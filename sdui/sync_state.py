"""One cheap "what changed" check for the cart app (replaces three polling calls per tick).

GET /v1/cart/sync-state  ->  {"ui": "<manifest etag>", "menu": <menu version>, "tables": "<floor revision>"}

The app compares each value with what it already has and fetches ONLY the parts that differ
(SDUI manifest / cloud menu / dining tables). A part that cannot be computed comes back as null,
and the app then falls back to fetching that part the old way, so this endpoint can never hide a change.
"""
from typing import Annotated, Any, Callable, Dict, Optional
from psycopg2.extras import RealDictCursor
from fastapi import Depends, FastAPI, Header
from .dining_tables import tables_rev
from .routes_cart import identify

def _tables_rev(cur, loc: Optional[int]) -> str:
    return tables_rev(cur, loc) if loc is not None else ""


def mount(app: FastAPI, *, get_conn: Callable, cart_dep: Callable) -> None:

    def _menu_version(cur, loc: Optional[int]) -> int:
        cur.execute("SELECT value FROM system_flags_test WHERE key = 'menu_cloud_enabled'")
        flag = cur.fetchone()
        if not flag or flag["value"] is not True:
            return 0
        row = None
        if loc is not None:
            cur.execute("SELECT version FROM menu_publications_test WHERE location_id = %s", (loc,))
            row = cur.fetchone()
        if not row:
            cur.execute("SELECT version FROM menu_config_test WHERE id = 1 AND payload IS NOT NULL")
            row = cur.fetchone()
        return int(row["version"]) if row else 0


    @app.get("/v1/cart/sync-state", tags=["sync"])
    def sync_state(caller=Depends(identify(cart_dep)),
                   x_shell_version: Annotated[int, Header(ge=1)] = 1) -> Dict[str, Any]:
        loc = caller.get("location_id")
        out: Dict[str, Any] = {"ui": None, "menu": None, "tables": None}
        ui = getattr(app.state, "sdui_manifest_etag", None)  # SDUI is optional
        with get_conn() as conn:  # one connection for all three parts
            cur = conn.cursor(cursor_factory=RealDictCursor)
            # Do read-only parts first so a rollback cannot erase the UI check-in.
            for key, fn in (("menu", lambda: _menu_version(cur, loc)),
                            ("tables", lambda: _tables_rev(cur, loc)),
                            ("ui", lambda: ui(caller, x_shell_version, cur) if ui else None)):
                try:
                    out[key] = fn()
                except Exception as e:  # noqa: BLE001
                    conn.rollback()
                    print(f"[sync-state] {key} failed: {e}")
            conn.commit()
        return out