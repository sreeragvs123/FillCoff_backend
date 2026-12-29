"""Dashboard endpoints: author, validate, publish, roll back, observe."""
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field, model_validator

from . import registry, seed, store, validator
from .ctx import Ctx
from .registry import SCREEN_ID_RE

ScreenId = Annotated[str, Path(pattern=SCREEN_ID_RE)]


_Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,30}$")]


class Audience(BaseModel, extra="forbid"):
    """all carts | specific carts | any AND-combination of locations / clients / roles."""
    environment: Literal["development", "demo", "production"] = "development"
    all: bool = False
    location_ids: Optional[List[int]] = Field(None, min_length=1, max_length=500)
    cart_user_ids: Optional[List[int]] = Field(None, min_length=1, max_length=500)
    clients: Optional[List[_Key]] = Field(None, min_length=1, max_length=50)  # e.g. ["acme"]
    roles: Optional[List[_Key]] = Field(None, min_length=1, max_length=50)    # e.g. ["cashier"]

    @model_validator(mode="after")
    def _valid(self):
        sel = [self.location_ids, self.clients, self.roles]
        has_sel = any(x is not None for x in sel)
        if self.all and (has_sel or self.cart_user_ids is not None):
            raise ValueError("'all' can't be combined with other targets")
        if self.cart_user_ids is not None and has_sel:
            raise ValueError("cart_user_ids can't be combined with location_ids / clients / roles")
        if not self.all and self.cart_user_ids is None and not has_sel:
            raise ValueError("choose all, cart_user_ids, or any of location_ids / clients / roles")
        return self

    def as_dict(self) -> dict:
        if self.all:
            return {"all": True, "environment": self.environment}
        return self.model_dump(exclude_none=True, exclude={"all"})


class ScreenIn(BaseModel):
    expected_version: Optional[int] = Field(None, ge=0)  # zero means create only
    title: str = Field(min_length=1, max_length=80)
    kind: Literal["screen", "nav", "theme"] = "screen"
    tree: Dict[str, Any]
    note: Optional[str] = Field(None, max_length=300)
    min_shell_version: int = Field(1, ge=1)


class ProfileIn(BaseModel):
    client_key: Optional[_Key] = None
    ui_role: Optional[_Key] = None


class ClientIn(BaseModel):
    client_key: Optional[_Key] = None  # null = remove the mapping (falls back to "default")


class ValidateIn(BaseModel):
    kind: Literal["screen", "nav", "theme"] = "screen"
    tree: Dict[str, Any]


class PublishIn(BaseModel):
    version: int = Field(ge=1)
    audience: Audience = Field(default_factory=lambda: Audience(all=True))
    rollout_pct: int = Field(100, ge=1, le=100)
    notify: bool = True
    force: bool = False  # publish even if the audience matches nobody / a nav tab has no live screen


class RollbackIn(BaseModel):
    to_version: Optional[int] = Field(None, ge=1)
    environment: Literal["development", "demo", "production"] = "development"
    notify: bool = True


def build(ctx: Ctx) -> APIRouter:
    r = APIRouter(prefix="/v1/dashboard/ui", tags=["server-driven-ui (dashboard)"])
    admin = Depends(ctx.admin_dep)

    def _cur(conn):
        return conn.cursor(cursor_factory=RealDictCursor)

    def _check(cur, kind: str, tree: Any):
        needed, errors = validator.validate(kind, tree, store.screen_ids(cur))
        if errors:
            raise HTTPException(422, {"errors": errors})
        return needed

    def _nav_missing_screens(cur, screen_id: str, version: int, env: str) -> List[str]:
        """For a nav version: tab screens that have no active release (carts would lose those tabs)."""
        cur.execute("SELECT kind FROM sdui_screens_test WHERE id = %s", (screen_id,))
        row = cur.fetchone()
        if not row or row["kind"] != "nav":
            return []
        tabs = (store.get_tree(cur, screen_id, version) or {}).get("tabs") or []
        cur.execute("SELECT DISTINCT screen_id FROM sdui_releases_test WHERE active "
                    "AND COALESCE(audience->>'environment', %s) = %s", (env, env))
        live = {x["screen_id"] for x in cur.fetchall()}
        return sorted({t.get("screen") for t in tabs if t.get("screen") not in live})

    @r.get("/registry")
    def get_registry(_=admin):
        return registry.describe()

    @r.post("/validate")
    def dry_run(body: ValidateIn, _=admin):
        with ctx.get_conn() as conn:
            needed, errors = validator.validate(body.kind, body.tree, store.screen_ids(_cur(conn)))
        return {"ok": not errors, "errors": errors, "min_shell_version": needed}

    @r.get("/screens")
    def screens(_=admin):
        with ctx.get_conn() as conn:
            return store.list_screens(_cur(conn))

    @r.put("/screens/{screen_id}")
    def save(screen_id: ScreenId, body: ScreenIn, caller=admin):
        """Create or update = always a NEW immutable version (not live until published)."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            needed = max(_check(cur, body.kind, body.tree), body.min_shell_version)
            try:
                v = store.save_version(cur, screen_id, body.kind, body.title, body.tree,
                                       body.note, caller["username"], needed, body.expected_version)
            except store.Conflict as e:
                raise HTTPException(409, str(e))
            conn.commit()
        return {"ok": True, "screen_id": screen_id, "version": v, "min_shell_version": needed}

    @r.get("/screens/{screen_id}/versions")
    def versions(screen_id: ScreenId, _=admin):
        with ctx.get_conn() as conn:
            return store.list_versions(_cur(conn), screen_id)

    @r.get("/screens/{screen_id}/versions/{version}")
    def version_tree(screen_id: ScreenId, version: int, _=admin):
        """Draft preview source: any saved version, live or not."""
        with ctx.get_conn() as conn:
            try:
                return {"screen_id": screen_id, "version": version,
                        "tree": store.get_tree(_cur(conn), screen_id, version)}
            except LookupError as e:
                raise HTTPException(404, str(e))

    @r.post("/screens/{screen_id}/publish")
    def publish(screen_id: ScreenId, body: PublishIn, bg: BackgroundTasks, caller=admin):
        aud = body.audience.as_dict()
        warnings: List[str] = []
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT 1 FROM sdui_versions_test WHERE screen_id = %s AND version = %s",
                        (screen_id, body.version))
            if not cur.fetchone():
                raise HTTPException(404, f"{screen_id} v{body.version} does not exist")
            reach = len(store.matching_user_ids(cur, aud))
            if reach == 0:
                if not body.force:
                    raise HTTPException(422, {
                        "error": "this audience matches no active cart user, so nobody would receive the release",
                        "matched_carts": 0, "audience": aud,
                        "hint": "check the ids (cart_user_ids / location_ids / clients / roles), or send \"force\": true"})
                warnings.append("audience matches no active cart user (published anyway: force)")
            missing = _nav_missing_screens(cur, screen_id, body.version, body.audience.environment)
            if missing:
                if not body.force:
                    raise HTTPException(422, {
                        "error": "nav tabs point at screens that have no active release; carts would lose those tabs",
                        "missing_screens": missing,
                        "hint": "publish those screens first, or send \"force\": true"})
                warnings.append(f"nav tab screens without an active release: {missing} (published anyway: force)")
            rid = store.publish(cur, screen_id, body.version, aud, body.rollout_pct, caller["username"])
            conn.commit()
        if body.notify:
            if ctx.push:
                bg.add_task(ctx.push, caller["username"], aud)
        out = {"ok": True, "release_id": rid, "audience": aud, "rollout_pct": body.rollout_pct,
               "matched_carts": reach}
        if warnings:
            out["warnings"] = warnings
        return out

    # ── who is which client / role ─────────────────────────────────────
    @r.get("/profiles")
    def profiles(caller=admin):
        with ctx.get_conn() as conn:
            return store.list_profiles(_cur(conn))

    @r.put("/clients/locations/{location_id}")
    def set_client(location_id: int, body: ClientIn, bg: BackgroundTasks, caller=admin):
        """Assign a location to a client (tenant). Carts there switch UI on the next push."""
        with ctx.get_conn() as conn:
            store.set_location_client(_cur(conn), location_id, body.client_key)
            store.audit(_cur(conn), caller["username"], "set_client", None, None,
                        {"location_id": location_id, "client_key": body.client_key})
            conn.commit()
        if ctx.push:
            bg.add_task(ctx.push, caller["username"], {"location_ids": [location_id]})
        return {"ok": True}

    @r.put("/users/{user_id}/profile")
    def set_profile(user_id: int, body: ProfileIn, bg: BackgroundTasks, caller=admin):
        """Give one cart user a UI role (waiter / cashier / manager ...) and optionally a client override."""
        with ctx.get_conn() as conn:
            store.set_user_profile(_cur(conn), user_id, body.client_key, body.ui_role)
            store.audit(_cur(conn), caller["username"], "set_profile", None, None,
                        {"user_id": user_id, **body.model_dump()})
            conn.commit()
        if ctx.push:
            bg.add_task(ctx.push, caller["username"], {"cart_user_ids": [user_id]})
        return {"ok": True}

    @r.post("/screens/{screen_id}/rollback")
    def rollback(screen_id: ScreenId, body: RollbackIn, bg: BackgroundTasks, caller=admin):
        """Only the carts whose UI actually changes are nudged (the rolled-back release's audience;
        everyone when re-releasing an explicit version)."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            try:
                v, aud = store.rollback(cur, screen_id, body.to_version, caller["username"], body.environment)
            except LookupError as e:
                raise HTTPException(404, str(e))
            affected = len(store.matching_user_ids(cur, aud))
            conn.commit()
        notified = bool(body.notify and ctx.push)
        if notified:
            bg.add_task(ctx.push, caller["username"], aud)
        return {"ok": True, "rolled_back_version": v, "affected_audience": aud,
                "affected_carts": affected, "notified": notified}

    @r.post("/seed")
    def seed_defaults(profile: Literal["pos"] = Query("pos"), caller=admin):
        """Idempotent: create + publish the default screens/nav for any that don't exist yet."""
        with ctx.get_conn() as conn:
            created = seed.run(_cur(conn), caller["username"], profile)
            conn.commit()
        return {"ok": True, "created": created}

    @r.get("/devices")
    def devices(_=admin):
        with ctx.get_conn() as conn:
            return store.list_devices(_cur(conn))

    @r.get("/audit")
    def audit_log(limit: int = Query(100, ge=1, le=500), _=admin):
        with ctx.get_conn() as conn:
            return store.list_audit(_cur(conn), limit)

    return r