"""Dining tables per location. Carts read their own; admin78 manages them.

    import dining_tables
    dining_tables.mount(app, get_conn=get_conn, cart_dep=require_cart_session,
                        admin_dep=require_dashboard_admin)

Layout lives in dining_tables_test; live occupancy lives in table_seatings_test so
every worker's device sees the same floor. A seating row with released_at IS NULL means
"occupied"; a partial unique index guarantees at most ONE open seating per table, so two
workers tapping the same table at the same instant can never both win (loser gets 409).
Rows are never deleted on release -> free seating history for turnover analytics.
Deletes of tables are soft (active=FALSE) so old orders keep a valid table reference.
"""
import hashlib
import time
from typing import Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from psycopg2 import errors as pg_errors
from psycopg2.extras import Json, RealDictCursor
from pydantic import BaseModel, Field


_SCHEMA = """
CREATE TABLE IF NOT EXISTS dining_tables_test (
    id          SERIAL PRIMARY KEY,
    location_id INTEGER NOT NULL,
    name        TEXT NOT NULL,
    capacity    INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 50),
    section     TEXT NOT NULL DEFAULT 'Main',
    sort        INTEGER NOT NULL DEFAULT 0,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dining_tables_name
    ON dining_tables_test (location_id, lower(name)) WHERE active;
"""

_SEATING_SCHEMA = """
CREATE TABLE IF NOT EXISTS table_seatings_test (
    id               SERIAL PRIMARY KEY,
    location_id      INTEGER NOT NULL,
    table_id         INTEGER NOT NULL REFERENCES dining_tables_test(id),
    guests           INTEGER NOT NULL CHECK (guests BETWEEN 1 AND 100),
    seated_by_id     INTEGER,
    seated_by_name   TEXT,
    client_id        TEXT,
    seated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_at      TIMESTAMPTZ,
    released_by_name TEXT
);
-- the whole concurrency story: one OPEN seating per table, enforced by the database
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_seating_per_table
    ON table_seatings_test (table_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_seatings_loc_open
    ON table_seatings_test (location_id) WHERE released_at IS NULL;
"""
# Bill held on the open seating: the waiter generates it from Review, it stays on the table until
# paid, can be edited/regenerated, and is wiped when the table is cleared (row is released).
_BILL_MIGRATION = """
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS bill JSONB;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS billed_at TIMESTAMPTZ;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS billed_by_name TEXT;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
"""
_COLS = "id, location_id, name, capacity, section, sort"
# A seating nobody vacated (worker forgot / phone died) frees itself after this long,
# so a table can never be stuck "occupied" forever.
STALE_AFTER_HOURS = 12



# Revision of everything the floor screen shows for one location: the active tables
# (name, capacity, section, order) and the OPEN seatings (who, guests, bill, paid).
# Any change to those rows changes the hash. Releasing a table removes its row, so that
# changes it too. Time-based display fields are deliberately not part of it.
TABLES_REV_SQL = """
SELECT md5(
    COALESCE((SELECT string_agg(id::text || ':' || name || ':' || capacity::text || ':' ||
                                section || ':' || sort::text, ',' ORDER BY id)
                FROM dining_tables_test WHERE location_id = %(loc)s AND active), '')
    || '|' ||
    COALESCE((SELECT string_agg(id::text || ':' || table_id::text || ':' || guests::text || ':' ||
                                COALESCE(seated_by_name, '') || ':' || COALESCE(billed_at::text, '') || ':' ||
                                COALESCE(paid_at::text, ''), ',' ORDER BY id)
                FROM table_seatings_test WHERE location_id = %(loc)s AND released_at IS NULL), '')
) AS rev
"""

def tables_rev(cur, loc: int) -> str:
    """cur must be a RealDictCursor."""
    cur.execute(TABLES_REV_SQL, {"loc": loc})
    return cur.fetchone()["rev"]

class TableIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    capacity: int = Field(ge=1, le=50)
    section: str = Field("Main", min_length=1, max_length=40)
    sort: Optional[int] = None


class SeatIn(BaseModel):
    guests: int = Field(ge=1, le=100)
    client_id: Optional[str] = Field(None, max_length=64)  # per-install id; tells two phones on one login apart


class GuestsIn(BaseModel):
    guests: int = Field(ge=1, le=100)


class MoveIn(BaseModel):
    to_table_id: int


class ReleaseIn(BaseModel):
    client_id: Optional[str] = Field(None, max_length=64)


class BillIn(BaseModel):
    # opaque snapshot built by the app: items[{id,name,price,qty}], discount_percent, packaging,
    # tax_ids, subtotal, total. Re-posting replaces the previous bill (edit + regenerate).
    bill: dict


class TablesIn(BaseModel):
    tables: List[TableIn] = Field(min_length=1, max_length=200)


def mount(app, *, get_conn, cart_dep, admin_dep, push=None) -> None:
    """push(location_id) -> None, optional: nudges the location's carts after any floor change."""
    @app.on_event("startup")
    def _init():
        try:
            with get_conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT pg_advisory_xact_lock(7731002)")
                cur.execute(_SCHEMA)
                cur.execute(_SEATING_SCHEMA)
                cur.execute(_BILL_MIGRATION)
                conn.commit()
        except Exception as e:  # never block the rest of the API from booting
            print(f"[startup] dining_tables schema init failed: {e}")

    r = APIRouter(tags=["dining-tables"])

    def _ping(bg: BackgroundTasks, caller=Depends(cart_dep)):
        """Runs after the response of every mutating route: other waiters get a push and re-fetch."""
        if push and caller.get("location_id") is not None:
            bg.add_task(push, caller["location_id"])

    def _cur(conn):
        return conn.cursor(cursor_factory=RealDictCursor)

    # ── live floor state ────────────────────────────────────────────────
    _SEAT_SELECT = (
        "SELECT t.id, t.location_id, t.name, t.capacity, t.section, t.sort, "
        "       s.id AS seating_id, s.guests, s.seated_by_id, s.seated_by_name, "
        "       s.client_id, s.seated_at, s.bill, s.billed_at, s.paid_at "
        "FROM dining_tables_test t "
        "LEFT JOIN table_seatings_test s ON s.table_id = t.id AND s.released_at IS NULL "
    )

    def _sweep(cur, loc: int) -> None:
        """Free seatings that were never vacated (see STALE_AFTER_HOURS)."""
        cur.execute(
            "UPDATE table_seatings_test SET released_at = NOW(), released_by_name = 'auto-expired' "
            "WHERE location_id = %s AND released_at IS NULL "
            "AND seated_at < NOW() - make_interval(hours => %s)", (loc, STALE_AFTER_HOURS))

        
    _last_sweep: Dict[int, float] = {}
    def _sweep_throttled(cur, loc: int) -> None:  # reads sweep at most once a minute per location
        now = time.monotonic()
        if now - _last_sweep.get(loc, 0.0) >= 60:
            _last_sweep[loc] = now
            _sweep(cur, loc)


    def _shape(row: dict, caller: dict, client_id: Optional[str] = None) -> dict:
        """One table + its (optional) open seating, in the shape the app consumes."""
        occupied = row["seating_id"] is not None
        if occupied:
            # "mine" = same user AND (when both sides sent one) same device
            mine = row["seated_by_id"] == caller.get("user_id") and (
                not client_id or not row["client_id"] or client_id == row["client_id"])
        else:
            mine = False
        return {
            "id": row["id"], "name": row["name"], "capacity": row["capacity"],
            "section": row["section"], "sort": row["sort"],
            "status": ("paid" if row["paid_at"] else "billed" if row["bill"] else "occupied")
                      if occupied else "available",
            "bill": row["bill"] if occupied else None,
            "bill_total": (row["bill"] or {}).get("total") if occupied else None,
            "billed_at": row["billed_at"].isoformat() if occupied and row["billed_at"] else None,
            "paid_at": row["paid_at"].isoformat() if occupied and row["paid_at"] else None,
            "seating_id": row["seating_id"],
            "guests": row["guests"],
            "seated_by": row["seated_by_name"],
            "seated_by_me": mine,
            "seated_at": row["seated_at"].isoformat() if row["seated_at"] else None,
        }

    def _floor(cur, caller: dict, client_id: Optional[str] = None) -> list:
        loc = caller["location_id"]
        _sweep_throttled(cur, loc)
        cur.execute(_SEAT_SELECT + "WHERE t.location_id = %s AND t.active "
                    "ORDER BY t.sort, t.section, t.name", (loc,))
        return [_shape(dict(x), caller, client_id) for x in cur.fetchall()]

    def _one(cur, table_id: int, caller: dict, client_id: Optional[str] = None) -> dict:
        cur.execute(_SEAT_SELECT + "WHERE t.id = %s AND t.active", (table_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Table not found")
        if row["location_id"] != caller.get("location_id"):
            raise HTTPException(404, "Table not found")  # never reveal other locations' tables
        return _shape(dict(row), caller, client_id)

    def _taken(table: dict):
        """409 body the app can render: who has it, plus the fresh table state."""
        who = table.get("seated_by") or "someone"
        return JSONResponse(status_code=409, content={
            "detail": {"code": "table_taken", "message": f"{table['name']} was just taken by {who}",
                       "table": table}})

    @r.get("/v1/cart/tables")
    def cart_tables(request: Request, client_id: Optional[str] = None, caller=Depends(cart_dep)):
        loc = caller.get("location_id")
        if loc is None:
            return {"tables": [], "server_time": None}
        with get_conn() as conn:
            cur = _cur(conn)
            _sweep_throttled(cur, loc)
            # "mine" flags depend on user + device, so they are part of the tag
            raw = f"{tables_rev(cur, loc)}|{caller.get('user_id')}|{client_id or ''}"
            tag = '"' + hashlib.md5(raw.encode()).hexdigest() + '"'
            if request.headers.get("if-none-match") == tag:
                conn.commit()
                return Response(status_code=304, headers={"ETag": tag})
            tables = _floor(cur, caller, client_id)
            cur.execute("SELECT NOW() AS n")
            now = cur.fetchone()["n"].isoformat()
            conn.commit()
        return JSONResponse({"tables": tables, "server_time": now}, headers={"ETag": tag})

    

    @r.post("/v1/cart/tables/{table_id}/seat")
    def seat(table_id: int, body: SeatIn, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Claim a free table. Atomic: if another worker got there first -> 409 table_taken."""
        with get_conn() as conn:
            cur = _cur(conn)
            _sweep(cur, caller["location_id"])
            _one(cur, table_id, caller, body.client_id)  # 404 on foreign/inactive table
            try:
                cur.execute(
                    "INSERT INTO table_seatings_test "
                    "(location_id, table_id, guests, seated_by_id, seated_by_name, client_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (caller["location_id"], table_id, body.guests, caller["user_id"],
                     caller["username"], body.client_id))
                conn.commit()
            except pg_errors.UniqueViolation:
                conn.rollback()
                cur = _cur(conn)
                return _taken(_one(cur, table_id, caller, body.client_id))
            cur = _cur(conn)
            return {"ok": True, "table": _one(cur, table_id, caller, body.client_id)}

    @r.post("/v1/cart/tables/{table_id}/bill")
    def save_bill(table_id: int, body: BillIn, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Attach (or replace) the bill on an occupied table. A paid table can't be re-billed."""
        with get_conn() as conn:
            cur = _cur(conn)
            _one(cur, table_id, caller)
            cur.execute("UPDATE table_seatings_test SET bill = %s, billed_at = NOW(), billed_by_name = %s "
                        "WHERE table_id = %s AND released_at IS NULL AND paid_at IS NULL RETURNING id",
                        (Json(body.bill), caller["username"], table_id))
            if not cur.fetchone():
                raise HTTPException(409, {"code": "table_free", "message": "Table is free or already paid"})
            conn.commit()
            return {"ok": True, "table": _one(cur, table_id, caller)}

    @r.post("/v1/cart/tables/{table_id}/paid")
    def mark_paid(table_id: int, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Bill settled. Table stays held until a worker presses Clear table (release)."""
        with get_conn() as conn:
            cur = _cur(conn)
            _one(cur, table_id, caller)
            cur.execute("UPDATE table_seatings_test SET paid_at = COALESCE(paid_at, NOW()) "
                        "WHERE table_id = %s AND released_at IS NULL RETURNING id", (table_id,))
            if not cur.fetchone():
                raise HTTPException(409, {"code": "table_free", "message": "Table is no longer occupied"})
            conn.commit()
            return {"ok": True, "table": _one(cur, table_id, caller)}

    @r.post("/v1/cart/tables")
    def cart_add_table(body: TableIn, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Waiters can add a table to their own location."""
        loc = caller.get("location_id")
        if loc is None:
            raise HTTPException(400, "No location for this login")
        with get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT COALESCE(MAX(sort), 0) + 10 AS n FROM dining_tables_test WHERE location_id = %s", (loc,))
            nxt = cur.fetchone()["n"]
            try:
                cur.execute("INSERT INTO dining_tables_test (location_id, name, capacity, section, sort) "
                            f"VALUES (%s,%s,%s,%s,%s) RETURNING {_COLS}",
                            (loc, body.name.strip(), body.capacity, body.section.strip(),
                             body.sort if body.sort is not None else nxt))
            except pg_errors.UniqueViolation:
                conn.rollback()
                raise HTTPException(409, {"code": "duplicate", "message": f"Table '{body.name}' already exists"})
            row = dict(cur.fetchone())
            conn.commit()
            return {"ok": True, "table": row}

    @r.delete("/v1/cart/tables/{table_id}")
    def cart_delete_table(table_id: int, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Soft-delete a FREE table of the caller's location (old orders keep their reference)."""
        with get_conn() as conn:
            cur = _cur(conn)
            t = _one(cur, table_id, caller)
            if t["status"] != "available":
                raise HTTPException(409, {"code": "table_busy", "message": f"{t['name']} is in use. Clear it first"})
            cur.execute("UPDATE dining_tables_test SET active = FALSE WHERE id = %s AND active", (table_id,))
            conn.commit()
            return {"ok": True}

    @r.post("/v1/cart/tables/{table_id}/guests")
    def set_guests(table_id: int, body: GuestsIn, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Change the party size of an occupied table (any worker at the location)."""
        with get_conn() as conn:
            cur = _cur(conn)
            _one(cur, table_id, caller)
            cur.execute("UPDATE table_seatings_test SET guests = %s "
                        "WHERE table_id = %s AND released_at IS NULL RETURNING id", (body.guests, table_id))
            if not cur.fetchone():
                raise HTTPException(409, {"code": "table_free", "message": "Table is no longer occupied"})
            conn.commit()
            return {"ok": True, "table": _one(cur, table_id, caller)}

    @r.post("/v1/cart/tables/{table_id}/release")
    def release(table_id: int, body: Optional[ReleaseIn] = None, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Vacate a table. Idempotent: releasing an already-free table is a success."""
        with get_conn() as conn:
            cur = _cur(conn)
            _one(cur, table_id, caller)
            cur.execute("UPDATE table_seatings_test SET released_at = NOW(), released_by_name = %s "
                        "WHERE table_id = %s AND released_at IS NULL", (caller["username"], table_id))
            conn.commit()
            return {"ok": True, "table": _one(cur, table_id, caller)}

    @r.post("/v1/cart/tables/{table_id}/move")
    def move(table_id: int, body: MoveIn, caller=Depends(cart_dep), _p=Depends(_ping)):
        """Move a seated party to another FREE table, in one transaction (keeps seated_at/guests)."""
        if body.to_table_id == table_id:
            raise HTTPException(400, "Pick a different table")
        with get_conn() as conn:
            cur = _cur(conn)
            _sweep(cur, caller["location_id"])
            _one(cur, table_id, caller)
            _one(cur, body.to_table_id, caller)
            try:
                # re-pointing the open row is atomic: the unique index rejects it if `to` is taken
                cur.execute("UPDATE table_seatings_test SET table_id = %s "
                            "WHERE table_id = %s AND released_at IS NULL RETURNING id",
                            (body.to_table_id, table_id))
                if not cur.fetchone():
                    conn.rollback()
                    raise HTTPException(409, {"code": "table_free", "message": "Source table is no longer occupied"})
                conn.commit()
            except pg_errors.UniqueViolation:
                conn.rollback()
                cur = _cur(conn)
                return _taken(_one(cur, body.to_table_id, caller))
            cur = _cur(conn)
            return {"ok": True, "table": _one(cur, body.to_table_id, caller)}

    @r.get("/v1/dashboard/locations/{location_id}/tables")
    def admin_list(location_id: int, _=Depends(admin_dep)):
        with get_conn() as conn:
            cur = _cur(conn)
            cur.execute(f"SELECT {_COLS} FROM dining_tables_test WHERE location_id = %s AND active "
                        "ORDER BY sort, section, name", (location_id,))
            return {"tables": [dict(x) for x in cur.fetchall()]}

    @r.post("/v1/dashboard/locations/{location_id}/tables")
    def admin_create(location_id: int, body: TablesIn, _=Depends(admin_dep)):
        """Create one or many tables (all-or-nothing). Duplicate names -> 409."""
        with get_conn() as conn:
            cur = _cur(conn)
            cur.execute("SELECT COALESCE(MAX(sort), 0) AS m FROM dining_tables_test WHERE location_id = %s",
                        (location_id,))
            nxt = cur.fetchone()["m"]
            out = []
            for t in body.tables:
                nxt += 10
                try:
                    cur.execute(
                        "INSERT INTO dining_tables_test (location_id, name, capacity, section, sort) "
                        f"VALUES (%s,%s,%s,%s,%s) RETURNING {_COLS}",
                        (location_id, t.name.strip(), t.capacity, t.section.strip(),
                         t.sort if t.sort is not None else nxt))
                except Exception as e:
                    conn.rollback()
                    if "uq_dining_tables_name" in str(e):
                        raise HTTPException(409, f"Table '{t.name}' already exists at this location")
                    raise
                out.append(dict(cur.fetchone()))
            conn.commit()
        return {"ok": True, "tables": out}

    @r.put("/v1/dashboard/tables/{table_id}")
    def admin_update(table_id: int, body: TableIn, _=Depends(admin_dep)):
        with get_conn() as conn:
            cur = _cur(conn)
            try:
                cur.execute(
                    "UPDATE dining_tables_test SET name=%s, capacity=%s, section=%s, "
                    "sort=COALESCE(%s, sort) WHERE id=%s AND active "
                    f"RETURNING {_COLS}",
                    (body.name.strip(), body.capacity, body.section.strip(), body.sort, table_id))
            except Exception as e:
                conn.rollback()
                if "uq_dining_tables_name" in str(e):
                    raise HTTPException(409, f"Table '{body.name}' already exists at this location")
                raise
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Table not found")
            conn.commit()
        return {"ok": True, "table": dict(row)}

    @r.delete("/v1/dashboard/tables/{table_id}")
    def admin_delete(table_id: int, _=Depends(admin_dep)):
        with get_conn() as conn:
            cur = _cur(conn)
            cur.execute("UPDATE dining_tables_test SET active = FALSE WHERE id = %s AND active RETURNING id",
                        (table_id,))
            if not cur.fetchone():
                raise HTTPException(404, "Table not found")
            cur.execute("UPDATE table_seatings_test SET released_at = NOW(), released_by_name = 'table-deleted' "
                        "WHERE table_id = %s AND released_at IS NULL", (table_id,))
            conn.commit()
        return {"ok": True}

    app.include_router(r)