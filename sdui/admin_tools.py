"""Admin debugging and release-safety tools for server-driven UI.

Everything here is READ-ONLY except `POST /releases/{id}/deactivate`. The module is
self-contained: it reuses the matching rules in `store.py` (so what it reports is what a
cart really receives) and is mounted from `sdui/__init__.py` with one line.

Endpoints (all under /v1/dashboard/ui, admin session required):

    GET  /users/{user_id}/effective          what does THIS cart get, and why
    GET  /devices/sync-status                which carts are behind / erroring / never synced
    POST /screens/{screen_id}/publish/preview   dry-run of a publish: who is reached, who is shadowed
    GET  /screens/{screen_id}/releases       release history + how many carts each release really serves
    POST /releases/{release_id}/deactivate   switch off ONE release (not a whole-screen rollback)
    GET  /reports                            render failures reported by carts, grouped by version

See SDUI_ADMIN_TOOLS.md for examples.
"""
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field

from . import registry, store
from .ctx import Ctx
from .registry import SCREEN_ID_RE
from .routes_admin import PublishIn, ScreenId

# A cart that never reported its app (shell) version is assumed able to draw everything,
# so "unknown" never hides a release in these reports. Responses say when this happened.
UNKNOWN_SHELL = 10_000


def _latest_shell() -> int:
    return max(s.since for s in {**registry.COMPONENTS, **registry.ACTIONS}.values())


def _cur(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


# ───────────────────────── resolution helpers (pure, unit-tested) ─────────────────────────
# These mirror store.effective_for exactly, but run over rows that were fetched once, so a
# report over hundreds of carts costs a handful of queries instead of one per cart.
# tests/test_sdui_admin_tools.py compares them with store.effective_for on a real database.

_ACTIVE_SQL = (
    "SELECT r.id AS release_id, r.screen_id, r.version, r.audience, r.rollout_pct, "
    "       r.published_by, r.published_at, v.tree_hash, v.min_shell_version, s.kind "
    "FROM sdui_releases_test r "
    "JOIN sdui_versions_test v ON v.screen_id = r.screen_id AND v.version = r.version "
    "JOIN sdui_screens_test s ON s.id = r.screen_id "
    "WHERE r.active ORDER BY r.id DESC")


def _active_rows(cur) -> List[dict]:
    """Every active release, newest first (the order store.effective_for relies on)."""
    cur.execute(_ACTIVE_SQL)
    return [dict(r) for r in cur.fetchall()]


def resolve(rows: List[dict], u: dict) -> Dict[str, dict]:
    """screen_id -> winning release row for cart-context `u`. Same rule as store.effective_for:
    skip releases the shell is too old for or whose audience/rollout misses the cart; the most
    specific audience wins; among equals the newest wins (rows are newest first)."""
    out: Dict[str, dict] = {}
    for r in rows:
        if r["min_shell_version"] > u["shell"]:
            continue
        if not store._matches(r, u["user_id"], u["location_id"], u["client"], u["role"], u.get("env"), u.get("terminal_id")):
            continue
        best = out.get(r["screen_id"])
        if best is None or store._specificity(r["audience"]) > store._specificity(best["audience"]):
            out[r["screen_id"]] = r
    return out


def audience_hits(audience: dict, u: dict) -> bool:
    """Audience only, ignoring rollout % (bucket is always < 100)."""
    return store._matches({"audience": audience, "screen_id": "", "rollout_pct": 100},
                          u["user_id"], u["location_id"], u["client"], u["role"], u.get("env"), u.get("terminal_id"))


def classify(r: dict, winner: Optional[dict], u: dict) -> Dict[str, str]:
    """Why a given active release is or isn't what this cart runs."""
    if not audience_hits(r["audience"], u):
        return {"status": "audience_mismatch", "detail": "the release's audience does not include this cart"}
    bucket = store._bucket(r["screen_id"], u["user_id"])
    if bucket >= r["rollout_pct"]:
        return {"status": "outside_rollout",
                "detail": f"this cart's rollout bucket is {bucket}; the release covers buckets 0-{r['rollout_pct'] - 1}"}
    if r["min_shell_version"] > u["shell"]:
        return {"status": "shell_too_old",
                "detail": f"release needs app shell v{r['min_shell_version']}, cart runs v{u['shell']}"}
    if winner is not None and winner.get("release_id") == r.get("release_id"):
        return {"status": "winner", "detail": "this is the release the cart receives"}
    if winner is None:  # unreachable in practice, kept so the function is total
        return {"status": "outranked", "detail": "not selected"}
    ws, rs = store._specificity(winner["audience"]), store._specificity(r["audience"])
    why = (f"outranked by release #{winner['release_id']} (v{winner['version']}): its audience is more specific "
           f"({ws} vs {rs})" if ws > rs else
           f"outranked by newer release #{winner['release_id']} (v{winner['version']}) with equal specificity")
    return {"status": "outranked", "detail": why}


def _load_users(cur, ctx: Ctx, *, active_only: bool = True) -> List[dict]:
    """Cart contexts in bulk: the same client/role/scope the cart endpoints derive per request."""
    cur.execute("SELECT id, username, location_id, active FROM cart_users_test"
                + " WHERE role = 'cart'" + (" AND active" if active_only else "") + " ORDER BY id")
    users = cur.fetchall()
    envs = store.environments(cur)
    cur.execute("SELECT location_id, client_key FROM sdui_client_locations_test")
    loc_client = {r["location_id"]: r["client_key"] for r in cur.fetchall()}
    cur.execute("SELECT user_id, client_key, ui_role FROM sdui_profiles_test")
    prof = {r["user_id"]: r for r in cur.fetchall()}
    cur.execute("SELECT * FROM sdui_devices_test")
    dev = {r["user_id"]: dict(r) for r in cur.fetchall()}
    out = []
    for x in users:
        scope = ctx.scope_of({"user_id": x["id"], "username": x["username"], "location_id": x["location_id"]})
        p = prof.get(x["id"]) or {}
        d = dev.get(x["id"])
        known = bool(d and d.get("shell_version"))
        out.append({
            "user_id": x["id"], "username": x["username"], "active": x["active"], "location_id": scope,
            "env": envs.get(scope),
            "client": p.get("client_key") or loc_client.get(scope) or store.DEFAULT_CLIENT,
            "role": p.get("ui_role") or store.DEFAULT_ROLE,
            "device": d, "shell_known": known, "shell": d["shell_version"] if known else UNKNOWN_SHELL,
        })
    return out


def _minutes_ago(ts) -> Optional[int]:
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - ts).total_seconds() // 60))


def _short(u: dict) -> dict:
    return {"user_id": u["user_id"], "username": u["username"], "location_id": u["location_id"],
            "client": u["client"], "role": u["role"]}


def _compare(expected: Dict[str, dict], reported: Dict[str, Any]) -> List[dict]:
    """Screens whose version on the cart differs from what the server would serve it.
    Only kind == 'screen' is comparable: the cart's ack carries screen versions only."""
    diffs = []
    reported = reported or {}
    for sid, e in sorted(expected.items()):
        if e["kind"] != "screen":
            continue
        dv = reported.get(sid)
        if dv is None:
            diffs.append({"screen": sid, "expected": e["version"], "device": None, "status": "not_reported"})
        elif dv < e["version"]:
            diffs.append({"screen": sid, "expected": e["version"], "device": dv, "status": "behind"})
        elif dv > e["version"]:
            diffs.append({"screen": sid, "expected": e["version"], "device": dv, "status": "ahead"})
    for sid, dv in sorted(reported.items()):
        if sid not in expected:
            diffs.append({"screen": sid, "expected": None, "device": dv, "status": "device_runs_unserved"})
    return diffs


# ───────────────────────────────────── request bodies ─────────────────────────────────────
class DeactivateIn(BaseModel):
    reason: Optional[str] = Field(None, max_length=100)
    notify: bool = True
    all_environments: bool = False  # required for releases made before environments


# ───────────────────────────────────────── router ─────────────────────────────────────────
def build(ctx: Ctx) -> APIRouter:
    r = APIRouter(prefix="/v1/dashboard/ui", tags=["server-driven-ui (admin tools)"])
    admin = Depends(ctx.admin_dep)

    # ── 1. what does this cart get? ────────────────────────────────────────────────────
    @r.get("/users/{user_id}/effective")
    def effective(user_id: int, terminal_id: Optional[str] = Query(None, pattern=r"^d_[a-z0-9]{6,48}$"),
                  shell_version: Optional[int] = Query(None, ge=1,
                                                       description="Pretend the cart runs this app shell version"),
                  _=admin):
        """Resolve the UI for one cart exactly as /v1/ui/manifest would, and explain every
        active release: winner, outranked, outside rollout, wrong audience, shell too old.
        Writes nothing (no device heartbeat) and needs no cart token."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT u.id, u.username, u.role, u.location_id, u.active, l.name AS location_name "
                        "FROM cart_users_test u LEFT JOIN locations_test l ON l.id = u.location_id "
                        "WHERE u.id = %s", (user_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, f"cart user {user_id} not found")
            scope = ctx.scope_of({"user_id": row["id"], "username": row["username"],
                                  "location_id": row["location_id"]})
            client, role = store.resolve_profile(cur, user_id, scope)
            cur.execute("SELECT client_key, ui_role FROM sdui_profiles_test WHERE user_id = %s", (user_id,))
            prof = cur.fetchone() or {}
            mapped = None
            if scope is not None:
                cur.execute("SELECT client_key FROM sdui_client_locations_test WHERE location_id = %s", (scope,))
                m = cur.fetchone()
                mapped = m["client_key"] if m else None
            if not terminal_id:
                cur.execute("SELECT * FROM sdui_devices_test WHERE user_id = %s", (user_id,))
            else:
                cur.execute("SELECT * FROM sdui_terminals_test WHERE user_id=%s AND terminal_id=%s AND scope_id=%s",
                            (user_id, terminal_id, scope))
            dev = cur.fetchone()
            if terminal_id and not dev:
                raise HTTPException(404, "Terminal not registered for this cart")
            dev = dict(dev) if dev else None

            if shell_version is not None:
                shell, shell_src = shell_version, "query"
            elif dev and dev.get("shell_version"):
                shell, shell_src = dev["shell_version"], "device_report"
            else:
                shell, shell_src = _latest_shell(), "assumed_latest"

            u = {"user_id": user_id, "username": row["username"], "location_id": scope,
                 "client": client, "role": role, "shell": shell, "env": store.environment_of(cur, scope), "terminal_id": terminal_id}
            rows = _active_rows(cur)
            eff = resolve(rows, u)
            real = store.effective_for(cur, user_id, scope, shell, client, role, terminal_id)  # what the cart endpoint computes
            verified = ({k: v["version"] for k, v in real.items()} == {k: v["version"] for k, v in eff.items()})

        served_nav = next((e for e in eff.values() if e["kind"] == "nav"), None)
        served_theme = next((e for e in eff.values() if e["kind"] == "theme"), None)
        by_id: Dict[str, List[dict]] = defaultdict(list)
        for x in rows:
            by_id[x["screen_id"]].append(x)

        items, item_warnings, warnings = [], [], []
        fallback = {"screen": "the app's bundled screen (or its built-in widget)",
                    "nav": "the app's built-in tabs", "theme": "the app's built-in colours"}
        for sid in sorted(by_id):
            rs, win = by_id[sid], eff.get(sid)
            kind = rs[0]["kind"]
            served = bool(win) and (kind == "screen" or (kind == "nav" and win is served_nav)
                                    or (kind == "theme" and win is served_theme))
            items.append({
                "id": sid, "kind": kind, "served": served,
                "version": win["version"] if win else None,
                "min_shell_version": win["min_shell_version"] if win else None,
                "tree_hash": win["tree_hash"] if win else None,
                "release_id": win["release_id"] if win else None,
                "if_not_served_cart_uses": None if served else fallback[kind],
                "candidates": [{"release_id": x["release_id"], "version": x["version"], "audience": x["audience"],
                                "rollout_pct": x["rollout_pct"], "published_by": x["published_by"],
                                "published_at": x["published_at"], **classify(x, win, u)} for x in rs],
            })
            if win and kind in ("nav", "theme") and not served:
                item_warnings.append(f"{kind} '{sid}' matches this cart but the manifest serves only the first "
                                f"{kind} it finds; keep a single {kind} id per audience")
            if not win and any(c["status"] == "shell_too_old" for c in items[-1]["candidates"]):
                item_warnings.append(f"'{sid}' has a release for this cart but it needs a newer app than v{shell}")

        if not row["active"]:
            warnings.append("this cart user is inactive: it cannot log in or fetch the manifest")
        if dev is None:
            warnings.append("this cart has never called /v1/ui/manifest (no device record)")
        if dev and dev.get("last_error"):
            warnings.append(f"device last reported an error: {dev['last_error']}")
        warnings.extend(item_warnings)
        if not verified:
            warnings.append("resolver drift: this view differs from store.effective_for; trust the cart endpoint "
                            "and report this as a bug")

        device = None
        sync: List[dict] = []
        if dev:
            device = {"shell_version": dev.get("shell_version"), "last_seen_at": dev.get("last_seen_at"),
                      "last_seen_minutes_ago": _minutes_ago(dev.get("last_seen_at")),
                      "manifest_hash": dev.get("manifest_hash"), "last_error": dev.get("last_error"),
                      "reported_screens": dev.get("screens") or {}}
            sync = _compare(eff, dev.get("screens"))
            if any(d["status"] in ("behind", "not_reported") for d in sync):
                warnings.append("device has not acknowledged the versions listed under 'sync' yet "
                                "(offline, push missed, or app not opened since the publish)")

        return {
            "user": {"user_id": user_id, "username": row["username"], "active": row["active"],
                     "location_id": row["location_id"], "scope_id": scope,
                     "location_name": row["location_name"], "environment": u["env"], "role": row["role"]},
            "profile": {"client": client,
                        "client_source": ("user_profile" if prof.get("client_key")
                                          else "location_mapping" if mapped else "default"),
                        "role": role, "role_source": "user_profile" if prof.get("ui_role") else "default"},
            "shell_version": {"used": shell, "source": shell_src},
            "verified_against_cart_logic": verified,
            "manifest_would_serve": {
                "nav": {"id": served_nav["screen_id"], "version": served_nav["version"]} if served_nav else None,
                "theme": {"id": served_theme["screen_id"], "version": served_theme["version"]} if served_theme else None,
                "screens": {sid: {"version": e["version"], "hash": e["tree_hash"], "release_id": e["release_id"]}
                            for sid, e in sorted(eff.items()) if e["kind"] == "screen"},
            },
            "items": items, "device": device, "sync": sync, "warnings": warnings,
        }

    # ── 2. which carts are out of sync? ────────────────────────────────────────────────
    @r.get("/devices/sync-status")
    def sync_status(only_problems: bool = Query(False),
                    stale_hours: int = Query(24, ge=1, le=24 * 30),
                    limit: int = Query(200, ge=1, le=1000),
                    _=admin):
        """Every cart that has contacted the server, compared with what it SHOULD run now.
        Statuses: behind, ahead, never_acked, has_error, stale, inactive_user.
        This legacy account summary uses the last reporting client. Use Studio devices
        for per-installation acknowledgements and terminal-specific assignments."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            rows = _active_rows(cur)
            users = _load_users(cur, ctx, active_only=False)

        counts: Counter = Counter()
        out, never_seen = [], []
        for u in users:
            d = u["device"]
            if d is None:
                if u["active"]:
                    never_seen.append({"user_id": u["user_id"], "username": u["username"]})
                continue
            eff = resolve(rows, u)
            diffs = _compare(eff, d.get("screens"))
            problems = []
            if not u["active"]:
                problems.append("inactive_user")
            if d.get("last_error"):
                problems.append("has_error")
            if any(x["status"] in ("behind", "not_reported", "device_runs_unserved") for x in diffs):
                problems.append("behind")
            if any(x["status"] == "ahead" for x in diffs):
                problems.append("ahead")
            if d.get("manifest_hash") is None and not (d.get("screens") or {}):
                problems.append("never_acked")
            age = _minutes_ago(d.get("last_seen_at"))
            if age is not None and age > stale_hours * 60:
                problems.append("stale")
            for p in problems or ["in_sync"]:
                counts[p] += 1
            if only_problems and not problems:
                continue
            out.append({**_short(u), "status": problems[0] if problems else "in_sync", "problems": problems,
                        "shell_version": d.get("shell_version"), "last_seen_minutes_ago": age,
                        "last_error": d.get("last_error"), "differences": diffs})
        out.sort(key=lambda x: (x["status"] == "in_sync", -(x["last_seen_minutes_ago"] or 0)))
        return {"summary": {"devices_seen": sum(1 for u in users if u["device"] is not None),
                            "by_status": dict(counts), "active_carts_never_seen": len(never_seen),
                            "stale_after_hours": stale_hours},
                "devices": out[:limit], "never_seen_sample": never_seen[:50]}

    # ── 3. dry-run a publish ───────────────────────────────────────────────────────────
    @r.post("/screens/{screen_id}/publish/preview")
    def publish_preview(screen_id: ScreenId, body: PublishIn,
                        max_users: int = Query(50, ge=1, le=500), _=admin):
        """Takes the SAME body as /publish and changes nothing. Shows which carts would
        receive the version, which would stay on an older release because a more specific
        one outranks it, and flags audiences that match nobody (typos in ids)."""
        aud = body.audience.as_dict()
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT kind FROM sdui_screens_test WHERE id = %s", (screen_id,))
            s = cur.fetchone()
            if not s:
                raise HTTPException(404, f"screen '{screen_id}' not found")
            cur.execute("SELECT min_shell_version, tree_hash FROM sdui_versions_test "
                        "WHERE screen_id = %s AND version = %s", (screen_id, body.version))
            v = cur.fetchone()
            if not v:
                raise HTTPException(404, f"{screen_id} v{body.version} does not exist")
            rows = _active_rows(cur)
            users = _load_users(cur, ctx)
            tree = store.get_tree(cur, screen_id, body.version) if s["kind"] == "nav" else None

        new = {"release_id": None, "screen_id": screen_id, "version": body.version, "audience": aud,
               "rollout_pct": body.rollout_pct, "published_by": "(preview)", "published_at": None,
               "tree_hash": v["tree_hash"], "min_shell_version": v["min_shell_version"], "kind": s["kind"]}
        with_new = [new] + rows  # a new release is always the newest

        groups: Dict[str, List[dict]] = defaultdict(list)
        moving: Counter = Counter()
        for u in users:
            if not audience_hits(aud, u):
                continue
            base = _short(u)
            if store._bucket(screen_id, u["user_id"]) >= body.rollout_pct:
                groups["outside_rollout"].append(base)
                continue
            if v["min_shell_version"] > u["shell"]:
                groups["shell_too_old"].append({**base, "cart_shell_version": u["shell"]})
                continue
            before = resolve(rows, u).get(screen_id)
            after = resolve(with_new, u).get(screen_id)
            if after is new:
                if before and before["version"] == body.version and before["tree_hash"] == v["tree_hash"]:
                    groups["no_change"].append({**base, "already_on": before["release_id"]})
                else:
                    groups["will_receive"].append({**base, "from_version": before["version"] if before else None})
                    moving["v%s" % before["version"] if before else "bundled_screen"] += 1
            elif after["version"] == body.version and after["tree_hash"] == v["tree_hash"]:
                # another (more specific) release already serves this very version to the cart
                groups["no_change"].append({**base, "already_on": after["release_id"]})
            else:
                groups["shadowed"].append({**base, "stays_on": {
                    "release_id": after["release_id"], "version": after["version"], "audience": after["audience"]}})

        targeted = sum(len(x) for x in groups.values())
        unknown: Dict[str, list] = {}
        known = {"cart_user_ids": {u["user_id"] for u in users}, "location_ids": {u["location_id"] for u in users},
                 "clients": {u["client"] for u in users}, "roles": {u["role"] for u in users}}
        for key, have in known.items():
            miss = [x for x in aud.get(key, []) if x not in have]
            if miss:
                unknown[key] = miss

        warnings = []
        if targeted == 0:
            warnings.append("this audience matches NO active cart user; nothing would change")
        for key, miss in unknown.items():
            warnings.append(f"{key} {miss} match no active cart user (typo, inactive user, or unmapped)")
        if groups["shadowed"]:
            warnings.append(f"{len(groups['shadowed'])} targeted cart(s) would NOT get this version: an older, "
                            "more specific release outranks it (see 'shadowed'; list releases and deactivate it)")
        if targeted and not groups["will_receive"]:
            warnings.append("no cart's UI would change")
        if groups["shell_too_old"]:
            warnings.append(f"{len(groups['shell_too_old'])} targeted cart(s) run an app older than "
                            f"v{v['min_shell_version']} and would keep their current version")
        unk = sum(1 for u in users if audience_hits(aud, u) and not u["shell_known"])
        if unk:
            warnings.append(f"{unk} targeted cart(s) never reported their app version; assumed able to render it")
        nav_missing: List[str] = []
        if tree:
            have = {x["screen_id"] for x in rows if x["kind"] == "screen" and x["audience"].get("environment") in (None, body.audience.environment)}
            for tab in tree.get("tabs", []):
                if tab.get("screen") not in have:
                    nav_missing.append(tab.get("screen"))
                    warnings.append(f"nav tab '{tab.get('route')}' shows screen '{tab.get('screen')}' which has no "
                                    "active release: carts use the app's bundled copy if it has one, else the tab is dropped")

        return {
            "screen_id": screen_id, "kind": s["kind"], "version": body.version, "audience": aud,
            "rollout_pct": body.rollout_pct, "min_shell_version": v["min_shell_version"],
            "summary": {"active_carts_total": len(users), "targeted_carts": targeted,
                        "will_receive": len(groups["will_receive"]), "no_change": len(groups["no_change"]),
                        "shadowed": len(groups["shadowed"]), "outside_rollout": len(groups["outside_rollout"]),
                        "shell_too_old": len(groups["shell_too_old"]),
                        "moving_from": dict(moving)},
            "carts": {k: g[:max_users] for k, g in groups.items()},
            "unknown_targets": unknown, "warnings": warnings,
            # /publish refuses these unless the body carries "force": true
            "would_be_rejected_without_force": targeted == 0 or bool(nav_missing),
        }

    # ── 4. release history with real reach ─────────────────────────────────────────────
    @r.get("/screens/{screen_id}/releases")
    def releases(screen_id: ScreenId, include_inactive: bool = Query(True),
                 limit: int = Query(50, ge=1, le=500), _=admin):
        """Release history for one id. For active releases: how many carts the audience covers
        ('reach') and how many actually run it ('serving_carts'). An active release serving
        nobody is dead weight: usually outranked by a more specific one, so clean it up."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT kind FROM sdui_screens_test WHERE id = %s", (screen_id,))
            if not cur.fetchone():
                raise HTTPException(404, f"screen '{screen_id}' not found")
            cur.execute("SELECT r.id AS release_id, r.version, r.audience, r.rollout_pct, r.active, "
                        "       r.published_by, r.published_at, r.deactivated_at, r.deactivated_reason "
                        "FROM sdui_releases_test r WHERE r.screen_id = %s"
                        + ("" if include_inactive else " AND r.active")
                        + " ORDER BY r.id DESC LIMIT %s", (screen_id, limit))
            hist = [dict(x) for x in cur.fetchall()]
            rows = _active_rows(cur)
            users = _load_users(cur, ctx)

        mine = [x for x in rows if x["screen_id"] == screen_id]
        serving: Counter = Counter()
        reach: Counter = Counter()
        for u in users:
            w = resolve(rows, u).get(screen_id)
            if w:
                serving[w["release_id"]] += 1
            for x in mine:
                if audience_hits(x["audience"], u) and store._bucket(screen_id, u["user_id"]) < x["rollout_pct"]:
                    reach[x["release_id"]] += 1
        for h in hist:
            h["specificity"] = store._specificity(h["audience"])
            if h["active"]:
                h["reach_carts"], h["serving_carts"] = reach[h["release_id"]], serving[h["release_id"]]
                h["state"] = ("serving" if h["serving_carts"] else
                              "shadowed" if h["reach_carts"] else "reaches_nobody")
            else:
                h["state"] = "deactivated"
        return {"screen_id": screen_id, "active_carts_total": len(users), "releases": hist}

    # ── 5. switch off exactly one release ──────────────────────────────────────────────
    @r.post("/releases/{release_id}/deactivate")
    def deactivate(release_id: int, body: DeactivateIn, bg: BackgroundTasks, caller=admin):
        """Unlike /rollback (newest release, or re-release to everyone) this turns off ONE
        release by id and leaves every other release untouched. Reversible by publishing the
        same version again. Reports which cart would fall back to what."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT id, screen_id, version, audience, active FROM sdui_releases_test "
                        "WHERE id = %s FOR UPDATE", (release_id,))
            rel = cur.fetchone()
            if not rel:
                raise HTTPException(404, f"release {release_id} not found")
            if not rel["active"]:
                raise HTTPException(409, f"release {release_id} is already inactive")
            if not rel["audience"].get("environment") and not body.all_environments:
                raise HTTPException(409, "this release predates environments and serves all of them; "
                                         "send all_environments=true to deactivate it")
            sid = rel["screen_id"]
            rows = _active_rows(cur)
            users = _load_users(cur, ctx)
            rest = [x for x in rows if x["release_id"] != release_id]
            affected, falls_to = 0, Counter()
            for u in users:
                w = resolve(rows, u).get(sid)
                if w and w["release_id"] == release_id:
                    affected += 1
                    a = resolve(rest, u).get(sid)
                    falls_to["v%s (release #%s)" % (a["version"], a["release_id"]) if a else "bundled_screen"] += 1
            reason = "manual" + (f": {body.reason}" if body.reason else "")
            cur.execute("UPDATE sdui_releases_test SET active = FALSE, deactivated_at = NOW(), "
                        "deactivated_reason = %s WHERE id = %s", (reason, release_id))
            store.audit(cur, caller["username"], "deactivate_release", sid, rel["version"],
                        {"release_id": release_id, "audience": rel["audience"], "reason": reason,
                         "affected_carts": affected})
            remaining = sum(1 for x in rest if x["screen_id"] == sid)
            conn.commit()
        if body.notify and ctx.push:
            bg.add_task(ctx.push, caller["username"], rel["audience"])
        warnings = []
        if remaining == 0:
            warnings.append(f"'{sid}' now has no active release: carts revert to the app's bundled screen "
                            "(or built-in tabs / colours)")
        return {"ok": True, "release_id": release_id, "screen_id": sid, "version": rel["version"],
                "deactivated_reason": reason, "affected_carts": affected, "affected_carts_fall_back_to": dict(falls_to),
                "remaining_active_releases": remaining, "warnings": warnings}

    # ── 6. what is failing on devices? ─────────────────────────────────────────────────
    @r.get("/reports")
    def reports(screen_id: Optional[str] = Query(None, pattern=SCREEN_ID_RE),
                version: Optional[int] = Query(None, ge=1),
                hours: int = Query(24, ge=1, le=24 * 30),
                limit: int = Query(50, ge=1, le=500), _=admin):
        """Render failures sent by carts (sdui_reports_test), grouped by screen+version, with the
        raw recent errors. 'carts' is compared with the auto-rollback threshold: when that many
        DISTINCT carts report the same version within an hour, its releases are deactivated."""
        where, args = ["rp.created_at > NOW() - make_interval(hours => %s)"], [hours]
        if screen_id:
            where.append("rp.screen_id = %s")
            args.append(screen_id)
        if version is not None:
            where.append("rp.version = %s")
            args.append(version)
        w = " AND ".join(where)
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            cur.execute(
                "SELECT rp.screen_id, rp.version, COUNT(*) AS reports, COUNT(DISTINCT rp.user_id) AS carts, "
                "       MAX(rp.created_at) AS last_report_at, "
                "       EXISTS (SELECT 1 FROM sdui_releases_test r WHERE r.screen_id = rp.screen_id "
                "               AND r.version = rp.version AND r.deactivated_reason = 'auto_rollback') AS auto_rolled_back, "
                "       EXISTS (SELECT 1 FROM sdui_releases_test r WHERE r.screen_id = rp.screen_id "
                "               AND r.version = rp.version AND r.active) AS still_live "
                f"FROM sdui_reports_test rp WHERE {w} "
                "GROUP BY rp.screen_id, rp.version ORDER BY MAX(rp.created_at) DESC", args)
            grouped = [dict(x) for x in cur.fetchall()]
            cur.execute(
                "SELECT rp.id, rp.created_at, rp.screen_id, rp.version, rp.user_id, u.username, rp.error "
                f"FROM sdui_reports_test rp LEFT JOIN cart_users_test u ON u.id = rp.user_id WHERE {w} "
                "ORDER BY rp.id DESC LIMIT %s", args + [limit])
            recent = [dict(x) for x in cur.fetchall()]
        return {"window_hours": hours,
                "auto_rollback_threshold": {"distinct_carts": int(os.environ.get("SDUI_AUTO_ROLLBACK_FAILS", "3")),
                                            "within": "1 hour"},
                "by_version": grouped, "recent": recent}

    return r