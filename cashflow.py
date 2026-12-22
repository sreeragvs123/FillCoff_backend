"""Cashflow waterfall engine — PROPRIETARY P&L distribution logic.

This module is the single source of truth for how revenue is split among
partners (royalties, skims, owner cuts, 50/50 splits, etc.). It lives entirely
server-side. The client NEVER receives the rule semantics (method / value /
amount_basis / rule_key) — only fully-computed Sankey geometry + amounts.
Do NOT port any of this into the frontend bundle.

Model
-----
Money lives in named *pools*. Two are built-in:
  - ``net_sales``   : frozen reference (the bill total); never drained. Percent
                      rules that quote "% of net sales" read this constant.
  - ``unallocated`` : the working balance; starts = net_sales. Everything drains
                      from here. Whatever remains after tier-1 deductions IS the
                      "remaining profit" that later rules split. Rendered as the
                      "Net Sales" source node (the frozen pool is not drawn).

Each rule moves money along one edge:
  - ``percent``   : value x balance(amount_basis)  (basis defaults to drains_from;
                    set it to ``net_sales`` for a royalty-style cut of the top line)
  - ``remainder`` : the entire current balance of drains_from
  - ``fixed``     : a flat amount

COGS + expenses are injected as built-in deductions (never user-editable), so an
owner's reported expenses and the WEF-resolved cost of goods both leave the top.

Conservation: after every edge runs, ``unallocated`` must land at ~0 and the sum
of all sink pools must equal net_sales. A leftover is surfaced as ``residual`` so
a mis-configured cart is caught instead of silently losing money.
"""

from collections import defaultdict, deque
from typing import Any, Dict, List, Optional

NET_SALES = "net_sales"      # frozen reference pool (percent basis); not drawn
UNALLOCATED = "unallocated"  # working balance; drawn as the "Net Sales" source
COST_POOLS = {"cogs", "expenses"}   # deductions, not partner payouts

# Pretty labels for built-in pools; unknown (user-defined party) pools are
# title-cased. Only affects display — no business logic.
POOL_LABELS = {
    UNALLOCATED: "Net Sales",
    "adil_royalty": "Adil royalty",
    "cogs": "COGS",
    "expenses": "Expenses",
}

EPS = 0.005   # rupee tolerance for "fully allocated"


def _pretty(name: str) -> str:
    return POOL_LABELS.get(name, name.replace("_", " ").title())


def _topo_order(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Order wires so a pool is fully funded before it's drained (Kahn topological
    sort over drains_from → pays_to). ``seq`` only breaks ties between wires
    leaving the SAME node (drain priority). Any wires left over by a cycle are
    appended in seq order — move() clamps to the live balance, so a cycle can't
    loop money or crash. This is what makes downstream splits non-zero regardless
    of the order the user added them."""
    n = len(rules)
    if n <= 1:
        return list(rules)
    nodes = {UNALLOCATED}
    for r in rules:
        nodes.add(r["drains_from"]); nodes.add(r["pays_to"])
    succ: Dict[str, List[int]] = defaultdict(list)   # node -> outgoing rule indices
    indeg: Dict[str, int] = {node: 0 for node in nodes}
    for i, r in enumerate(rules):
        succ[r["drains_from"]].append(i)
        indeg[r["pays_to"]] += 1

    ready = deque(sorted(node for node in nodes if indeg[node] == 0))
    order: List[int] = []
    used = [False] * n
    while ready:
        node = ready.popleft()
        # Among wires leaving the same node: fixed/percent come off first, then
        # "remainder" sweeps whatever is left (so the catch-all is always last).
        # seq is a stable tiebreak only — there is no user-facing priority.
        for i in sorted(succ[node], key=lambda j: (rules[j].get("method") == "remainder", rules[j].get("seq", 0))):
            order.append(i); used[i] = True
            tgt = rules[i]["pays_to"]
            indeg[tgt] -= 1
            if indeg[tgt] == 0:
                ready.append(tgt)
    for i in sorted((j for j in range(n) if not used[j]), key=lambda j: rules[j].get("seq", 0)):
        order.append(i)
    return [rules[i] for i in order]


def evaluate(net_sales: float, cogs: float, expenses: float,
             rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run the waterfall. ``rules`` are the resolved (WEF-picked) wires; they are
    re-ordered topologically here so fill-before-drain always holds. Returns
    pools, ordered transfers, payouts, a plain-English trace, and the residual."""
    net_sales = round(float(net_sales or 0), 2)
    cogs = round(float(cogs or 0), 2)
    expenses = round(float(expenses or 0), 2)

    pools: Dict[str, float] = defaultdict(float)
    pools[NET_SALES] = net_sales      # frozen reference
    pools[UNALLOCATED] = net_sales    # working balance

    transfers: List[Dict[str, Any]] = []
    trace: List[str] = []

    def move(src: str, dst: str, amt: float, label: str):
        amt = round(min(amt, pools[src]), 2)   # never over-drain a pool
        if amt <= 0:
            return
        pools[src] -= amt
        pools[dst] += amt
        transfers.append({"from": src, "to": dst, "amount": round(amt, 2), "label": label})

    # ── Built-in deductions (COGS + reported expenses) leave the top first ──
    if cogs > 0:
        move(UNALLOCATED, "cogs", cogs, "Cost of goods (WEF)")
        trace.append(f"COGS {_rs(cogs)} deducted from net sales")
    if expenses > 0:
        move(UNALLOCATED, "expenses", expenses, "Operating expenses")
        trace.append(f"Expenses {_rs(expenses)} deducted from net sales")

    # ── User-defined distribution rules, in topological (fill-before-drain) order ──
    # A pool's balance is FROZEN the moment its distribution starts, so every
    # percent wire off that pool is a share of the same number. That makes equal
    # splits exact and order-independent: 25% × 4 = 25% each, 50% + 50% = 50/50,
    # regardless of which wire runs first. ``remainder`` still sweeps whatever is
    # actually left. net_sales is always frozen (the top-line reference).
    frozen: Dict[str, float] = {NET_SALES: net_sales}
    for r in _topo_order(rules):
        method = r["method"]
        src = r["drains_from"]
        dst = r["pays_to"]
        if src not in frozen:
            frozen[src] = pools.get(src, 0.0)   # snapshot before this pool is drained
        label = r.get("label") or f"{_pretty(src)} -> {_pretty(dst)}"
        if method == "fixed":
            amt = float(r.get("value") or 0)
        elif method == "percent":
            basis = r.get("amount_basis") or src
            base_val = frozen.get(basis, pools.get(basis, 0.0))
            amt = float(r.get("value") or 0) * base_val
        elif method == "remainder":
            amt = pools.get(src, 0.0)
        else:
            raise ValueError(f"Unknown method: {method}")
        before = pools[src]
        move(src, dst, amt, label)
        moved = round(before - pools[src], 2)
        trace.append(f"{label}: {_rs(moved)} ({_pretty(src)} -> {_pretty(dst)})")

    residual = round(pools[UNALLOCATED], 2)

    # Partner payouts = every non-cost, non-working pool with a positive balance.
    payouts = {
        name: round(bal, 2)
        for name, bal in pools.items()
        if bal > EPS and name not in (NET_SALES, UNALLOCATED) and name not in COST_POOLS
    }

    return {
        "net_sales": net_sales,
        "cogs": cogs,
        "expenses": expenses,
        "pools": dict(pools),
        "transfers": transfers,
        "payouts": payouts,
        "trace": trace,
        "residual": residual,
    }


def _rs(n: float) -> str:
    return f"Rs.{n:,.2f}".rstrip("0").rstrip(".")


# ─── Sankey layout (server-side geometry so the client is a dumb renderer) ───

def _layout(result: Dict[str, Any], width: float = 1000.0, height: float = 540.0,
            pad: float = 16.0, node_w: float = 20.0, node_gap: float = 12.0) -> Dict[str, Any]:
    """Turn the evaluated transfers into absolute SVG geometry: node rects and
    ribbon paths. The client draws exactly what it's told — no math, no logic."""
    net_sales = result["net_sales"]
    transfers = result["transfers"]

    # Node set (exclude the frozen reference pool; it's never drawn).
    order: List[str] = [UNALLOCATED]
    seen = {UNALLOCATED}
    for t in transfers:
        for n in (t["from"], t["to"]):
            if n != NET_SALES and n not in seen:
                seen.add(n)
                order.append(n)

    # Depth = longest path from the source (transfers are already topo-ordered).
    depth: Dict[str, int] = {UNALLOCATED: 0}
    for t in transfers:
        if t["from"] == NET_SALES:
            continue
        depth.setdefault(t["from"], 0)
        depth[t["to"]] = max(depth.get(t["to"], 0), depth[t["from"]] + 1)
    for n in order:
        depth.setdefault(n, 0)
    max_depth = max(depth.values()) if depth else 0

    # Throughput per node (its visual height basis).
    inflow: Dict[str, float] = defaultdict(float)
    outflow: Dict[str, float] = defaultdict(float)
    for t in transfers:
        outflow[t["from"]] += t["amount"]
        inflow[t["to"]] += t["amount"]
    thru = {n: max(inflow[n], outflow[n], net_sales if n == UNALLOCATED else 0.0) for n in order}

    # Columns by depth.
    cols: Dict[int, List[str]] = defaultdict(list)
    for n in order:
        cols[depth[n]].append(n)

    # Scale amounts -> pixels using the busiest column so it fits vertically.
    usable_h = height - 2 * pad
    scale = 1.0
    for d, ns in cols.items():
        col_amt = sum(thru[n] for n in ns)
        if col_amt <= 0:
            continue
        avail = usable_h - node_gap * (len(ns) - 1)
        scale = min(scale, avail / col_amt) if scale != 1.0 else avail / col_amt
    if scale <= 0 or scale == float("inf"):
        scale = 1.0

    col_span = (width - 2 * pad - node_w) / max(max_depth, 1)

    rects: Dict[str, Dict[str, Any]] = {}
    nodes_out: List[Dict[str, Any]] = []
    for d in sorted(cols.keys()):
        ns = cols[d]
        total_h = sum(thru[n] * scale for n in ns) + node_gap * (len(ns) - 1)
        y = pad + max(0.0, (usable_h - total_h) / 2)
        x = pad + d * col_span
        for n in ns:
            h = max(thru[n] * scale, 2.0)
            rect = {"x": round(x, 2), "y": round(y, 2), "w": node_w, "h": round(h, 2)}
            rects[n] = rect
            amount = net_sales if n == UNALLOCATED else max(inflow[n], outflow[n])
            nodes_out.append({
                "id": n,
                "label": _pretty(n),
                "amount": round(amount, 2),
                "kind": _kind(n),
                "x": rect["x"], "y": rect["y"], "w": rect["w"], "h": rect["h"],
                # anchor for the text label (source labels sit left, others right)
                "labelX": round(rect["x"] - 6 if d == 0 else rect["x"] + node_w + 6, 2),
                "labelY": round(y + h / 2, 2),
                "labelAnchor": "end" if d == 0 else "start",
            })
            y += h + node_gap

    # Ribbons: stack bands along each node's edge in transfer order.
    out_off: Dict[str, float] = defaultdict(float)
    in_off: Dict[str, float] = defaultdict(float)
    links_out: List[Dict[str, Any]] = []
    for t in transfers:
        src = UNALLOCATED if t["from"] == NET_SALES else t["from"]
        dst = t["to"]
        if src not in rects or dst not in rects:
            continue
        s, d = rects[src], rects[dst]
        w = t["amount"] * scale
        y1 = s["y"] + out_off[src]; out_off[src] += w
        y2 = d["y"] + in_off[dst]; in_off[dst] += w
        x1 = s["x"] + s["w"]; x2 = d["x"]
        mx = (x1 + x2) / 2
        path = (f"M{x1:.2f},{y1:.2f} C{mx:.2f},{y1:.2f} {mx:.2f},{y2:.2f} {x2:.2f},{y2:.2f} "
                f"L{x2:.2f},{y2 + w:.2f} C{mx:.2f},{y2 + w:.2f} {mx:.2f},{y1 + w:.2f} {x1:.2f},{y1 + w:.2f} Z")
        links_out.append({
            "from": src, "to": dst,
            "label": t["label"],
            "amount": round(t["amount"], 2),
            "kind": _kind(dst),
            "path": path,
        })

    return {"width": width, "height": height, "nodes": nodes_out, "links": links_out}


def _kind(name: str) -> str:
    if name in (UNALLOCATED, NET_SALES):
        return "source"
    if name in COST_POOLS:
        return "cost"
    if name.endswith("_royalty") or name == "adil_royalty":
        return "pool"
    return "party"


def compute_flow(net_sales: float, cogs: float, expenses: float,
                 rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Full pipeline: evaluate the waterfall then lay it out. Returns the exact
    JSON the client renders (geometry + amounts + labels + trace).

    Two render payloads are included so the UI can toggle without recomputing:
      - ``sankey`` : absolute SVG geometry (legacy dumb renderer)
      - ``graph``  : node balances + edges for the React Flow canvas (positions
                     come from the per-cart saved layout; the client places them)
    """
    result = evaluate(net_sales, cogs, expenses, rules)
    sankey = _layout(result)
    graph = _graph(result)
    return {
        "totals": {
            "net_sales": result["net_sales"],
            "cogs": result["cogs"],
            "expenses": result["expenses"],
            "residual": result["residual"],
        },
        "payouts": [
            {"party": _pretty(k), "id": k, "amount": v}
            for k, v in sorted(result["payouts"].items(), key=lambda kv: -kv[1])
        ],
        "sankey": sankey,
        "graph": graph,
        "trace": result["trace"],
        # residual != 0 means the rules don't fully allocate net sales — a config bug.
        "balanced": abs(result["residual"]) <= EPS,
    }


def _graph(result: Dict[str, Any]) -> Dict[str, Any]:
    """Node balances + edges for the interactive canvas. No coordinates here —
    the client overlays the cart's saved layout. Still fully server-computed, so
    the split math never ships to the browser: the client only sees final rupee
    amounts per node/edge, not how they were derived."""
    transfers = result["transfers"]
    pools = result["pools"]

    inflow: Dict[str, float] = defaultdict(float)
    outflow: Dict[str, float] = defaultdict(float)
    for t in transfers:
        outflow[t["from"]] += t["amount"]
        inflow[t["to"]] += t["amount"]

    # Every pool that saw activity becomes a node (frozen reference excluded).
    keys = [UNALLOCATED]
    seen = {UNALLOCATED, NET_SALES}
    for t in transfers:
        for n in (t["from"], t["to"]):
            if n not in seen:
                seen.add(n)
                keys.append(n)

    def amount(n: str) -> float:
        # The inlet's headline number is the top-line; leaves show what they got.
        if n == UNALLOCATED:
            return result["net_sales"]
        return round(max(inflow[n], outflow[n]), 2)

    nodes = [{
        "id": n,
        "label": _pretty(n),
        "kind": _kind(n),
        "amount": amount(n),
        "balance": round(pools.get(n, 0.0), 2),   # what's left sitting in the pool
    } for n in keys]

    edges = [{
        "from": t["from"],
        "to": t["to"],
        "amount": round(t["amount"], 2),
        "label": t["label"],
    } for t in transfers]

    return {
        "nodes": nodes,
        "edges": edges,
        "net_sales": result["net_sales"],
        "residual": result["residual"],
    }
