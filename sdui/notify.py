"""FCM nudges, reusing the project's existing fcm.py fan-out. Pushes carry no payload beyond an
action name: the app re-fetches over HTTPS. Never raises (the change already succeeded; carts that
miss a push catch up on the next event-driven sync)."""
import time
from typing import List
from concurrent.futures import ThreadPoolExecutor
from psycopg2.extras import RealDictCursor

from . import store

_WORKERS = 8
_FANOUT = ThreadPoolExecutor(_WORKERS, thread_name_prefix="sdui-fcm")

def _send(fcm, get_conn, by, ids, data, tag):
    """fcm sends one HTTP call per token; split big audiences across threads."""
    if len(ids) <= 16:
        return _FANOUT.submit(fcm._fanout_to_carts, get_conn, by, ids, data, tag).result()
    chunks = [c for c in (ids[i::_WORKERS] for i in range(_WORKERS)) if c]
    list(_FANOUT.map(lambda c: fcm._fanout_to_carts(get_conn, by, c, data, tag), chunks))


def _cart_ids_at(get_conn, location_ids: List[int]) -> List[int]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM cart_users_test WHERE location_id = ANY(%s) AND active", (location_ids,))
        return [r[0] for r in cur.fetchall()]


def fillcoff_push(get_conn):
    """Returns a ctx.push callable that fans out via the Fillcoff api/fcm.py."""
    return lambda actor, audience: nudge(get_conn, actor, audience)


def tables_push(get_conn):
    """Returns push(location_id): tell every cart at that location the table floor changed."""
    return lambda location_id: _tables_nudge(get_conn, location_id)


def nudge(get_conn, actor: str, audience: dict) -> None:
    """UI changed for `audience` (all / cart_user_ids / any mix of location_ids, clients, roles)."""
    try:
        import fcm  # api/fcm.py
        data = {"action": "ui-changed", "ts": str(int(time.time()))}
        by = f"ui:{actor}"
        if "terminal_id" in audience:
            fcm._fanout_to_carts(get_conn, by, [audience["terminal_user_id"]], data, "ui-changed",
                                 terminal_id=audience["terminal_id"], environment=audience["environment"])
            return
        ids = audience.get("cart_user_ids")
        if audience.get("environment"):
            ids = None
        if audience.get("all") and not audience.get("environment"):
            with get_conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT DISTINCT user_id FROM cart_fcm_tokens_test")
                ids = [r[0] for r in cur.fetchall()]
        elif ids is None:
            with get_conn() as conn:
                ids = store.matching_user_ids(conn.cursor(cursor_factory=RealDictCursor), audience)
        _send(fcm, get_conn, by, ids, data, "ui-changed")
    except Exception as e:  # noqa: BLE001
        print(f"[sdui] nudge failed: {e}")

def _tables_nudge(get_conn, location_id: int) -> None:
    try:
        import fcm
        ids = _cart_ids_at(get_conn, [location_id])
        _send(fcm, get_conn, "tables", ids,
                             {"action": "tables-changed", "ts": str(int(time.time()))}, "tables")
    except Exception as e:  # noqa: BLE001
        print(f"[tables] nudge failed: {e}")
