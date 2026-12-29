"""Read-only, admin-scoped views over release, heartbeat and acknowledgement data."""
from collections import Counter
from typing import Literal

from fastapi import Depends, Query
from psycopg2.extras import RealDictCursor

from sdui import admin_tools
from sdui.routes_cart import _etag_of
from .releases import Environment, _users
from .updates import settings_for


def _snapshot(conn):
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    return cur


def _status(u, device, releases, now, stale_hours):
    if not device:
        return dict(u, status="never", stale=False, differences=[])
    ack = device["acknowledged_at"]
    screens = device["screens"] if ack else {}
    resolved = admin_tools.resolve(releases, u)
    differences = admin_tools._compare(resolved, screens) if ack else []
    current = _etag_of(resolved, u["client"], u["role"])
    stale = (now - device["last_seen_at"]).total_seconds() >= stale_hours * 3600
    if device["last_error"] and ack:
        status = "error"
    elif not ack:
        status = "pending"
    elif differences or (device["manifest_hash"] and current != device["manifest_hash"]):
        status = "different"
    elif not device["manifest_hash"]:
        status = "unverified"
    else:
        status = "matched"
    return dict(u, status=status, stale=stale, differences=differences,
                last_seen_at=device["last_seen_at"], acknowledged_at=ack,
                last_error=device["last_error"] if ack else None)


def mount(router, get_conn, admin_dep):
    admin = Depends(admin_dep)

    @router.get("/devices")
    def devices(environment: Environment, search: str = Query("", max_length=80),
                status: Literal["all","never","pending","different","matched","error","unverified","stale"]="all",
                offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), _=admin):
        with get_conn() as conn:
            cur = _snapshot(conn)
            stale_hours = settings_for(cur, environment)["stale_hours"]
            users = _users(cur, environment)
            releases = admin_tools._active_rows(cur)
            cur.execute("SELECT NOW() AS stamp")
            now = cur.fetchone()["stamp"]
            cur.execute("""SELECT * FROM sdui_terminals_test WHERE user_id=ANY(%s)""",
                        (list({u["user_id"] for u in users}),))
            snapshots = {(d["user_id"], d["terminal_id"], d["scope_id"]): d for d in cur.fetchall()}
            cur.execute("""SELECT user_id,scope_id, last_seen_at, NULL AS acknowledged_at,
                                  NULL AS last_error, NULL AS manifest_hash FROM sdui_devices_test
                           WHERE user_id=ANY(%s)""", ([u["user_id"] for u in users if u["terminal_id"] is None],))
            for d in cur.fetchall():
                snapshots[d["user_id"], None, d["scope_id"]] = d
        items, counts, matched = [], Counter(), 0
        term = search.strip().casefold()
        for u in users:
            if term and not any(term in str(u[k] or "").casefold()
                                for k in ("username","location","user_id","terminal_id")):
                continue
            key = (u["user_id"], u["terminal_id"], u["location_id"])
            row = _status(u, snapshots.get(key), releases, now, stale_hours)
            counts["all"] += 1
            counts[row["status"]] += 1
            if row["stale"]:
                counts["stale"] += 1
            if status not in ("all", row["status"]) and not (status == "stale" and row["stale"]):
                continue
            if offset <= matched < offset + limit:
                items.append(row)
            matched += 1
        return dict(items=items, summary=dict(counts), matched=matched, as_of=now, stale_hours=stale_hours)

    @router.get("/audit")
    def audit(environment: Literal["development","demo","production","unscoped"],
              search: str = Query("", max_length=80), before: int | None = Query(None, gt=0),
              limit: int = Query(25, ge=1, le=100), _=admin):
        with get_conn() as conn:
            cur = _snapshot(conn)
            cur.execute("""
                SELECT id, actor, action, screen_id, version, created_at,
                    detail->>'release_id' AS release_id, detail->>'reason' AS reason,
                    detail->>'notification_queued' AS notification_queued,
                    detail->>'rollout_pct' AS rollout_pct, detail->>'distinct_failures' AS failures,
                    detail->'summary'->>'changes' AS changes,
                    COALESCE(detail->>'terminal_id',detail->'audience'->>'terminal_id') AS terminal_id
                FROM sdui_audit_test
                WHERE COALESCE(detail->>'environment',detail->'audience'->>'environment','unscoped')=%s
                  AND (%s IS NULL OR id<%s)
                  AND strpos(lower(concat_ws(' ',actor,action,screen_id,detail->>'reason',
                             detail->>'release_id',detail->>'terminal_id',detail->'audience'->>'terminal_id')),lower(%s))>0
                ORDER BY id DESC LIMIT %s""", (environment,before,before,search.strip(),limit+1))
            rows = cur.fetchall()
        return dict(items=rows[:limit], next=rows[limit-1]["id"] if len(rows)>limit else None)

    @router.get("/failures")
    def failures(environment: Environment, search: str = Query("", max_length=80),
                 before: int | None = Query(None, gt=0), limit: int = Query(25, ge=1, le=100), _=admin):
        with get_conn() as conn:
            cur = _snapshot(conn)
            cur.execute("""
                SELECT r.id,r.user_id,r.screen_id,r.version,r.error,r.created_at,r.terminal_id,u.username
                FROM sdui_reports_test r JOIN cart_users_test u ON r.user_id=u.id AND u.role='cart'
                WHERE r.environment=%s AND (%s IS NULL OR r.id<%s)
                  AND strpos(lower(concat_ws(' ',u.username,r.terminal_id,r.screen_id,r.error)),lower(%s))>0
                ORDER BY r.id DESC LIMIT %s""", (environment,before,before,search.strip(),limit+1))
            rows = cur.fetchall()
        return dict(items=rows[:limit], next=rows[limit-1]["id"] if len(rows)>limit else None)
