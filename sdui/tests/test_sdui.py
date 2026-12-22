"""Run: python -m pytest tests/test_sdui.py   (or: python tests/test_sdui.py)
Covers the pure modules (validator, signing, seed trees); no DB/FastAPI needed."""
import base64
import json
import os
import sys

sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from sdui import signing, validator  # noqa: E402
from sdui.registry import COMPONENTS  # noqa: E402

KNOWN = frozenset({"pos", "today"})


def ok(tree, kind="screen"):
    since, errs = validator.validate(kind, tree, KNOWN)
    assert errs == [], errs
    return since


def bad(tree, needle, kind="screen"):
    _, errs = validator.validate(kind, tree, KNOWN)
    assert any(needle in e for e in errs), (needle, errs)


def test_valid_composition():
    ok({"type": "column", "children": [
        {"type": "text", "value": "Hi"},
        {"type": "button", "label": "Go", "on_tap": {"type": "navigate", "to": "today"}},
        {"type": "pos_menu", "columns": 4}]})


def test_rejects_unknown_component_and_prop():
    bad({"type": "webview", "url": "https://x"}, "unknown component")
    bad({"type": "text", "value": "x", "colour": "red"}, "unknown prop 'colour'")
    bad({"type": "text"}, "missing required prop 'value'")


def test_children_only_on_containers():
    bad({"type": "text", "value": "x", "children": []}, "unknown prop 'children'")


def test_action_allowlist_and_paths():
    btn = lambda a: {"type": "button", "label": "x", "on_tap": a}  # noqa: E731
    bad(btn({"type": "eval", "code": "1"}), "unknown action")
    bad(btn({"type": "call_api", "method": "GET", "path": "https://evil.com/x"}), "must be a backend path")
    bad(btn({"type": "call_api", "method": "GET", "path": "/v1/../admin"}), "must be a backend path")
    bad(btn({"type": "call_api", "method": "PATCH", "path": "/v1/orders"}), "method")
    bad(btn({"type": "navigate", "to": "Bad Route!"}), "navigate.to")
    ok(btn({"type": "call_api", "method": "POST", "path": "/v1/orders/bulk",
            "on_success": [{"type": "snackbar", "message": "Saved"}, {"type": "back"}]}))


def test_data_source_and_image_url_rules():
    bad({"type": "list", "source": "http://x", "item": {"type": "text", "value": "a"}}, "source")
    bad({"type": "image", "url": "http://x/a.png"}, "url must be https")
    ok({"type": "list", "source": "/v1/orders", "item": {"type": "text", "value": "a"}})


def test_limits():
    deep = {"type": "text", "value": "x"}
    for _ in range(30):
        deep = {"type": "column", "children": [deep]}
    bad(deep, "nesting deeper")
    wide = {"type": "column", "children": [{"type": "spacer"}] * 201}
    bad(wide, "children must be a list")


def test_min_shell_version_is_derived(monkeypatch=None):
    COMPONENTS["fancy_new"] = COMPONENTS["spacer"]._replace(since=4)
    try:
        assert ok({"type": "column", "children": [{"type": "fancy_new"}]}) == 4
        assert ok({"type": "spacer"}) == 1
    finally:
        del COMPONENTS["fancy_new"]


def test_nav():
    tab = {"route": "pos", "screen": "pos", "label": "Sell"}
    ok({"initial": "pos", "tabs": [tab]}, "nav")
    bad({"initial": "nope", "tabs": [tab]}, "initial must match", "nav")
    bad({"initial": "pos", "tabs": [dict(tab, screen="ghost")]}, "not a known screen", "nav")
    bad({"initial": "pos", "tabs": [tab, tab]}, "duplicate route", "nav")


def test_seed_trees_are_valid():
    import types
    if "psycopg2" not in sys.modules:  # store.py only needs Json; stub it when the driver is absent
        try:
            import psycopg2  # noqa: F401
        except ModuleNotFoundError:
            pg, ex = types.ModuleType("psycopg2"), types.ModuleType("psycopg2.extras")
            ex.Json = lambda x: x
            pg.extras = ex
            sys.modules.update({"psycopg2": pg, "psycopg2.extras": ex})
    from sdui import seed
    for sid, (_, tree) in seed._SCREENS.items():
        ok(tree)
    since, errs = validator.validate("nav", seed._NAV, frozenset(seed._SCREENS))
    assert errs == [], errs


def test_signing_roundtrip():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    kp = signing.generate_keypair()
    os.environ["SDUI_SIGNING_KEY"] = kp["private_b64"]
    env = signing.envelope({"b": 1, "a": [1, 2]})
    assert env["payload"] == '{"a":[1,2],"b":1}' and env["alg"] == "ed25519"
    pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(kp["public_b64"]))
    pub.verify(base64.b64decode(env["sig"]), env["payload"].encode())  # raises if invalid
    try:
        pub.verify(base64.b64decode(env["sig"]), b"tampered")
        raise AssertionError("tampered payload verified")
    except Exception as e:  # InvalidSignature
        assert type(e).__name__ == "InvalidSignature"
    del os.environ["SDUI_SIGNING_KEY"]
    assert signing.envelope({"x": 1})["sig"] is None


def test_public_key_is_derived_from_signing_key():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    kp = signing.generate_keypair()
    os.environ["SDUI_SIGNING_KEY"] = kp["private_b64"]
    try:
        assert signing.public_key_b64() == kp["public_b64"]
        raw = base64.b64decode(signing.public_key_b64())
        assert len(raw) == 32
        env = signing.envelope({"k": 1})
        Ed25519PublicKey.from_public_bytes(raw).verify(base64.b64decode(env["sig"]), env["payload"].encode())
    finally:
        del os.environ["SDUI_SIGNING_KEY"]
    assert signing.public_key_b64() is None


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            try:
                f()
                print("PASS", n)
            except ModuleNotFoundError as e:
                print("SKIP", n, e)


# ── theme kind + per-client / per-role targeting (pure logic, no DB) ──
def test_theme_validation():
    ok({"dark": {"primary": "#E4572E"}, "light": {"bg": "#FFFFFFFF"}}, kind="theme")
    bad({"dark": {"primary": "red"}}, "use #RRGGBB", kind="theme")
    bad({"dark": {"sparkle": "#000000"}}, "unknown colour", kind="theme")
    bad({"fonts": {}}, "unknown key", kind="theme")


def test_audience_matching_and_specificity():
    from sdui import store
    rel = lambda a: {"audience": a, "screen_id": "order", "rollout_pct": 100}  # noqa: E731
    m = store._matches
    assert m(rel({"clients": ["acme"], "roles": ["cashier"]}), 1, 5, "acme", "cashier")
    assert not m(rel({"clients": ["acme"], "roles": ["cashier"]}), 1, 5, "acme", "waiter")
    assert not m(rel({"clients": ["acme"]}), 1, 5, "other", "waiter")
    assert m(rel({"roles": ["waiter"]}), 1, 5)  # defaults: client 'default', role 'waiter'
    assert m(rel({"cart_user_ids": [1]}), 1, 5) and not m(rel({"cart_user_ids": [2]}), 1, 5)
    s = store._specificity
    assert (s({"cart_user_ids": [1]}) > s({"location_ids": [1]}) > s({"clients": ["a"], "roles": ["b"]})
            > s({"clients": ["a"]}) > s({"roles": ["b"]}) > s({"all": True}))


def test_theme_layout_tokens():
    from sdui import validator as v
    ok = {"dark": {"primary": "#112233"}, "layout": {"radius": 6, "table_columns": 3, "density": "compact"}}
    assert v.validate("theme", ok)[1] == []
    for bad in ({"layout": {"radius": 99}}, {"layout": {"table_columns": 0}},
                {"layout": {"density": "huge"}}, {"layout": {"font": 1}}, {"layout": 5}):
        assert v.validate("theme", bad)[1], bad


def test_matching_roles_and_clients_combine():
    from sdui import store
    row = {"audience": {"clients": ["acme"], "roles": ["cashier"]}, "screen_id": "x", "rollout_pct": 100}
    assert store._matches(row, 1, 7, "acme", "cashier")
    assert not store._matches(row, 1, 7, "acme", "waiter")
    assert not store._matches(row, 1, 7, "other", "cashier")


def test_destructive_run_requires_confirm():
    tree = {"type": "list_tile", "title": "x",
            "on_tap": {"type": "run", "name": "reset_all_data"}}
    _, errors = validator.validate("screen", tree, frozenset())
    assert any("confirm" in e for e in errors)
    tree["on_tap"]["confirm"] = True
    assert not validator.validate("screen", tree, frozenset())[1]