"""Server-driven UI backend. Self-contained: only main.py's `mount()` call touches the host app.

    import sdui
    sdui.mount(app, get_conn=get_conn, cart_dep=require_cart_session, admin_dep=require_dashboard_admin)
"""
from .ctx import Ctx


def mount(app, *, get_conn, cart_dep, admin_dep, scope_of=None, push=None) -> None:
    from . import admin_tools, routes_admin, routes_cart, signing, store

    try:
        signing.check_config()
    except (RuntimeError, ValueError):
        # Keep legacy startup available, but never serve unsigned UI on a configuration failure.
        import logging
        logging.getLogger(__name__).exception("SDUI disabled: invalid signing configuration")
        return

    @app.on_event("startup")
    def _sdui_schema():
        try:
            store.ensure_schema(get_conn)
        except Exception as e:  # never block the rest of the API from booting
            print(f"[startup] sdui schema init failed: {e}")

    from .ctx import _default_scope
    ctx = Ctx(get_conn, cart_dep, admin_dep, scope_of or _default_scope, push)
    cart_router = routes_cart.build(ctx)
    app.state.sdui_manifest_etag = cart_router.manifest_etag  # used by /v1/cart/sync-state
    app.include_router(cart_router)
    app.include_router(routes_admin.build(ctx))
    app.include_router(admin_tools.build(ctx))  # read-only debug tools + single-release deactivate