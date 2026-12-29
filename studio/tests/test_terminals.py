from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg2.extras import RealDictCursor

from sdui import store, routes_cart, admin_tools, sync_state
from sdui.ctx import Ctx
from studio.tests.test_releases import setup, review, publish, BASE, pytestmark

ROOT = "/v1/dashboard/studio"


def test_terminals(setup):
    client, pushes, _, db = setup
    app = FastAPI()
    def cart():
        return dict(user_id=1, username="one", location_id=1)
    ctx = Ctx(db, cart, lambda: {"username":"test"})
    router = routes_cart.build(ctx)
    app.include_router(router)
    app.include_router(admin_tools.build(ctx))
    app.state.sdui_manifest_etag = router.manifest_etag
    sync_state.mount(app, get_conn=db, cart_dep=cart)
    phone = TestClient(app)
    a, b = "d_aaaaaa1", "d_bbbbbb2"
    def headers(key):
        return {"X-Terminal-Id": key, "X-Shell-Version": "1"}
    def sync(key):
        return phone.get("/v1/cart/sync-state", headers=headers(key)).json()["ui"]
    def status():
        return client.get(ROOT+"/devices?environment=development").json()
    assert status()["summary"]["never"] == 2
    old = sync(a)
    assert old and sync(b) == old
    assert status()["summary"]["pending"] == 2
    assert phone.get("/v1/ui/manifest", headers=headers("!")).status_code == 422
    target = publish(terminal_user_id=1, terminal_id=a)
    plan, body = review(client, target)
    assert plan["targeted"] == 1 and not plan["blockers"]
    result = client.post(BASE+"/confirm", json=body).json()
    assert result["changed"] == 1 and pushes == [target["change"]["audience"]]
    new = sync(a)
    assert new != old and new and sync(b) == old
    with db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for uid, tid, version in [(1,a,2),(1,b,1),(1,None,1),(6,a,1)]:
            assert store.effective_for(cur, uid, 1, 1, terminal_id=tid)["pos_home"]["version"] == version
    assert phone.post("/v1/ui/ack", headers=headers(a), json=dict(shell_version=1, manifest_hash=new,
                     screens={"pos_home":2})).status_code == 200
    assert status()["summary"]["matched"] == 1
    assert status()["summary"]["pending"] == 1
    effective = phone.get("/v1/dashboard/ui/users/1/effective?terminal_id="+a).json()
    assert effective["verified_against_cart_logic"] and effective["items"][0]["version"] == 2
    assert phone.post("/v1/ui/report", headers=headers(a), json=dict(screen_id="pos_home",version=2,
                      error="test")).status_code == 200
    assert client.get(ROOT+"/failures?environment=demo").json()["items"] == []
    assert client.get(ROOT+"/failures?environment=development").json()["items"][0]["terminal_id"] == a
    _, remove = review(client, {"change":dict(operation="remove",environment="development",
                                               release_id=result["release_id"])})
    assert client.post(BASE+"/confirm", json=remove).status_code == 200
    assert sync(a) == old and status()["summary"]["different"] == 1
    assert review(client, publish(terminal_user_id=6, terminal_id=a))[0]["blockers"]


def test_audit(setup):
    client, _, _, db = setup
    with db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for env in ("production","demo","demo"):
            store.audit(cur, "operator", "studio_publish", "pos_home", 1,
                        {"environment":env,"reason":"sample","token":"not-for-display"})
        conn.commit()
    url = ROOT+"/audit?environment=demo&search=operator&limit=1"
    first = client.get(url).json()
    assert "token" not in first["items"][0] and first["next"]
    second = client.get(url+"&before="+str(first["next"])).json()
    assert second["next"] is None and second["items"][0]["id"] < first["next"]
    assert not client.get(ROOT+"/audit?environment=development").json()["items"]
