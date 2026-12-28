"""Tests for sdui/admin_tools.py.

    python -m pytest tests/test_sdui_admin_tools.py

* The pure tests need nothing.
* The integration tests need a THROW-AWAY Postgres database and are skipped unless
  SDUI_TEST_DSN is set, e.g.
      SDUI_TEST_DSN="host=localhost port=5432 dbname=sdui_test user=postgres" python -m pytest ...
  They create the sdui_* tables plus a minimal cart_users_test, so never point them at a real DB.
"""
import json
import os
import sys
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from sdui import admin_tools as at  # noqa: E402


# ───────────────────────────── pure logic ─────────────────────────────
def rel(rid, sid, ver, aud, pct=100, min_shell=1, kind="screen"):
    return {"release_id": rid, "screen_id": sid, "version": ver, "audience": aud, "rollout_pct": pct,
            "min_shell_version": min_shell, "kind": kind, "tree_hash": f"h{ver}",
            "published_by": "t", "published_at": None}


def cart(uid=1, loc=10, client="default", role="waiter", shell=2):
    return {"user_id": uid, "location_id": loc, "client": client, "role": role, "shell": shell}


def test_most_specific_beats_newer_broad_release():
    rows = [rel(3, "s", 3, {"all": True}), rel(2, "s", 2, {"cart_user_ids": [1]}), rel(1, "s", 1, {"all": True})]
    assert at.resolve(rows, cart(1))["s"]["version"] == 2     # named cart wins over the newer 'all'
    assert at.resolve(rows, cart(5))["s"]["version"] == 3     # everyone else: newest 'all'


def test_equal_specificity_newest_wins_and_shell_gate():
    rows = [rel(2, "s", 2, {"cart_user_ids": [1]}, min_shell=3), rel(1, "s", 1, {"cart_user_ids": [1]})]
    assert at.resolve(rows, cart(1, shell=2))["s"]["version"] == 1   # v2 needs shell 3, skipped
    assert at.resolve(rows, cart(1, shell=3))["s"]["version"] == 2


def test_classify_reasons():
    rows = [rel(3, "s", 3, {"location_ids": [20]}), rel(2, "s", 2, {"cart_user_ids": [1]}),
            rel(1, "s", 1, {"all": True}), rel(4, "s", 4, {"all": True}, min_shell=9)]
    u = cart(1, loc=10)
    win = at.resolve(rows, u)["s"]
    st = {x["release_id"]: at.classify(x, win, u)["status"] for x in rows}
    assert st == {3: "audience_mismatch", 2: "winner", 1: "outranked", 4: "shell_too_old"}


def test_classify_outside_rollout():
    from sdui import store
    uid = next(i for i in range(1, 500) if store._bucket("s", i) >= 50)
    x = rel(1, "s", 1, {"all": True}, pct=50)
    assert at.classify(x, None, cart(uid))["status"] == "outside_rollout"


def test_compare_statuses():
    exp = {"a": {"kind": "screen", "version": 3}, "b": {"kind": "screen", "version": 2},
           "c": {"kind": "screen", "version": 1}, "nav": {"kind": "nav", "version": 9}}
    d = {x["screen"]: x["status"] for x in at._compare(exp, {"a": 2, "b": 2, "c": 5, "old": 1})}
    assert d == {"a": "behind", "c": "ahead", "old": "device_runs_unserved"}
    assert at._compare(exp, {})[0]["status"] == "not_reported"


# ───────────────────────── integration (real Postgres) ─────────────────────────
DSN = os.environ.get("SDUI_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="set SDUI_TEST_DSN to a throw-away Postgres database")


@pytest.fixture(scope="module")
def env():
    import psycopg2
    from fastapi import FastAPI, Header
    from fastapi.testclient import TestClient
    import sdui
    from sdui import store

    @contextmanager
    def get_conn():
        c = psycopg2.connect(DSN)
        try:
            yield c
        finally:
            c.close()

    with get_conn() as c:
        cur = c.cursor()
        cur.execute("DROP TABLE IF EXISTS sdui_audit_test, sdui_reports_test, sdui_devices_test, sdui_releases_test,"
                    " sdui_profiles_test, sdui_client_locations_test, sdui_versions_test, sdui_screens_test,"
                    " cart_users_test, locations_test CASCADE")
        cur.execute("CREATE TABLE locations_test (id INT PRIMARY KEY, is_dev BOOL, is_demo BOOL, name TEXT DEFAULT 'Test location')")
        cur.execute("INSERT INTO locations_test VALUES (10,true,false),(20,true,false),(30,true,false)")
        cur.execute("CREATE TABLE cart_users_test (id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
                    "location_id INTEGER, active BOOLEAN NOT NULL DEFAULT TRUE, role TEXT NOT NULL DEFAULT 'cart')")
        for i, (loc, act) in enumerate([(10, True), (10, True), (20, True), (20, True), (30, True), (30, True),
                                        (30, False)], start=1):
            cur.execute("INSERT INTO cart_users_test (username, location_id, active) VALUES (%s,%s,%s)",
                        (f"cart{i}", loc, act))
        c.commit()

    app = FastAPI()
    admin = lambda: {"username": "tester"}  # noqa: E731

    def cart_dep(x_test_user: int = Header(...)):
        with get_conn() as c:
            cur = c.cursor()
            cur.execute("SELECT username, location_id FROM cart_users_test WHERE id = %s", (x_test_user,))
            n, loc = cur.fetchone()
        return {"user_id": x_test_user, "username": n, "location_id": loc}

    pushes = []   # every audience the server asked to nudge
    sdui.mount(app, get_conn=get_conn, cart_dep=cart_dep, admin_dep=admin,
               push=lambda actor, aud: pushes.append(aud))
    with TestClient(app) as client:  # runs the startup hook -> creates the sdui tables
        yield {"client": client, "get_conn": get_conn, "store": store, "pushes": pushes}


def _cur(e):
    import psycopg2
    from psycopg2.extras import RealDictCursor
    c = psycopg2.connect(DSN)
    return c, c.cursor(cursor_factory=RealDictCursor)


def _save(e, sid, tree, kind="screen", min_shell=1):
    c, cur = _cur(e)
    v = e["store"].save_version(cur, sid, kind, sid.title(), tree, None, "tester", min_shell)
    c.commit()
    c.close()
    return v


def _publish(e, sid, v, aud, pct=100):
    aud = {**aud, "environment": "development"}
    c, cur = _cur(e)
    rid = e["store"].publish(cur, sid, v, aud, pct, "tester")
    c.commit()
    c.close()
    return rid


@needs_db
def test_01_seed_state(env):
    S = {"type": "scaffold", "title": "x", "body": {"type": "text", "value": "hi"}}
    for _ in range(3):
        _save(env, "settings", {**S, "title": f"t{_}"})           # settings v1..v3
    _save(env, "order", S)                                        # order v1
    _save(env, "app_nav", {"initial": "order", "tabs": [{"route": "order", "screen": "order", "label": "POS", "icon": "add"},
                                                        {"route": "settings", "screen": "settings", "label": "S", "icon": "add"}]}, "nav")
    _save(env, "theme_a", {"dark": {"primary": "#112233"}}, "theme")
    _save(env, "theme_b", {"dark": {"primary": "#445566"}}, "theme")
    env["rid_all"] = _publish(env, "settings", 1, {"all": True})
    env["rid_loc"] = _publish(env, "settings", 2, {"location_ids": [10]})
    env["rid_cart"] = _publish(env, "settings", 3, {"cart_user_ids": [2]})
    env["rid_old_cart"] = _publish(env, "settings", 1, {"cart_user_ids": [3]})   # later outranked by nothing: stays serving cart3
    _publish(env, "order", 1, {"all": True})
    _publish(env, "app_nav", 1, {"all": True})
    _publish(env, "theme_a", 1, {"all": True})
    _publish(env, "theme_b", 1, {"location_ids": [30]})


@needs_db
def test_02_resolver_matches_store_for_every_cart(env):
    """The bulk resolver must give the same answer as the code the carts really hit."""
    c, cur = _cur(env)
    rows = at._active_rows(cur)
    for uid, loc in [(1, 10), (2, 10), (3, 20), (4, 20), (5, 30), (6, 30)]:
        for shell in (1, 2, 3, 10_000):
            client, role = env["store"].resolve_profile(cur, uid, loc)
            real = env["store"].effective_for(cur, uid, loc, shell, client, role)
            mine = at.resolve(rows, {"user_id": uid, "location_id": loc, "client": client, "role": role, "shell": shell, "env": "development"})
            assert {k: v["version"] for k, v in real.items()} == {k: v["version"] for k, v in mine.items()}, (uid, shell)
    c.close()


@needs_db
def test_03_effective_explains_and_matches_manifest(env):
    cl = env["client"]
    r = cl.get("/v1/dashboard/ui/users/2/effective", params={"shell_version": 2}).json()
    assert r["verified_against_cart_logic"] is True
    s = next(i for i in r["items"] if i["id"] == "settings")
    assert (s["version"], s["release_id"]) == (3, env["rid_cart"])
    st = {c["release_id"]: c["status"] for c in s["candidates"]}
    assert st[env["rid_cart"]] == "winner" and st[env["rid_loc"]] == "outranked" and st[env["rid_all"]] == "outranked"
    assert st[env["rid_old_cart"]] == "audience_mismatch"
    assert r["profile"]["client_source"] == "default"
    # must agree with what the cart itself is told
    m = cl.get("/v1/ui/manifest", headers={"X-Test-User": "2", "X-Shell-Version": "2"}).json()
    payload = json.loads(m["payload"])
    assert {k: v["version"] for k, v in payload["screens"].items()} == \
           {k: v["version"] for k, v in r["manifest_would_serve"]["screens"].items()}
    assert payload["nav"]["version"] == r["manifest_would_serve"]["nav"]["version"]
    assert cl.get("/v1/dashboard/ui/users/999/effective").status_code == 404


@needs_db
def test_04_effective_flags_theme_quirk_and_profile_source(env):
    cl = env["client"]
    r = cl.get("/v1/dashboard/ui/users/5/effective", params={"shell_version": 2}).json()   # location 30: both themes match
    themes = [i for i in r["items"] if i["kind"] == "theme"]
    assert sum(1 for t in themes if t["served"]) == 1 and any(not t["served"] and t["version"] for t in themes)
    assert any("single theme id" in w or "single theme" in w for w in r["warnings"])
    assert r["manifest_would_serve"]["theme"]["id"] == "theme_b"   # newest matching release is found first
    cl.put("/v1/dashboard/ui/users/5/profile", json={"client_key": "acme", "ui_role": "cashier"})
    r2 = cl.get("/v1/dashboard/ui/users/5/effective").json()
    assert r2["profile"] == {"client": "acme", "client_source": "user_profile", "role": "cashier", "role_source": "user_profile"}
    assert cl.get("/v1/dashboard/ui/users/7/effective").json()["warnings"][0].startswith("this cart user is inactive")


@needs_db
def test_05_publish_preview(env):
    cl = env["client"]
    # v2 to everyone: carts 2 (named) and 3 (named) stay shadowed; 1 is shadowed by the location-10 release
    p = cl.post("/v1/dashboard/ui/screens/settings/publish/preview", json={"version": 3, "audience": {"all": True}}).json()
    assert p["summary"]["targeted_carts"] == 6 and p["summary"]["active_carts_total"] == 6
    assert p["summary"]["will_receive"] + p["summary"]["no_change"] + p["summary"]["shadowed"] == 6
    shadowed = {c["user_id"] for c in p["carts"]["shadowed"]}
    assert shadowed == {1, 3}    # cart1: location-10 release (v2) outranks 'all'; cart3: its own named release (v1)
    assert {c["user_id"] for c in p["carts"]["no_change"]} == {2}     # cart2 already runs v3 via its named release
    assert {c["user_id"] for c in p["carts"]["will_receive"]} == {4, 5, 6}
    assert any("older, more specific release" in w for w in p["warnings"])
    # typo'd cart id
    p = cl.post("/v1/dashboard/ui/screens/settings/publish/preview",
                json={"version": 2, "audience": {"cart_user_ids": [999]}}).json()
    assert p["summary"]["targeted_carts"] == 0 and p["unknown_targets"] == {"cart_user_ids": [999]}
    # the preview must not have created anything
    c, cur = _cur(env)
    cur.execute("SELECT COUNT(*) AS n FROM sdui_releases_test")
    n = cur.fetchone()["n"]
    c.close()
    assert n == 8
    assert cl.post("/v1/dashboard/ui/screens/settings/publish/preview", json={"version": 99}).status_code == 404
    assert cl.post("/v1/dashboard/ui/screens/nope/publish/preview", json={"version": 1}).status_code == 404


@needs_db
def test_06_preview_warns_about_unpublished_nav_tab(env):
    _save(env, "app_nav", {"initial": "order", "tabs": [
        {"route": "order", "screen": "order", "label": "POS", "icon": "add"},
        {"route": "report", "screen": "settings", "label": "S", "icon": "add"}]}, "nav")
    # make a saved-but-never-published screen and reference it
    _save(env, "ghost", {"type": "text", "value": "boo"})
    v = _save(env, "app_nav", {"initial": "order", "tabs": [
        {"route": "order", "screen": "order", "label": "POS", "icon": "add"},
        {"route": "ghost", "screen": "ghost", "label": "G", "icon": "add"}]}, "nav")
    p = env["client"].post("/v1/dashboard/ui/screens/app_nav/publish/preview", json={"version": v}).json()
    assert any("'ghost'" in w and "no active release" in w for w in p["warnings"])


@needs_db
def test_07_release_history_reach_and_serving(env):
    r = env["client"].get("/v1/dashboard/ui/screens/settings/releases").json()
    by = {x["release_id"]: x for x in r["releases"]}
    assert by[env["rid_cart"]]["serving_carts"] == 1 and by[env["rid_cart"]]["state"] == "serving"
    assert by[env["rid_loc"]]["serving_carts"] == 1          # cart1 only (cart2 has its own named release)
    assert by[env["rid_loc"]]["reach_carts"] == 2
    assert by[env["rid_all"]]["serving_carts"] == 3          # carts 4, 5, 6; cart3 has a named release
    assert by[env["rid_old_cart"]]["serving_carts"] == 1
    assert env["client"].get("/v1/dashboard/ui/screens/nope/releases").status_code == 404


@needs_db
def test_08_deactivate_single_release(env):
    cl = env["client"]
    out = cl.post(f"/v1/dashboard/ui/releases/{env['rid_cart']}/deactivate", json={"reason": "wrong cart"}).json()
    assert out["ok"] and out["affected_carts"] == 1
    assert out["affected_carts_fall_back_to"] == {"v2 (release #%s)" % env["rid_loc"]: 1}
    assert out["deactivated_reason"] == "manual: wrong cart"
    assert cl.post(f"/v1/dashboard/ui/releases/{env['rid_cart']}/deactivate", json={}).status_code == 409
    assert cl.post("/v1/dashboard/ui/releases/99999/deactivate", json={}).status_code == 404
    # other releases untouched, cart 2 now resolves to the location release
    r = cl.get("/v1/dashboard/ui/users/2/effective", params={"shell_version": 2}).json()
    assert next(i for i in r["items"] if i["id"] == "settings")["version"] == 2
    audit = cl.get("/v1/dashboard/ui/audit").json()
    assert audit[0]["action"] == "deactivate_release" and audit[0]["detail"]["release_id"] == env["rid_cart"]
    # deactivating the last release of a screen warns
    only = cl.get("/v1/dashboard/ui/screens/order/releases").json()["releases"][0]["release_id"]
    w = cl.post(f"/v1/dashboard/ui/releases/{only}/deactivate", json={}).json()
    assert w["remaining_active_releases"] == 0 and w["warnings"]
    assert w["affected_carts_fall_back_to"] == {"bundled_screen": 6}


@needs_db
def test_09_sync_status(env):
    cl = env["client"]
    # cart1 acks the right versions, cart3 acks an old one, cart4 only hits the manifest
    cl.post("/v1/ui/ack", headers={"X-Test-User": "1"}, json={"shell_version": 2, "manifest_hash": "x", "screens": {"settings": 2}})
    cl.post("/v1/ui/ack", headers={"X-Test-User": "3"}, json={"shell_version": 2, "manifest_hash": "x", "screens": {"settings": 7}})
    cl.get("/v1/ui/manifest", headers={"X-Test-User": "4", "X-Shell-Version": "2"})
    s = cl.get("/v1/dashboard/ui/devices/sync-status").json()
    st = {d["user_id"]: d for d in s["devices"]}
    assert st[1]["status"] == "in_sync"
    assert "ahead" in st[3]["problems"]
    assert "never_acked" in st[4]["problems"]
    assert s["summary"]["active_carts_never_seen"] == 2        # carts 5 and 6
    only = cl.get("/v1/dashboard/ui/devices/sync-status", params={"only_problems": True}).json()
    assert 1 not in {d["user_id"] for d in only["devices"]}


@needs_db
def test_10_reports(env):
    cl = env["client"]
    env["pushes"].clear()
    for uid in (1, 2, 3):
        response = cl.post("/v1/ui/report", headers={"X-Test-User": str(uid)},
                json={"screen_id": "settings", "version": 2, "error": f"boom {uid}"})
        assert response.json()["auto_rolled_back"] is (uid == 3)
    assert env["pushes"] == [{"location_ids": [10], "environment": "development"}]
    r = cl.get("/v1/dashboard/ui/reports", params={"screen_id": "settings"}).json()
    g = r["by_version"][0]
    assert (g["screen_id"], g["version"], g["reports"], g["carts"]) == ("settings", 2, 3, 3)
    assert g["auto_rolled_back"] is True and g["still_live"] is False
    assert r["auto_rollback_threshold"]["distinct_carts"] == 3
    assert r["recent"][0]["username"].startswith("cart")
    assert cl.get("/v1/dashboard/ui/reports", params={"screen_id": "BAD ID"}).status_code == 422

@needs_db
def test_11_publish_rejects_audience_that_matches_nobody(env):
    cl, B = env["client"], "/v1/dashboard/ui/screens/settings/publish"
    for aud in ({"cart_user_ids": [999]}, {"location_ids": [777]}, {"cart_user_ids": [7]}):   # unknown id, no carts there, INACTIVE user
        r = cl.post(B, json={"version": 1, "audience": aud})
        assert r.status_code == 422 and r.json()["detail"]["matched_carts"] == 0, aud
    c, cur = _cur(env)
    cur.execute("SELECT COUNT(*) AS n FROM sdui_releases_test WHERE screen_id = 'settings'")
    before = cur.fetchone()["n"]
    c.close()
    f = cl.post(B, json={"version": 1, "audience": {"cart_user_ids": [999]}, "force": True}).json()
    assert f["ok"] and f["matched_carts"] == 0 and "force" in f["warnings"][0]
    ok = cl.post(B, json={"version": 1, "audience": {"location_ids": [10]}}).json()
    assert ok["ok"] and ok["matched_carts"] == 2 and "warnings" not in ok           # carts 1 and 2 are at location 10
    assert cl.post(B, json={"version": 1}).json()["matched_carts"] == 6                  # 'all' = active carts only (cart 7 is inactive)
    assert cl.post(B, json={"version": 99, "audience": {"cart_user_ids": [999]}}).status_code == 404   # missing version stays a 404
    c, cur = _cur(env)
    cur.execute("SELECT COUNT(*) AS n FROM sdui_releases_test WHERE screen_id = 'settings'")
    after = cur.fetchone()["n"]
    c.close()
    assert after == before + 3          # forced + location + all; the three rejected ones created nothing


@needs_db
def test_12_publish_blocks_nav_with_unpublished_tab_screens(env):
    cl = env["client"]
    P = lambda sid, body: cl.post(f"/v1/dashboard/ui/screens/{sid}/publish", json=body)  # noqa: E731
    c, cur = _cur(env)
    cur.execute("SELECT version FROM sdui_versions_test WHERE screen_id = 'app_nav' ORDER BY version DESC LIMIT 1")
    ghost_nav = cur.fetchone()["version"]               # test_06 saved this one: its tab points at 'ghost' (never published)
    c.close()
    r = P("app_nav", {"version": ghost_nav})
    assert r.status_code == 422 and "ghost" in r.json()["detail"]["missing_screens"]
    pre = cl.post("/v1/dashboard/ui/screens/app_nav/publish/preview", json={"version": ghost_nav}).json()
    assert pre["would_be_rejected_without_force"] is True            # the preview agrees with the real publish
    f = P("app_nav", {"version": ghost_nav, "force": True}).json()
    assert f["ok"] and "ghost" in f["warnings"][0]
    # once every tab screen is live a nav publishes normally
    assert P("order", {"version": 1}).json()["ok"]                    # test_08 had switched its only release off
    ok = P("app_nav", {"version": 1})
    assert ok.status_code == 200 and "warnings" not in ok.json()
    assert cl.post("/v1/dashboard/ui/screens/app_nav/publish/preview", json={"version": 1}).json()["would_be_rejected_without_force"] is False


@needs_db
def test_13_rollback_nudges_only_the_affected_carts(env):
    cl, pushes = env["client"], env["pushes"]
    T = {"type": "scaffold", "title": "rb", "body": {"type": "text", "value": "x"}}
    _save(env, "rb_screen", T)
    _save(env, "rb_screen", {**T, "title": "rb2"})
    R = "/v1/dashboard/ui/screens/rb_screen"
    assert cl.post(R + "/publish", json={"version": 1}).status_code == 200                                   # everyone
    assert cl.post(R + "/publish", json={"version": 2, "audience": {"cart_user_ids": [1]}}).status_code == 200  # only cart 1
    pushes.clear()
    out = cl.post(R + "/rollback", json={}).json()          # switches off the newest release (cart 1's v2)
    assert out["rolled_back_version"] == 2 and out["affected_audience"] == {"cart_user_ids": [1], "environment": "development"}
    assert out["affected_carts"] == 1 and out["notified"] is True
    assert pushes == [{"cart_user_ids": [1], "environment": "development"}]                # NOT {"all": True, "environment": "development"}
    pushes.clear()
    out = cl.post(R + "/rollback", json={"notify": False}).json()   # now the 'all' release
    assert out["affected_audience"] == {"all": True, "environment": "development"} and out["affected_carts"] == 6 and out["notified"] is False
    assert pushes == []                                       # notify:false sends nothing
    assert cl.post(R + "/rollback", json={}).status_code == 404     # nothing active left
    pushes.clear()
    out = cl.post(R + "/rollback", json={"to_version": 1}).json()  # re-release v1 to everyone -> everyone is nudged
    assert out["rolled_back_version"] == 1 and pushes == [{"all": True, "environment": "development"}]


@needs_db
def test_14_deactivate_release_nudges_its_audience(env):
    cl, pushes = env["client"], env["pushes"]
    rid = cl.post("/v1/dashboard/ui/screens/rb_screen/publish",
                  json={"version": 1, "audience": {"location_ids": [10]}}).json()["release_id"]
    pushes.clear()
    assert cl.post(f"/v1/dashboard/ui/releases/{rid}/deactivate", json={}).json()["ok"]
    assert pushes == [{"location_ids": [10], "environment": "development"}]


@needs_db
def test_studio_parallel_saves_and_inspector(env):
    from concurrent.futures import ThreadPoolExecutor

    client = env["client"]
    url = "/v1/dashboard/ui/screens/studio_test"
    body = {"title": "Test", "tree": {"type": "text", "value": "Test"}, "expected_version": 0}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.put(url, json=body), range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert client.put(url, json={**body, "expected_version": 1}).json()["version"] == 2
    assert client.put(url, json={**body, "expected_version": 1, "title": "stale"}).status_code == 409
    assert len(client.get(url + "/versions").json()) == 2
    user = client.get("/v1/dashboard/ui/users/1/effective").json()["user"]
    assert user["environment"] == "development" and user["location_name"] == "Test location"


def test_studio_invalid_selector_types_return_validation_errors():
    from sdui.validator import validate

    for kind, tree in [
        ("nav", {"tabs": [{"route": "pos", "label": "POS", "screen": []}], "initial": {}}),
        ("screen", {"type": "button", "label": "X", "on_tap": {"type": "run", "name": []}}),
        ("screen", {"type": "button", "label": "X", "on_tap": {"type": "call_api", "method": {}, "path": "/v1/test"}}),
    ]:
        assert validate(kind, tree, frozenset({"pos"}))[1]
