"""Seating tests. Needs a scratch Postgres:  TEST_DATABASE_URL=postgresql://... pytest tests/test_dining_seating.py"""
import os, sys, threading
from contextlib import contextmanager

import psycopg2
import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import sdui.dining_tables as dining_tables  # noqa: E402

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

USERS = {"anu": {"user_id": 1, "username": "anu", "location_id": 7},
         "ravi": {"user_id": 2, "username": "ravi", "location_id": 7},
         "other": {"user_id": 3, "username": "other", "location_id": 8}}


@contextmanager
def get_conn():
    c = psycopg2.connect(URL)
    try:
        yield c
    finally:
        c.close()


def cart_dep(x_user: str = Header("anu")):
    return USERS[x_user]


@pytest.fixture()
def client():
    with get_conn() as c:
        cur = c.cursor()
        cur.execute("DROP TABLE IF EXISTS table_seatings_test, dining_tables_test CASCADE")
        c.commit()
    app = FastAPI()
    dining_tables.mount(app, get_conn=get_conn, cart_dep=cart_dep, admin_dep=lambda: True)
    with TestClient(app) as tc:  # runs startup -> creates schema
        for name, cap in [("T1", 4), ("T2", 4), ("T3", 2)]:
            r = tc.post("/v1/dashboard/locations/7/tables", json={"tables": [{"name": name, "capacity": cap}]})
            assert r.status_code == 200
        tc.post("/v1/dashboard/locations/8/tables", json={"tables": [{"name": "X1", "capacity": 2}]})
        yield tc


def H(u): return {"x-user": u}
def ids(c): return {t["name"]: t for t in c.get("/v1/cart/tables", headers=H("anu")).json()["tables"]}


def test_initially_all_free(client):
    t = ids(client)
    assert set(t) == {"T1", "T2", "T3"} and all(x["status"] == "available" for x in t.values())


def test_seat_visible_to_other_worker(client):
    t = ids(client)
    r = client.post(f"/v1/cart/tables/{t['T1']['id']}/seat", json={"guests": 3}, headers=H("anu"))
    assert r.status_code == 200 and r.json()["table"]["seated_by_me"] is True
    seen_by_ravi = {x["name"]: x for x in client.get("/v1/cart/tables", headers=H("ravi")).json()["tables"]}
    assert seen_by_ravi["T1"]["status"] == "occupied"
    assert seen_by_ravi["T1"]["seated_by"] == "anu" and seen_by_ravi["T1"]["guests"] == 3
    assert seen_by_ravi["T1"]["seated_by_me"] is False
    assert seen_by_ravi["T2"]["status"] == "available"


def test_second_worker_gets_409(client):
    tid = ids(client)["T1"]["id"]
    assert client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("anu")).status_code == 200
    r = client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("ravi"))
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["code"] == "table_taken" and "anu" in d["message"] and d["table"]["status"] == "occupied"


def test_race_exactly_one_winner(client):
    tid = ids(client)["T2"]["id"]
    codes = []
    def go(u):
        codes.append(client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H(u)).status_code)
    ths = [threading.Thread(target=go, args=("anu" if i % 2 else "ravi",)) for i in range(12)]
    [t.start() for t in ths]; [t.join() for t in ths]
    assert sorted(codes) == [200] + [409] * 11


def test_release_then_reseat(client):
    tid = ids(client)["T3"]["id"]
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("anu"))
    assert client.post(f"/v1/cart/tables/{tid}/release", headers=H("ravi")).status_code == 200  # any worker can vacate
    assert ids(client)["T3"]["status"] == "available"
    assert client.post(f"/v1/cart/tables/{tid}/release", headers=H("ravi")).status_code == 200  # idempotent
    assert client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 1}, headers=H("ravi")).status_code == 200
    with get_conn() as c:
        cur = c.cursor(); cur.execute("SELECT count(*) FROM table_seatings_test WHERE table_id=%s", (tid,))
        assert cur.fetchone()[0] == 2  # history kept


def test_move(client):
    t = ids(client)
    a, b, c = t["T1"]["id"], t["T2"]["id"], t["T3"]["id"]
    client.post(f"/v1/cart/tables/{a}/seat", json={"guests": 3}, headers=H("anu"))
    client.post(f"/v1/cart/tables/{c}/seat", json={"guests": 1}, headers=H("ravi"))
    assert client.post(f"/v1/cart/tables/{a}/move", json={"to_table_id": c}, headers=H("anu")).status_code == 409
    assert ids(client)["T1"]["status"] == "occupied"  # rolled back, party not lost
    r = client.post(f"/v1/cart/tables/{a}/move", json={"to_table_id": b}, headers=H("anu"))
    assert r.status_code == 200 and r.json()["table"]["guests"] == 3
    t = ids(client)
    assert t["T1"]["status"] == "available" and t["T2"]["status"] == "occupied"


def test_guests_update_and_free_conflict(client):
    tid = ids(client)["T1"]["id"]
    assert client.post(f"/v1/cart/tables/{tid}/guests", json={"guests": 2}, headers=H("anu")).status_code == 409
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("anu"))
    r = client.post(f"/v1/cart/tables/{tid}/guests", json={"guests": 5}, headers=H("ravi"))
    assert r.status_code == 200 and r.json()["table"]["guests"] == 5


def test_location_isolation(client):
    tid = ids(client)["T1"]["id"]
    assert client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 1}, headers=H("other")).status_code == 404
    assert [x["name"] for x in client.get("/v1/cart/tables", headers=H("other")).json()["tables"]] == ["X1"]


def test_same_login_two_devices(client):
    tid = ids(client)["T1"]["id"]
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2, "client_id": "phoneA"}, headers=H("anu"))
    mine = client.get("/v1/cart/tables?client_id=phoneA", headers=H("anu")).json()["tables"][0]
    other = client.get("/v1/cart/tables?client_id=phoneB", headers=H("anu")).json()["tables"][0]
    assert mine["seated_by_me"] is True and other["seated_by_me"] is False


def test_stale_seating_autoexpires(client):
    tid = ids(client)["T1"]["id"]
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("anu"))
    with get_conn() as c:
        cur = c.cursor()
        cur.execute("UPDATE table_seatings_test SET seated_at = NOW() - interval '13 hours'"); c.commit()
    assert ids(client)["T1"]["status"] == "available"


def test_deleting_table_closes_seating(client):
    tid = ids(client)["T1"]["id"]
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 2}, headers=H("anu"))
    assert client.delete(f"/v1/dashboard/tables/{tid}").status_code == 200
    with get_conn() as c:
        cur = c.cursor(); cur.execute("SELECT count(*) FROM table_seatings_test WHERE released_at IS NULL")
        assert cur.fetchone()[0] == 0


def test_bill_edit_pay_clear_and_table_crud(client):
    tid = ids(client)["T1"]["id"]
    client.post(f"/v1/cart/tables/{tid}/seat", json={"guests": 1}, headers=H("anu"))
    b1 = {"items": [{"id": "i1", "qty": 1}], "total": 100}
    r = client.post(f"/v1/cart/tables/{tid}/bill", json={"bill": b1}, headers=H("anu"))
    assert r.json()["table"]["status"] == "billed" and r.json()["table"]["bill_total"] == 100
    # another waiter edits + regenerates
    r = client.post(f"/v1/cart/tables/{tid}/bill", json={"bill": {**b1, "total": 150}}, headers=H("ravi"))
    assert r.json()["table"]["bill_total"] == 150
    assert client.post(f"/v1/cart/tables/{tid}/paid", headers=H("ravi")).json()["table"]["status"] == "paid"
    assert client.post(f"/v1/cart/tables/{tid}/bill", json={"bill": b1}, headers=H("anu")).status_code == 409
    assert client.post(f"/v1/cart/tables/{tid}/release", headers=H("anu")).json()["table"]["status"] == "available"
    # add / delete (free only)
    assert client.post("/v1/cart/tables", json={"name": "T9", "capacity": 2}, headers=H("anu")).status_code == 200
    assert client.post("/v1/cart/tables", json={"name": "t9", "capacity": 2}, headers=H("anu")).status_code == 409
    t9 = ids(client)["T9"]["id"]
    client.post(f"/v1/cart/tables/{t9}/seat", json={"guests": 1}, headers=H("anu"))
    assert client.delete(f"/v1/cart/tables/{t9}", headers=H("anu")).status_code == 409
    client.post(f"/v1/cart/tables/{t9}/release", headers=H("anu"))
    assert client.delete(f"/v1/cart/tables/{t9}", headers=H("anu")).status_code == 200
    assert "T9" not in ids(client)