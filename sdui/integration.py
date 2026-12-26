"""FillCoff-only adapters. The other API routes keep their existing connection lifecycle."""
import os
from contextlib import contextmanager
from queue import Empty, LifoQueue
from typing import Annotated, Optional

from fastapi import Header, HTTPException
from psycopg2 import InterfaceError, OperationalError, connect
from psycopg2.extras import RealDictCursor


def pooled_connections(app, dsn):
    # Per worker. Leave room for the legacy routes and their logging connections.
    capacity = max(1, int(os.getenv("SDUI_DB_POOL_SIZE", "6")))
    # A slot starts empty. Retain all healthy connections after a burst instead of
    # reconnecting on every checkout above psycopg2's minimum idle count.
    slots = LifoQueue(maxsize=capacity)
    for _ in range(capacity):
        slots.put_nowait(None)

    @contextmanager
    def connection():
        try:
            conn = slots.get(timeout=3)
        except Empty:
            raise HTTPException(503, "Busy, retry shortly", headers={"Retry-After": "3"}) from None
        try:
            if conn is None or conn.closed:
                conn = connect(dsn, connect_timeout=5)
            try:
                yield conn
                conn.rollback()  # clear read transactions; writes explicitly commit
            except (OperationalError, InterfaceError):
                conn.close()
                raise
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    conn.close()
                raise
        finally:
            slots.put_nowait(None if conn is None or conn.closed else conn)
            slots.task_done()

    @app.on_event("shutdown")
    def close():
        while True:
            try:
                conn = slots.get_nowait()
            except Empty:
                break
            if conn is not None:
                conn.close()
            slots.task_done()
    return connection


def cart_access(get_conn, bearer, expired, grace):
    def require(authorization: Annotated[Optional[str], Header()] = None):
        token = bearer(authorization)
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                "SELECT u.id AS user_id, u.username, u.location_id, u.is_dev, u.expiry_date "
                "FROM cart_sessions_test s JOIN cart_users_test u ON u.id=s.user_id "
                "JOIN locations_test l ON l.id=u.location_id AND l.is_dev=u.is_dev "
                "WHERE s.token=%s AND NOT s.revoked AND u.active AND u.role='cart'",
                (token,))
            row = cur.fetchone()
            if not row or (row["expiry_date"] and expired(row["expiry_date"], grace(cur))):
                raise HTTPException(401, "Active cart session required")
            cur.execute("UPDATE cart_sessions_test SET last_used_at=NOW() WHERE token=%s "
                        "AND last_used_at < NOW() - INTERVAL '5 minutes'", (token,))
            conn.commit()
            return dict(row)
    return require
