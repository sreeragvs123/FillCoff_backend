"""Nexora mobile API. Only pre-existing accounts, credentials and assigned locations."""
import json
import math
import re
from pathlib import Path
from typing import Literal
from uuid import UUID
from typing import Annotated, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from psycopg2.extras import Json, RealDictCursor
from pydantic import BaseModel, ConfigDict, Field

from . import policy
from .notify import _send

Name = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, strict=True)


class PrinterProfile(Strict):
    transport: Literal['bluetooth', 'usb']
    paper: Literal[58, 80]
    columns: int = Field(ge=16, le=64)
    feed: Literal[2, 4, 6, 8, 10]
    baud: Literal[9600, 19200, 38400, 57600, 115200]


class PrinterUpdate(Strict):
    revision: int = Field(ge=0, le=9223372036854775806)
    profile: PrinterProfile


class Category(Strict):
    id: Name
    name: Name
    sort: int = 0
    color: Optional[str] = Field(default=None, pattern=r'^#[a-fA-F0-9]{6}$')
    hidden: bool = False


class Item(Strict):
    id: Name
    categoryId: Name
    name: Name
    sort: int = 0
    price: float = Field(ge=0, le=10000000)
    hidden: bool = False
    available: bool = True


class Catalog(Strict):
    seedVersion: int = Field(default=1, ge=1, le=1)
    categories: list[Category] = Field(max_length=2000)
    items: list[Item] = Field(max_length=20000)


class Worker(Strict):
    username: str = Field(pattern=r'^[a-zA-Z0-9._-]{3,48}$')
    password: str
    role: str


class Grant(Strict):
    actions: list[str] = Field(max_length=100)
    revision: int = Field(ge=0)


class Change(Strict):
    revision: int = Field(ge=0)
    settings: Optional[dict[str,str]] = None
    catalog: Optional[Catalog] = None
    item: Optional[str] = None
    available: Optional[bool] = None
    operation: str = 'publish'


def validate_catalog(catalog):
    ids = {'specials','famous'}
    for c in catalog.categories:
        if c.id in ids:
            raise HTTPException(422, 'Duplicate or reserved category')
        ids.add(c.id)
    seen = set()
    for i in catalog.items:
        if i.id in seen or i.categoryId not in ids:
            raise HTTPException(422, 'Invalid item or unknown category')
        seen.add(i.id)


def catalog_actions(previous, menu, operation):
    actions={'catalog.view','catalog.edit'}
    if operation not in ('publish','import','restore','reset'):
        raise HTTPException(422,'Invalid catalog operation')
    if operation!='publish':
        actions.add('device.reset_catalog' if operation=='reset' else 'catalog.'+operation)
    if previous is None:
        # First publication replaces the device seed or legacy cloud menu.
        actions.add('catalog.initialize')
        return actions
    fields={'price':'prices','available':'availability','hidden':'visibility','sort':'reorder'}
    for group in ('categories','items'):
        before={v['id']:v for v in previous[group]}
        after={v['id']:v for v in menu[group]}
        if before.keys() - after.keys():
            actions.add('catalog.delete')
        if after.keys() - before.keys():
            actions.add('catalog.create')
            if group=='items':
                actions.add('catalog.prices')
        for key in before.keys() & after.keys():
            for field,action in fields.items():
                if before[key].get(field)!=after[key].get(field):
                    actions.add('catalog.'+action)
    return actions


def settings_access(values):
    keys = {'shop.name','shop.address','shop.gstin','shop.phone','pay.upiVpa','pay.payeeName',
            'payment.cash_enabled','payment.upi_enabled','order.discountLimit','tax.rules'}
    if not values or not values.keys() <= keys:
        raise HTTPException(422, 'Unsupported settings')
    actions = set()
    for key,value in values.items():
        if key != 'tax.rules' and len(value)>300:
            raise HTTPException(422, 'Setting too long')
        if key == 'pay.upiVpa' and value and not re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+', value):
            raise HTTPException(422,'Invalid UPI ID')
        if key.startswith('payment.') and value not in ('true','false'):
            raise HTTPException(422,'Invalid payment option')
        if key=='order.discountLimit' and not re.fullmatch(r'(100|[0-9]{1,2})',value):
            raise HTTPException(422,'Invalid discount limit')
        if key=='tax.rules':
            try:
                rows=json.loads(value)
                if not isinstance(rows,list) or len(rows)>50 or len(value)>20000:
                    raise ValueError()
                seen=set()
                for row in rows:
                    if (not isinstance(row,dict) or not isinstance(row['name'],str) or
                        not isinstance(row['id'],str) or not row['id'] or row['id'] in seen or
                        type(row['enabled']) is not bool or type(row['sort']) is not int or
                        row['kind'] not in ('percent','flat','fixed') or
                        type(row['value']) not in (int,float) or not 0 <= row['value'] <= 100000):
                        raise ValueError()
                    seen.add(row['id'])
            except (ValueError,TypeError,KeyError):
                raise HTTPException(422,'Invalid taxes')
        actions.add('shop.edit' if key.startswith('shop.') else
                    'taxes.edit' if key.startswith(('tax.','order.')) else 'payments.edit')
    return actions


ROUTES = {'/v1/cart/inventory':'inventory.view','/v1/cart/ingredients':'inventory.view',
          '/v1/cart/inventory/close':'inventory.close','/v1/cart/procurement/raise':'procurement.raise',
          '/v1/cart/procurement/incoming':'procurement.receive','/v1/cart/procurement/receive':'procurement.receive',
          '/v1/cart/item-stock':'inventory.view','/v1/cart/item-closing':'inventory.close',
          '/v1/menu':'catalog.view'}


def check_orders(actor, orders):
    policy.require(actor,'orders.create')
    for order in orders:
        mode={'cash':'cash','upi':'upi','mix':'split'}.get(order.payment_method)
        if not mode:
            raise HTTPException(422,'Unsupported payment method')
        policy.require(actor,'orders.'+mode)
        if not all(math.isfinite(v) and 0 <= v <= 1e12 for v in (order.total,order.cash_amount or 0,order.upi_amount or 0)):
            raise HTTPException(422,'Invalid payment amounts')
        if mode=='split':
            policy.require(actor,'orders.cash','orders.upi')
            if (order.cash_amount is not None or order.upi_amount is not None) and (
                not order.cash_amount or not order.upi_amount or min(order.cash_amount,order.upi_amount)<=0
                or round(order.cash_amount*100)+round(order.upi_amount*100)!=round(order.total*100)
            ):
                raise HTTPException(422,'Invalid split amounts')
        if order.packaging_charge:
            policy.require(actor,'orders.packaging')
        if order.discount_pct:
            policy.require(actor,'orders.discount')
            if not 0 <= order.discount_pct <= float(actor['settings'].get('order.discountLimit','100')):
                raise HTTPException(403,'Discount exceeds the location limit')
        for m in (['cash','upi'] if mode=='split' else [mode]):
            if actor['settings'].get('payment.'+m+'_enabled')=='false':
                raise HTTPException(403,'Payment method disabled')


def mount(app,get_conn,bearer,expired,grace,scope,is_demo):
    r=APIRouter(prefix='/v1/nexora',tags=['Nexora'])

    @app.on_event('startup')
    def install():
        with get_conn() as db:
            cur=db.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(7731011)')
            cur.execute(Path(__file__).with_name('nexora.sql').read_text(encoding='utf8'))
            db.commit()

    def session(cur, authorization):
        cur.execute("""SELECT u.id AS user_id,u.username,u.role,u.location_id,u.is_dev,u.expiry_date
            FROM cart_sessions_test s JOIN cart_users_test u ON u.id=s.user_id
            WHERE s.token=%s AND NOT s.revoked AND u.active""",(bearer(authorization),))
        u=cur.fetchone()
        if not u or (u['expiry_date'] and expired(u['expiry_date'],grace(cur))):
            raise HTTPException(401,'Active session required')
        return dict(u)

    def members(cur,loc,uid,all_users=False):
        # Traverse only the caller's ancestors on the common path. Validate every
        # link against the live account role, active status, realm and mapping.
        cur.execute("""WITH RECURSIVE chain(id) AS (
            SELECT %s::integer UNION SELECT g.parent FROM nexora_grants g JOIN chain c ON c.id=g.subject
            WHERE g.location_id=%s)
            SELECT u.id,u.role,u.username,u.expiry_date,d.modules,g.parent,g.subject_role,
            g.parent_role,g.actions,g.revision,s.user_id IS NOT NULL AS mapped
            FROM cart_users_test u JOIN locations_test l ON l.id=%s
            LEFT JOIN dashboard_user_scope_test s ON s.user_id=u.id AND s.location_id=l.id
            LEFT JOIN dashboard_roles_test d ON d.slug=u.role AND d.active
            LEFT JOIN nexora_grants g ON g.subject=u.id AND g.location_id=l.id
            WHERE u.active AND (%s OR u.id IN (SELECT id FROM chain)) AND
            (u.role='admin78' OR (u.is_dev=l.is_dev AND
             (u.role IN ('owner','inventory_manager') OR (u.role='cart' AND u.location_id=l.id)
              OR (u.role<>'cart' AND s.user_id IS NOT NULL AND
                (u.role IN ('franchise_owner','cart_owner','nexora:manager','nexora:staff') OR d.slug IS NOT NULL)))))""",
            (uid,loc,loc,all_users))
        rows=cur.fetchall()
        days=grace(cur) if any(u['expiry_date'] for u in rows) else 0
        return {u['id']:u for u in rows if not expired(u['expiry_date'],days)
                and not (u['role']=='owner' and is_demo(u['username']) and not u['mapped'])}

    def resolve(cur,authorization,loc,manage=False):
        user=session(cur,authorization)
        uid=user['user_id']
        loc=loc if loc is not None else user['location_id']
        if loc is None:
            raise HTTPException(403,'Select an assigned location')
        users=members(cur,loc,uid,manage)
        if uid not in users:
            raise HTTPException(403,'Location unavailable')
        perms=policy.effective(users,uid)
        user.update(location_id=loc,permissions=perms)
        return user,users

    def require_mobile(request:Request, authorization:Annotated[Optional[str],Header()]=None,
                       x_nexora_location:Annotated[Optional[int],Header()]=None):
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            user,_=resolve(cur,authorization,x_nexora_location)
            cur.execute("UPDATE cart_sessions_test SET last_used_at=now() WHERE token=%s "
                        "AND last_used_at < now() - interval '5 minutes'",(bearer(authorization),))
            db.commit()
            path=request.scope['route'].path
            action=ROUTES.get(path)
            if path.startswith('/v1/cart/tables'):
                verb={'GET':'view','DELETE':'delete'}.get(request.method)
                if not verb:
                    verb='add' if path.endswith('/tables') else path.split('/')[-1]
                action='tables.'+verb
            if action:
                policy.require(user,action)
            if path=='/v1/orders/bulk':
                cur.execute('SELECT settings FROM nexora_config WHERE location_id=%s',(user['location_id'],))
                user['settings']=(cur.fetchone() or {}).get('settings',{})
            return user

    @r.get('/locations')
    def locations(authorization:Annotated[Optional[str],Header()]=None):
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            u=session(cur,authorization)
            ids=([u['location_id']] if u['role']=='cart' else
                 scope(cur,u['user_id'],u['role'],u['is_dev'],u['username']))
            cur.execute("""SELECT id,name,city,area,is_dev FROM locations_test
                WHERE (%s OR (is_dev=%s AND id=ANY(%s))) ORDER BY name,id""",
                (ids is None,u['is_dev'],ids or []))
            return {'role':u['role'],'locations':cur.fetchall()}

    @r.get('/context')
    def context(request:Request, user=Depends(require_mobile)):
        loc=user['location_id']
        perms=user['permissions']
        result={'location':loc,'role':user['role'],'permissions':sorted(perms),'revision':0}
        if user['role']=='admin78':
            return {**result,'permissions':['access.manage']}
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT revision,settings FROM nexora_config WHERE location_id=%s',(loc,))
            row=cur.fetchone()
            if row:
                result['revision']=row['revision']
                result['settings']={k:v for k,v in row['settings'].items()
                    if 'orders.create' in perms or
                    ('shop.edit' if k.startswith('shop.') else 'payments.edit' if k.startswith(('pay.','payment.')) else 'taxes.edit') in perms}
                if 'catalog.view' in perms and request.headers.get('if-none-match')!=str(row['revision']):
                    cur.execute('SELECT catalog FROM nexora_config WHERE location_id=%s AND revision=%s',
                                (loc,row['revision']))
                    catalog=cur.fetchone()
                    if catalog is None:
                        raise HTTPException(409,'Refresh location')
                    result['catalog']=catalog['catalog']
            return result

    def notify(loc):
        try:
            import fcm
            with get_conn() as db:
                cur=db.cursor()
                cur.execute("""SELECT id FROM cart_users_test WHERE location_id=%s AND active UNION
                    SELECT subject FROM nexora_grants WHERE location_id=%s""",(loc,loc))
                ids=[x[0] for x in cur.fetchall()]
            if ids:
                _send(fcm,get_conn,'nexora',ids,{'action':'access-changed'},'access-changed')
        except Exception as exc:
            print('[nexora] refresh nudge failed',type(exc).__name__)

    @r.get('/grants')
    def grants(x_nexora_location:Annotated[int,Header()],authorization:Annotated[str,Header()]):
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            u,users=resolve(cur,authorization,x_nexora_location,True)
            if 'access.manage' not in u['permissions']:
                raise HTTPException(403,'Delegation unavailable')
            return {'members':[
                dict(id=v['id'],username=v['username'],role=v['role'],revision=v['revision'] or 0,
                     allowed=sorted(u['permissions'] & policy.ceiling(v)),
                     actions=sorted(policy.effective(users,v['id']) & u['permissions']))
                for v in users.values() if policy.direct(u['role'],v['role'])
                and v.get('parent') in (None,u['user_id'])]}

    def audit(cur,loc,uid,subject,op,version,changes):
        cur.execute("""INSERT INTO nexora_history(location_id,actor,subject,operation,revision,changes)
                    VALUES(%s,%s,%s,%s,%s,%s)""",(loc,uid,subject,op,version,Json(changes)))

    @r.get('/printers/{terminal}')
    def read_printer(terminal: UUID, user=Depends(require_mobile)):
        policy.require(user, 'device.printer')
        with get_conn() as db:
            cur = db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT revision, profile FROM nexora_printers WHERE location_id=%s AND terminal=%s',
                        (user['location_id'], str(terminal)))
            return cur.fetchone() or {'revision': 0, 'profile': None}

    @r.put('/printers/{terminal}')
    def save_printer(terminal: UUID, body: PrinterUpdate, user=Depends(require_mobile)):
        policy.require(user, 'device.printer')
        loc, uid = user['location_id'], user['user_id']
        profile = body.profile.model_dump()
        with get_conn() as db:
            cur = db.cursor()
            if body.revision == 0:
                cur.execute('''INSERT INTO nexora_printers(location_id,terminal,revision,profile)
                               VALUES(%s,%s,1,%s) ON CONFLICT DO NOTHING RETURNING revision''',
                            (loc, str(terminal), Json(profile)))
            else:
                cur.execute('''UPDATE nexora_printers SET profile=%s,revision=revision+1
                               WHERE location_id=%s AND terminal=%s AND revision=%s RETURNING revision''',
                            (Json(profile), loc, str(terminal), body.revision))
            row = cur.fetchone()
            if not row:
                raise HTTPException(409, 'Printer settings changed. Reopen Printer and try again.')
            audit(cur, loc, uid, uid, 'printer', row[0], {'terminal': str(terminal), **profile})
            db.commit()
            return {'revision': row[0], 'profile': profile}

    @r.post('/team')
    def create_worker(body:Worker,x_nexora_location:Annotated[int,Header()],
                      authorization:Annotated[str,Header()]):
        loc=x_nexora_location
        if body.role not in ('staff','manager') or not 12<=len(body.password.encode())<=72 or not body.password.strip():
            raise HTTPException(422,'Choose a role and a password of 12 to 72 bytes')
        role='nexora:'+body.role
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT pg_advisory_xact_lock(7731012,%s)',(loc,))
            u,_=resolve(cur,authorization,loc)
            policy.require(u,'team.create','access.manage')
            if u['role']!='cart_owner':
                raise HTTPException(403,'Requires cart owner')
            cur.execute("""INSERT INTO cart_users_test(username,password_hash,role,is_dev)
                VALUES(%s,crypt(%s,gen_salt('bf',12)),%s,%s)
                ON CONFLICT(username) DO NOTHING RETURNING id""",
                (body.username,body.password,role,u['is_dev']))
            row=cur.fetchone()
            if not row:
                raise HTTPException(409,'Username unavailable')
            target=row['id']
            cur.execute('INSERT INTO dashboard_user_scope_test(user_id,location_id) VALUES(%s,%s)',(target,loc))
            cur.execute("""INSERT INTO nexora_grants(location_id,subject,parent,subject_role,parent_role,actions)
                VALUES(%s,%s,%s,%s,%s,'{}')""",(loc,target,u['user_id'],role,u['role']))
            audit(cur,loc,u['user_id'],target,'create',1,[role])
            db.commit()
        return {'id':target}

    @r.put('/grants/{target}')
    def delegate(target:int,body:Grant,bg:BackgroundTasks,x_nexora_location:Annotated[int,Header()],
                 authorization:Annotated[str,Header()]):
        loc=x_nexora_location
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT pg_advisory_xact_lock(7731012,%s)',(loc,))
            u,users=resolve(cur,authorization,loc,True)
            uid=u['user_id']
            policy.grant(users,uid,target,set(body.actions),body.revision)
            cur.execute("""INSERT INTO nexora_grants(location_id,subject,parent,subject_role,parent_role,actions)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(location_id,subject) DO UPDATE SET
                actions=EXCLUDED.actions,subject_role=EXCLUDED.subject_role,parent_role=EXCLUDED.parent_role,
                revision=nexora_grants.revision+1 RETURNING revision""",
                (loc,target,uid,users[target]['role'],u['role'],sorted(set(body.actions))))
            rev=cur.fetchone()['revision']
            audit(cur,loc,uid,target,'grant',rev,sorted(set(body.actions)))
            db.commit()
        bg.add_task(notify,loc)
        return {'revision':rev}

    @r.put('/config')
    def update(body:Change,bg:BackgroundTasks,x_nexora_location:Annotated[int,Header()],
               authorization:Annotated[str,Header()]):
        loc=x_nexora_location
        with get_conn() as db:
            cur=db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT pg_advisory_xact_lock(7731012,%s)',(loc,))
            u,_=resolve(cur,authorization,loc)
            cur.execute('SELECT revision,settings,catalog FROM nexora_config WHERE location_id=%s',(loc,))
            old=cur.fetchone() or dict(revision=0,settings={},catalog=None)
            if old['revision']!=body.revision:
                raise HTTPException(409,'Configuration changed. Refresh first.')
            settings,menu=old['settings'],old['catalog']
            if sum(x is not None for x in (body.settings,body.catalog,body.item))!=1:
                raise HTTPException(422,'Specify one change')
            if body.catalog is not None:
                policy.require(u,'catalog.edit','catalog.view')
                validate_catalog(body.catalog)
                incoming=body.catalog.model_dump()
                changes=sorted(catalog_actions(menu,incoming,body.operation))
                policy.require(u,*changes)
                menu=incoming
            elif body.item is not None:
                policy.require(u,'catalog.availability','catalog.view')
                item=next((i for i in (menu or {}).get('items',[]) if i['id']==body.item),None)
                if item is None or body.available is None:
                    raise HTTPException(422,'Publish a catalog first')
                item['available']=body.available
                changes=['availability',body.item]
            else:
                policy.require(u,*settings_access(body.settings))
                settings.update(body.settings)
                if settings.get('payment.cash_enabled')=='false' and settings.get('payment.upi_enabled')=='false':
                    raise HTTPException(422,'Keep a payment method enabled')
                changes=sorted(body.settings)
            rev=old['revision']+1
            cur.execute("""INSERT INTO nexora_config(location_id,revision,settings,catalog) VALUES(%s,%s,%s,%s)
                ON CONFLICT(location_id) DO UPDATE SET revision=EXCLUDED.revision,
                settings=EXCLUDED.settings,catalog=EXCLUDED.catalog""",(loc,rev,Json(settings),Json(menu)))
            audit(cur,loc,u['user_id'],None,'config',rev,changes)
            db.commit()
        bg.add_task(notify,loc)
        return {'revision':rev}

    app.include_router(r)
    return require_mobile
