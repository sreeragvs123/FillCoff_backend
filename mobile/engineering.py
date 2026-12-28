'A separate development cart per engineer. Never put dashboard rights on a phone.'
import secrets

from fastapi import HTTPException
from psycopg2.extras import RealDictCursor

PREFIX = 'cs_nexora_test_'


def install(cur):
    cur.execute('SELECT pg_advisory_xact_lock(7731031)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS mobile_test_carts (
            admin_id integer PRIMARY KEY REFERENCES cart_users_test(id) ON DELETE CASCADE,
            cart_id integer UNIQUE NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
            location_id integer UNIQUE NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE
        )
    ''')


def test_cart(cur, admin):
    # Serialise concurrent first logins across all Render instances.
    cur.execute("SELECT id FROM cart_users_test WHERE id=%s AND active AND role='admin78' FOR UPDATE",
                (admin['id'],))
    if not cur.fetchone():
        raise HTTPException(403, 'Administrator account required')
    cur.execute('SELECT cart_id FROM mobile_test_carts WHERE admin_id=%s', (admin['id'],))
    if not cur.fetchone():
        cur.execute('''INSERT INTO shops_test(name) VALUES ('Nexora Engineering')
                       ON CONFLICT (name) DO NOTHING''')
        name = f"Nexora Test #{admin['id']}"
        cur.execute('''INSERT INTO locations_test(shop_id,name,area,is_dev,is_demo,map_active)
                       SELECT id,%s,'Engineering',TRUE,FALSE,FALSE FROM shops_test
                       WHERE name='Nexora Engineering' RETURNING id''', (name,))
        loc = cur.fetchone()['id']
        cur.execute('''INSERT INTO cart_users_test(username,password_hash,role,location_id,is_dev)
                       VALUES (%s,crypt(%s,gen_salt('bf')),'cart',%s,TRUE) RETURNING id''',
                    ('nexora_test_' + secrets.token_hex(10), secrets.token_urlsafe(32), loc))
        cart = cur.fetchone()['id']
        cur.execute('INSERT INTO mobile_test_carts(admin_id,cart_id,location_id) VALUES (%s,%s,%s)',
                    (admin['id'], cart, loc))
    cur.execute('''SELECT u.id, u.role, u.location_id, l.name AS location_name,
                          l.state, l.city, l.area
                   FROM mobile_test_carts m
                   JOIN cart_users_test u ON u.id=m.cart_id AND u.location_id=m.location_id
                   JOIN locations_test l ON l.id=m.location_id
                   WHERE m.admin_id=%s AND u.active AND u.role='cart' AND u.is_dev
                   AND l.is_dev AND NOT l.is_demo AND NOT u.is_demo''', (admin['id'],))
    row = cur.fetchone()
    if not row:
        raise HTTPException(403, 'Test location is unavailable')
    return dict(row, username=admin['username'])


def check_session(get_conn, token, expired, grace):
    # Test sessions also depend on the sponsoring engineer remaining active.
    with get_conn() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        cur.execute('''SELECT a.expiry_date, u.expiry_date AS cart_expiry
                       FROM cart_sessions_test s
                       JOIN mobile_test_carts m ON m.cart_id=s.user_id
                       JOIN cart_users_test a ON a.id=m.admin_id
                       JOIN cart_users_test u ON u.id=m.cart_id AND u.location_id=m.location_id
                       JOIN locations_test l ON l.id=m.location_id
                       WHERE s.token=%s AND NOT s.revoked AND a.active AND a.role='admin78'
                       AND u.role='cart' AND u.active AND u.is_dev AND l.is_dev
                       AND NOT l.is_demo AND NOT u.is_demo''', (token,))
        row = cur.fetchone()
        if not row or any(d and expired(d, grace(cur)) for d in row.values()):
            raise HTTPException(401, 'Test session is no longer active')
