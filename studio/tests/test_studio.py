import os
from contextlib import contextmanager

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import studio

URL = os.environ.get("STUDIO_TEST_DATABASE_URL", "")
SCHEMA = """
DROP SCHEMA IF EXISTS studio_test CASCADE; CREATE SCHEMA studio_test; SET search_path TO studio_test;
CREATE TABLE locations_test(id int PRIMARY KEY, name text, is_dev bool, is_demo bool);
CREATE TABLE cart_users_test(id int PRIMARY KEY, username text, active bool, location_id int, role text);
CREATE TABLE sdui_devices_test(user_id int, last_seen_at timestamptz, shell_version int, last_error text);
CREATE TABLE cart_sessions_test(token text, revoked bool DEFAULT false);
INSERT INTO locations_test VALUES (1,'Dev',true,false),(2,'Demo',true,true),(3,'Shop',false,false);
INSERT INTO cart_users_test VALUES (1,'dev',true,1,'cart'),(2,'demo',true,2,'cart'),(3,'prod',true,3,'cart'),
 (4,'lost',true,NULL,'cart'),(5,'owner',true,3,'owner');
INSERT INTO cart_sessions_test VALUES ('tok');
"""


@contextmanager
def get_conn():
    conn = psycopg2.connect(URL, options="-c search_path=studio_test")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def client():
    if "localhost" not in URL and "127.0.0.1" not in URL:
        pytest.skip("set STUDIO_TEST_DATABASE_URL to a local, disposable database")
    with get_conn() as c:
        c.cursor().execute(SCHEMA)
        c.commit()
    app = FastAPI()
    studio.mount(app, get_conn=get_conn, admin_dep=lambda: {})
    return TestClient(app)


@pytest.mark.parametrize("env,name", [("development", "dev"), ("demo", "demo"), ("production", "prod")])
def test_environments_are_isolated_and_exclude_non_carts(client, env, name):
    body = client.get(f"/v1/dashboard/studio/carts?environment={env}").json()
    assert [x["username"] for x in body["items"]] == [name]
    assert body["summary"]["unresolved"] == 1


def test_logout_revokes_only_this_token(client):
    assert client.post("/v1/dashboard/studio/logout", headers={"Authorization": "Bearer tok"}).status_code == 200
    with get_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT revoked FROM cart_sessions_test")
        assert cur.fetchone()[0] is True
