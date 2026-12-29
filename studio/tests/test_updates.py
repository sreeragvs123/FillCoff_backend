from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from sdui import routes_cart
from sdui.ctx import Ctx
from studio.tests.test_releases import setup, pytestmark

ROOT = "/v1/dashboard/studio"


def test_updates(setup):
    admin, _, _, db = setup
    app = FastAPI()
    app.include_router(routes_cart.build(Ctx(db, lambda: dict(user_id=1,location_id=1), lambda: {})))
    phone = TestClient(app)
    url = "/v1/ui/code-status"
    report = dict(release="1.0.9+12", running="p1", phase="upToDate", platform="android")
    terminal = "d_aaaaaa1"
    headers = {"X-Terminal-Id": terminal}
    assert phone.post(url,json=report).status_code == 422
    assert phone.post(url,headers=headers,json=dict(report,pending=3)).status_code == 422
    assert phone.post(url,headers=headers,json=report).status_code == 200
    assert phone.post(url,headers={"X-Terminal-Id":"d_bbbbbb2"},
                      json=dict(report,phase="restartNeeded",pending=2)).status_code == 200
    inventory = ROOT + "/code?environment=development"
    data = admin.get(inventory).json()
    assert data["summary"] == dict(total=2,reported=2,pending=1,errors=0,releases=1)
    assert admin.get(ROOT+"/code?environment=demo").json()["items"] == []
    check = dict(environment="development", user_id=1, terminal_id=terminal, reason="verify",
                 reported_at=data["items"][0]["reported_at"], confirmation="CHECK DEVELOPMENT "+terminal)
    action = ROOT + "/code/check"
    assert admin.post(action,json=check).status_code == 403
    config = dict(environment="development", stale_hours=12, checks_enabled=True, revision=0, reason="test")
    assert admin.put(ROOT+"/settings", json=dict(config,environment="production")).status_code == 403
    assert admin.put(ROOT+"/settings", json=config).status_code == 200
    assert admin.put(ROOT+"/settings", json=config).status_code == 409
    assert admin.get(ROOT+"/devices?environment=development").json()["stale_hours"] == 12
    with patch("studio.updates._send",return_value="accepted") as sender:
        assert admin.post(action,json=dict(check,confirmation="bad")).status_code == 409
        assert admin.post(action,json=dict(check,user_id=6)).status_code == 409
        assert admin.post(action,json=dict(check,reported_at="2020-01-01T00:00:00Z")).status_code == 409
        with ThreadPoolExecutor(2) as pool:
            responses=list(pool.map(lambda _:admin.post(action,json=check),range(2)))
        assert sorted(r.status_code for r in responses)==[200,409]
        sender.assert_called_once()
        assert sender.call_args.args[2].terminal_id == terminal
    item = admin.get(inventory).json()["items"][0]
    assert item["result"]=="accepted" and item["report"]["running"]=="p1"
    audit=admin.get(ROOT+"/audit?environment=development&search="+terminal).json()
    assert {r["action"] for r in audit["items"]}=={"code_check_requested","code_check_accepted"}
