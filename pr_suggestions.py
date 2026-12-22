"""V2 ERP POC #2 — PR-suggestion notification engine.

When a cart's live stock drops below its per-ingredient threshold, this module
pushes a silent FCM data message to the Franchise Owner (FO) that owns the
cart. Hourly-batch — the engine only fires after a sync (via POC #1) or via
the manual `/v1/admin/pr-suggestions/run` endpoint.

Two seams into main.py:
  1. `compute_live_stock(cur, cart_id, ist_date) -> {ingredient_id: float}`
     — canonical impl lives in main.py (POC #1 owns it). This module CONSUMES it.
     Until POC #1 lands, a lightweight stub is used (SUM of stock_ledger deltas,
     same shape as _compute_stock_rows).
  2. `notify_fo_pr_suggestion(fo_user_id, cart_id, cart_name, suggestions)`
     — OWNED here. main.py imports it from this module and calls it from the
     threshold check in the sync handler (POC #1).

No-spam contract:
  - One OPEN row per (cart, ingredient) in pr_suggestions_test suppresses
    further pushes for the same breach. When live_stock recovers ABOVE the
    threshold, the OPEN row is flipped to CLEARED, so the next breach fires
    a fresh push.
  - Runs get an audit row in sync_pull_events_test (reused table).
"""

from __future__ import annotations

import math
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from psycopg2.extras import RealDictCursor


# ─── Threshold math ────────────────────────────────────────────────────────

def _threshold_and_suggest(
    cur_stock: float,
    per_day: float,
    pack_size: float,
    waste_pct: float,
    cfg: Dict[str, Any],
) -> Tuple[float, float]:
    """Returns (threshold, suggested_reorder_qty) using the same formula
    _compute_stock_rows uses. threshold = 0 when there's no consumption
    history — never trigger on cold data."""
    cover = float(cfg.get("cover_days", 7))
    lead = float(cfg.get("lead_days", 1))
    safety = float(cfg.get("safety_pct", 20)) / 100.0
    waste = float(waste_pct) if waste_pct is not None else float(cfg.get("waste_pct_default", 10))
    eff_per_day = per_day * (1 + waste / 100.0)
    if eff_per_day <= 0:
        return 0.0, 0.0
    threshold = eff_per_day * lead * (1 + safety)
    need = eff_per_day * (cover + lead) * (1 + safety)
    reorder_units = max(0.0, need - cur_stock)
    packs = math.ceil(reorder_units / pack_size) if reorder_units > 0 and pack_size > 0 else 0
    suggested_qty = packs * pack_size
    return threshold, suggested_qty


# ─── Live-stock fallback (used until POC #1 wires the shared seam) ────────

def _fallback_live_stock(cur, cart_id: int, ist_date: Optional[str] = None) -> Dict[int, Dict[str, float]]:
    """Per-ingredient current stock + rolling per-day consumption for one cart.

    Returns {ingredient_id: {"current": float, "per_day": float, "pack_size": float,
                             "waste_pct": float, "name": str}}.

    POC #1's cache-backed compute_live_stock() will replace this with an
    OS + AS − theoretical_depletion computation. Until then this reads the
    ledger directly — same shape _compute_stock_rows uses.
    """
    cfg_window_days = 7
    cur.execute(
        "SELECT COALESCE(value->>'rate_window_days', '7')::int AS w "
        "FROM system_flags_test WHERE key = 'inventory_config'"
    )
    r = cur.fetchone()
    if r:
        cfg_window_days = int(r.get("w") if isinstance(r, dict) else r[0])

    cur.execute(
        "SELECT id, name, pack_size, waste_pct "
        "FROM ingredients_test WHERE active = TRUE"
    )
    ings = {r["id"]: r for r in cur.fetchall()}
    if not ings:
        return {}

    cur.execute(
        "SELECT ingredient_id, COALESCE(SUM(delta), 0) AS stock "
        "FROM stock_ledger_test WHERE location_id = %s GROUP BY 1",
        (cart_id,),
    )
    stock = {r["ingredient_id"]: float(r["stock"]) for r in cur.fetchall()}

    cur.execute(
        "SELECT ingredient_id, COALESCE(SUM(-delta), 0) AS used "
        "FROM stock_ledger_test "
        "WHERE kind = 'sale' AND location_id = %s "
        "AND ts >= NOW() - make_interval(days => %s) GROUP BY 1",
        (cart_id, cfg_window_days),
    )
    used = {r["ingredient_id"]: float(r["used"]) for r in cur.fetchall()}

    cur.execute(
        "SELECT COUNT(DISTINCT ist_date) AS days FROM orders_test "
        "WHERE location_id = %s AND ist_date >= (CURRENT_DATE - make_interval(days => %s))",
        (cart_id, cfg_window_days),
    )
    dr = cur.fetchone()
    days = int(dr["days"] if isinstance(dr, dict) else dr[0]) if dr else 0

    out: Dict[int, Dict[str, float]] = {}
    for ing_id, ing in ings.items():
        cs = stock.get(ing_id, 0.0)
        u = used.get(ing_id, 0.0)
        if cs == 0 and u == 0:
            continue
        per_day = (u / days) if days > 0 else 0.0
        out[ing_id] = {
            "current": cs,
            "per_day": per_day,
            "pack_size": float(ing["pack_size"] or 1) or 1.0,
            "waste_pct": float(ing["waste_pct"]) if ing["waste_pct"] is not None else 0.0,
            "name": ing["name"],
        }
    return out


# ─── Engine ────────────────────────────────────────────────────────────────

def _fo_for_cart(cur, cart_id: int) -> Optional[int]:
    """Duplicated from main.py so this module has no back-import.
    (main.py exposes the same function; both point at the same rows.)"""
    cur.execute(
        "SELECT s.user_id FROM dashboard_user_scope_test s "
        "JOIN cart_users_test u ON u.id = s.user_id "
        "WHERE s.location_id = %s AND u.role = 'franchise_owner' "
        "ORDER BY s.user_id LIMIT 1",
        (cart_id,),
    )
    r = cur.fetchone()
    if not r:
        return None
    return r["user_id"] if isinstance(r, dict) else r[0]


def _inv_cfg(cur) -> Dict[str, Any]:
    default = {"waste_pct_default": 10, "rate_window_days": 7,
               "cover_days": 7, "safety_pct": 20, "lead_days": 1}
    cur.execute("SELECT value FROM system_flags_test WHERE key = 'inventory_config'")
    r = cur.fetchone()
    if r:
        v = r["value"] if isinstance(r, dict) else r[0]
        if isinstance(v, dict):
            for k in default:
                if k in v and v[k] is not None:
                    default[k] = v[k]
    return default


def _clear_recovered_open_rows(cur, cart_id: int, breach_ing_ids: List[int]) -> None:
    """Any OPEN row for this cart whose ingredient is no longer in breach →
    mark CLEARED so the next breach fires a fresh push (no-spam reset)."""
    if breach_ing_ids:
        cur.execute(
            "UPDATE pr_suggestions_test SET state = 'CLEARED' "
            "WHERE cart_id = %s AND state = 'OPEN' AND NOT (ingredient_id = ANY(%s))",
            (cart_id, breach_ing_ids),
        )
    else:
        cur.execute(
            "UPDATE pr_suggestions_test SET state = 'CLEARED' "
            "WHERE cart_id = %s AND state = 'OPEN'",
            (cart_id,),
        )


def _open_ingredient_ids(cur, cart_id: int) -> set:
    cur.execute(
        "SELECT ingredient_id FROM pr_suggestions_test "
        "WHERE cart_id = %s AND state = 'OPEN'",
        (cart_id,),
    )
    return {row["ingredient_id"] if isinstance(row, dict) else row[0] for row in cur.fetchall()}


def _record_open_row(cur, cart_id: int, ingredient_id: int, fo_user_id: int,
                     current: float, suggested: float, threshold: float) -> None:
    # Python filters against `_open_ingredient_ids` before calling this, so no
    # ON CONFLICT is needed — the unique partial index (cart, ingredient) WHERE
    # state='OPEN' is a belt-and-braces guard, not the primary enforcement.
    cur.execute(
        """
        INSERT INTO pr_suggestions_test
            (cart_id, ingredient_id, fo_user_id, current_stock,
             suggested_qty, threshold_used, state)
        VALUES (%s, %s, %s, %s, %s, %s, 'OPEN')
        """,
        (cart_id, ingredient_id, fo_user_id, current, suggested, threshold),
    )


def notify_fo_pr_suggestion(
    fo_user_id: int,
    cart_id: int,
    cart_name: str,
    suggestions: List[Dict[str, Any]],
) -> Tuple[int, int, Optional[str]]:
    """Push a data-only FCM message to every registered token for the FO.
    Returns (sent, failed, last_err). Import lazily so cart-only paths that
    never touch this don't pay the FCM import cost."""
    from fcm import send_data_message, FcmError

    # Look up tokens through the same get_conn seam main.py uses.
    from main import get_conn  # local import avoids circular at module load
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT token FROM cart_fcm_tokens_test WHERE user_id = %s",
            (fo_user_id,),
        )
        tokens = [r["token"] for r in cur.fetchall()]

    if not tokens:
        return 0, 0, "no_tokens"

    # FCM v1 requires stringy data values — compact payload.
    import json as _json
    data = {
        "action": "pr_suggestion",
        "cart_id": str(cart_id),
        "cart_name": cart_name,
        "suggestions": _json.dumps(suggestions),
        "deep_link": f"raise_pr?cart_id={cart_id}",
        "ts": str(int(time.time())),
    }

    sent = 0
    failed = 0
    last_err: Optional[str] = None
    for tok in tokens:
        try:
            ok, err = send_data_message(tok, data)
        except FcmError as e:
            return sent, failed + (len(tokens) - sent - failed), str(e)[:500]
        if ok:
            sent += 1
        else:
            failed += 1
            last_err = err
    return sent, failed, last_err


def run_pr_suggestions(
    get_conn: Callable,
    triggered_by: str,
    compute_live_stock: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Scan every active cart, compute live stock per ingredient, and push
    to the cart's FO for any ingredient below threshold.

    `compute_live_stock(cur, cart_id, ist_date) -> {ing_id: {current,per_day,
    pack_size,waste_pct,name}}` is the seam owned by POC #1's cache. When it's
    None, falls back to `_fallback_live_stock` (direct ledger read).

    Records ONE row in sync_pull_events_test summarising the run.
    """
    from datetime import datetime, timezone, timedelta
    ist_offset = timedelta(hours=5, minutes=30)
    today_ist = (datetime.now(timezone.utc) + ist_offset).date().isoformat()

    compute = compute_live_stock or _fallback_live_stock

    total_carts = 0
    carts_below = 0
    total_pushed = 0
    total_skipped_no_fo = 0
    total_skipped_no_token = 0
    tokens_sent = 0
    tokens_failed = 0
    last_err: Optional[str] = None

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cfg = _inv_cfg(cur)

        # Prod carts only — dev locations get no push.
        cur.execute(
            "SELECT id, name FROM locations_test "
            "WHERE COALESCE(is_dev, FALSE) = FALSE ORDER BY id"
        )
        carts = [dict(r) for r in cur.fetchall()]
        total_carts = len(carts)

        for cart in carts:
            cart_id = cart["id"]
            cart_name = cart["name"]
            try:
                stock_map = compute(cur, cart_id, today_ist)
            except Exception as e:
                sys.stderr.write(f"[pr-suggest] compute_live_stock cart={cart_id} error: {e}\n")
                continue

            breaches: List[Tuple[int, float, float, float, str]] = []
            for ing_id, s in stock_map.items():
                threshold, suggested_qty = _threshold_and_suggest(
                    s["current"], s["per_day"], s["pack_size"], s["waste_pct"], cfg
                )
                if threshold <= 0:
                    continue
                if s["current"] < threshold:
                    breaches.append((ing_id, s["current"], suggested_qty, threshold, s["name"]))

            breach_ids = [b[0] for b in breaches]
            _clear_recovered_open_rows(cur, cart_id, breach_ids)

            if not breaches:
                conn.commit()
                continue

            fo_user_id = _fo_for_cart(cur, cart_id)
            if not fo_user_id:
                total_skipped_no_fo += 1
                conn.commit()
                continue

            already_open = _open_ingredient_ids(cur, cart_id)
            fresh = [b for b in breaches if b[0] not in already_open]
            if not fresh:
                # Everything already OPEN → no-spam suppresses this cart.
                conn.commit()
                continue

            carts_below += 1
            suggestions_payload = [
                {"ingredient_id": ing_id, "name": name,
                 "current": round(cs, 2), "suggested_qty": round(sq, 2)}
                for (ing_id, cs, sq, _th, name) in fresh
            ]

            sent, failed, err = notify_fo_pr_suggestion(
                fo_user_id, cart_id, cart_name, suggestions_payload
            )
            tokens_sent += sent
            tokens_failed += failed
            if err:
                last_err = err
            if sent == 0 and failed == 0:
                total_skipped_no_token += 1
                conn.commit()
                continue
            if sent == 0:
                # All FCM sends failed — DON'T record OPEN rows, so a retry can fire again.
                conn.commit()
                continue

            total_pushed += len(fresh)
            for (ing_id, cs, sq, th, _name) in fresh:
                _record_open_row(cur, cart_id, ing_id, fo_user_id, cs, sq, th)
            conn.commit()

    # Audit row (reuse sync_pull_events_test schema; scope is descriptive).
    scope = (f"pr-suggest carts={total_carts} below={carts_below} "
             f"pushed={total_pushed} no_fo={total_skipped_no_fo} "
             f"no_token={total_skipped_no_token}")
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO sync_pull_events_test
                    (triggered_by, target_scope, tokens_total, tokens_sent,
                     tokens_failed, error)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (triggered_by, scope, tokens_sent + tokens_failed,
                 tokens_sent, tokens_failed, last_err),
            )
            conn.commit()
    except Exception as e:
        sys.stderr.write(f"[pr-suggest] audit insert failed: {e}\n")

    sys.stderr.write(f"[pr-suggest] {scope}\n")
    sys.stderr.flush()

    return {
        "ok": tokens_failed == 0,
        "carts_scanned": total_carts,
        "carts_notified": carts_below,
        "suggestions_pushed": total_pushed,
        "skipped_no_fo": total_skipped_no_fo,
        "skipped_no_token": total_skipped_no_token,
        "tokens_sent": tokens_sent,
        "tokens_failed": tokens_failed,
        "last_error": last_err,
    }
