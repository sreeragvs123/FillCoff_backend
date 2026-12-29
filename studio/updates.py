"""Studio controls a check request only. Shorebird owns build, delivery and rollout."""
import os

from fastapi import Depends, HTTPException, Query
from psycopg2.extras import RealDictCursor
from pydantic import AwareDatetime, BaseModel, Field, PositiveInt

from sdui import store
from sdui.routes_cart import TERMINAL_PATTERN
from .releases import Environment


class Settings(BaseModel, extra="forbid"):
    environment: Environment
    revision: int = Field(ge=0)
    stale_hours: int = Field(ge=1, le=720)
    checks_enabled: bool
    reason: str = Field(min_length=1, max_length=240)


class Check(BaseModel, extra="forbid"):
    environment: Environment
    user_id: PositiveInt
    terminal_id: str = Field(pattern=TERMINAL_PATTERN)
    reported_at: AwareDatetime
    confirmation: str
    reason: str = Field(min_length=1, max_length=240)


def settings_for(cur, env):
    cur.execute("SELECT revision, stale_hours, checks_enabled FROM studio_settings_test WHERE environment=%s", (env,))
    result = cur.fetchone() or dict(revision=0, stale_hours=24, checks_enabled=False)
    return dict(result, environment=env, writable=env != "production" or os.getenv("STUDIO_ALLOW_PRODUCTION") == "1")


def _guard(settings, reason):
    if not settings["writable"]:
        raise HTTPException(403, "Production changes are disabled on this server.")
    if not reason.strip():
        raise HTTPException(422, "Enter an audit reason.")


def _send(get_conn, actor, body):
    from fcm import _fanout_to_carts
    result = _fanout_to_carts(get_conn, "studio:" + actor, [body.user_id],
                              {"action": "code-changed"}, "code-changed",
                              terminal_id=body.terminal_id, environment=body.environment)
    if result["tokens_sent"]:
        return "accepted"
    return "failed" if result["tokens_failed"] else "no_token"


_SCOPE = """
    u.active AND u.role='cart' AND t.user_id=u.id AND t.scope_id=l.id
    AND l.id=u.location_id AND t.terminal_id <> ''
    AND CASE WHEN l.is_demo THEN 'demo' WHEN l.is_dev THEN 'development'
             ELSE 'production' END = %(env)s
"""


def mount(router, get_conn, admin_dep):
    admin = Depends(admin_dep)

    @router.get("/settings")
    def settings(environment: Environment, _=admin):
        with get_conn() as conn:
            return settings_for(conn.cursor(cursor_factory=RealDictCursor), environment)

    @router.put("/settings")
    def save(body: Settings, caller=admin):
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            env = body.environment
            cur.execute("INSERT INTO studio_settings_test(environment) VALUES (%s) ON CONFLICT DO NOTHING", (env,))
            _guard(settings_for(cur, env), body.reason)
            cur.execute("""UPDATE studio_settings_test SET revision=revision+1, stale_hours=%s, checks_enabled=%s
                           WHERE environment=%s AND revision=%s RETURNING revision""",
                        (body.stale_hours, body.checks_enabled, env, body.revision))
            if not cur.fetchone():
                raise HTTPException(409, "Settings changed. Reload and review them again.")
            store.audit(cur, caller["username"], "studio_settings", None, None, body.model_dump())
            result = settings_for(cur, env)
            conn.commit()
            return result

    @router.get("/code")
    def inventory(environment: Environment, search: str = Query("", max_length=80),
                  offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), _=admin):
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            config = settings_for(cur, environment)
            args = dict(env=environment, q=search.strip(), limit=limit, offset=offset)
            source = """
                FROM sdui_terminals_test t, cart_users_test u, locations_test l
                WHERE """ + _SCOPE + """
                AND strpos(lower(concat_ws(' ',u.username,l.name,t.terminal_id,
                    CASE WHEN code_reported_at IS NOT NULL THEN concat_ws(' ',code_release,running_patch,
                        code_phase,code_platform) END)),lower(%(q)s))>0
            """
            cur.execute("""SELECT count(*) AS total, count(code_reported_at) AS reported,
                count(*) FILTER (WHERE code_phase='restartNeeded' AND code_reported_at IS NOT NULL) AS pending,
                count(*) FILTER (WHERE code_phase='error' AND code_reported_at IS NOT NULL) AS errors,
                count(DISTINCT (code_platform,code_release)) FILTER (WHERE code_reported_at IS NOT NULL
                    AND code_release <> 'Unknown') AS releases """ + source, args)
            summary = cur.fetchone()
            cur.execute("""SELECT u.id AS user_id,u.username,l.name AS location,t.terminal_id,
                code_reported_at AS reported_at,code_requested_at AS requested_at,code_result AS result,
                CASE WHEN code_reported_at IS NOT NULL THEN json_build_object('release',code_release,
                'running',running_patch,'pending',pending_patch,'platform',code_platform,'phase',code_phase)
                END AS report,
                code_requested_at > now()-interval '60 seconds' AS cooldown
                """ + source + " ORDER BY u.id,t.terminal_id LIMIT %(limit)s OFFSET %(offset)s", args)
            return dict(settings=config, summary=summary, items=cur.fetchall())

    @router.post("/code/check")
    def check(body: Check, caller=admin):
        env, actor = body.environment, caller["username"]
        if body.confirmation != f"CHECK {env.upper()} {body.terminal_id}":
            raise HTTPException(409, "Confirmation does not match the installation.")
        detail = dict(environment=env, terminal_id=body.terminal_id, user_id=body.user_id,
                      reason=body.reason.strip())
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("SELECT 1 FROM studio_settings_test WHERE environment=%s FOR SHARE", (env,))
            config = settings_for(cur, env)
            _guard(config, body.reason)
            if not config["checks_enabled"]:
                raise HTTPException(403, "Check requests are disabled in Studio settings.")
            # Reserve before contacting Firebase. A retry cannot send the same request twice in a burst.
            cur.execute("""UPDATE sdui_terminals_test t SET code_requested_at=clock_timestamp(), code_result='requested'
                FROM cart_users_test u, locations_test l WHERE """ + _SCOPE + """
                AND t.user_id=%(uid)s AND t.terminal_id=%(tid)s AND code_reported_at=%(stamp)s
                AND code_phase IN ('upToDate','error')
                AND (code_requested_at IS NULL OR code_requested_at <= now()-interval '60 seconds')
                RETURNING code_requested_at""",
                dict(env=env, uid=body.user_id, tid=body.terminal_id, stamp=body.reported_at))
            row = cur.fetchone()
            if not row:
                raise HTTPException(409, "Report changed, unavailable or recently requested. Refresh before retrying.")
            store.audit(cur, actor, "code_check_requested", None, None, detail)
            conn.commit()
        try:
            result = _send(get_conn, actor, body)
        except Exception:
            result = "failed"
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""UPDATE sdui_terminals_test SET code_result=%s
                WHERE user_id=%s AND terminal_id=%s AND code_requested_at=%s""",
                (result,body.user_id,body.terminal_id,row["code_requested_at"]))
            store.audit(cur, actor, "code_check_" + result, None, None, detail)
            conn.commit()
        return {"result": result}
