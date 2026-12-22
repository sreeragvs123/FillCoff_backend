"""Cashflow v2 — editable central-spine ("T-bone") waterfall engine. PROPRIETARY.

Pure and server-side. Given the seeded net_sales, per-expense data amounts, and a
snapshot's typed node/wire set, it runs the ordered waterfall and returns each
node's amount + deficit + display flags, the edge flows, and the spine's running
balance. All money math stays here — the client only renders returned numbers.

Node kinds
----------
  net_sales   : the one source; seeded from real sales; outflow only.
  pool        : bi-directional intermediate (in + out).
  stakeholder : inflow sink; a real owner/FO user account.
  expense     : inflow sink; amount is DATA-DRIVEN (GRN/OPEX/travel/tax).
  residual    : the one final sink; floors at 0 (a loss shows as expense deficits).

Wires carry ``method`` and a ``level`` (priority):
  percent   : value% (0-100) of the source's FROZEN balance.
  fixed     : a flat ₹ amount.
  remainder : whatever is left in the source.
A pool's balance is frozen the instant its distribution starts, so every percent
wire off it shares one base — 25%×4 = 25% each, 50%+50% = 50/50, order-independent.
Equal ``level`` = parallel (same frozen base); higher level = later (sequential).
"""

from collections import defaultdict, deque
from typing import Any, Dict, List

EPS = 0.005


def _order(nodes: List[Dict[str, Any]], wires: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pure node-topological execution order (Kahn): a node's OUTGOING wires run
    only after ALL its incoming wires have funded it — so a pool filled by a
    `rest` wire distributes the money it actually received. WITHIN one node's
    outgoing wires, fixed/percent run first (by level = the priority tier the
    user set by dragging), then `remainder` sweeps whatever is left — so a mid-
    spine `rest` can't starve expenses draining the SAME node. Cycle leftovers
    are appended (move() clamps, so no crash/loop)."""
    n = len(wires)
    if n <= 1:
        return list(wires)
    succ: Dict[str, List[int]] = defaultdict(list)   # node -> outgoing wire indices
    indeg: Dict[str, int] = defaultdict(int)
    keys = {x["node_key"] for x in nodes}
    for i, w in enumerate(wires):
        succ[w["source_key"]].append(i)
        indeg[w["target_key"]] += 1
        keys.add(w["source_key"]); keys.add(w["target_key"])
    for k in keys:
        indeg.setdefault(k, 0)
    # within a node: non-remainder first (by level), remainder last (by level)
    within = lambda j: (1 if wires[j]["method"] == "remainder" else 0, int(wires[j].get("level", 0)))
    q = deque(sorted(k for k in keys if indeg[k] == 0))
    order: List[int] = []
    used = [False] * n
    while q:
        node = q.popleft()
        for i in sorted(succ[node], key=within):
            order.append(i); used[i] = True
            tgt = wires[i]["target_key"]
            indeg[tgt] -= 1
            if indeg[tgt] == 0:
                q.append(tgt)
    for i in sorted((j for j in range(n) if not used[j]), key=within):
        order.append(i)
    return [wires[i] for i in order]


def evaluate(net_sales: float, nodes: List[Dict[str, Any]], wires: List[Dict[str, Any]],
             expense_amounts: Dict[str, float]) -> Dict[str, Any]:
    net_sales = round(float(net_sales or 0), 2)
    kind = {n["node_key"]: n["kind"] for n in nodes}
    pools: Dict[str, float] = defaultdict(float)
    ns_key = None
    residual_key = None
    for n in nodes:
        if n["kind"] == "net_sales":
            ns_key = n["node_key"]; pools[ns_key] = net_sales
        elif n["kind"] == "residual":
            residual_key = n["node_key"]

    transfers: List[Dict[str, Any]] = []
    deficit: Dict[str, float] = defaultdict(float)   # unmet fixed/expense demand
    demand: Dict[str, float] = defaultdict(float)     # target (want) for fixed/expense sinks
    frozen: Dict[str, float] = {}
    spine: List[Dict[str, Any]] = []                  # running balance of the spine per level

    def move(src: str, dst: str, amt: float) -> float:
        amt = round(min(amt, pools[src]), 2)
        if amt <= 0:
            return 0.0
        pools[src] -= amt
        pools[dst] += amt
        transfers.append({"source": src, "target": dst, "amount": amt})
        return amt

    ordered = _order(nodes, wires)
    cur_level = None
    for w in ordered:
        src = w["source_key"]; dst = w["target_key"]
        # Spine running balance: only track the central trunk (net_sales' own
        # outgoing wires), so pool-child wires don't add spurious chips.
        if src == ns_key:
            lvl = int(w.get("level", 0))
            if cur_level is not None and lvl != cur_level:
                spine.append({"level": cur_level, "balance": round(pools[ns_key], 2)})
            cur_level = lvl
        if src not in frozen:
            frozen[src] = pools[src]                  # snapshot before this pool drains
        if kind.get(dst) == "expense":
            want = round(float(expense_amounts.get(dst, 0.0)), 2)
            demand[dst] += want
            moved = move(src, dst, want)
            if want - moved > EPS:
                deficit[dst] += round(want - moved, 2)
        elif w["method"] == "fixed":
            want = float(w.get("value") or 0)
            demand[dst] += round(want, 2)
            moved = move(src, dst, want)
            if want - moved > EPS:
                deficit[dst] += round(want - moved, 2)
        elif w["method"] == "percent":
            move(src, dst, (float(w.get("value") or 0) / 100.0) * frozen[src])
        elif w["method"] == "remainder":
            move(src, dst, pools[src])
    if cur_level is not None and ns_key is not None:
        spine.append({"level": cur_level, "balance": round(pools[ns_key], 2)})

    # Residual = whatever is left on the SPINE (net_sales) after all deductions
    # and the remainder sweeps. Pools keep their own balance (a pool is a named
    # holding bucket, e.g. Fillcoff's share — not retained earnings). Floors at 0.
    leftover = 0.0
    for n in nodes:
        if n["kind"] == "net_sales":
            leftover += max(pools[n["node_key"]], 0.0)
    if residual_key is not None:
        pools[residual_key] += round(leftover, 2)

    inflow: Dict[str, float] = defaultdict(float)
    outflow: Dict[str, float] = defaultdict(float)
    for t in transfers:
        inflow[t["target"]] += t["amount"]
        outflow[t["source"]] += t["amount"]

    out_nodes = []
    for n in nodes:
        k = n["node_key"]
        if n["kind"] == "net_sales":
            amt = net_sales
        elif n["kind"] == "residual":
            amt = round(max(pools[k], 0.0), 2)
        else:
            amt = round(max(inflow[k], outflow[k], pools[k]), 2)
        out_nodes.append({
            "node_key": k, "kind": n["kind"], "name": n["name"],
            "ref_user_id": n.get("ref_user_id"), "expense_source": n.get("expense_source"),
            "x": n.get("x"), "y": n.get("y"),
            "amount": amt,
            "target": round(demand[k], 2) if k in demand else amt,
            "deficit": round(deficit.get(k, 0.0), 2),
            # 0-value stakeholders grey out (possible on a no-profit day).
            "greyed": (n["kind"] == "stakeholder" and amt <= EPS),
        })

    residual_amt = round(max(pools[residual_key], 0.0), 2) if residual_key is not None else round(max(leftover, 0.0), 2)
    return {
        "net_sales": net_sales,
        "residual": residual_amt,
        "nodes": out_nodes,
        "edges": transfers,
        "spine": spine,
    }
