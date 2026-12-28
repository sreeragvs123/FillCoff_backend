import os
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extras import RealDictCursor

from sdui import store

LEGACY = {"all": True}


def hit(audience, env):
    r = {"audience": audience, "screen_id": "pos", "rollout_pct": 100}
    return store._matches(r, 1, 10, env=env)


def test_release_reaches_only_its_environment():
    for released in ("development", "demo", "production"):
        for cart in ("development", "demo", "production", None):
            for target in ({"all": True}, {"cart_user_ids": [1]}, {"location_ids": [10]}):
                assert hit({**target, "environment": released}, cart) == (released == cart)


def test_releases_from_before_environments_still_apply():
    assert all(hit(LEGACY, e) for e in ("development", "demo", "production", None))


DSN = os.environ.get("SDUI_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="set SDUI_TEST_DSN to a throw-away Postgres database")
def test_database_isolation_and_rollback():
    conn = psycopg2.connect(DSN, options="-c search_path=env_test")
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("DROP SCHEMA IF EXISTS env_test CASCADE; CREATE SCHEMA env_test")
    cur.execute(Path(store.__file__).with_name("schema.sql").read_text(encoding="utf-8"))
    cur.execute("CREATE TABLE locations_test(id int, is_dev bool, is_demo bool);"
                "CREATE TABLE cart_users_test(id int, location_id int, active bool, role text);"
                "INSERT INTO locations_test VALUES (1,true,false),(2,true,true),(3,false,false);"
                "INSERT INTO cart_users_test VALUES (1,1,true,'cart'),(2,2,true,'cart'),(3,3,true,'cart'),"
                "(4,NULL,true,'cart'),(5,3,true,'owner')")
    for _ in range(2):
        store.save_version(cur, "pos", "screen", "POS", {"type": "text", "value": "x"}, None, "t", 1)
    ids = {"development": 1, "demo": 2, "production": 3}

    def seen(env):
        return store.effective_for(cur, ids[env], ids[env], 9).get("pos", {}).get("version")

    for env, uid in ids.items():
        assert store.matching_user_ids(cur, {"all": True, "environment": env}) == [uid]
    store.publish(cur, "pos", 1, {"all": True, "environment": "production"}, 100, "t")
    assert (seen("production"), seen("demo"), seen("development")) == (1, None, None)
    store.publish(cur, "pos", 2, {"all": True, "environment": "development"}, 100, "t")
    store.rollback(cur, "pos", 1, "t", "development")
    assert (seen("production"), seen("development")) == (1, 1)
    store.rollback(cur, "pos", None, "t", "development")
    assert (seen("production"), seen("development")) == (1, None)
    with pytest.raises(LookupError):
        store.rollback(cur, "pos", None, "t", "demo")
    conn.close()
