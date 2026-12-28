import os
import secrets
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg2.extras import RealDictCursor

import mobile
from sdui.integration import cart_access


@pytest.fixture
def env():
    url = os.getenv('TEST_DATABASE_URL')
    if not url:
        pytest.skip('Use a disposable PostgreSQL test DB')
    schema = 'mob_' + secrets.token_hex(6)
    conn = psycopg2.connect(url)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute('CREATE SCHEMA ' + schema)
    try:
        cur.execute('SET search_path TO ' + schema + ', public')
        cur.execute('''
            CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;
            CREATE TABLE shops_test(id serial primary key,name text unique);
            CREATE TABLE locations_test(id serial primary key,shop_id int,name text,area text,
              state text, city text, is_dev bool default false, is_demo bool default false,
              map_active bool default true, unique(shop_id,name));
            INSERT INTO locations_test(name) VALUES ('First'),('Second');
            CREATE TABLE cart_users_test(id serial primary key,username text unique,location_id int,
              password_hash text,role text,active bool default true,is_dev bool default false,
              is_demo bool default false,expiry_date date);
            INSERT INTO cart_users_test(username,location_id,role) VALUES
              ('staff',1,'cart'),('other',2,'cart'),('admin',null,'admin78');
            CREATE TABLE cart_sessions_test(token text primary key,user_id int,
              revoked bool default false,last_used_at timestamptz);
            INSERT INTO cart_sessions_test(token,user_id) SELECT username,id FROM cart_users_test;
            CREATE TABLE orders_test(id text primary key,location_id int,ist_date date,
              created_at timestamptz,items jsonb,total numeric,payment_method text,
              cash_amount numeric,upi_amount numeric,subtotal numeric,discount_pct numeric);
            INSERT INTO orders_test VALUES
              ('a',1,'2026-12-28','2026-12-27 18:30Z','[{"name":"Coffee","qty":2}]',100.5,'mix',50,50.5,100,0),
              ('b',1,'2026-12-28','2026-12-28 10:00Z','[{"name":"Coffee","qty":1}]',50,'cash',NULL,NULL,50,0),
              ('c',2,'2026-12-28','2026-12-28 09:00Z','[]',400,'upi',NULL,NULL,400,0);
            INSERT INTO orders_test SELECT n::text,1,'2026-12-27','2026-12-27 10:00Z',
              '[]',1,'upi',NULL,NULL,1,0 FROM generate_series(1,5001) n;
        ''')

        @contextmanager
        def db():
            c = psycopg2.connect(url, options='-c search_path=' + schema + ',public')
            try:
                yield c
            finally:
                c.close()

        def bearer(token):
            if token.startswith(mobile.PREFIX):
                mobile.check_session(db, token, lambda *_: False, lambda _: 0)
            return token

        app = FastAPI()
        mobile.mount(app, db, cart_access(db, bearer, lambda *_: False, lambda _: 0))
        with TestClient(app) as client:
            yield client, cur, db
    finally:
        cur.execute('DROP SCHEMA ' + schema + ' CASCADE')
        conn.close()


URL = '/v1/cart/reports/summary?from=2026-12-28&to=2026-12-28'


def test_scope_dates_and_split(env):
    client, _, _ = env
    h = {'authorization': 'staff'}
    data = client.get(URL + '&location_id=2', headers=h).json()
    assert data['location_id'] == 1
    assert not data['has_archived_sales']
    assert data['summary'] == dict(sales=150.5, cash=100, upi=50.5, orders=2, card=0)
    assert data['items_sold'] == [dict(name='Coffee', qty=3)]
    assert [r['quantity'] for r in data['recent']] == [1, 2]
    assert client.get(URL, headers={'authorization':'other'}).json()['summary']['sales'] == 400
    assert client.get(URL, headers={'authorization':'admin'}).status_code == 401
    assert client.get(URL.replace('to=2026-12-28','to=2026-12-27'), headers=h).status_code == 422
    assert client.get(URL.replace('28','29'), headers=h).json()['summary']['orders'] == 0


def test_export_and_pagination(env):
    client, _, _ = env
    url = URL.replace('from=2026-12-28','from=2026-12-27')
    h = {'authorization':'staff'}
    data = client.get(url, headers=h).json()
    assert len(data['recent']) == 20
    assert data['summary']['orders'] == 5003
    last = data['recent'][-1]
    cursor = urlencode(dict(before_ts=last['created_at'], before_id=last['id']))
    more = client.get(url.replace('summary','orders') + '&' + cursor, headers=h).json()
    assert len({r['id'] for r in data['recent'] + more['recent']}) == 40
    rows = client.get(url.replace('summary','export'), headers=h).text.splitlines()
    assert len(rows) == 5004
    assert rows[2].startswith('a,2026-12-28,00:00,')


def test_simultaneous_admin_logins_and_disable(env):
    client, cur, db = env

    def provision(_):
        with db() as c:
            row = mobile.test_cart(c.cursor(cursor_factory=RealDictCursor), dict(id=3, username='admin'))
            c.commit()
            return row

    with ThreadPoolExecutor(2) as executor:
        one, two = executor.map(provision, range(2))
    assert one == two and one['role'] == 'cart' and one['location_id'] > 2
    token = mobile.PREFIX + secrets.token_hex(10)
    cur.execute('INSERT INTO cart_sessions_test(token,user_id) VALUES (%s,%s)', (token,one['id']))
    assert client.get(URL,headers={'authorization':token}).json()['summary']['orders'] == 0
    cur.execute("UPDATE cart_users_test SET active=false WHERE role='admin78'")
    assert client.get(URL,headers={'authorization':token}).status_code == 401


def test_real_login_adapter(env, monkeypatch):
    _, cur, db = env
    # Keep local Render/SDUI configuration out of the test process.
    import dotenv
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *args, **kwargs: False)
    monkeypatch.setenv('DATABASE_URL', os.environ['TEST_DATABASE_URL'] + '?sslmode=disable')
    monkeypatch.setenv('API_TOKEN', secrets.token_hex(18))
    import main
    monkeypatch.setattr(main, 'get_conn', db)
    monkeypatch.setattr(main, 'sdui_conn', db)
    monkeypatch.setattr(main, '_load_server_flags', lambda: {})
    app = FastAPI()
    app.post('/v1/cart/login')(main.cart_login)
    cart = cart_access(db, main._extract_bearer, main._is_past_grace, main._grace_period_days)
    mobile.mount(app, db, cart)
    pwd = secrets.token_hex(12)
    cur.execute("UPDATE cart_users_test SET password_hash=crypt(%s,gen_salt('bf'))", (pwd,))
    with TestClient(app) as client:
        url = '/v1/cart/login'
        headers = {'X-Nexora-Client': 'pos'}
        body = {'username':'admin','password':pwd}
        original = client.post(url, json=body).json()
        assert original['role'] == 'admin78' and original['location_id'] is None
        assert client.post(url, json=dict(body,password='wrong'),headers=headers).status_code == 401
        staff = client.post(url, json=dict(body,username='staff'),headers=headers).json()
        assert staff['role'] == 'cart' and staff['location_id'] == 1
        result = client.post(url, json=body, headers=headers).json()
        assert result['role'] == 'cart' and result['location_name'] == 'Nexora Test #3'
        assert result['session_token'].startswith(mobile.PREFIX)
        bearer = 'Bearer ' + result['session_token']
        assert client.get(URL, headers={'authorization':bearer}).json()['summary']['orders'] == 0
        cur.execute("SELECT location_id,role FROM cart_users_test WHERE username='admin'")
        assert cur.fetchone() == (None,'admin78')


def test_archive_warning_is_scoped(env):
    client, cur, _ = env
    cur.execute('''CREATE TABLE orders_monthly_rollup_test
                   (location_id integer,first_ist_date date,last_ist_date date);
                   INSERT INTO orders_monthly_rollup_test VALUES
                   (1,'2026-12-01','2026-12-29')''')
    assert client.get(URL,headers={'authorization':'staff'}).json()['has_archived_sales']
    assert not client.get(URL,headers={'authorization':'other'}).json()['has_archived_sales']
