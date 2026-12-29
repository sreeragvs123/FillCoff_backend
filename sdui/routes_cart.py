"""Endpoints the shell app calls (cart session auth)."""

from typing import Literal, Annotated, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field
import threading
from collections import OrderedDict
from . import signing, store
from .ctx import Ctx
from .registry import SCREEN_ID_RE


class CodeStatus(BaseModel, extra="forbid"):
    release: str = Field(pattern=r"^(Unknown|[0-9A-Za-z][0-9A-Za-z._+-]{0,63})$")
    running: str = Field(pattern=r"^(base|Unknown|Unavailable|p[1-9][0-9]{0,8})$")
    pending: Optional[int] = Field(None, gt=0, le=999999999)
    phase: Literal["upToDate", "restartNeeded", "unavailable", "error"]
    platform: Literal["android", "ios", "other"]


class AckIn(BaseModel):
    shell_version: int = Field(ge=1)
    manifest_hash: Optional[str] = Field(None, max_length=64)
    screens: Dict[str, int] = Field(default_factory=dict)  # screen_id -> version now running
    error: Optional[str] = Field(None, max_length=500)


class ReportIn(BaseModel):
    screen_id: str = Field(pattern=SCREEN_ID_RE)
    version: int = Field(ge=1)
    error: Optional[str] = Field(None, max_length=500)

class BatchIn(BaseModel):
    ids: List[Annotated[str, Field(pattern=SCREEN_ID_RE)]] = Field(min_length=1, max_length=40)

def _etag_of(eff, client, role):
    rows = sorted((e["kind"], sid, e["version"], e["tree_hash"]) for sid, e in eff.items())
    return signing.sha256_hex(signing.canon([rows, client, role]))[:32]


_ENV_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()  # versions are immutable
_ENV_LOCK = threading.Lock()

def _envelopes(cur, entries):
    """entries: [(screen_id, effective_row)] -> {screen_id: signed envelope}"""
    out, miss = {}, []
    with _ENV_LOCK:
        for sid, e in entries:
            hit = _ENV_CACHE.get((sid, e["version"], e["tree_hash"]))
            if hit:
                out[sid] = hit
            else:
                miss.append((sid, e))

    trees = store.get_trees(cur, [(sid, e["version"]) for sid, e in miss])
    for sid, e in miss:
        tree = trees.get((sid, e["version"]))
        if tree is None:
            raise HTTPException(404, "Screen not available")
        env = signing.envelope({"id": sid, "version": e["version"], "hash": e["tree_hash"],
                                "min_shell": e["min_shell_version"], "tree": tree})
        out[sid] = env
        with _ENV_LOCK:
            _ENV_CACHE[(sid, e["version"], e["tree_hash"])] = env
            while len(_ENV_CACHE) > 256:
                _ENV_CACHE.popitem(last=False)
    return out




TERMINAL_PATTERN = r"^d_[a-z0-9]{6,48}$"


def identify(cart_dep):
    def identified(caller=Depends(cart_dep),
                   x_terminal_id: Annotated[Optional[str], Header(pattern=TERMINAL_PATTERN)] = None):
        return dict(caller, terminal_id=x_terminal_id)
    return identified


def build(ctx: Ctx) -> APIRouter:
    r = APIRouter(prefix="/v1/ui", tags=["server-driven-ui"])
    identified = identify(ctx.cart_dep)
    ShellVer = Annotated[int, Header(ge=1)]  # X-Shell-Version

    def _cur(conn):
        return conn.cursor(cursor_factory=RealDictCursor)

    def _resolve(cur, caller, v):
        sc = ctx.scope_of(caller)
        client, role = store.resolve_profile(cur, caller["user_id"], sc)
        eff = store.effective_for(cur, caller["user_id"], sc, v, client, role, caller.get("terminal_id"))
        return client, role, eff, _etag_of(eff, client, role)

    manifests = OrderedDict()

    def _signed_manifest(cur, eff, client, role, etag):
        # Recompute eligibility each time. Only the signed bytes are reused.
        with _ENV_LOCK:
            if etag in manifests:
                manifests.move_to_end(etag)
                return manifests[etag]
        def tree_of(kind):
            row = next((e for e in eff.values() if e["kind"] == kind), None)
            return ({"version": row["version"], "tree": store.get_tree(cur, row["screen_id"], row["version"])}
                    if row else None)
        screens = {sid: {"version": e["version"], "hash": e["tree_hash"], "min_shell": e["min_shell_version"]}
                   for sid, e in sorted(eff.items()) if e["kind"] == "screen"}
        result = signing.envelope({"schema": 1, "nav": tree_of("nav"), "theme": tree_of("theme"),
                                 "screens": screens, "profile": {"client": client, "role": role}})

        with _ENV_LOCK:
            manifests[etag] = result
            if len(manifests) > 128:
                manifests.popitem(last=False)
        return result

    @r.get("/manifest")
    def manifest(request: Request, caller=Depends(identified), x_shell_version: ShellVer = 1):
        """Signed list of {screen -> version/hash} this cart should run, plus nav. ETag/304."""
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            client, role, eff, etag = _resolve(cur, caller, x_shell_version)
            store.touch_device(cur, caller["user_id"], caller.get("username"), ctx.scope_of(caller), x_shell_version)
            store.track_terminal(cur, caller, ctx.scope_of(caller), x_shell_version)
            headers = {"ETag": f'"{etag}"', "Cache-Control": "private, no-cache", "Vary": "Authorization, X-Shell-Version"}
            env = (None if request.headers.get("if-none-match") == headers["ETag"]
                   else _signed_manifest(cur, eff, client, role, etag))
            conn.commit()
        if env is None:
            return Response(status_code=304, headers=headers)
        return JSONResponse({**env, "etag": etag}, headers=headers)

    def _etag_only(caller, x_shell_version, cur=None):
        """For /v1/cart/sync-state. Pass an open RealDictCursor to share its connection."""
        if cur is None:
            with ctx.get_conn() as conn:
                etag = _etag_only(caller, x_shell_version, _cur(conn))
                conn.commit()
                return etag
        etag = _resolve(cur, caller, x_shell_version)[3]
        store.touch_device(cur, caller["user_id"], caller.get("username"), ctx.scope_of(caller), x_shell_version)
        store.track_terminal(cur, caller, ctx.scope_of(caller), x_shell_version)
        return etag

    r.manifest_etag = _etag_only

    @r.get("/screens/{screen_id}")
    def screen(screen_id: Annotated[str, Path(pattern=SCREEN_ID_RE)], version: Optional[int] = None,
               caller=Depends(identified), x_shell_version: ShellVer = 1):
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            e = _resolve(cur, caller, x_shell_version)[2].get(screen_id)
            if not e or e["kind"] != "screen":
                raise HTTPException(404, "Screen not available")
            if version is not None and version != e["version"]:
                raise HTTPException(409, f"Current version is {e['version']}; re-fetch the manifest")
            return _envelopes(cur, [(screen_id, e)])[screen_id]

    @r.post("/screens/batch")
    def screens_batch(body: BatchIn, caller=Depends(identified), x_shell_version: ShellVer = 1):
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            eff = _resolve(cur, caller, x_shell_version)[2]
            entries = [(sid, eff[sid]) for sid in body.ids if sid in eff and eff[sid]["kind"] == "screen"]
            return {"screens": _envelopes(cur, entries)}

    @r.post("/code-status")
    def code_status(body: CodeStatus, caller=Depends(identified), x_shell_version: ShellVer = 1):
        if not caller.get("terminal_id"):
            raise HTTPException(422, "A terminal ID is required.")
        if body.pending is not None and body.phase != "restartNeeded":
            raise HTTPException(422, "Pending patch requires a restart.")
        with ctx.get_conn() as conn:
            cur = _cur(conn)
            scope = ctx.scope_of(caller)
            store.track_terminal(cur, caller, scope, x_shell_version)
            cur.execute("""
                UPDATE sdui_terminals_test SET code_release=%s, running_patch=%s, pending_patch=%s,
                    code_phase=%s, code_platform=%s, code_reported_at=clock_timestamp()
                WHERE user_id=%s AND terminal_id=%s AND scope_id=%s
            """, (body.release, body.running, body.pending, body.phase, body.platform,
                  caller["user_id"], caller["terminal_id"], scope))
            conn.commit()
        return {"ok": True}

    @r.post("/ack")
    def ack(body: AckIn, caller=Depends(identified)):
        """Shell reports what it is running after a successful swap."""
        with ctx.get_conn() as conn:
            store.track_terminal(_cur(conn), caller, ctx.scope_of(caller), body.shell_version, body)
            store.ack_device(_cur(conn), caller["user_id"], caller.get("username"), ctx.scope_of(caller),
                             body.shell_version, body.manifest_hash, body.screens, body.error)
            conn.commit()
        return {"ok": True}

    @r.post("/report")
    def report(body: ReportIn, bg: BackgroundTasks, caller=Depends(identified)):
        """Shell reports a screen it failed to render (and fell back from)."""
        with ctx.get_conn() as conn:
            # A cached version can fail after the cart has already been retargeted.
            cur = _cur(conn)
            cur.execute("SELECT 1 FROM sdui_versions_test WHERE screen_id=%s AND version=%s",
                        (body.screen_id, body.version))
            if not cur.fetchone():
                raise HTTPException(404, "Unknown screen version")
            audiences = store.record_report(cur, caller["user_id"], body.screen_id, body.version, body.error,
                                            caller.get("terminal_id"))
            conn.commit()
        if ctx.push:
            for audience in audiences:
                bg.add_task(ctx.push, "auto_rollback", audience)
        return {"ok": True, "auto_rolled_back": bool(audiences)}

    return r
