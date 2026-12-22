"""Default screens as server-driven trees for the 'pos' profile (the Juicy POS app).

SCREEN NAMING:  <area>_<purpose>   (snake_case; the SAME string is the screen id, the nav-tab
route and the value of navigate.to, so an admin only has to learn one name per screen).
  pos_*        the cashier flow     pos_home (menu + cart), pos_order_review
  inventory_*  stock                inventory_home
  report_*     sales                report_home (Report tab), report_today
  settings_*   configuration        settings_home + settings_catalog / _taxes / _shop /
                                    _payments / _printer / _appearance
  app_nav      the bottom tab bar (kind 'nav', not a screen)

ADMIN CHEAT-SHEET (all under /v1/dashboard/ui, admin token):
  PUT  /screens/{screen_id}                 save a new version of a screen, e.g. settings_home
  POST /screens/{screen_id}/publish         release a saved version to carts
  PUT  /screens/app_nav                     change the bottom tabs (kind "nav")
  POST /seed                                (re)create any default screen that is missing

Kept in step with the app's bundled assets/seed/screens.json. Smart components wrap compiled
widgets, so behaviour is unchanged. Only component names the server validator accepts are used
(inventory_tabs, today_summary), so the bundled file's inventory_page / today_page are
represented here by their server-side names."""
from typing import Any, Dict, List, Tuple

from . import store, validator

_PROFILES = {}  # filled below


def run(cur, actor: str, profile: str = "pos") -> List[str]:
    cur.execute("SELECT id FROM sdui_screens_test")
    have = {r["id"] for r in cur.fetchall()}
    screens, nav = _PROFILES[profile]
    items = [(sid, "screen", t, tree) for sid, (t, tree) in screens.items()] + [("app_nav", "nav", "App navigation", nav)]
    created: List[str] = []
    for sid, kind, title, tree in items:  # screens first, nav last (it references them)
        if sid in have:
            continue
        needed, errors = validator.validate(kind, tree, store.screen_ids(cur))
        if errors:
            raise RuntimeError(f"seed '{sid}' invalid: {errors}")
        v = store.save_version(cur, sid, kind, title, tree, "seed", actor, needed)
        store.publish(cur, sid, v, {"all": True}, 100, actor)
        created.append(sid)
    return created


# ── POS profile (screens match the Juicy POS app and assets/seed/screens.json) ──
def _tile(title, sub, to, sheet=False):
    nav = {"type": "navigate", "to": to}
    if sheet:
        nav["sheet"] = True
    return {"type": "list_tile", "title": title, "subtitle": sub, "on_tap": nav}


def _run_tile(title, sub, name, tone=None):
    t = {"type": "list_tile", "title": title, "subtitle": sub,
         "on_tap": {"type": "run", "name": name, "confirm": tone == "danger" or name.startswith("reset")}}
    if tone:
        t["tone"] = tone
    return t


def _section(label, *tiles):
    return [{"type": "text", "value": label, "style": "section"}, {"type": "card", "children": list(tiles)}]


_SCREENS: Dict[str, Tuple[str, Dict[str, Any]]] = {
    "pos_home": ("POS - Menu and cart", {"type": "scaffold", "title": "{{shop.name}}", "body":
        {"type": "pos_menu", "show_cart_bar": True, "show_famous": True, "columns": 3}}),
    "pos_order_review": ("POS - Order review", {"type": "scaffold", "title": "Review", "show_back": True, "body": {"type": "order_review"}}),
    "inventory_home": ("Inventory - Closing, GRN, Procurement", {"type": "inventory_tabs", "tabs": ["closing", "grn", "procurement"]}),
    "report_home": ("Report - Sales dashboard", {"type": "report_page"}),
    "report_today": ("Report - Today summary", {"type": "today_summary"}),
    "settings_home": ("Settings - Home", {"type": "scaffold", "title": "Settings", "body": {"type": "column", "scroll": True, "padding": 16, "children": [
        *_section("MENU",
            _tile("Catalog", "{{catalog.summary}}", "settings_catalog"),
            _tile("Taxes & discounts", "CGST, SGST, custom charges", "settings_taxes", sheet=True)),
        *_section("SHOP",
            _tile("Shop details", "Name, address, phone, GSTIN on receipts", "settings_shop", sheet=True),
            _tile("Payments", "UPI ID for the QR shown at checkout", "settings_payments", sheet=True),
            _tile("Printer", "Pair a Bluetooth or USB thermal printer", "settings_printer"),
            _tile("Appearance", "Theme, text size", "settings_appearance", sheet=True)),
        *_section("DATA",
            _run_tile("Sync now", "Check the server for UI, menu and table changes", "sync_now"),
            _run_tile("Export catalog", "Save a JSON file you can load onto another device", "export_catalog"),
            _run_tile("Import catalog", "Load a catalog from a JSON file", "import_catalog"),
            _run_tile("Restore last backup", "Auto-saved {{backup.label}}", "restore_backup")),
        *_section("ACCOUNT",
            {"type": "list_tile", "title": "Sign Out", "subtitle": "Sign out of this POS terminal", "tone": "danger", "on_tap": {"type": "run", "name": "logout", "confirm": True}}),
        *_section("ABOUT",
            {"type": "list_tile", "title": "Version", "value": "{{app.version}}"},
            {"type": "list_tile", "title": "Patch", "value": "{{app.patch}}"},
            {"type": "list_tile", "title": "App ID", "value": "{{app.id}}"},
            {"type": "list_tile", "title": "Mode", "value": "{{app.mode}}"},
            {"type": "list_tile", "title": "Orders stored", "value": "{{orders.count}}"}),
        {"type": "spacer", "height": 8},
        {"type": "card", "children": [
            _run_tile("Reset orders", "Deletes all sales history on this device — catalog is untouched", "reset_orders"),
            _run_tile("Reset catalog", "Deletes every category and item — orders are untouched", "reset_catalog"),
            _run_tile("Reset all data", "Deletes the catalog and every order on this device", "reset_all_data", "danger")]},
        {"type": "text", "value": "Powered by stackfusionlabs", "style": "caption", "align": "center"}]}}),
    "settings_catalog": ("Settings - Catalog", {"type": "scaffold", "title": "Catalog", "show_back": True, "body": {"type": "catalog_editor"}}),
    "settings_taxes": ("Settings - Taxes and discounts", {"type": "tax_settings"}),
    "settings_shop": ("Settings - Shop details", {"type": "shop_form"}),
    "settings_payments": ("Settings - Payments", {"type": "payments_form"}),
    "settings_printer": ("Settings - Printer", {"type": "scaffold", "title": "Printer", "show_back": True, "body": {"type": "printer_settings"}}),
    "settings_appearance": ("Settings - Appearance", {"type": "appearance_form"}),
}
_NAV = {"initial": "pos_home", "tabs": [
    {"route": "pos_home", "screen": "pos_home", "label": "POS", "icon": "point_of_sale"},
    {"route": "inventory_home", "screen": "inventory_home", "label": "Inv", "icon": "inventory_2"},
    {"route": "report_home", "screen": "report_home", "label": "Report", "icon": "bar_chart"},
    {"route": "settings_home", "screen": "settings_home", "label": "Settings", "icon": "settings"}]}

_PROFILES["pos"] = (_SCREENS, _NAV)