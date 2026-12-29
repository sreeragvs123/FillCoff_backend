"""Studio release reviews. Reuse the same audience rules and winners as the cart API."""
import hashlib
import json
import os
from collections import Counter
from typing import Annotated, Literal

from fastapi import BackgroundTasks, Depends, HTTPException, Query
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from sdui import admin_tools, store, validator
from sdui.routes_admin import Audience, ScreenId

Environment = Literal["development", "demo", "production"]


class Target(Audience):
    model_config = ConfigDict(extra="forbid")
    environment: Environment


class TerminalTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment: Environment
    terminal_user_id: PositiveInt
    terminal_id: str = Field(pattern=r"^d_[a-z0-9]{6,48}$")

    def as_dict(self):
        return self.model_dump()


class Publish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["publish"]
    version: PositiveInt
    audience: Target | TerminalTarget
    rollout_pct: int = Field(ge=1, le=100)


class Remove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["remove"]
    release_id: PositiveInt
    environment: Environment


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    change: Annotated[Publish | Remove, Field(discriminator="operation")]
    notify: bool = False


class Confirm(Review):
    revision: str = Field(min_length=64, max_length=64)
    confirmation: str
    reason: str = Field(min_length=1, max_length=240)


def _users(cur, env):
    # One bulk read, with no session, device token or JSON payload.
    cur.execute("""
        SELECT u.id AS user_id, u.username, l.id AS location_id, l.name AS location,
               COALESCE(p.client_key, c.client_key, %s) AS client,
               COALESCE(p.ui_role, %s) AS role, COALESCE(t.shell_version,d.shell_version) AS shell_version, t.terminal_id
        FROM cart_users_test u JOIN locations_test l ON l.id=u.location_id
        LEFT JOIN sdui_profiles_test p ON p.user_id=u.id
        LEFT JOIN sdui_client_locations_test c ON c.location_id=l.id
        LEFT JOIN sdui_devices_test d ON d.user_id=u.id
        LEFT JOIN sdui_terminals_test t ON t.user_id=u.id AND t.scope_id=l.id
        WHERE u.active AND u.role='cart' AND
          CASE WHEN l.is_demo THEN 'demo' WHEN l.is_dev THEN 'development'
               ELSE 'production' END = %s ORDER BY u.id, t.terminal_id
    """, (store.DEFAULT_CLIENT, store.DEFAULT_ROLE, env))
    return [dict(u, env=env, shell=u["shell_version"] or admin_tools.UNKNOWN_SHELL)
            for u in cur.fetchall()]


def _visible(rows, user, kind, sid):
    winners = admin_tools.resolve(rows, user)
    if kind == "screen":
        return winners.get(sid)
    return next((row for row in winners.values() if row["kind"] == kind), None)


def _label(row):
    return f"{row['screen_id']} v{row['version']}" if row else "Bundled fallback"


def _review(cur, sid, body, actor):
    change = body.change
    publishing = isinstance(change, Publish)
    env = change.audience.environment if publishing else change.environment
    cur.execute("SELECT kind FROM sdui_screens_test WHERE id=%s", (sid,))
    screen = cur.fetchone()
    if not screen:
        raise HTTPException(404, "Configuration not found")
    kind = screen["kind"]
    rows = [r for r in admin_tools._active_rows(cur)
            if r["audience"].get("environment") in (None, env)]
    warnings, blockers = [], []
    if publishing:
        cur.execute("SELECT tree, tree_hash, min_shell_version FROM sdui_versions_test "
                    "WHERE screen_id=%s AND version=%s", (sid, change.version))
        version = cur.fetchone()
        if not version:
            raise HTTPException(404, "Saved version not found")
        required, errors = validator.validate(kind, version["tree"], store.screen_ids(cur))
        if errors or required > version["min_shell_version"]:
            blockers.append("Revalidate and save this version in the editor before publishing.")
        aud = change.audience.as_dict()
        target = dict(screen_id=sid, release_id=None, version=change.version, kind=kind,
                      audience=aud, rollout_pct=change.rollout_pct,
                      min_shell_version=version["min_shell_version"], tree_hash=version["tree_hash"])
        proposed = [target] + rows
        if aud.get("terminal_id"):
            if change.rollout_pct != 100:
                blockers.append("A single terminal needs a 100% rollout.")
            warnings.append("This installation overrides cart and group releases until removed.")
        elif aud.get("cart_user_ids"):
            warnings.append("Named carts stay pinned ahead of broader releases until the override is removed.")
        elif aud.get("all"):
            warnings.append("This audience includes future carts assigned to this environment.")
    else:
        target = next((r for r in rows if r["release_id"] == change.release_id and
                       r["screen_id"] == sid and r["audience"].get("environment") == env), None)
        if not target:
            raise HTTPException(409, "Only active releases in the selected environment can be removed.")
        aud = target["audience"]
        proposed = [r for r in rows if r is not target]
        warnings.append("Removing this release can restore an older override or the bundled layout.")

    # Limit the hot path to the configuration being reviewed. Navigation and
    # themes compete with other IDs of their kind for a single manifest slot.
    def relevant(r):
        return r["screen_id"] == sid if kind == "screen" else r["kind"] == kind

    before_rows = list(filter(relevant, rows))
    after_rows = list(filter(relevant, proposed))
    users = _users(cur, env)
    selected = [u for u in users if admin_tools.audience_hits(aud, u)]
    if publishing:
        if not selected:
            blockers.append("No active carts match this audience.")
        for key, field in (("cart_user_ids", "user_id"), ("location_ids", "location_id"),
                           ("clients", "client"), ("roles", "role")):
            if set(aud.get(key, [])) - {u[field] for u in selected}:
                blockers.append(f"Some {key} have no matching active cart in this environment.")
    impact, changed, missing = [], [], set()
    for u in selected:
        old = _visible(before_rows, u, kind, sid)
        new = _visible(after_rows, u, kind, sid)
        if store._bucket(sid, u["user_id"]) >= target["rollout_pct"]:
            state = "outside_rollout"
        elif target["min_shell_version"] > u["shell"]:
            state = "shell_too_old"
        elif (new if publishing else old) is not target:
            state = "shadowed"
        elif _label(old) == _label(new):
            state = "unchanged"
        else:
            state = "changes"
            changed.append(u["user_id"])
        if publishing and kind == "nav" and new is target and not errors:
            available = admin_tools.resolve(rows, u)
            missing.update(t["screen"] for t in version["tree"]["tabs"] if t["screen"] not in available)
        impact.append({**u, "before": _label(old), "after": _label(new), "status": state,
                       "previous_release": old and old["release_id"],
                       "next_release": new and new["release_id"]})
    if missing:
        blockers.append("Some targeted carts lack a navigation destination: " + ", ".join(sorted(missing)))
    if publishing and not changed:
        blockers.append("This release would not change any active cart.")
    unknown = sum(not u["shell_version"] for u in selected)
    if unknown:
        warnings.append(f"{unknown} carts have an unknown shell version. Compatibility is assumed.")
    if env == "production" and os.getenv("STUDIO_ALLOW_PRODUCTION") != "1":
        blockers.append("Production writes are disabled on this Studio server.")
    phrase = f"{change.operation.upper()} {env.upper()} {sid} " + (
        f"v{target['version']}" if publishing else f"#{target['release_id']}")
    # The same version may be released more than once. Include release identity,
    # even for inactive history, so a retried request cannot replay an old review.
    cur.execute("SELECT MAX(id) AS latest FROM sdui_releases_test WHERE screen_id=%s "
                "AND audience->>'environment'=%s", (sid, env))
    revision = hashlib.sha256(json.dumps([
        actor, sid, change.model_dump(), body.notify, cur.fetchone()["latest"],
        [r["release_id"] for r in before_rows], target["tree_hash"], impact, blockers,
    ], sort_keys=True).encode()).hexdigest()
    return {"environment": env, "screen_id": sid, "version": target["version"],
            "audience": aud, "rollout_pct": target["rollout_pct"],
            "min_shell_version": target["min_shell_version"], "revision": revision,
            "confirmation": phrase, "warnings": warnings, "blockers": blockers,
            "summary": dict(Counter(x["status"] for x in impact)), "targeted": len(impact),
            "active": len(users), "carts": impact[:100]}, sorted(set(changed))


def mount(router, get_conn, admin_dep, push):
    admin = Depends(admin_dep)

    @router.get("/releases/{screen_id}")
    def history(screen_id: ScreenId, environment: Environment,
                before: int | None = Query(None, gt=0), _=admin):
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("""
                SELECT id AS release_id, version, audience, rollout_pct, active, published_by,
                       published_at, deactivated_at, deactivated_reason
                FROM sdui_releases_test WHERE screen_id=%s
                AND COALESCE(audience->>'environment',%s)=%s AND (%s IS NULL OR id<%s)
                ORDER BY id DESC LIMIT 26""", (screen_id, environment, environment, before, before))
            rows = cur.fetchall()
            return {"items": rows[:25], "next": rows[24]["release_id"] if len(rows) > 25 else None}

    @router.post("/releases/{screen_id}/preview")
    def preview(screen_id: ScreenId, body: Review, caller=admin):
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return _review(cur, screen_id, body, caller["username"])[0]

    @router.post("/releases/{screen_id}/confirm")
    def confirm(screen_id: ScreenId, body: Confirm, bg: BackgroundTasks, caller=admin):
        actor = caller["username"]
        reason = body.reason.strip()
        if not reason:
            raise HTTPException(422, "Enter a release reason.")
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            # Only release writers serialize. Cart reads and order entry stay available.
            cur.execute("LOCK TABLE sdui_releases_test IN SHARE ROW EXCLUSIVE MODE")
            plan, ids = _review(cur, screen_id, body, actor)
            if body.revision != plan["revision"] or body.confirmation != plan["confirmation"]:
                raise HTTPException(409, "Review expired or confirmation incorrect. Preview again.")
            if plan["blockers"]:
                raise HTTPException(409, plan["blockers"][0])
            if isinstance(body.change, Publish):
                rid = store.publish(cur, screen_id, plan["version"], plan["audience"],
                                    plan["rollout_pct"], actor)
            else:
                rid = body.change.release_id
                cur.execute("UPDATE sdui_releases_test SET active=FALSE, deactivated_at=NOW(), "
                            "deactivated_reason=%s WHERE id=%s AND active", ("Studio: " + reason, rid))
            queued = bool(ids and body.notify and push)
            store.audit(cur, actor, "studio_" + body.change.operation, screen_id, plan["version"],
                        {"release_id": rid, "reason": reason, "environment": plan["environment"],
                         "audience": plan["audience"],
                         "summary": plan["summary"], "notification_queued": queued})
            conn.commit()
        if queued:
            audience = plan["audience"]
            if "terminal_id" not in audience:
                audience = {"cart_user_ids": ids, "environment": plan["environment"]}
            bg.add_task(push, actor, audience)
        return {"release_id": rid, "changed": plan["summary"].get("changes", 0), "notification_queued": queued}

