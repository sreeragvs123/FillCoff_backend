'Location-scoped mobile reports. All dates are inclusive IST business dates.'
import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from psycopg2.extras import RealDictCursor

from .engineering import install


def _dates(start: date = Query(alias='from'), end: date = Query(alias='to')):
    if end < start:
        raise HTTPException(422, 'End date precedes start date')
    return start, end


_WHERE = ' FROM orders_test WHERE location_id=%s AND ist_date BETWEEN %s AND %s'
_SORT = ' ORDER BY created_at DESC, id DESC'
_TOTALS = '''
    SELECT count(*) AS orders, coalesce(sum(total),0) AS sales,
      coalesce(sum(CASE WHEN payment_method='cash' THEN total
        WHEN payment_method IN ('mix','split') THEN cash_amount END),0) AS cash,
      coalesce(sum(CASE WHEN payment_method='upi' THEN total
        WHEN payment_method IN ('mix','split') THEN upi_amount END),0) AS upi,
      coalesce(sum(total) FILTER (WHERE payment_method='card'),0) AS card
'''
_ITEMS = '''
    SELECT item->>'name' AS name, sum((item->>'qty')::integer) AS qty
      FROM (SELECT items ''' + _WHERE + ''') AS sale
      CROSS JOIN LATERAL jsonb_array_elements(sale.items) AS item
    WHERE item->>'name' IS NOT NULL
    GROUP BY 1 ORDER BY qty DESC, name
'''
_RECENT = '''
    SELECT id, created_at, payment_method, total,
      (SELECT coalesce(sum((i->>'qty')::integer),0)
         FROM jsonb_array_elements(items) i) AS quantity
    FROM (SELECT id, created_at, payment_method, total, items ''' + _WHERE + _SORT + '''
          LIMIT 20) AS recent
''' + _SORT
_PRIVATE = {'Cache-Control': 'private, no-store'}


def _has_archive(cur, params):
    # archive.py moves raw orders out of Postgres. Never present that gap as zero sales.
    cur.execute("SELECT to_regclass('orders_monthly_rollup_test') AS rollups")
    if cur.fetchone()['rollups'] is None:
        return False
    cur.execute('''SELECT 1 FROM orders_monthly_rollup_test
                   WHERE location_id=%s AND last_ist_date >= %s AND first_ist_date <= %s
                   LIMIT 1''', params)
    return cur.fetchone() is not None


def _cell(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def _csv(get_conn, params):
    # Named cursor keeps large exports bounded. Only receipt fields leave the server.
    ist = timezone(timedelta(hours=5, minutes=30))
    with get_conn() as db, db.cursor(name='mobile_receipts') as cur:
        cur.execute('SELECT id, ist_date, created_at, payment_method, subtotal, '
                    'discount_pct, total, cash_amount, upi_amount, items' + _WHERE + _SORT, params)
        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow(['Order ID', 'Date', 'Time', 'Payment Method', 'Subtotal',
                         'Discount %', 'Total', 'Cash', 'UPI', 'Items'])
        for oid, day, ts, method, subtotal, discount, total, cash, upi, items in cur:
            lines = '; '.join(f"{i['name']} x{i['qty']}" for i in items)
            writer.writerow([_cell(oid), day, ts.astimezone(ist).strftime('%H:%M'),
                             _cell(method), subtotal, discount, total,
                             total if method == 'cash' else cash,
                             total if method == 'upi' else upi, _cell(lines)])
            if buf.tell() >= 65536:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue()


def mount(app, get_conn, cart_dep):
    router = APIRouter(prefix='/v1/cart/reports', tags=['Cart reports'])

    @app.on_event('startup')
    def startup():
        with get_conn() as db:
            install(db.cursor())
            db.commit()

    @router.get('/summary')
    def summary(response: Response, dates=Depends(_dates), user=Depends(cart_dep)):
        location = user['location_id']
        params = (location, *dates)
        response.headers.update(_PRIVATE)
        with get_conn() as db, db.cursor(cursor_factory=RealDictCursor) as cur:
            # A payment committed between queries must not change just one panel.
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            archived = _has_archive(cur, params)
            cur.execute(_TOTALS + _WHERE, params)
            totals = cur.fetchone()
            cur.execute(_ITEMS, params)
            items = cur.fetchall()
            cur.execute(_RECENT, params)
            return dict(location_id=location, summary=totals, items_sold=items,
                        recent=cur.fetchall(), has_archived_sales=archived)

    @router.get('/orders')
    def orders(response: Response, dates=Depends(_dates), user=Depends(cart_dep),
               before_ts: Optional[datetime] = None, before_id: Optional[str] = None):
        if (before_ts is None) != (before_id is None) or (before_ts and not before_ts.tzinfo):
            raise HTTPException(422, 'A timestamp with timezone and order ID are required together')
        params = (user['location_id'], *dates)
        sql = _RECENT
        if before_ts is not None:
            sql = sql.replace(_WHERE, _WHERE + ' AND (created_at,id) < (%s,%s)')
            params += (before_ts, before_id)
        response.headers.update(_PRIVATE)
        with get_conn() as db, db.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return dict(location_id=user['location_id'], recent=cur.fetchall())

    @router.get('/export')
    def export(dates=Depends(_dates), user=Depends(cart_dep)):
        return StreamingResponse(_csv(get_conn, (user['location_id'], *dates)),
                                 media_type='text/csv', headers=_PRIVATE)

    app.include_router(router)
