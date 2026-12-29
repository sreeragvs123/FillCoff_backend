"""Single source of truth for what the shell can draw and do.

`since` is the first shell version that implements the entry. The validator
uses it to compute each screen's min_shell_version automatically, so an old
shell is never sent a widget it cannot render. Adding a component/action here
(and in the shell) is the ONLY thing that needs an app release.
"""
from typing import Any, Dict, FrozenSet, NamedTuple

SCREEN_ID_RE = r"^[a-z][a-z0-9_]{1,40}$"


class Spec(NamedTuple):
    since: int
    props: FrozenSet[str]
    required: FrozenSet[str] = frozenset()
    children: bool = False


def _s(since: int, props: str = "", required: str = "", children: bool = False) -> Spec:
    return Spec(since, frozenset(props.split()), frozenset(required.split()), children)


# Props any component may carry (layout + conditional visibility).
COMMON = frozenset("id padding margin flex width height bg visible_if".split())

REPORT_FLAGS = frozenset(
    "show_sales show_orders show_payment_breakdown show_items_sold show_recent_orders show_export".split()
)
REPORT_PROPS = REPORT_FLAGS | {"card_columns"}

COMPONENTS: Dict[str, Spec] = {
    # ── layout / basic ──
    "column": _s(1, "gap align justify scroll", children=True),
    "row": _s(1, "gap align justify scroll", children=True),
    "card": _s(1, "radius elevation on_tap", children=True),
    "text": _s(1, "value style color max_lines align", "value"),
    "image": _s(1, "url asset fit radius"),
    "icon": _s(1, "name size color", "name"),
    "button": _s(1, "label icon variant on_tap disabled", "label on_tap"),
    "spacer": _s(1),
    "divider": _s(1, "thickness color"),
    "list": _s(1, "source item empty on_refresh", "source item"),
    "grid": _s(1, "source item empty columns spacing", "source item columns"),
    "scaffold": _s(1, "title show_back body actions"),
    "list_tile": _s(1, "title subtitle value tone on_tap", "title"),
    # ── smart components (POS app) ──
    "order_review": _s(1),
    "dashboard_report": _s(1, "ranges"),
    "report_page": Spec(2, REPORT_PROPS),
    "catalog_editor": _s(1),
    "settings_page": _s(1),
    "tax_settings": _s(1),
    "shop_form": _s(1),
    "payments_form": _s(1),
    "printer_settings": _s(1),
    "appearance_form": _s(1),
    # ── smart components (Fillcoff cart): logic stays compiled in the shell; server only configures ──
    "pos_menu": _s(1, "columns show_search show_cart_bar show_famous"),
    "today_summary": _s(1, "show_tiles"),
    "inventory_tabs": _s(1, "tabs"),
}

ACTIONS: Dict[str, Spec] = {
    "navigate": _s(1, "to args replace sheet", "to"),
    "run": _s(1, "name args confirm", "name"),
    "back": _s(1),
    "refresh": _s(1),
    "snackbar": _s(1, "message", "message"),
    "call_api": _s(1, "method path body on_success on_error", "method path"),
    "show_dialog": _s(1, "title message buttons", "title"),
    "print": _s(1, "template data", "template"),
    "capture_photo": _s(1, "field on_success on_error", "field"),
}

# Compiled-in device behaviours a screen may trigger by name (shell implements each).
RUN_NAMES = frozenset("""export_catalog import_catalog restore_backup reset_orders reset_catalog
reset_all_data export_csv logout sync_now clear_cart""".split())

NAV_TAB_KEYS = frozenset("route screen label icon".split())


def describe() -> Dict[str, Any]:
    """JSON description for the dashboard editor (palette + property hints)."""
    def d(specs: Dict[str, Spec]) -> Dict[str, Any]:
        return {k: {"since": v.since, "props": sorted(v.props), "required": sorted(v.required),
                    "children": v.children} for k, v in specs.items()}
    return {"common_props": sorted(COMMON), "components": d(COMPONENTS), "actions": d(ACTIONS)}