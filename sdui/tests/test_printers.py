"""Integration test using the original cart dependency and a disposable schema."""
import os
import secrets
from contextlib import contextmanager

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sdui import printers
from sdui.integration import cart_access


@pytest.fixture
def client():
    url = os.getenv('TEST_DATABASE_URL')
    if not url:
        pytest.skip('TEST_DATABASE_URL not set')
    schema = 'printer_' + secrets.token_hex(8)
    conn = psycopg2.connect(url)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute('CREATE SCHEMA ' + schema)
    try:
        cur.execute('SET search_path TO ' + schema)
        cur.execute("""
            CREATE TABLE locations_test(id int primary key,is_dev bool default false);
            INSERT INTO locations_test(id) VALUES (1),(2);
            CREATE TABLE cart_users_test(id int,username text,location_id int,role text,
              active bool default true,is_dev bool default false,expiry_date date);
            INSERT INTO cart_users_test(id,username,location_id,role) VALUES
              (1,'staff',1,'cart'),(2,'other',2,'cart'),(3,'owner',1,'owner');
            CREATE TABLE cart_sessions_test(token text,user_id int,revoked bool default false,last_used_at timestamptz);
            INSERT INTO cart_sessions_test(token,user_id) SELECT username,id FROM cart_users_test;
        """)

        @contextmanager
        def get_conn():
            db = psycopg2.connect(url, options='-c search_path=' + schema)
            try:
                yield db
            finally:
                db.close()

        app = FastAPI()
        cart = cart_access(get_conn, lambda value: value, lambda *_: False, lambda *_: 0)
        printers.mount(app, get_conn, cart)
        with TestClient(app) as c:
            yield c
    finally:
        cur.execute('DROP SCHEMA ' + schema + ' CASCADE')
        conn.close()


def test_printer_profiles(client):
    c = client
    path = '/v1/nexora/printers/11e20634-3169-4e38-b2f2-8ba1fcf6af50'
    h = {'authorization': 'staff'}
    profile = dict(transport='usb', paper=58, columns=32, feed=4, baud=9600)
    body = dict(revision=0, profile=profile)
    assert c.get(path, headers=h).json() == dict(revision=0, profile=None)
    assert c.put(path, headers=h, json=body).json() == dict(revision=1, profile=profile)
    assert c.put(path, headers=h, json=body).status_code == 409
    assert c.get(path, headers={'authorization':'other'}).json()['profile'] is None
    assert c.get(path, headers={**h,'x-nexora-location':'2'}).json()['profile'] == profile
    assert c.put(path, headers={'authorization':'owner','x-nexora-location':'1'}, json=body).status_code == 401
    for invalid in [dict(columns=0), dict(feed=1), dict(transport='wifi'), dict(address='private')]:
        assert c.put(path, headers=h, json=dict(revision=1, profile={**profile, **invalid})).status_code == 422
    profile.update(transport='bluetooth', paper=80, columns=48)
    assert c.put(path, headers=h, json=dict(revision=1,profile=profile)).json()['revision'] == 2
    assert c.get(path, headers=h).json()['profile'] == profile
