"""Validates a screen/nav tree against the registry. Pure (no DB, no FastAPI).

validate() -> (min_shell_version_required, [error strings]).
Everything the shell will execute is data checked here: known components only,
known props only, a fixed action list, API paths confined to this backend's /v1/.
"""
import json
import re
from typing import Any, FrozenSet, List, Tuple

from . import registry as R

MAX_BYTES, MAX_NODES, MAX_DEPTH, MAX_CHILDREN, MAX_ERRORS, MAX_ACTION_DEPTH = 256_000, 1500, 24, 200, 20, 6
_ROUTE = re.compile(r"^[a-z][a-z0-9_/]{0,60}$")
_MUST_CONFIRM = frozenset({"reset_orders", "reset_catalog", "reset_all_data", "logout", "clear_cart"})
_METHODS = {"GET", "POST", "PUT", "DELETE"}
_NODE_SLOTS = ("item", "empty", "body")  # props that hold a single child node


def _safe_path(p: Any) -> bool:
    return (isinstance(p, str) and p.startswith("/v1/") and len(p) <= 200
            and ".." not in p and "//" not in p and "://" not in p)


class _Walk:
    def __init__(self) -> None:
        self.errors: List[str] = []
        self.nodes = 0
        self.since = 1

    def err(self, path: str, msg: str) -> None:
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(f"{path}: {msg}")

    def _check_props(self, obj: dict, spec: R.Spec, extra: FrozenSet[str], path: str, label: str) -> FrozenSet[str]:
        allowed = spec.props | extra | {"type"}
        for k in sorted(obj.keys() - allowed):
            self.err(path, f"{label}: unknown prop '{k}'")
        for k in sorted(spec.required - obj.keys()):
            self.err(path, f"{label}: missing required prop '{k}'")
        return allowed

    # ── components ──
    def node(self, n: Any, path: str, depth: int) -> None:
        if len(self.errors) >= MAX_ERRORS:
            return
        self.nodes += 1
        if self.nodes > MAX_NODES:
            return self.err(path, f"more than {MAX_NODES} nodes")
        if depth > MAX_DEPTH:
            return self.err(path, f"nesting deeper than {MAX_DEPTH}")
        if not isinstance(n, dict):
            return self.err(path, "node must be an object")
        t = n.get("type")
        spec = R.COMPONENTS.get(t) if isinstance(t, str) else None
        if spec is None:
            return self.err(path, f"unknown component type {t!r}")
        self.since = max(self.since, spec.since)
        extra = R.COMMON | ({"children"} if spec.children else frozenset())
        allowed = self._check_props(n, spec, extra, path, t)
        if t == "report_page" and R.REPORT_PROPS.intersection(n):
            self.since = max(self.since, 3)
            for key in sorted(R.REPORT_FLAGS.intersection(n)):
                if not isinstance(n[key], bool):
                    self.err(f"{path}.{key}", "must be true or false")
            cols = n.get("card_columns", 2)
            if type(cols) is not int or cols not in (1, 2):
                self.err(f"{path}.card_columns", "must be 1 or 2")
            if all(n.get(key) is False for key in R.REPORT_FLAGS):
                self.err(path, "keep at least one report section or export visible")
        for k, v in n.items():
            if k not in allowed or k == "type":
                continue
            p = f"{path}.{k}"
            if k == "children":
                if not isinstance(v, list) or len(v) > MAX_CHILDREN:
                    self.err(p, f"children must be a list of at most {MAX_CHILDREN}")
                else:
                    for i, c in enumerate(v):
                        self.node(c, f"{p}[{i}]", depth + 1)
            elif k in _NODE_SLOTS:
                self.node(v, p, depth + 1)
            elif k.startswith("on_"):
                self.action(v, p, 0)
            elif k == "source" and not _safe_path(v):
                self.err(p, "source must be a backend path starting with /v1/")
            elif k == "url" and not (isinstance(v, str) and v.startswith("https://")):
                self.err(p, "url must be https://")
            elif isinstance(v, str) and len(v) > 2000:
                self.err(p, "string too long")

    # ── actions ──
    def action(self, a: Any, path: str, depth: int) -> None:
        if depth > MAX_ACTION_DEPTH:
            return self.err(path, "actions nested too deeply")
        if isinstance(a, list):
            if not 1 <= len(a) <= 5:
                return self.err(path, "action list must hold 1-5 actions")
            for i, x in enumerate(a):
                self.action(x, f"{path}[{i}]", depth + 1)
            return
        if not isinstance(a, dict):
            return self.err(path, "action must be an object or list")
        t = a.get("type")
        spec = R.ACTIONS.get(t) if isinstance(t, str) else None
        if spec is None:
            return self.err(path, f"unknown action {t!r}")
        self.since = max(self.since, spec.since)
        self._check_props(a, spec, frozenset(), path, t)
        if t == "navigate" and not _ROUTE.match(str(a.get("to", ""))):
            self.err(path, "navigate.to must be a route like 'today' or 'inventory/grn'")
        if t == "run":
            name = a.get("name")
            if not isinstance(name, str) or name not in R.RUN_NAMES:
                self.err(path, f"run.name must be one of {sorted(R.RUN_NAMES)}")
            elif name in _MUST_CONFIRM and a.get("confirm") is not True:
                self.err(path, f"run '{name}' must set confirm: true")
        if t == "call_api":
            if not isinstance(a.get("method"), str) or a.get("method") not in _METHODS:
                self.err(path, f"call_api.method must be one of {sorted(_METHODS)}")
            if not _safe_path(a.get("path")):
                self.err(path, "call_api.path must be a backend path starting with /v1/")
            if "body" in a and not isinstance(a["body"], dict):
                self.err(path, "call_api.body must be an object")
        for k in ("on_success", "on_error"):
            if k in a:
                self.action(a[k], f"{path}.{k}", depth + 1)
        if t == "show_dialog" and "buttons" in a:
            btns = a["buttons"]
            if not isinstance(btns, list) or len(btns) > 3:
                return self.err(path, "dialog buttons must be a list of at most 3")
            for i, b in enumerate(btns):
                bp = f"{path}.buttons[{i}]"
                if not (isinstance(b, dict) and isinstance(b.get("label"), str) and b.keys() <= {"label", "on_tap"}):
                    self.err(bp, "button needs 'label' (and optional 'on_tap')")
                elif "on_tap" in b:
                    self.action(b["on_tap"], f"{bp}.on_tap", depth + 1)

    # ── navigation config ──
    def nav(self, tree: Any, known: FrozenSet[str]) -> None:
        tabs = tree.get("tabs") if isinstance(tree, dict) else None
        if not isinstance(tabs, list) or not 1 <= len(tabs) <= 6:
            return self.err("$.tabs", "nav needs 1-6 tabs")
        for k in sorted(tree.keys() - {"tabs", "initial"}):
            self.err("$", f"unknown nav prop '{k}'")
        routes = set()
        for i, t in enumerate(tabs):
            p = f"$.tabs[{i}]"
            if not isinstance(t, dict):
                self.err(p, "tab must be an object")
                continue
            for k in sorted(t.keys() - R.NAV_TAB_KEYS):
                self.err(p, f"unknown tab prop '{k}'")
            route = t.get("route")
            if not (isinstance(route, str) and _ROUTE.match(route)):
                self.err(p, "tab.route invalid")
            elif route in routes:
                self.err(p, f"duplicate route '{route}'")
            else:
                routes.add(route)
            if not (isinstance(t.get("label"), str) and t["label"].strip()):
                self.err(p, "tab.label required")
            if not isinstance(t.get("screen"), str) or t.get("screen") not in known:
                self.err(p, f"tab.screen {t.get('screen')!r} is not a known screen")
        if not isinstance(tree.get("initial"), str) or tree.get("initial") not in routes:
            self.err("$.initial", "initial must match one of the tab routes")


_THEME_KEYS = {"bg", "surface", "surface2", "surfaceHighlight", "surfaceHighlightBorder", "bar", "text",
               "muted", "primary", "primaryDark", "danger", "ok", "border", "shadow"}
_HEX = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")


_LAYOUT_RULES = {"radius": (0, 28), "table_columns": (1, 4)}


def _layout_errors(lay: Any) -> List[str]:
    """layout = {radius: 0-28, table_columns: 1-4, density: compact|comfortable}. Tokens only, no code."""
    if lay is None:
        return []
    if not isinstance(lay, dict):
        return ["$.layout: must be an object"]
    errs = []
    for k, v in lay.items():
        if k in _LAYOUT_RULES:
            lo, hi = _LAYOUT_RULES[k]
            if not (isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi):
                errs.append(f"$.layout.{k}: integer {lo}-{hi}")
        elif k == "density":
            if v not in ("compact", "comfortable"):
                errs.append("$.layout.density: 'compact' or 'comfortable'")
        else:
            errs.append(f"$.layout.{k}: unknown token")
    return errs


def _theme_errors(tree: Any) -> List[str]:
    """Theme = {dark?: {colour: #hex}, light?: {...}}. Colours only, no code."""
    if not isinstance(tree, dict):
        return ["theme must be an object"]
    errs = [f"$.{k}: unknown key" for k in tree if k not in ("dark", "light", "layout")]
    errs += _layout_errors(tree.get("layout"))
    for mode in ("dark", "light"):
        pal = tree.get(mode)
        if pal is None:
            continue
        if not isinstance(pal, dict):
            errs.append(f"$.{mode}: must be an object")
            continue
        for k, v in pal.items():
            if k not in _THEME_KEYS:
                errs.append(f"$.{mode}.{k}: unknown colour")
            elif not (isinstance(v, str) and _HEX.match(v)):
                errs.append(f"$.{mode}.{k}: use #RRGGBB or #RRGGBBAA")
    return errs


def validate(kind: str, tree: Any, known_screens: FrozenSet[str] = frozenset()) -> Tuple[int, List[str]]:
    if kind == "theme":
        return 1, _theme_errors(tree)
    if kind not in ("screen", "nav"):
        return 1, [f"unknown kind {kind!r}"]
    try:
        size = len(json.dumps(tree, separators=(",", ":")))
    except (TypeError, ValueError):
        return 1, ["tree is not valid JSON"]
    if size > MAX_BYTES:
        return 1, [f"tree is {size} bytes; limit is {MAX_BYTES}"]
    w = _Walk()
    w.nav(tree, known_screens) if kind == "nav" else w.node(tree, "$", 1)
    return w.since, w.errors
