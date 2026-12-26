"""Offline tests for the adapters used only by the incremental endpoints."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg2 import OperationalError

import sdui
from sdui import integration, routes_cart, store
from sdui.ctx import Ctx


def test_pool_returns_connection_after_failure(monkeypatch):
    first, second = MagicMock(), MagicMock()
    first.closed = second.closed = False
    first.close.side_effect = lambda: setattr(first, "closed", True)
    connect = MagicMock(side_effect=[first, second])
    monkeypatch.setenv("SDUI_DB_POOL_SIZE", "1")
    monkeypatch.setattr(integration, "connect", connect)
    app = FastAPI()
    get = integration.pooled_connections(app, "unused")
    with pytest.raises(OperationalError):
        with get():
            raise OperationalError()
    first.close.assert_called_once()
    with get() as healthy:
        assert healthy is second
    with get() as reused:
        assert reused is second
    assert connect.call_count == 2
    assert second.rollback.call_count == 2


def test_signing_failure_keeps_host_available(monkeypatch):
    monkeypatch.setenv("SDUI_REQUIRE_SIGNING", "1")
    monkeypatch.delenv("SDUI_SIGNING_KEY", raising=False)
    app = FastAPI()
    app.get("/health")(lambda: True)
    sdui.mount(app, get_conn=None, cart_dep=None, admin_dep=None)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/ui/manifest").status_code == 404


@pytest.fixture
def db():
    conn = MagicMock()

    @contextmanager
    def get():
        yield conn

    return SimpleNamespace(get=get, conn=conn, cur=conn.cursor.return_value)


def test_session_revalidated(db):
    check = integration.cart_access(db.get, lambda value: value, lambda *_: True, lambda _: 0)
    for row in (None, {"expiry_date": "expired"}):
        db.cur.fetchone.return_value = row
        with pytest.raises(HTTPException) as error:
            check("fixture")
        assert error.value.status_code == 401
    db.cur.fetchone.return_value = {"user_id": 1, "location_id": 4, "expiry_date": None}
    assert check("fixture")["location_id"] == 4
    db.conn.commit.assert_called_once()


def test_manifest_cache_reuses_payload_but_rechecks_visibility(db, monkeypatch):
    app = FastAPI()
    ctx = Ctx(db.get, lambda: {"user_id": 1, "location_id": 4}, lambda: {})
    monkeypatch.setattr(store, "resolve_profile", lambda *_: ("default", "waiter"))
    effective = MagicMock(return_value={})
    monkeypatch.setattr(store, "effective_for", effective)
    signer = MagicMock(return_value={"payload": "sample"})
    monkeypatch.setattr(routes_cart.signing, "envelope", signer)
    app.include_router(routes_cart.build(ctx))
    with TestClient(app) as client:
        url = "/v1/ui/manifest"
        first = client.get(url)
        assert client.get(url).json() == first.json()
        assert client.get(url, headers={"If-None-Match": first.headers["etag"]}).status_code == 304
        assert effective.call_count == 3
        assert signer.call_count == 1
        effective.return_value = {"pos": dict(kind="screen", version=2, tree_hash="x", min_shell_version=1)}
        assert client.get(url).headers["etag"] != first.headers["etag"]
        assert signer.call_count == 2


def test_pool_bounds_concurrent_reads(monkeypatch):
    """Run only with the same isolated Postgres as the other SDUI integration tests."""
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    dsn = os.environ.get("SDUI_TEST_DSN")
    if not dsn:
        pytest.skip("requires isolated SDUI_TEST_DSN")
    monkeypatch.setenv("SDUI_DB_POOL_SIZE", "4")
    app = FastAPI()
    get = integration.pooled_connections(app, dsn)
    lock = Lock()
    active = peak = 0

    def read_one(i):
        nonlocal active, peak
        with get() as conn:
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT %s::int, pg_sleep(0.01)", (i,))
                    return cur.fetchone()[0]
            finally:
                with lock:
                    active -= 1

    with TestClient(app), ThreadPoolExecutor(max_workers=16) as workers:
        assert list(workers.map(read_one, range(64))) == list(range(64))
    assert 1 < peak <= 4
