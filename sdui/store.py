"""All SQL for server-driven UI. Functions take an open RealDictCursor; the
caller owns the transaction (commit/rollback)."""
import hashlib
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from psycopg2.extras import Json

from . import signing

_SCHEMA = Path(__file__).with_name("schema.sql")


class Conflict(Exception):
    pass


def ensure_schema(get_conn) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(7731001)")  # serialise multi-worker boot
        cur.execute(_SCHEMA.read_text(encoding="utf-8"))
        conn.commit()


def audit(cur, actor: str, action: str, screen_id: Optional[str] = None,
          version: Optional[int] = None, detail: Optional[dict] = None) -> None:
    cur.execute(
        "INSERT INTO sdui_audit_test (actor, action, screen_id, version, detail) VALUES (%s,%s,%s,%s,%s)",
        (actor, action, screen_id, version, Json(detail or {})))


# ── authoring ──
def screen_ids(cur) -> frozenset:
    cur.execute("SELECT id FROM sdui_screens_test WHERE kind = 'screen'")
    return frozenset(r["id"] for r in cur.fetchall())


def save_version(cur, screen_id: str, kind: str, title: str, tree: Any,
                 note: Optional[str], actor: str, min_shell: int, expected_version: Optional[int] = None) -> int:
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"sdui:{screen_id}",))
    cur.execute("SELECT kind FROM sdui_screens_test WHERE id = %s", (screen_id,))
    row = cur.fetchone()
    if row and row["kind"] != kind:
        raise Conflict(f"'{screen_id}' already exists as kind '{row['kind']}'")
    cur.execute(
        "INSERT INTO sdui_screens_test (id, kind, title) VALUES (%s,%s,%s) "
        "ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title", (screen_id, kind, title))
    cur.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM sdui_versions_test WHERE screen_id = %s", (screen_id,))
    version = cur.fetchone()["v"]
    # Check inside the same transaction and per-screen lock used by all writers.
    if expected_version is not None and expected_version != version - 1:
        raise Conflict(f"Expected v{expected_version}, found v{version - 1}. Compare the latest version before saving.")
    cur.execute(
        "INSERT INTO sdui_versions_test (screen_id, version, tree, tree_hash, min_shell_version, note, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (screen_id, version, Json(tree), signing.sha256_hex(signing.canon(tree)), min_shell, note, actor))
    audit(cur, actor, "save", screen_id, version, {"min_shell_version": min_shell})
    return version


def publish(cur, screen_id: str, version: int, audience: dict, pct: int, actor: str) -> int:
    cur.execute("SELECT 1 FROM sdui_versions_test WHERE screen_id = %s AND version = %s", (screen_id, version))
    if not cur.fetchone():
        raise LookupError(f"{screen_id} v{version} does not exist")
    cur.execute(
        "INSERT INTO sdui_releases_test (screen_id, version, audience, rollout_pct, published_by) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING id", (screen_id, version, Json(audience), pct, actor))
    rid = cur.fetchone()["id"]
    audit(cur, actor, "publish", screen_id, version, {"audience": audience, "rollout_pct": pct, "release_id": rid})
    return rid


def rollback(cur, screen_id: str, to_version: Optional[int], actor: str,
             environment: str = "development") -> Tuple[int, dict]:
    """Returns (version, audience_to_nudge).
    No target: deactivate the newest active release (the previous one resurfaces); only that
    release's audience sees a change, so only it is nudged.
    With a target: deactivate everything active and re-release that version to all (everyone is nudged)."""
    if to_version is None:
        cur.execute(
            "UPDATE sdui_releases_test SET active = FALSE, deactivated_at = NOW(), deactivated_reason = 'rollback' "
            "WHERE id = (SELECT id FROM sdui_releases_test WHERE screen_id = %s AND active "
            "AND audience->>'environment' = %s ORDER BY id DESC LIMIT 1) "
            "RETURNING version, audience", (screen_id, environment))
        row = cur.fetchone()
        if not row:
            raise LookupError(f"no active {environment} release to roll back")
        audit(cur, actor, "rollback", screen_id, row["version"], {"audience": row["audience"]})
        return row["version"], row["audience"]
    cur.execute(
        "UPDATE sdui_releases_test SET active = FALSE, deactivated_at = NOW(), deactivated_reason = 'rollback' "
        "WHERE screen_id = %s AND active AND audience->>'environment' = %s", (screen_id, environment))
    aud = {"all": True, "environment": environment}
    publish(cur, screen_id, to_version, aud, 100, actor)
    audit(cur, actor, "rollback", screen_id, to_version, {"to_version": to_version, "environment": environment})
    return to_version, aud


# ── resolution (what a given cart should run) ──
def _bucket(screen_id: str, user_id: int) -> int:
    return int(hashlib.sha256(f"{screen_id}:{user_id}".encode()).hexdigest()[:8], 16) % 100


DEFAULT_CLIENT = "default"
DEFAULT_ROLE = "waiter"


def resolve_profile(cur, user_id: int, location_id: Optional[int]) -> Tuple[str, str]:
    """(client_key, ui_role) for a cart: per-user override, else the location's client, else defaults."""
    cur.execute(
        "SELECT COALESCE(p.client_key, l.client_key) AS client_key, p.ui_role "
        "FROM (VALUES (%s::int, %s::int)) AS account(uid, loc) "
        "LEFT JOIN sdui_profiles_test p ON p.user_id=account.uid "
        "LEFT JOIN sdui_client_locations_test l ON l.location_id=account.loc",
        (user_id, location_id))
    row = cur.fetchone() or {}
    return row.get("client_key") or DEFAULT_CLIENT, row.get("ui_role") or DEFAULT_ROLE


_ENV_SQL = ("SELECT id, CASE WHEN is_demo THEN 'demo' WHEN is_dev THEN 'development' "
            "ELSE 'production' END AS env FROM locations_test")


def environments(cur) -> Dict[int, str]:
    cur.execute(_ENV_SQL)
    return {r["id"]: r["env"] for r in cur.fetchall()}


def environment_of(cur, location_id: Optional[int]) -> Optional[str]:
    """None = no valid location: only releases that predate environments apply."""
    cur.execute(_ENV_SQL + " WHERE id = %s", (location_id,))
    row = cur.fetchone()
    return row["env"] if row else None


def _matches(r: dict, user_id: int, location_id: Optional[int],
             client: str = DEFAULT_CLIENT, role: str = DEFAULT_ROLE, env: Optional[str] = None, terminal_id: Optional[str] = None) -> bool:
    a = r["audience"] or {}
    if a.get("environment") and a["environment"] != env:
        return False
    if "terminal_id" in a:
        ok = bool(terminal_id) and a["terminal_id"] == terminal_id and a.get("terminal_user_id") == user_id
    elif a.get("all"):
        ok = True
    elif "cart_user_ids" in a:
        ok = user_id in a["cart_user_ids"]
    else:
        # selectors combine with AND: {clients:[acme], roles:[cashier]} = acme's cashiers only
        checks = []
        if "location_ids" in a:
            checks.append(location_id in a["location_ids"])
        if "clients" in a:
            checks.append(client in a["clients"])
        if "roles" in a:
            checks.append(role in a["roles"])
        ok = bool(checks) and all(checks)
    return ok and _bucket(r["screen_id"], user_id) < r["rollout_pct"]


def _specificity(audience: dict) -> int:
    """Most specific release wins for one screen: terminal > named carts > client+role > location/client > role > all."""
    a = audience or {}
    if "terminal_id" in a:
        return 200
    if "cart_user_ids" in a:
        return 100
    return (20 if "location_ids" in a else 0) + (10 if "clients" in a else 0) + (5 if "roles" in a else 0)


def effective_for(cur, user_id: int, location_id: Optional[int], shell_version: int,
                  client: str = DEFAULT_CLIENT, role: str = DEFAULT_ROLE,
                  terminal_id: Optional[str] = None) -> Dict[str, dict]:
    """screen_id -> {version, tree_hash, min_shell_version, kind} for this cart.
    Several releases of one screen can be live for different audiences (per client / role);
    the most specific match wins, newest breaks ties. A release the shell is too old to
    draw is skipped, so the cart keeps the newest version it CAN render."""
    cur.execute(
        "SELECT r.screen_id, r.version, r.audience, r.rollout_pct, v.tree_hash, v.min_shell_version, s.kind "
        "FROM sdui_releases_test r "
        "JOIN sdui_versions_test v ON v.screen_id = r.screen_id AND v.version = r.version "
        "JOIN sdui_screens_test s ON s.id = r.screen_id "
        "WHERE r.active AND v.min_shell_version <= %s AND ("
        "r.audience @> %s OR r.audience @> %s OR ("
        "NOT (r.audience ? 'cart_user_ids') AND "
        "(NOT (r.audience ? 'terminal_id') OR r.audience @> %s) AND "
        "(NOT (r.audience ? 'location_ids') OR r.audience @> %s) AND "
        "(NOT (r.audience ? 'clients') OR r.audience @> %s) AND "
        "(NOT (r.audience ? 'roles') OR r.audience @> %s))) ORDER BY r.id DESC",
        (shell_version, Json({"all": True}), Json({"cart_user_ids": [user_id]}),
         Json({"terminal_id": terminal_id, "terminal_user_id": user_id}),
         Json({"location_ids": [location_id]}), Json({"clients": [client]}), Json({"roles": [role]})))
    rows = cur.fetchall()
    env = environment_of(cur, location_id)
    out: Dict[str, dict] = {}
    for r in rows:  # newest first
        if r["min_shell_version"] > shell_version or not _matches(r, user_id, location_id, client, role, env, terminal_id):
            continue
        cur_best = out.get(r["screen_id"])
        if cur_best is None or _specificity(r["audience"]) > _specificity(cur_best["audience"]):
            out[r["screen_id"]] = r
    return out


def matching_user_ids(cur, audience: dict) -> List[int]:
    """Active cart users a release audience reaches (used to aim the FCM nudge)."""
    cur.execute("SELECT id, location_id FROM cart_users_test WHERE active AND role = 'cart'")
    users = cur.fetchall()
    envs = environments(cur)
    cur.execute("SELECT location_id, client_key FROM sdui_client_locations_test")
    loc_client = {r["location_id"]: r["client_key"] for r in cur.fetchall()}
    cur.execute("SELECT user_id, client_key, ui_role FROM sdui_profiles_test")
    prof = {r["user_id"]: r for r in cur.fetchall()}
    # Studio can send a large list of changed carts. Avoid scanning that
    # list again for every account, while keeping the environment check.
    if "cart_user_ids" in audience:
        audience = dict(audience, cart_user_ids=set(audience["cart_user_ids"]))
    probe = {"audience": audience, "screen_id": "", "rollout_pct": 100}
    out = []
    for u in users:
        p = prof.get(u["id"]) or {}
        client = p.get("client_key") or loc_client.get(u["location_id"]) or DEFAULT_CLIENT
        role = p.get("ui_role") or DEFAULT_ROLE
        if _matches(probe, u["id"], u["location_id"], client, role, envs.get(u["location_id"])):
            out.append(u["id"])
    return out


def set_location_client(cur, location_id: int, client_key: Optional[str]) -> None:
    if client_key is None:
        cur.execute("DELETE FROM sdui_client_locations_test WHERE location_id = %s", (location_id,))
    else:
        cur.execute("INSERT INTO sdui_client_locations_test (location_id, client_key) VALUES (%s,%s) "
                    "ON CONFLICT (location_id) DO UPDATE SET client_key = EXCLUDED.client_key",
                    (location_id, client_key))


def set_user_profile(cur, user_id: int, client_key: Optional[str], ui_role: Optional[str]) -> None:
    cur.execute("INSERT INTO sdui_profiles_test (user_id, client_key, ui_role) VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET client_key = EXCLUDED.client_key, ui_role = EXCLUDED.ui_role",
                (user_id, client_key, ui_role))


def list_profiles(cur) -> dict:
    cur.execute("SELECT location_id, client_key FROM sdui_client_locations_test ORDER BY location_id")
    locs = cur.fetchall()
    cur.execute("SELECT p.user_id, u.username, p.client_key, p.ui_role FROM sdui_profiles_test p "
                "LEFT JOIN cart_users_test u ON u.id = p.user_id ORDER BY p.user_id")
    return {"locations": [dict(x) for x in locs], "users": [dict(x) for x in cur.fetchall()]}

def get_trees(cur, pairs: List[Tuple[str, int]]) -> Dict[Tuple[str, int], Any]:
    """Batch version of get_tree: [(screen_id, version)] -> {(screen_id, version): tree}.
    Missing pairs are simply absent from the result (the caller decides what that means)."""
    if not pairs:
        return {}
    cur.execute(
        "SELECT screen_id, version, tree FROM sdui_versions_test "
        "WHERE (screen_id, version) IN (SELECT * FROM unnest(%s::text[], %s::int[]))",
        ([p[0] for p in pairs], [p[1] for p in pairs]))
    return {(r["screen_id"], r["version"]): r["tree"] for r in cur.fetchall()}


def get_tree(cur, screen_id: str, version: int) -> Any:
    cur.execute("SELECT tree FROM sdui_versions_test WHERE screen_id = %s AND version = %s", (screen_id, version))
    row = cur.fetchone()
    if not row:
        raise LookupError(f"{screen_id} v{version} not found")
    return row["tree"]


# ── device telemetry + auto-rollback ──
def track_terminal(cur, caller, scope, shell, ack=None):
    args = (caller["user_id"], caller.get("terminal_id") or "", scope, shell)
    if ack is None:
        cur.execute("""
            INSERT INTO sdui_terminals_test AS t (user_id,terminal_id,scope_id,shell_version)
            VALUES (%s,%s,%s,%s) ON CONFLICT(user_id,terminal_id) DO UPDATE
            SET scope_id=excluded.scope_id, shell_version=excluded.shell_version, last_seen_at=NOW(),
                code_reported_at=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id THEN t.code_reported_at END,
                screens=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id THEN t.screens ELSE '{}' END,
                manifest_hash=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id THEN t.manifest_hash END,
                last_error=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id THEN t.last_error END,
                acknowledged_at=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id
                                     THEN t.acknowledged_at END
            WHERE t.last_seen_at < NOW()-INTERVAL '5 minutes' OR t.shell_version<>excluded.shell_version
               OR t.scope_id IS DISTINCT FROM excluded.scope_id
        """, args)
    else:
        cur.execute("""
            INSERT INTO sdui_terminals_test AS t (user_id,terminal_id,scope_id,shell_version,manifest_hash,
                                             screens,last_error,acknowledged_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,NOW()) ON CONFLICT(user_id,terminal_id) DO UPDATE
            SET scope_id=excluded.scope_id, shell_version=excluded.shell_version,
                code_reported_at=CASE WHEN t.scope_id IS NOT DISTINCT FROM excluded.scope_id THEN t.code_reported_at END,
                manifest_hash=excluded.manifest_hash, screens=excluded.screens, last_error=excluded.last_error,
                last_seen_at=NOW(), acknowledged_at=NOW()
        """, args + (ack.manifest_hash, Json(ack.screens), ack.error))


def touch_device(cur, user_id: int, username: Optional[str], scope_id: Optional[int], shell_version: int) -> None:
    cur.execute(
        "INSERT INTO sdui_devices_test (user_id, username, scope_id, shell_version) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username, scope_id = EXCLUDED.scope_id, "
        "shell_version = EXCLUDED.shell_version, last_seen_at = NOW() "
        "WHERE sdui_devices_test.last_seen_at < NOW() - INTERVAL '5 minutes' "
        "OR sdui_devices_test.shell_version <> EXCLUDED.shell_version "
        "OR sdui_devices_test.scope_id IS DISTINCT FROM EXCLUDED.scope_id",
        (user_id, username, scope_id, shell_version))


def ack_device(cur, user_id: int, username: Optional[str], scope_id: Optional[int], shell_version: int,
               manifest_hash: Optional[str], screens: Dict[str, int], error: Optional[str]) -> None:
    cur.execute(
        "INSERT INTO sdui_devices_test (user_id, username, scope_id, shell_version, manifest_hash, screens, last_error) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username, "
        "scope_id = EXCLUDED.scope_id, shell_version = EXCLUDED.shell_version, "
        "manifest_hash = EXCLUDED.manifest_hash, screens = EXCLUDED.screens, "
        "last_error = EXCLUDED.last_error, last_seen_at = NOW()",
        (user_id, username, scope_id, shell_version, manifest_hash, Json(screens), error))


def record_report(cur, user_id: int, screen_id: str, version: int, error: Optional[str],
                  terminal_id: Optional[str] = None) -> List[dict]:
    """Return the distinct audiences deactivated by this render failure."""
    # Serialize only failures of the same version to avoid missing a concurrent threshold crossing.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), %s)", (screen_id, version))
    cur.execute("SELECT location_id FROM cart_users_test WHERE id = %s", (user_id,))
    env = environment_of(cur, (cur.fetchone() or {}).get("location_id"))
    cur.execute("INSERT INTO sdui_reports_test (user_id, screen_id, version, error, terminal_id, environment) "
                "VALUES (%s,%s,%s,%s,%s,%s)", (user_id, screen_id, version, (error or "")[:500], terminal_id, env))
    cur.execute(
        "SELECT COUNT(DISTINCT rp.user_id) AS n FROM sdui_reports_test rp "
        "JOIN cart_users_test u ON u.id = rp.user_id "
        f"LEFT JOIN ({_ENV_SQL}) e ON e.id = u.location_id "
        "WHERE rp.screen_id = %s AND rp.version = %s AND rp.created_at > NOW() - INTERVAL '1 hour' "
        "AND COALESCE(rp.environment, e.env) IS NOT DISTINCT FROM %s", (screen_id, version, env))
    n = cur.fetchone()["n"]
    if n < int(os.environ.get("SDUI_AUTO_ROLLBACK_FAILS", "3")):
        return []
    cur.execute(
        "UPDATE sdui_releases_test SET active = FALSE, deactivated_at = NOW(), deactivated_reason = 'auto_rollback' "
        "WHERE screen_id = %s AND version = %s AND active "
        "AND (audience->>'environment' = %s OR (NOT audience ? 'environment' AND %s = 'production')) "
        "RETURNING audience", (screen_id, version, env, env))
    audiences = []
    for row in cur.fetchall():
        if row["audience"] not in audiences:
            audiences.append(row["audience"])
    if audiences:
        audit(cur, "system", "auto_rollback", screen_id, version,
              {"distinct_failures": n, "environment": env})
    return audiences


# ── dashboard reads ──
def list_screens(cur) -> List[dict]:
    cur.execute(
        "SELECT s.id, s.kind, s.title, "
        " (SELECT MAX(version) FROM sdui_versions_test v WHERE v.screen_id = s.id) AS latest_version, "
        " (SELECT json_agg(json_build_object('release_id', r.id, 'version', r.version, 'audience', r.audience, "
        "    'rollout_pct', r.rollout_pct, 'published_at', r.published_at) ORDER BY r.id DESC) "
        "  FROM sdui_releases_test r WHERE r.screen_id = s.id AND r.active) AS active_releases "
        "FROM sdui_screens_test s ORDER BY s.kind DESC, s.id")
    return cur.fetchall()


def list_versions(cur, screen_id: str) -> List[dict]:
    cur.execute(
        "SELECT v.version, v.min_shell_version, v.note, v.created_by, v.created_at, v.tree_hash, "
        " EXISTS (SELECT 1 FROM sdui_releases_test r WHERE r.screen_id = v.screen_id "
        "         AND r.version = v.version AND r.active) AS live "
        "FROM sdui_versions_test v WHERE v.screen_id = %s ORDER BY v.version DESC", (screen_id,))
    return cur.fetchall()


def list_devices(cur) -> List[dict]:
    cur.execute("SELECT * FROM sdui_devices_test ORDER BY last_seen_at DESC")
    return cur.fetchall()


def list_audit(cur, limit: int) -> List[dict]:
    cur.execute("SELECT * FROM sdui_audit_test ORDER BY id DESC LIMIT %s", (limit,))
    return cur.fetchall()
