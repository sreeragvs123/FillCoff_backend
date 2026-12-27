"""Terminal-specific printer preferences, scoped by the existing cart session."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg2.extras import Json, RealDictCursor
from pydantic import BaseModel, ConfigDict, Field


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


def mount(app, get_conn, cart_dep):
    r = APIRouter(prefix='/v1/nexora', tags=['Printers'])

    @app.on_event("startup")
    def install():
        with get_conn() as db:
            cur = db.cursor()
            cur.execute("SELECT pg_advisory_xact_lock(7731013)")
            cur.execute("""CREATE TABLE IF NOT EXISTS nexora_printers (
 location_id integer NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
 terminal uuid NOT NULL,
 revision bigint NOT NULL CHECK (revision > 0),
 profile jsonb NOT NULL,
 PRIMARY KEY(location_id, terminal)
);""")
            db.commit()

    @r.get('/printers/{terminal}')
    def read_printer(terminal: UUID, user=Depends(cart_dep)):
        with get_conn() as db:
            cur = db.cursor(cursor_factory=RealDictCursor)
            cur.execute('SELECT revision, profile FROM nexora_printers WHERE location_id=%s AND terminal=%s',
                        (user['location_id'], str(terminal)))
            return cur.fetchone() or {'revision': 0, 'profile': None}

    @r.put('/printers/{terminal}')
    def save_printer(terminal: UUID, body: PrinterUpdate, user=Depends(cart_dep)):
        loc = user['location_id']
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
            db.commit()
            return {'revision': row[0], 'profile': profile}

    app.include_router(r)
