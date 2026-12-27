"""Run only against a disposable PostgreSQL database via NEXORA_TEST_DSN."""
import os
import secrets
from contextlib import contextmanager

import psycopg2
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sdui import nexora, policy


def test_custom_and_inventory_ceilings():
    assert policy.ceiling(dict(role='manager',modules={'menu':{'r':True}})) - policy.DEVICE == {'catalog.view'}
    assert 'payments.edit' not in policy.ceiling(dict(role='inventory_manager'))
    assert 'access.manage' not in policy.ceiling(dict(role='cart'))
    assert not policy.direct('cart_owner','owner')


def test_changed_role_and_expired_ancestor():
    users={1:dict(role='admin78'),2:dict(role='owner',parent=1,subject_role='owner',
          parent_role='admin78',actions=['catalog.edit'])}
    assert policy.effective(users,2)=={'catalog.edit'}
    users[2]['role']='cart'
    assert not policy.effective(users,2)
    users.pop(1)
    assert not policy.effective(users,2)


@pytest.fixture
def client(monkeypatch):
    dsn=os.getenv('NEXORA_TEST_DSN')
    if not dsn:
        pytest.skip('requires disposable PostgreSQL')
    schema='test_mobile_'+secrets.token_hex(8)
    conn=psycopg2.connect(dsn)
    conn.autocommit=True
    cur=conn.cursor()
    cur.execute('CREATE EXTENSION IF NOT EXISTS pgcrypto')
    cur.execute('CREATE SCHEMA '+schema)
    try:
        cur.execute('SET search_path TO '+schema)
        cur.execute("""
        CREATE TABLE locations_test(id int primary key,name text,city text,area text,is_dev bool default false);
        CREATE TABLE cart_users_test(id serial primary key,role text,username text unique,password_hash text,location_id int,active bool default true,
          expiry_date date,is_dev bool default false);
        CREATE TABLE cart_sessions_test(token text,user_id int,revoked bool default false,last_used_at timestamptz default now());
        CREATE TABLE dashboard_user_scope_test(user_id int,location_id int);
        CREATE TABLE dashboard_roles_test(slug text,modules jsonb,active bool);
        INSERT INTO locations_test(id,name) VALUES (1,'First'),(2,'Second');
        INSERT INTO cart_users_test(id,role,username,location_id) VALUES
          (1,'admin78','developer',null),(2,'owner','brand',null),(3,'franchise_owner','fo',null),
          (4,'cart_owner','owner',null),(5,'cart','staff',1),(6,'cart','other',2);
        SELECT setval(pg_get_serial_sequence('cart_users_test','id'),6);
        INSERT INTO cart_sessions_test(token,user_id,revoked) SELECT username,id,false FROM cart_users_test;
        INSERT INTO dashboard_user_scope_test VALUES (3,1),(4,1);
        """)
        @contextmanager
        def get_conn():
            db=psycopg2.connect(dsn,options='-c search_path='+schema+',public')
            try:
                yield db
            finally:
                db.close()
        app=FastAPI()
        monkeypatch.setattr(nexora,'_send',lambda *args:None)
        mobile=nexora.mount(app,get_conn,lambda x:x,lambda *_:False,lambda _:0,lambda *_:[1],lambda _:False)
        @app.post('/v1/cart/tables')
        def add_table(user=Depends(mobile)):
            return user['location_id']
        @app.delete('/v1/cart/tables/{table_id}')
        def remove_table(table_id:int,user=Depends(mobile)):
            return user['location_id']
        with TestClient(app) as c:
            yield c,cur
    finally:
        cur.execute('DROP SCHEMA '+schema+' CASCADE')
        conn.close()


def test_chain_and_atomic_config(client):
    c,cur=client
    def call(actor,path='context',body=None,loc=1):
        return c.request('GET' if body is None else 'PUT','/v1/nexora/'+path,json=body,
                         headers={'authorization':actor,'x-nexora-location':str(loc)})
    actions=['access.manage','team.create','catalog.view','catalog.edit','catalog.initialize','payments.edit','tables.add']
    def allow(actor,target,values,rev=0):
        return call(actor,'grants/'+str(target),dict(revision=rev,actions=values))
    assert call('staff',loc=2).status_code==403
    assert call('staff','grants').status_code==403
    assert call('developer','grants').json()['members'][0]['username']=='brand'
    assert allow('developer',4,actions).status_code==403
    for i,actor in enumerate(['developer','brand','fo']):
        assert allow(actor,i+2,actions).status_code==200
    worker=dict(role='manager',username='shift',password=secrets.token_hex(14))
    assert c.post('/v1/nexora/team',json=worker,headers={'authorization':'staff','x-nexora-location':'1'}).status_code==403
    res=c.post('/v1/nexora/team',json=worker,headers={'authorization':'owner','x-nexora-location':'1'})
    assert res.status_code==200,res.text
    target=res.json()['id']
    cur.execute("INSERT INTO cart_sessions_test(token,user_id) VALUES('shift',%s)",(target,))
    assert call('shift').json()['permissions']==[]
    assert allow('owner',target,['catalog.view'],1).status_code==200
    assert call('shift').json()['permissions']==['catalog.view']
    assert call('shift',loc=2).status_code==403
    assert allow('owner',6,['catalog.edit']).status_code==403
    assert allow('owner',5,['inventory.close']).status_code==403
    assert allow('owner',5,['tables.add']).status_code==200
    assert call('staff').json()['permissions']==['tables.add']
    staff={'authorization':'staff'}
    assert c.post('/v1/cart/tables',headers=staff).json()==1
    assert c.delete('/v1/cart/tables/7',headers=staff).status_code==403
    assert c.post('/v1/cart/tables',headers={**staff,'x-nexora-location':'2'}).status_code==403
    assert allow('owner',5,[]).status_code==409
    update=dict(revision=0,settings={'pay.upiVpa':'test@upi'})
    assert call('staff','config',update).status_code==403
    assert call('owner','config',update).status_code==200
    assert call('owner','config',update).status_code==409
    assert call('owner').json()['settings']==update['settings']
    menu=dict(revision=1,catalog=dict(categories=[],items=[dict(id='a',name='A',price=5,categoryId='missing')]))
    assert call('owner','config',menu).status_code==422
    menu['catalog']['categories']=[dict(id='missing',name='Drinks')]
    assert call('owner','config',menu).status_code==200
    assert call('owner').json()['catalog']['items'][0]['price']==5
    menu['revision']=2
    menu['catalog']['items'][0]['price']=10
    assert call('owner','config',menu).status_code==403
    assert allow('developer',2,['access.manage'],1).status_code==200
    assert call('staff').json()['permissions']==[]
    assert c.post('/v1/cart/tables',headers=staff).status_code==403
    cur.execute('UPDATE cart_users_test SET active=false WHERE id=3')
    assert call('owner').json()['permissions']==[]
    cur.execute('UPDATE cart_sessions_test SET revoked=true WHERE user_id=5')
    assert call('staff').status_code==401



def test_order_permissions_and_discounts():
    from types import SimpleNamespace
    user=dict(role='cart',permissions=set(policy.DEFAULT_CART),settings={'order.discountLimit':'10'})
    order=SimpleNamespace(payment_method='mix',total=12.25,cash_amount=10,upi_amount=2.25,
                          packaging_charge=0,discount_pct=0)
    nexora.check_orders(user,[order])
    order.upi_amount=2
    with pytest.raises(HTTPException) as error:
        nexora.check_orders(user,[order])
    assert error.value.status_code==422
    order.upi_amount=2.25
    user['permissions'].remove('orders.cash')
    with pytest.raises(HTTPException):
        nexora.check_orders(user,[order])
    user['permissions'].update(['orders.cash','orders.discount'])
    order.discount_pct=15
    with pytest.raises(HTTPException):
        nexora.check_orders(user,[order])


def test_catalog_diff_requires_each_sensitive_action():
    prior={'categories':[], 'items':[dict(id='one',price=1,available=True),dict(id='two')]}
    new={'categories':[], 'items':[dict(id='one',price=2,available=False)]}
    assert nexora.catalog_actions(prior,new,'import') >= {
        'catalog.edit','catalog.delete','catalog.prices','catalog.availability','catalog.import'}


def test_printer_profiles(client):
    c, cur = client
    path = '/v1/nexora/printers/11e20634-3169-4e38-b2f2-8ba1fcf6af50'
    h = {'authorization': 'staff'}
    profile = dict(transport='usb', paper=58, columns=32, feed=4, baud=9600)
    body = dict(revision=0, profile=profile)
    assert c.get(path, headers=h).json() == dict(revision=0, profile=None)
    assert c.put(path, headers=h, json=body).json() == dict(revision=1, profile=profile)
    assert c.put(path, headers=h, json=body).status_code == 409
    assert c.get(path, headers={'authorization':'other'}).json()['profile'] is None
    assert c.get(path, headers={**h,'x-nexora-location':'2'}).status_code == 403
    assert c.put(path, headers={'authorization':'owner','x-nexora-location':'1'}, json=body).status_code == 403
    for invalid in [dict(columns=0), dict(feed=1), dict(transport='wifi'), dict(address='private')]:
        assert c.put(path, headers=h, json=dict(revision=1, profile={**profile, **invalid})).status_code == 422
    profile.update(transport='bluetooth', paper=80, columns=48)
    assert c.put(path, headers=h, json=dict(revision=1,profile=profile)).json()['revision'] == 2
    assert c.get(path, headers=h).json()['profile'] == profile
    cur.execute("SELECT count(*) FROM nexora_history WHERE operation='printer'")
    assert cur.fetchone()[0] == 2
