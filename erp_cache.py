"""V2 ERP in-process reference cache (POC #1, re-scoped).

Holds the STATIC reference data that the PR-suggestion engine would otherwise
re-query for *every cart on every run*: active ingredient metadata, recipes,
and the `inventory_config` thresholds. Hydrated into module-level globals on
FastAPI startup.

Scope note (why this is smaller than the original POC #1 spec):
  The original spec also cached per-cart `cached_os` / `cached_cumulative_as`
  and fed them from ONE atomic `POST /v1/sync/process` chokepoint. That
  chokepoint was never built — order/GRN/CS ingestion is spread across
  `/v1/orders/bulk`, `/v1/cart/procurement/receive`, and
  `/v1/cart/inventory/close`. With no single writer, cached OS/AS would go
  stale and serve wrong stock, so we deliberately do NOT cache them:
  `compute_live_stock()` reads the per-cart ledger sums live from the DB, and
  only the static bits (ingredients/recipes/thresholds) come from the cache.

Concurrency: module globals are safe ONLY because the server runs a single
uvicorn worker (see render.yaml — no `--workers`). A startup log line records
the worker PID; do not add more workers without moving this to shared storage.
"""
import os
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

_lock = threading.Lock()
_ready: bool = False
_worker_pid: Optional[int] = None

_ingredients: Dict[int, Dict[str, Any]] = {}         # id -> {name, pack_size, waste_pct}
_recipes: Dict[str, List[Tuple[int, float, float]]] = {}  # menu_item_id -> [(ing_id, qty, factor)]
_cfg: Dict[str, Any] = {}
_rate_window_days: int = 7

_CFG_DEFAULTS = {
    "waste_pct_default": 10,
    "rate_window_days": 7,
    "cover_days": 7,
    "safety_pct": 20,
    "lead_days": 1,
}


def hydrate(get_conn: Callable) -> Dict[str, Any]:
    """(Re)load the cache from the DB synchronously. Safe to call repeatedly;
    the swap into globals happens under a lock so a concurrent reader sees
    either the whole old snapshot or the whole new one, never a half-write."""
    global _ready, _worker_pid, _ingredients, _recipes, _cfg, _rate_window_days

    from psycopg2.extras import RealDictCursor

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        cur.execute(
            "SELECT id, name, pack_size, waste_pct FROM ingredients_test WHERE active = TRUE"
        )
        ings = {
            r["id"]: {
                "name": r["name"],
                "pack_size": float(r["pack_size"] or 1) or 1.0,
                "waste_pct": float(r["waste_pct"]) if r["waste_pct"] is not None else 0.0,
            }
            for r in cur.fetchall()
        }

        cur.execute(
            "SELECT menu_item_id, ingredient_id, qty, to_stock_factor FROM recipes_test"
        )
        recs: Dict[str, List[Tuple[int, float, float]]] = {}
        for r in cur.fetchall():
            recs.setdefault(r["menu_item_id"], []).append(
                (r["ingredient_id"], float(r["qty"]), float(r["to_stock_factor"]))
            )

        cfg = dict(_CFG_DEFAULTS)
        cur.execute("SELECT value FROM system_flags_test WHERE key = 'inventory_config'")
        row = cur.fetchone()
        if row and isinstance(row["value"], dict):
            for k in cfg:
                if row["value"].get(k) is not None:
                    cfg[k] = row["value"][k]

    with _lock:
        _ingredients = ings
        _recipes = recs
        _cfg = cfg
        try:
            _rate_window_days = int(cfg.get("rate_window_days") or 7)
        except (TypeError, ValueError):
            _rate_window_days = 7
        _worker_pid = os.getpid()
        _ready = True

    meta = status()
    sys.stderr.write(
        f"[erp-cache] hydrated pid={meta['worker_pid']} "
        f"ingredients={meta['ingredients']} recipes={meta['recipes']} "
        f"rate_window_days={meta['rate_window_days']}\n"
    )
    return meta


def is_ready() -> bool:
    return _ready


def status() -> Dict[str, Any]:
    return {
        "ready": _ready,
        "worker_pid": _worker_pid,
        "ingredients": len(_ingredients),
        "recipes": len(_recipes),
        "rate_window_days": _rate_window_days,
        "config": dict(_cfg),
    }


def compute_live_stock(cur, cart_id: int, ist_date: Optional[str] = None) -> Dict[int, Dict[str, float]]:
    """Cache-backed drop-in for `pr_suggestions._fallback_live_stock`, matching
    its contract exactly:

        (cur, cart_id, ist_date) -> {ingredient_id: {"current", "per_day",
                                     "pack_size", "waste_pct", "name"}}

    Static per-ingredient metadata + the rate window come from the cache (shared
    across all carts in a run, instead of one query per cart). The per-cart
    dynamic numbers — current stock and rolling usage — are read live from the
    ledger so they are never stale. `cur` is expected to be a RealDictCursor,
    same as the fallback."""
    if not _ingredients:
        return {}
    win = _rate_window_days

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
        (cart_id, win),
    )
    used = {r["ingredient_id"]: float(r["used"]) for r in cur.fetchall()}

    cur.execute(
        "SELECT COUNT(DISTINCT ist_date) AS days FROM orders_test "
        "WHERE location_id = %s AND ist_date >= (CURRENT_DATE - make_interval(days => %s))",
        (cart_id, win),
    )
    dr = cur.fetchone()
    days = int(dr["days"] if isinstance(dr, dict) else dr[0]) if dr else 0

    out: Dict[int, Dict[str, float]] = {}
    for ing_id, meta in _ingredients.items():
        cs = stock.get(ing_id, 0.0)
        u = used.get(ing_id, 0.0)
        if cs == 0 and u == 0:
            continue
        out[ing_id] = {
            "current": cs,
            "per_day": (u / days) if days > 0 else 0.0,
            "pack_size": meta["pack_size"],
            "waste_pct": meta["waste_pct"],
            "name": meta["name"],
        }
    return out
