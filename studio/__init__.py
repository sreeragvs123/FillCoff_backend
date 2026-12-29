"""Nexora Studio routes. Mounted from main.py; reuses its connection and admin auth."""
from typing import Annotated, Callable, Literal, Optional

from fastapi import APIRouter, Depends, Header, Query
from psycopg2.extras import RealDictCursor

Environment = Literal["development", "demo", "production"]

# Environment comes from the assigned location only. No location means unresolved (NULL).
_CARTS = """
WITH c AS (
  SELECT u.id, u.username, u.active, u.location_id, l.name AS location_name,
         CASE WHEN l.id IS NULL THEN NULL WHEN l.is_demo THEN 'demo'
              WHEN l.is_dev THEN 'development' ELSE 'production' END AS environment,
         d.last_seen_at, d.shell_version, d.last_error
  FROM cart_users_test u
  LEFT JOIN locations_test l ON l.id = u.location_id
  LEFT JOIN sdui_devices_test d ON d.user_id = u.id
  WHERE u.role = 'cart')
"""


def mount(app, *, get_conn: Callable, admin_dep: Callable, push=None) -> None:
    r = APIRouter(prefix="/v1/dashboard/studio", tags=["studio"])

    @r.post("/logout")
    def logout(authorization: Annotated[str, Header()], _=Depends(admin_dep)):
        with get_conn() as conn:
            conn.cursor().execute("UPDATE cart_sessions_test SET revoked = TRUE WHERE token = %s",
                                  (authorization.split(" ", 1)[1].strip(),))
            conn.commit()
        return {"ok": True}

    @r.get("/carts")
    def carts(environment: Environment = "development", search: Optional[str] = Query(None, max_length=80),
              limit: int = Query(25, ge=1, le=200), offset: int = Query(0, ge=0), _=Depends(admin_dep)):
        where = "environment = %(env)s"
        if search:
            where += " AND (strpos(lower(username), lower(%(q)s)) > 0 OR strpos(lower(location_name), lower(%(q)s)) > 0)"
        args = {"env": environment, "q": search, "limit": limit, "offset": offset}
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(_CARTS + """SELECT
                COUNT(*) FILTER (WHERE environment = %(env)s) AS total,
                COUNT(*) FILTER (WHERE environment = %(env)s AND active) AS active,
                COUNT(*) FILTER (WHERE environment = %(env)s AND active AND last_seen_at > NOW() - INTERVAL '24 hours') AS seen_24h,
                COUNT(*) FILTER (WHERE environment = %(env)s AND active AND last_seen_at IS NULL) AS never_connected,
                COUNT(*) FILTER (WHERE environment IS NULL) AS unresolved
                FROM c""", args)
            summary = cur.fetchone()
            cur.execute(_CARTS + f"SELECT COUNT(*) AS n FROM c WHERE {where}", args)
            matched = cur.fetchone()["n"]
            cur.execute(_CARTS + f"SELECT * FROM c WHERE {where} ORDER BY username, id LIMIT %(limit)s OFFSET %(offset)s", args)
            items = cur.fetchall()
        return {"summary": summary, "matched": matched, "items": items}

    from . import releases, monitoring, updates
    updates.mount(r, get_conn, admin_dep)
    monitoring.mount(r, get_conn, admin_dep)
    releases.mount(r, get_conn, admin_dep, push)
    app.include_router(r)
