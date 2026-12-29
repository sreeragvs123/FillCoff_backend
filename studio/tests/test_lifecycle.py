"""Exercise the real Studio and SDUI routers with isolated data and no external pushes."""
import base64
import json
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sdui import routes_admin, routes_cart, signing
from sdui.ctx import Ctx
from studio.tests.test_releases import BASE, pytestmark, review, setup


def test_release_lifecycle(setup):
    studio, pushes, _, db = setup
    app = FastAPI()
    ctx = Ctx(db, lambda: dict(user_id=1, location_id=1, username="one"), lambda: dict(username="test"))
    app.include_router(routes_admin.build(ctx))
    app.include_router(routes_cart.build(ctx))
    client = TestClient(app)
    ui = "/v1/dashboard/ui"
    tree = {"type": "scaffold", "title": "Review", "body": {"type": "text", "value": "Ready"}}
    data = dict(title="POS", kind="screen", tree=tree, expected_version=2, note="Release test")
    assert not client.post(ui + "/validate", json={"tree": {"type": "missing"}}).json()["ok"]
    assert client.post(ui + "/validate", json={"tree": tree}).json()["ok"]
    assert client.put(ui + "/screens/pos_home", json=data).json()["version"] == 3
    assert client.put(ui + "/screens/pos_home", json=data).status_code == 409
    assert client.get(ui + "/screens/pos_home/versions/3").json()["tree"] == tree

    first, second = "d_abcdef1", "d_abcdef2"
    headers = {"X-Terminal-Id": first, "X-Shell-Version": "2"}
    other = dict(headers, **{"X-Terminal-Id": second})
    key = signing.generate_keypair()
    public = Ed25519PublicKey.from_public_bytes(base64.b64decode(key["public_b64"]))

    def verified(envelope):
        public.verify(base64.b64decode(envelope["sig"]), envelope["payload"].encode())
        return json.loads(envelope["payload"])

    def manifest(h):
        response = client.get("/v1/ui/manifest", headers=h).json()
        return verified(response)["screens"]["pos_home"]["version"], response["etag"]

    with patch.dict("os.environ", SDUI_SIGNING_KEY=key["private_b64"]), patch.object(
            routes_cart, "_ENV_CACHE", routes_cart.OrderedDict()), patch.object(signing, "_cache", {}):
        version, old = manifest(headers)
        assert version == 1 and manifest(other) == (1, old)
        target = dict(terminal_user_id=1, terminal_id=first, environment="development")
        change = dict(operation="publish", version=3, audience=target, rollout_pct=100)
        plan, confirm = review(studio, dict(change=change, notify=False))
        assert plan["targeted"] == 1 and not plan["blockers"]
        assert manifest(headers) == (1, old)
        rid = studio.post(BASE + "/confirm", json=confirm).json()["release_id"]
        version, etag = manifest(headers)
        assert version == 3 and etag != old and manifest(other) == (1, old)
        assert client.get("/v1/ui/manifest", headers={**headers, "If-None-Match": f'"{etag}"'}).status_code == 304
        batch = client.post("/v1/ui/screens/batch", headers=headers, json={"ids": ["pos_home"]})
        assert verified(batch.json()["screens"]["pos_home"])["tree"] == tree
        assert client.get("/v1/ui/screens/pos_home?version=3", headers=other).status_code == 409
        ack = dict(shell_version=2, manifest_hash=etag, screens={"pos_home": 3})
        assert client.post("/v1/ui/ack", headers=headers, json=ack).status_code == 200
        url = "/v1/dashboard/studio/devices?environment=development&search=" + first
        assert studio.get(url).json()["summary"]["matched"] == 1
        removal = dict(operation="remove", environment="development", release_id=rid)
        plan, confirm = review(studio, dict(change=removal))
        assert plan["carts"][0]["after"] == "pos_home v1"
        assert studio.post(BASE + "/confirm", json=confirm).status_code == 200
        assert manifest(headers) == manifest(other) == (1, old)
        assert studio.get(url).json()["summary"]["different"] == 1
        assert not pushes
