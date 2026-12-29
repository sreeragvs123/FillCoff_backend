import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg2.extras import RealDictCursor

import studio
from sdui import store

URL = os.getenv("STUDIO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Requires a disposable Studio test database")
BASE = "/v1/dashboard/studio/releases/pos_home"


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.delenv("STUDIO_ALLOW_PRODUCTION", raising=False)
    schema = "test_" + uuid4().hex

    @contextmanager
    def db():
        conn = psycopg2.connect(URL, options="-c search_path=" + schema)
        try:
            yield conn
        finally:
            conn.close()

    with db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("CREATE SCHEMA " + schema)
        cur.execute(Path(store.__file__).with_name("schema.sql").read_text(encoding="utf-8-sig"))
        cur.execute("""
            CREATE TABLE locations_test(id int primary key,name text,is_dev bool,is_demo bool);
            CREATE TABLE cart_users_test(id int primary key,username text,location_id int,active bool,role text);
            INSERT INTO locations_test VALUES (1,'Dev',true,false),(2,'Demo',true,true),(3,'Live',false,false);
            INSERT INTO cart_users_test VALUES (1,'one',1,true,'cart'),(2,'two',2,true,'cart'),
                (3,'three',3,true,'cart'),(4,'owner',1,true,'owner'),(5,'off',1,false,'cart'),
                (6,'other',1,true,'cart'),(7,'none',NULL,true,'cart');
        """)
        for value in ["Hello", "Updated"]:
            store.save_version(cur, "pos_home", "screen", "POS", {"type":"text","value":value}, None, "test", 1)
        legacy = store.publish(cur, "pos_home", 1, {"all": True}, 100, "test")
        conn.commit()
    pushes = []
    app = FastAPI()
    studio.mount(app, get_conn=db, admin_dep=lambda: {"username":"test"},
                 push=lambda actor, aud: pushes.append(aud))
    try:
        yield TestClient(app), pushes, legacy, db
    finally:
        with db() as conn:
            conn.cursor().execute("DROP SCHEMA " + schema + " CASCADE")
            conn.commit()


def publish(env="development", **target):
    return {"change": {"operation":"publish", "version":2, "rollout_pct":100,
                       "audience":{"environment":env, **(target or {"all":True})}}, "notify":True}


def review(client, body):
    res = client.post(BASE + "/preview", json=body)
    assert res.status_code == 200, res.text
    plan = res.json()
    return plan, dict(body, revision=plan["revision"], confirmation=plan["confirmation"], reason="Test")


def test_concurrent_confirm_and_rollback(setup):
    client, pushes, legacy, _ = setup
    plan, body = review(client, publish(cart_user_ids=[1]))
    assert plan["active"] == 2 and plan["summary"] == {"changes":1}
    assert not pushes and not plan["blockers"]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: client.post(BASE+"/confirm", json=body), range(2)))
    assert sorted(r.status_code for r in results) == [200,409]
    assert pushes == [{"cart_user_ids":[1],"environment":"development"}]
    rid = next(r.json()["release_id"] for r in results if r.status_code == 200)
    assert review(client, publish())[0]["summary"] == {"shadowed":1,"changes":1}
    assert [i["release_id"] for i in client.get(BASE+"?environment=demo").json()["items"]] == [legacy]
    remove = {"change":{"operation":"remove","environment":"development","release_id":rid}}
    for key, value in [("release_id",legacy), ("environment","demo")]:
        assert client.post(BASE+"/preview", json={"change":dict(remove["change"], **{key:value})}).status_code == 409
    fallback, confirm = review(client, remove)
    assert fallback["carts"][0]["after"] == "pos_home v1"
    assert client.post(BASE+"/confirm", json=confirm).status_code == 200
    assert not client.get(BASE+"?environment=development").json()["items"][0]["active"]
    assert len(pushes) == 1


def test_guards(setup):
    client, pushes, _, _ = setup
    assert review(client, publish("demo"))[0]["active"] == 1
    for data in (publish("production"), publish(cart_user_ids=[1,2]), publish(location_ids=[3])):
        plan, body = review(client, data)
        assert plan["blockers"]
        assert client.post(BASE+"/confirm", json=body).status_code == 409
    _, good = review(client, publish())
    for change in ({"confirmation":"yes"}, {"notify":False}, {"revision":"a"*64}):
        assert client.post(BASE+"/confirm", json=dict(good, **change)).status_code == 409
    invalid = publish()
    del invalid["change"]["audience"]["environment"]
    assert client.post(BASE+"/preview", json=invalid).status_code == 422
    assert not pushes


def test_changed_membership(setup):
    client, pushes, _, db = setup
    plan, confirm = review(client, publish(location_ids=[1], roles=["waiter"]))
    assert plan["targeted"] == 2
    with db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("UPDATE cart_users_test SET location_id=2 WHERE id=6")
        conn.commit()
        audience = {"cart_user_ids": [1, 2, 4, 5, 6], "environment": "development"}
        assert store.matching_user_ids(cur, audience) == [1]
    assert client.post(BASE + "/confirm", json=confirm).status_code == 409
    assert not pushes
