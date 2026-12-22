"""Sales aggregation — nightly daily rollups + the Sales-tab summary read path.

Why: the dashboard used to download EVERY order in the range to compute the
summary cards client-side. Now the aggregates come from daily rollup tables
(sales_daily_test / sales_item_daily_test / sales_qr_daily_test); orders_test is
touched only for "today" (merged in live) or the paged orders table.

Rollups are rebuilt per (location, day) idempotently. Hour-level detail (peak
hour, hourly trend) is deliberately NOT rolled up — it's served live and only
offered for the Today / Yesterday ranges. The UPI-QR / cash drill-down filter
also falls back to a live scan (rollups can't slice arbitrary per-QR subsets).

All Python aggregation mirrors web/src/insights.js exactly so numbers match.
"""
from datetime import datetime, timezone, timedelta, date
from typing import Any, Dict, List, Optional, Tuple

from psycopg2.extras import RealDictCursor, execute_values

IST = timezone(timedelta(hours=5, minutes=30))


def ist_today() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()


# ─── Per-order helpers (mirror insights.js) ─────────────────────────────
def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def qr_key(o: Dict[str, Any]) -> str:
    nick = (o.get("qr_nickname") or "").strip()
    if nick:
        return nick
    qid = o.get("qr_id")
    return qid[-6:] if qid else "unknown"


def cash_portion(o: Dict[str, Any]) -> float:
    if o.get("cash_amount") is not None:
        return _num(o["cash_amount"])
    return _num(o.get("total")) if o.get("payment_method") == "cash" else 0.0


def upi_portion(o: Dict[str, Any]) -> float:
    if o.get("upi_amount") is not None:
        return _num(o["upi_amount"])
    return _num(o.get("total")) if o.get("payment_method") == "upi" else 0.0


def _ist_hour(o: Dict[str, Any]) -> int:
    dt = o.get("created_at")
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt is None:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).hour % 24


def day_totals(rows: List[Dict[str, Any]]) -> Dict[str, float]:
    """summarizePayment + cash_orders, over a set of orders."""
    t = {"order_count": 0, "revenue": 0.0, "cash_amount": 0.0, "upi_amount": 0.0,
         "cash_count": 0, "upi_count": 0, "mix_count": 0, "cash_orders": 0}
    for o in rows:
        t["order_count"] += 1
        t["revenue"] += _num(o.get("total"))
        t["cash_amount"] += cash_portion(o)
        t["upi_amount"] += upi_portion(o)
        pm = o.get("payment_method")
        if pm == "cash":
            t["cash_count"] += 1
        elif pm == "upi":
            t["upi_count"] += 1
        elif pm == "mix":
            t["mix_count"] += 1
        if cash_portion(o) > 0:
            t["cash_orders"] += 1
    return t


def item_qty(rows: List[Dict[str, Any]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for o in rows:
        for it in (o.get("items") or []):
            name = it.get("name")
            if not name:
                continue
            out[name] = out.get(name, 0) + _num(it.get("qty"))
    return out


def qr_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for o in rows:
        portion = upi_portion(o)
        if portion <= 0:
            continue
        k = qr_key(o)
        e = out.setdefault(k, {"count": 0, "revenue": 0.0})
        e["count"] += 1
        e["revenue"] += portion
    return out


def per_location(rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    for o in rows:
        lid = o.get("location_id")
        e = out.setdefault(lid, {"location_id": lid,
                                 "location_name": o.get("location_name") or f"#{lid}",
                                 "order_count": 0, "revenue": 0.0})
        e["order_count"] += 1
        e["revenue"] += _num(o.get("total"))
    return out


# ─── Date window (mirror insights.filterByDayRange bounds) ──────────────
def range_window(rng: str, today: date) -> Tuple[Optional[date], Optional[date]]:
    if rng == "today":
        return today, today
    if rng == "yesterday":
        y = today - timedelta(days=1)
        return y, y
    if rng == "week":
        return today - timedelta(days=today.weekday()), today   # Monday..today
    if rng == "month":
        return today.replace(day=1), today
    return None, today   # 'all' — no lower bound, through today


# ─── Rollup writers ─────────────────────────────────────────────────────
def rollup_day(cur, d: date) -> None:
    """Authoritatively (re)build the 3 rollup tables for one IST day. Idempotent:
    deletes that day's rows first, then reinserts from orders_test."""
    ds = d.isoformat()
    cur.execute("DELETE FROM sales_daily_test WHERE ist_date = %s", (ds,))
    cur.execute(
        """
        INSERT INTO sales_daily_test
            (location_id, ist_date, order_count, revenue, cash_amount, upi_amount,
             cash_count, upi_count, mix_count, cash_orders)
        SELECT location_id, ist_date, COUNT(*), COALESCE(SUM(total),0),
               COALESCE(SUM(cash_amount),0), COALESCE(SUM(upi_amount),0),
               COUNT(*) FILTER (WHERE payment_method='cash'),
               COUNT(*) FILTER (WHERE payment_method='upi'),
               COUNT(*) FILTER (WHERE payment_method='mix'),
               COUNT(*) FILTER (WHERE cash_amount > 0)
        FROM orders_test WHERE ist_date = %s
        GROUP BY location_id, ist_date
        """,
        (ds,),
    )
    cur.execute("DELETE FROM sales_item_daily_test WHERE ist_date = %s", (ds,))
    cur.execute(
        """
        INSERT INTO sales_item_daily_test (location_id, ist_date, item_name, qty, revenue)
        SELECT o.location_id, o.ist_date, e->>'name',
               COALESCE(SUM((e->>'qty')::numeric), 0),
               COALESCE(SUM((e->>'qty')::numeric * COALESCE((e->>'price')::numeric, 0)), 0)
        FROM orders_test o, jsonb_array_elements(o.items) e
        WHERE o.ist_date = %s AND (e->>'name') IS NOT NULL
        GROUP BY o.location_id, o.ist_date, e->>'name'
        """,
        (ds,),
    )
    cur.execute("DELETE FROM sales_qr_daily_test WHERE ist_date = %s", (ds,))
    cur.execute(
        """
        INSERT INTO sales_qr_daily_test (location_id, ist_date, qr_key, upi_count, upi_revenue)
        SELECT location_id, ist_date,
               COALESCE(NULLIF(qr_nickname, ''), RIGHT(qr_id, 6), 'unknown'),
               COUNT(*), COALESCE(SUM(upi_amount), 0)
        FROM orders_test WHERE ist_date = %s AND upi_amount > 0
        GROUP BY location_id, ist_date,
                 COALESCE(NULLIF(qr_nickname, ''), RIGHT(qr_id, 6), 'unknown')
        """,
        (ds,),
    )


def rollup_missing(cur, upto: Optional[date] = None) -> Dict[str, Any]:
    """Roll up every PAST day (< today) that has orders but no daily rollup yet.
    First run = full backfill; later runs = fill gaps. Cheap once caught up."""
    today = ist_today()
    cur.execute(
        """
        SELECT DISTINCT o.ist_date FROM orders_test o
        WHERE o.ist_date < %s
          AND NOT EXISTS (SELECT 1 FROM sales_daily_test s WHERE s.ist_date = o.ist_date)
        ORDER BY o.ist_date
        """,
        (today.isoformat(),),
    )
    days = [r["ist_date"] for r in cur.fetchall()]
    for d in days:
        rollup_day(cur, d)
    return {"rolled": [d.isoformat() for d in days], "count": len(days)}


def _ensure_rolled(cur, from_d: Optional[date], to_d: date) -> None:
    """Roll up any day in [from_d..to_d] that has orders but no rollup yet. Used
    on read (bounded to the viewed window) so the rollup path never silently
    undercounts before the nightly job / backfill has run. from_d None ('all')
    starts at the earliest order date."""
    if to_d is None:
        return
    if from_d is None:
        cur.execute("SELECT MIN(ist_date) AS m FROM orders_test")
        row = cur.fetchone()
        from_d = row["m"] if row else None
        if from_d is None:
            return
    cur.execute(
        """
        SELECT DISTINCT o.ist_date FROM orders_test o
        WHERE o.ist_date >= %s AND o.ist_date <= %s
          AND NOT EXISTS (SELECT 1 FROM sales_daily_test s WHERE s.ist_date = o.ist_date)
        ORDER BY o.ist_date
        """,
        (from_d.isoformat(), to_d.isoformat()),
    )
    for r in cur.fetchall():
        rollup_day(cur, r["ist_date"])


def rollup_recent(cur, days_back: int = 3) -> Dict[str, Any]:
    """Nightly: authoritatively rebuild the last N past days (catches late-arriving
    orders / edits), THEN fill any older gaps. 'today' is never rolled (served live)."""
    today = ist_today()
    rebuilt = []
    for i in range(1, days_back + 1):
        d = today - timedelta(days=i)
        rollup_day(cur, d)
        rebuilt.append(d.isoformat())
    gaps = rollup_missing(cur)
    return {"rebuilt": rebuilt, "backfilled": gaps["count"]}


# ─── Read path ──────────────────────────────────────────────────────────
_ORDER_COLS = ("o.total, o.payment_method, o.cash_amount, o.upi_amount, o.ist_date, "
               "o.created_at, o.location_id, l.name AS location_name, "
               "o.qr_nickname, o.qr_id, o.items")


def _fetch_orders(cur, scope_ids: List[int], from_d: Optional[date], to_d: date) -> List[Dict[str, Any]]:
    where = ["o.location_id = ANY(%s)"]
    params: List[Any] = [scope_ids]
    if from_d is not None:
        where.append("o.ist_date >= %s"); params.append(from_d.isoformat())
    where.append("o.ist_date <= %s"); params.append(to_d.isoformat())
    cur.execute(
        f"SELECT {_ORDER_COLS} FROM orders_test o JOIN locations_test l ON l.id = o.location_id "
        f"WHERE {' AND '.join(where)}",
        params,
    )
    return [dict(r) for r in cur.fetchall()]


def _empty_summary(rng: str) -> Dict[str, Any]:
    x_label = "Hour" if rng in ("today", "yesterday") else ("Month" if rng == "all" else "Day")
    return {
        "summary": {"total": 0, "count": 0, "cashRev": 0, "cashCount": 0, "upiRev": 0, "upiCount": 0, "mixCount": 0},
        "topItem": None, "aov": 0, "peak": None,
        "tvy": {"today": {"revenue": 0, "count": 0}, "yesterday": {"revenue": 0, "count": 0}, "deltaPct": None},
        "trend": {"buckets": [], "xLabel": x_label},
        "byLocation": [], "qrList": [], "cashSummary": {"count": 0, "revenue": 0},
    }


def _summary_block(totals: Dict[str, float]) -> Dict[str, float]:
    return {
        "total": totals["revenue"], "count": totals["order_count"],
        "cashRev": totals["cash_amount"], "cashCount": totals["cash_count"],
        "upiRev": totals["upi_amount"], "upiCount": totals["upi_count"],
        "mixCount": totals["mix_count"],
    }


def _tvy(cur, scope_ids: List[int], today: date) -> Dict[str, Any]:
    """Today (live) vs yesterday (rollup, else live) — unfiltered by qr, per insights."""
    y = today - timedelta(days=1)
    cur.execute(
        "SELECT COALESCE(SUM(total),0) AS rev, COUNT(*) AS cnt FROM orders_test "
        "WHERE location_id = ANY(%s) AND ist_date = %s", (scope_ids, today.isoformat()))
    tr = cur.fetchone()
    cur.execute(
        "SELECT COALESCE(SUM(revenue),0) AS rev, COALESCE(SUM(order_count),0) AS cnt "
        "FROM sales_daily_test WHERE location_id = ANY(%s) AND ist_date = %s", (scope_ids, y.isoformat()))
    yr = cur.fetchone()
    if (yr["cnt"] or 0) == 0:   # yesterday not rolled up yet → live
        cur.execute(
            "SELECT COALESCE(SUM(total),0) AS rev, COUNT(*) AS cnt FROM orders_test "
            "WHERE location_id = ANY(%s) AND ist_date = %s", (scope_ids, y.isoformat()))
        yr = cur.fetchone()
    t_rev, y_rev = _num(tr["rev"]), _num(yr["rev"])
    delta = None if y_rev == 0 else ((t_rev - y_rev) / y_rev) * 100
    return {"today": {"revenue": t_rev, "count": tr["cnt"]},
            "yesterday": {"revenue": y_rev, "count": yr["cnt"]}, "deltaPct": delta}


def _top_item(qty_map: Dict[str, float]) -> Optional[Dict[str, Any]]:
    best, best_qty = None, 0
    for name, qty in qty_map.items():
        if qty > best_qty:
            best, best_qty = name, qty
    return {"name": best, "qty": best_qty} if best else None


def _qr_list(bd: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
    out = [{"key": k, "count": v["count"], "revenue": v["revenue"]} for k, v in bd.items()]
    out.sort(key=lambda x: -x["count"])
    return out


def _peak(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    buckets = [0] * 24
    for o in rows:
        buckets[_ist_hour(o)] += 1
    best_h, best_c = 0, 0
    for h in range(24):
        if buckets[h] > best_c:
            best_h, best_c = h, buckets[h]
    return {"hour": best_h, "count": best_c}


def _hourly_trend(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    buckets = [{"label": f"{h:02d}", "revenue": 0.0, "count": 0} for h in range(24)]
    for o in rows:
        b = buckets[_ist_hour(o)]
        b["revenue"] += _num(o.get("total"))
        b["count"] += 1
    return {"buckets": buckets, "xLabel": "Hour"}


def summary(cur, scope_ids: List[int], rng: str, qr: Optional[str] = None) -> Dict[str, Any]:
    """The Sales-tab summary. scope_ids already resolved (realm/scope/location)."""
    if not scope_ids:
        return _empty_summary(rng)
    today = ist_today()
    win_from, win_to = range_window(rng, today)
    out = _empty_summary(rng)
    out["tvy"] = _tvy(cur, scope_ids, today)

    live = qr is not None and qr != "" or rng in ("today", "yesterday")
    if live:
        # LIVE path: single-day ranges, or a QR/cash drill-down rollups can't slice.
        rows = _fetch_orders(cur, scope_ids, win_from, win_to)
        # qrList + cashSummary are always from the UNFILTERED window (the dropdown
        # lists every QR even while one is selected — mirrors availableQrs).
        bd = qr_breakdown(rows)
        out["qrList"] = _qr_list(bd)
        cash_rows = [o for o in rows if cash_portion(o) > 0]
        out["cashSummary"] = {"count": len(cash_rows),
                              "revenue": sum(cash_portion(o) for o in cash_rows)}
        if qr == "__cash__":
            rows = cash_rows
        elif qr:
            rows = [o for o in rows if upi_portion(o) > 0 and qr_key(o) == qr]
        totals = day_totals(rows)
        out["summary"] = _summary_block(totals)
        out["aov"] = (totals["revenue"] / totals["order_count"]) if totals["order_count"] else 0
        out["topItem"] = _top_item(item_qty(rows))
        loc = per_location(rows)
        out["byLocation"] = sorted(loc.values(), key=lambda r: -r["revenue"])
        out["peak"] = _peak(rows)                        # today/yesterday only
        out["trend"] = _hourly_trend(rows)               # hourly, this single day
        return out

    # ROLLUP path: week / month / all, no drill-down. Past from rollups, today live.
    past_to = today - timedelta(days=1)
    # Self-heal: roll up any PAST day in this window that isn't rolled up yet, so
    # week/month/all work immediately without a separate backfill step. Bounded to
    # the window; idempotent; a no-op once the days are present. (Caller commits.)
    _ensure_rolled(cur, win_from, past_to)
    today_rows = _fetch_orders(cur, scope_ids, today, today)
    t_tot = day_totals(today_rows)

    # Totals
    cur.execute(
        "SELECT COALESCE(SUM(revenue),0) rev, COALESCE(SUM(order_count),0) cnt, "
        "COALESCE(SUM(cash_amount),0) ca, COALESCE(SUM(upi_amount),0) ua, "
        "COALESCE(SUM(cash_count),0) cc, COALESCE(SUM(upi_count),0) uc, "
        "COALESCE(SUM(mix_count),0) mc, COALESCE(SUM(cash_orders),0) co "
        "FROM sales_daily_test WHERE location_id = ANY(%s) AND ist_date >= %s AND ist_date <= %s",
        (scope_ids, (win_from.isoformat() if win_from else "0001-01-01"), past_to.isoformat()))
    p = cur.fetchone()
    out["summary"] = {
        "total": _num(p["rev"]) + t_tot["revenue"], "count": (p["cnt"] or 0) + t_tot["order_count"],
        "cashRev": _num(p["ca"]) + t_tot["cash_amount"], "cashCount": (p["cc"] or 0) + t_tot["cash_count"],
        "upiRev": _num(p["ua"]) + t_tot["upi_amount"], "upiCount": (p["uc"] or 0) + t_tot["upi_count"],
        "mixCount": (p["mc"] or 0) + t_tot["mix_count"],
    }
    out["aov"] = (out["summary"]["total"] / out["summary"]["count"]) if out["summary"]["count"] else 0
    out["cashSummary"] = {"count": (p["co"] or 0) + t_tot["cash_orders"],
                          "revenue": _num(p["ca"]) + t_tot["cash_amount"]}

    # Per-location (rollup past + today live)
    loc: Dict[int, Dict[str, Any]] = {}
    cur.execute(
        "SELECT s.location_id, l.name AS location_name, SUM(s.order_count) cnt, SUM(s.revenue) rev "
        "FROM sales_daily_test s JOIN locations_test l ON l.id = s.location_id "
        "WHERE s.location_id = ANY(%s) AND s.ist_date >= %s AND s.ist_date <= %s "
        "GROUP BY s.location_id, l.name",
        (scope_ids, (win_from.isoformat() if win_from else "0001-01-01"), past_to.isoformat()))
    for r in cur.fetchall():
        loc[r["location_id"]] = {"location_id": r["location_id"], "location_name": r["location_name"],
                                 "order_count": r["cnt"] or 0, "revenue": _num(r["rev"])}
    for lid, e in per_location(today_rows).items():
        cur_e = loc.setdefault(lid, {"location_id": lid, "location_name": e["location_name"], "order_count": 0, "revenue": 0.0})
        cur_e["order_count"] += e["order_count"]; cur_e["revenue"] += e["revenue"]
    out["byLocation"] = sorted(loc.values(), key=lambda r: -r["revenue"])

    # Top item (rollup past + today live)
    qty: Dict[str, float] = {}
    cur.execute(
        "SELECT item_name, SUM(qty) q FROM sales_item_daily_test "
        "WHERE location_id = ANY(%s) AND ist_date >= %s AND ist_date <= %s GROUP BY item_name",
        (scope_ids, (win_from.isoformat() if win_from else "0001-01-01"), past_to.isoformat()))
    for r in cur.fetchall():
        qty[r["item_name"]] = _num(r["q"])
    for name, q in item_qty(today_rows).items():
        qty[name] = qty.get(name, 0) + q
    out["topItem"] = _top_item(qty)

    # QR list (rollup past + today live)
    bd: Dict[str, Dict[str, float]] = {}
    cur.execute(
        "SELECT qr_key, SUM(upi_count) c, SUM(upi_revenue) r FROM sales_qr_daily_test "
        "WHERE location_id = ANY(%s) AND ist_date >= %s AND ist_date <= %s GROUP BY qr_key",
        (scope_ids, (win_from.isoformat() if win_from else "0001-01-01"), past_to.isoformat()))
    for r in cur.fetchall():
        bd[r["qr_key"]] = {"count": r["c"] or 0, "revenue": _num(r["r"])}
    for k, v in qr_breakdown(today_rows).items():
        e = bd.setdefault(k, {"count": 0, "revenue": 0.0})
        e["count"] += v["count"]; e["revenue"] += v["revenue"]
    out["qrList"] = _qr_list(bd)

    # Trend (daily buckets for week/month; monthly for all) — past rollup + today live
    out["trend"] = _daily_trend(cur, scope_ids, rng, win_from, past_to, today, t_tot)
    out["peak"] = None   # hour detail is today/yesterday-only (served in the live path)
    return out


def _daily_trend(cur, scope_ids, rng, win_from, past_to, today, today_tot) -> Dict[str, Any]:
    # per-day revenue/count from rollup (past)
    by_date: Dict[str, Dict[str, float]] = {}
    cur.execute(
        "SELECT ist_date, SUM(revenue) rev, SUM(order_count) cnt FROM sales_daily_test "
        "WHERE location_id = ANY(%s) AND ist_date >= %s AND ist_date <= %s GROUP BY ist_date",
        (scope_ids, (win_from.isoformat() if win_from else "0001-01-01"), past_to.isoformat()))
    for r in cur.fetchall():
        by_date[r["ist_date"].isoformat()] = {"revenue": _num(r["rev"]), "count": r["cnt"] or 0}
    by_date[today.isoformat()] = {"revenue": today_tot["revenue"], "count": today_tot["order_count"]}

    if rng == "all":
        by_month: Dict[str, Dict[str, float]] = {}
        for ds, v in by_date.items():
            m = ds[:7]
            e = by_month.setdefault(m, {"revenue": 0.0, "count": 0})
            e["revenue"] += v["revenue"]; e["count"] += v["count"]
        buckets = [{"label": m, "revenue": e["revenue"], "count": e["count"]}
                   for m, e in sorted(by_month.items())]
        return {"buckets": buckets, "xLabel": "Month"}

    # week: Monday..today (weekday short label); month: 1st..today (day-of-month label)
    start = today - timedelta(days=today.weekday()) if rng == "week" else today.replace(day=1)
    buckets = []
    d = start
    while d <= today:
        v = by_date.get(d.isoformat(), {"revenue": 0.0, "count": 0})
        label = d.strftime("%a") if rng == "week" else f"{d.day:02d}"
        buckets.append({"label": label, "revenue": v["revenue"], "count": v["count"]})
        d += timedelta(days=1)
    return {"buckets": buckets, "xLabel": "Day" if rng == "week" else "Day of month"}
