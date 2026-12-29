"""
Fillcoff Pilot API
- Receives bulk orders + inventory from the Capacitor POS app once per hour
- Stores into Postgres on AWS RDS (shuttle endpoint)
- Idempotent: same record re-pushed is silently de-duped
- All tables suffixed _test until promoted
"""

import os
import json
import time
import sys
import math
import re
import calendar
import secrets
import urllib.request
import urllib.error
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Annotated, Dict, Any

import psycopg2
import mobile
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv
from fastapi import FastAPI, Depends, HTTPException, Header, Request, Query
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

load_dotenv(
    dotenv_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    override=False
)

DATABASE_URL = os.environ.get("DATABASE_URL")
API_TOKEN = os.environ.get("API_TOKEN")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set. Copy api/.env.example to api/.env or set on Render.")
if not API_TOKEN:
    raise RuntimeError("API_TOKEN is not set.")

# Ensure SSL for RDS (defensive — most RDS endpoints require it)
if "sslmode" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL + ("&" if "?" in DATABASE_URL else "?") + "sslmode=require"

# Assistant (text-to-SQL) module. Imported after load_dotenv so it can read its
# own env (GEMINI_API_KEY / ASSISTANT_DATABASE_URL) — though it re-reads at call time.
import assistant
import cashflow
import cashflow2
import demo_seed
import sales_agg

# Hard cap on rows returned by /v1/orders so a client can't request an
# unbounded table scan. Dashboard windows fetches by date, so this rarely bites.
MAX_ORDERS_LIMIT = 5000

# All user-facing timestamps render in IST (the business runs in India).
_IST = timezone(timedelta(hours=5, minutes=30))

# ─── Password policy + login rate-limiting ────────────────────────
MIN_PASSWORD_LEN = 8

def _validate_password(pw: str) -> None:
    """Reject weak passwords for accounts/carts created or reset via the dashboard."""
    if not pw or len(pw) < MIN_PASSWORD_LEN:
        raise HTTPException(400, f"Password must be at least {MIN_PASSWORD_LEN} characters")
    if pw.isdigit() or pw.isalpha():
        raise HTTPException(400, "Password must mix letters and numbers")

# In-memory sliding-window limiter (best-effort; per-process). Keyed by
# username+client_ip. Blocks brute-force on the login endpoints.
LOGIN_MAX_ATTEMPTS = 8
LOGIN_WINDOW_SEC = 300
_login_hits: Dict[str, deque] = defaultdict(deque)

def _login_rate_limit(key: str) -> None:
    now = time.time()
    dq = _login_hits[key]
    while dq and now - dq[0] > LOGIN_WINDOW_SEC:
        dq.popleft()
    if len(dq) >= LOGIN_MAX_ATTEMPTS:
        raise HTTPException(429, "Too many login attempts. Try again in a few minutes.")
    dq.append(now)


# ─── Cart validity: global grace period + calendar-safe month math ─────
_GRACE_FLAG = "cart_grace_period_days"
_GRACE_DEFAULT = 10

def _grace_period_days(cur) -> int:
    """Days past expiry_date a cart may still log in. One global setting,
    admin-editable — changing it instantly affects every cart's cutoff."""
    cur.execute("SELECT value FROM system_flags_test WHERE key = %s", (_GRACE_FLAG,))
    row = cur.fetchone()
    raw = row["value"] if isinstance(row, dict) else (row[0] if row else None)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return _GRACE_DEFAULT

def _is_past_grace(expiry_date, grace_days: int) -> bool:
    if not expiry_date:
        return False
    today = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
    return (expiry_date + timedelta(days=grace_days)) < today

def _add_months(d, months: int):
    """Calendar-safe add-months (clamps to the target month's last day, e.g.
    Jan 31 + 1 month = Feb 28/29, not an overflow into March)."""
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    last_day = calendar.monthrange(y, m)[1]
    return d.replace(year=y, month=m, day=min(d.day, last_day))


@contextmanager
def get_conn():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
    finally:
        conn.close()


app = FastAPI(title="Fillcoff Pilot API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.on_event("startup")
def _rotate_admin78_password():
    """If ADMIN78_PASSWORD is set (e.g. on Render), overwrite admin78's
    password_hash to match on every boot — rotate the admin password by
    changing the env var + redeploying/restarting, no SQL needed. Safe to
    leave set permanently: only rows whose CURRENT password doesn't already
    match are touched, so an unchanged value is a no-op on later boots.
    Any account actually rotated has its existing sessions revoked too, so a
    previously issued login token stops working immediately — same as the
    admin's manual "reset cart password" / deactivate actions elsewhere."""
    new_pw = os.environ.get("ADMIN78_PASSWORD", "").strip()
    if not new_pw:
        return
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE cart_users_test SET password_hash = crypt(%(pw)s, gen_salt('bf')) "
                "WHERE role = 'admin78' AND password_hash <> crypt(%(pw)s, password_hash) "
                "RETURNING id",
                {"pw": new_pw},
            )
            ids = [r[0] for r in cur.fetchall()]
            if ids:
                cur.execute(
                    "UPDATE cart_sessions_test SET revoked = TRUE WHERE user_id = ANY(%s) AND revoked = FALSE",
                    (ids,),
                )
            conn.commit()
        if ids:
            print(f"[startup] ADMIN78_PASSWORD changed — rotated + revoked sessions for {len(ids)} account(s).")
        else:
            print("[startup] ADMIN78_PASSWORD set but already matches — no change.")
    except Exception as e:
        print(f"[startup] ADMIN78_PASSWORD rotation failed: {e}")


@app.on_event("startup")
def _hydrate_erp_cache():
    """Warm the V2 ERP reference cache (recipes/ingredients/thresholds) so the
    PR-suggestion run reads static data from memory instead of re-querying it
    per cart. Never fatal to boot — a failure just leaves the cache unhydrated
    and cache-dependent endpoints return 503 until /v1/admin/cache-refresh."""
    try:
        import erp_cache
        erp_cache.hydrate(get_conn)
    except Exception as e:
        print(f"[startup] erp-cache hydration failed (will 503 until refreshed): {e}")


LOG_SKIP_PATHS = {"/", "/v1/health"}
LOGIN_PATH = "/v1/cart/login"


def _resolve_caller(auth_header: Optional[str]) -> Dict[str, Any]:
    """Best-effort: given the Authorization header, return
    {user_id, username, location_id, session_prefix}. Never raises."""
    out = {"user_id": None, "username": None, "location_id": None, "session_prefix": None}
    if not auth_header or not auth_header.startswith("Bearer "):
        return out
    token = auth_header[7:]
    out["session_prefix"] = token[:10]
    if token == API_TOKEN:
        out["username"] = "shared_api_token"
        return out
    try:
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                """
                SELECT u.id AS user_id, u.username, u.location_id
                FROM cart_sessions_test s
                JOIN cart_users_test u ON u.id = s.user_id
                WHERE s.token = %s
                """,
                (token,),
            )
            row = cur.fetchone()
            if row:
                out.update(row)
    except Exception:
        pass
    return out


async def _peek_login_username(request: Request) -> Optional[str]:
    """Cache the request body so downstream can still parse it, and extract
    the 'username' field for log attribution. Login body is tiny, safe to buffer."""
    try:
        body_bytes = await request.body()
        if not body_bytes:
            return None
        async def receive():
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        request._receive = receive
        parsed = json.loads(body_bytes.decode("utf-8"))
        val = parsed.get("username")
        return str(val)[:64] if val else None
    except Exception:
        return None


@app.middleware("http")
async def request_logger(request: Request, call_next):
    path = request.url.path
    if path in LOG_SKIP_PATHS or request.method == "OPTIONS":
        return await call_next(request)

    login_attempt_username: Optional[str] = None
    if path == LOGIN_PATH and request.method == "POST":
        login_attempt_username = await _peek_login_username(request)

    start = time.time()
    status = 500
    err_msg: Optional[str] = None
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception as e:
        err_msg = str(e)[:500]
        raise
    finally:
        elapsed_ms = int((time.time() - start) * 1000)
        caller = _resolve_caller(request.headers.get("authorization"))
        if login_attempt_username and not caller["username"]:
            caller["username"] = login_attempt_username
        client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() \
                    or (request.client.host if request.client else None)
        skipped_count = getattr(request.state, "skipped_count", 0)
        if skipped_count and not err_msg:
            reasons = getattr(request.state, "skipped_reasons", "")
            err_msg = f"skipped={skipped_count} reasons={reasons}"
        try:
            with get_conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO api_logs_test
                        (method, path, status, elapsed_ms, user_id, username,
                         location_id, session_prefix, client_ip, error)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        request.method, path, status, elapsed_ms,
                        caller["user_id"], caller["username"],
                        caller["location_id"], caller["session_prefix"],
                        client_ip, err_msg,
                    ),
                )
                conn.commit()
        except Exception:
            pass


def _extract_bearer(authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing Bearer token")
    token = authorization[7:]
    if token.startswith(mobile.PREFIX):
        mobile.check_session(sdui_conn, token, _is_past_grace, _grace_period_days)
    return token


def verify_token(authorization: Annotated[Optional[str], Header()] = None):
    """Accept either the shared API_TOKEN (dashboard, admin scripts) or a
    valid non-revoked cart session token issued via /v1/cart/login."""
    token = _extract_bearer(authorization)
    if token.startswith(mobile.PREFIX):
        raise HTTPException(403, "Use location-scoped mobile endpoints")
    if token == API_TOKEN:
        return True
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT s.user_id, u.active
            FROM cart_sessions_test s
            JOIN cart_users_test u ON u.id = s.user_id
            WHERE s.token = %s AND s.revoked = FALSE
            """,
            (token,),
        )
        row = cur.fetchone()
        if not row or not row["active"]:
            raise HTTPException(401, "Invalid or revoked token")
        cur.execute(
            "UPDATE cart_sessions_test SET last_used_at = NOW() WHERE token = %s",
            (token,),
        )
        conn.commit()
    return True


def require_cart_session(authorization: Annotated[Optional[str], Header()] = None) -> Dict[str, Any]:
    """Reject the shared API_TOKEN — this endpoint requires an actual cart
    session so we know which location to enforce."""
    token = _extract_bearer(authorization)
    if token == API_TOKEN:
        raise HTTPException(401, "Cart session token required, not shared API token")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id AS user_id, u.username, u.location_id, u.active, u.is_dev
            FROM cart_sessions_test s
            JOIN cart_users_test u ON u.id = s.user_id
            WHERE s.token = %s AND s.revoked = FALSE
            """,
            (token,),
        )
        row = cur.fetchone()
        if not row or not row["active"]:
            raise HTTPException(401, "Invalid or revoked token")
        cur.execute(
            "UPDATE cart_sessions_test SET last_used_at = NOW() WHERE token = %s",
            (token,),
        )
        conn.commit()
    return dict(row)


# ─── Pydantic models ──────────────────────────────────────────────

class OrderItem(BaseModel):
    menu_item_id: Optional[str] = None
    name: str
    price: float
    qty: int


class Order(BaseModel):
    id: str
    location_id: int
    created_at: str             # ISO 8601 with timezone, client clock
    ist_date: str               # YYYY-MM-DD in IST
    items: List[OrderItem]
    total: float                # post-discount amount actually collected
    payment_method: str         # 'cash' | 'upi' | 'mix'
    cash_given: Optional[float] = None
    change_returned: Optional[float] = None
    qr_id: Optional[str] = None
    qr_nickname: Optional[str] = None
    app_version: Optional[str] = None
    discount_pct: Optional[float] = 0
    taken_as_guest: Optional[bool] = False
    # v2.0.2 split-payment: pure cash → cash_amount=total, upi_amount=0.
    # Pure UPI → mirror. Mix → both > 0. Older clients omit these; server
    # backfills from payment_method+total below so aggregations always work.
    cash_amount: Optional[float] = None
    upi_amount: Optional[float] = None
    # v2.0.7: pre-discount subtotal. Older APKs omit → server derives from
    # total + discount_pct so the aggregation column is always non-null.
    subtotal: Optional[float] = None
    # Optional customer mobile, staff-entered at receipt time. Blank if skipped.
    contact: Optional[str] = None
    # PhonePe QR (v2.8+): the bill's payment intent + what the POS believes
    # happened ('phonepe' | 'marked_paid' | 'manual_qr'). The server re-derives
    # the stored upi_verification from the intent — see _pay_resolve_order.
    payment_txn_id: Optional[str] = None
    upi_verification: Optional[str] = None


class BulkOrders(BaseModel):
    orders: List[Order] = Field(default_factory=list)


class InventoryDay(BaseModel):
    location_id: int
    date: str                   # YYYY-MM-DD
    items: Dict[str, Any]       # { item_id: { opening, closing } }
    updated_at: str             # ISO 8601, client clock
    app_version: Optional[str] = None


class BulkInventory(BaseModel):
    inventory_days: List[InventoryDay] = Field(default_factory=list)


class LocationOut(BaseModel):
    id: int
    name: str
    shop_id: int
    state: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None


class CartLoginIn(BaseModel):
    username: str
    password: str


class CartLoginOut(BaseModel):
    session_token: str
    location_id: Optional[int] = None
    location_name: Optional[str] = None
    location_state: Optional[str] = None
    location_city: Optional[str] = None
    location_area: Optional[str] = None
    username: str
    role: str
    server_flags: Optional[Dict[str, Any]] = None


class CartUserOut(BaseModel):
    id: int
    username: str
    location_id: Optional[int]
    location_name: Optional[str]
    role: str
    active: bool
    expiry_date: Optional[str]
    created_at: str
    is_dev: bool = False


class CartToggleIn(BaseModel):
    active: bool


class CartExpiryIn(BaseModel):
    expiry_date: Optional[str] = None  # 'YYYY-MM-DD' or null to clear


class CartLedgerEntryOut(BaseModel):
    id: int
    cart_id: int
    entry_type: str
    amount: Optional[float] = None
    payment_date: str
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    note: Optional[str] = None
    created_by: Optional[str] = None
    created_at: str


class CartRenewIn(BaseModel):
    mode: str                             # 'years' | 'months' | 'date'
    years: Optional[int] = None
    months: Optional[int] = None
    expiry_date: Optional[str] = None     # required when mode == 'date'
    amount: Optional[float] = None
    payment_date: Optional[str] = None    # defaults to today
    note: Optional[str] = None


# ─── Dashboard RBAC models ────────────────────────────────────────

class DashboardLoginIn(BaseModel):
    username: str
    password: str


class ScopeLocationOut(BaseModel):
    id: int
    name: str
    state: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    is_dev: bool = False
    is_demo: bool = False
    lat: Optional[float] = None
    lng: Optional[float] = None
    map_active: bool = True


class DashboardLoginOut(BaseModel):
    session_token: str
    username: str
    role: str
    role_name: Optional[str] = None                 # display label for a custom role
    modules: Dict[str, Dict[str, bool]] = Field(default_factory=dict)  # custom role {key:{r,w}}
    # None = full access (admin78 / owner). Otherwise the locations in scope.
    scope_all: bool
    scope: List[ScopeLocationOut] = Field(default_factory=list)
    tabs: List[str] = Field(default_factory=list)   # tabs this viewer may see
    # Server-side tunables every dashboard role needs (e.g. cache TTL) — same
    # idea as CartLoginOut.server_flags for the mobile cart app.
    server_flags: Dict[str, Any] = Field(default_factory=dict)


class DashboardUserOut(BaseModel):
    id: int
    username: str
    role: str
    active: bool
    expiry_date: Optional[str]
    created_at: str
    is_dev: bool = False
    scope: List[ScopeLocationOut] = Field(default_factory=list)


class CreateDashboardUserIn(BaseModel):
    username: str
    password: str
    role: str                       # 'owner' | 'franchise_owner'
    location_ids: List[int] = Field(default_factory=list)
    expiry_date: Optional[str] = None
    is_dev: bool = False            # dev-realm account (sandbox data only)


class SetScopeIn(BaseModel):
    location_ids: List[int] = Field(default_factory=list)


class CreateLocationIn(BaseModel):
    state: str
    city: str
    area: str
    cart_username: Optional[str] = None    # defaults to a slug of the area
    cart_password: Optional[str] = None    # defaults to a generated one
    is_dev: bool = False                   # dev-realm location + cart


class CreateLocationOut(BaseModel):
    location: ScopeLocationOut
    created: bool                          # False if it already existed
    cart_username: Optional[str] = None
    cart_password: Optional[str] = None    # plaintext — shown ONCE, never stored


class MenuItemOut(BaseModel):
    menu_item_id: str
    name: str
    price: float
    cost: Optional[float] = None
    item_cost: Optional[float] = None      # recipe-derived COGS (additive; profit still uses `cost`)
    category: Optional[str] = None
    active: bool = True
    bg: Optional[str] = None               # tile background (colour/gradient) for the POS grid
    text: Optional[str] = None             # tile foreground colour
    sort_order: int = 0                    # order within its category on the scroll page
    assignable: bool = False               # can an FO push this item straight to a cart?


class MenuItemUpdateIn(BaseModel):
    price: float
    cost: Optional[float] = None           # null = unknown (excluded from profit)
    name: Optional[str] = None             # optional rename (display name; never the id)
    category: Optional[str] = None
    bg: Optional[str] = None
    text: Optional[str] = None
    sort_order: Optional[int] = None
    assignable: Optional[bool] = None


class MenuItemCreateIn(BaseModel):
    menu_item_id: str
    name: str
    price: float
    cost: Optional[float] = None
    category: Optional[str] = None
    bg: Optional[str] = None
    text: Optional[str] = None
    sort_order: Optional[int] = None
    assignable: Optional[bool] = None


class MenuActiveIn(BaseModel):
    active: bool


class PriceVersionIn(BaseModel):
    price: float
    effective_from: Optional[str] = None    # ISO datetime; must be now/future (no past)


class CostVersionIn(BaseModel):
    cost: Optional[float] = None            # null = unknown
    effective_from: Optional[str] = None    # ISO datetime, null = from beginning; past/future ok


class IngredientIn(BaseModel):
    name: str
    stock_unit: str                          # base/consumption unit recipes decrement in (mL, g, pcs)
    stock_key: Optional[str] = None
    active: bool = True
    category: str = "consumable"             # 'consumable' | 'packaging'
    purchase_unit: Optional[str] = None      # orderable pack unit (L, kg, pack); None → same as stock_unit
    pack_size: float = 1.0                   # base units per ONE purchase unit (1 L = 1000 mL)
    waste_pct: Optional[float] = None        # per-ingredient waste override; None → global default


class IngredientOut(BaseModel):
    id: int
    name: str
    stock_unit: str
    stock_key: Optional[str] = None
    active: bool
    category: str = "consumable"
    purchase_unit: Optional[str] = None
    pack_size: float = 1.0
    waste_pct: Optional[float] = None
    code: Optional[str] = None
    unit_cost: Optional[float] = None


class RecipeLineIn(BaseModel):
    ingredient_id: int
    qty: float
    recipe_unit: str
    to_stock_factor: float = 1.0


class RecipeSetIn(BaseModel):
    lines: List[RecipeLineIn] = Field(default_factory=list)


class LocationUpdateIn(BaseModel):
    state: str
    city: str
    area: str


class UserActiveIn(BaseModel):
    active: bool


class CartPasswordIn(BaseModel):
    password: str


# ─── Routes ──────────────────────────────────────────────────────

@app.get("/")
def root():
    return {"service": "fillcoff-pilot-api", "status": "ok"}


@app.post("/v1/cart/login", response_model=CartLoginOut)
def cart_login(body: CartLoginIn, request: Request):
    """Validate cart credentials, issue a session token, return location context.
    No bearer required — this IS how a cart gets its bearer.
    Nexora can request a development cart for authenticated admins."""
    _login_rate_limit(f"{body.username}|{request.client.host if request.client else '?'}")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id, u.username, u.location_id, u.role, u.active, u.expiry_date,
                   (u.password_hash = crypt(%s, u.password_hash)) AS password_ok,
                   l.name AS location_name, l.state, l.city, l.area
            FROM cart_users_test u
            LEFT JOIN locations_test l ON l.id = u.location_id
            WHERE u.username = %s
            """,
            (body.password, body.username),
        )
        row = cur.fetchone()
        if not row or not row["password_ok"]:
            raise HTTPException(401, "Invalid username or password")
        if not row["active"]:
            raise HTTPException(403, "This account is disabled. Contact admin.")
        if row["expiry_date"] and _is_past_grace(row["expiry_date"], _grace_period_days(cur)):
            raise HTTPException(403, "This account has expired. Contact admin.")

        prefix = "cs_"
        if request.headers.get("x-nexora-client") == "pos" and row["role"] == "admin78":
            row = mobile.test_cart(cur, row)
            prefix = mobile.PREFIX
        token = prefix + secrets.token_urlsafe(32)
        cur.execute(
            "INSERT INTO cart_sessions_test (token, user_id) VALUES (%s, %s)",
            (token, row["id"]),
        )
        conn.commit()

    return CartLoginOut(
        session_token=token,
        location_id=row["location_id"],
        location_name=row["location_name"],
        location_state=row["state"],
        location_city=row["city"],
        location_area=row["area"],
        username=row["username"],
        role=row["role"],
        # Cache flags at login time so guest-mode UI on a fresh install
        # (no orders yet → sync loop hasn't run) still knows whether to
        # show the Continue-as-guest button.
        server_flags=_load_server_flags(),
    )


# ─── Dashboard RBAC ───────────────────────────────────────────────

DASHBOARD_ROLES = {"admin78", "owner", "franchise_owner", "cart_owner", "inventory_manager"}
FULL_ACCESS_ROLES = {"admin78", "owner"}   # may see every location
# V2 ERP: inventory_manager (IM) logs into the dashboard to dispatch procurements
# and resolve item mismatches. Central scope (sees all carts) for Phase 1.
IM_ROLE = "inventory_manager"
# cart_owner = franchise_owner in every data/scope/permission respect (same
# location-scoped access, same procurement/opex/cashflow rights) — the ONLY
# difference is which tabs Access Manager shows them. Exists so admin can
# demote/promote an account between the two without touching its scope rows,
# username, password, or user_id — nothing about their data changes.
FRANCHISE_LIKE_ROLES = {"franchise_owner", "cart_owner"}


def _dashboard_scope_ids(cur, user_id: int, role: str, is_dev: bool = False,
                         username: Optional[str] = None) -> Optional[List[int]]:
    """location_ids a dashboard user may see. None = unrestricted (admin78 only).
    Realm-aware: owner sees all locations in their own realm (dev vs prod);
    franchise sees their mapped locations (already realm-consistent).
    Exception: the demo Owner is still role='owner' (so Profits shows the same
    full-transparency privacy tier a real owner gets) but must NOT see the rest
    of the dev realm — it's scoped to its own dashboard_user_scope_test rows
    like a franchise account, isolating it from any other ad-hoc dev-realm
    carts/accounts that exist outside the demo."""
    if role == "admin78":
        return None   # admin78 (reserved for us) sees every realm
    if role == "owner" and demo_seed.is_demo_username(username):
        cur.execute(
            "SELECT location_id FROM dashboard_user_scope_test WHERE user_id = %s",
            (user_id,),
        )
        return [r["location_id"] for r in cur.fetchall()]
    if role in ("owner", IM_ROLE):
        # owner + inventory_manager: every cart in their realm (IM is central for
        # Phase 1 — dispatches to any cart). Realm-scoped so dev never leaks.
        cur.execute("SELECT id FROM locations_test WHERE is_dev = %s", (is_dev,))
        return [r["id"] for r in cur.fetchall()]
    # franchise_owner: their explicit scope, intersected with their realm so a
    # mis-mapped cart in the other realm can never leak.
    cur.execute(
        "SELECT s.location_id FROM dashboard_user_scope_test s "
        "JOIN locations_test l ON l.id = s.location_id "
        "WHERE s.user_id = %s AND l.is_dev = %s",
        (user_id, is_dev),
    )
    return [r["location_id"] for r in cur.fetchall()]


def _scope_locations(cur, user_id: int, role: str) -> List[ScopeLocationOut]:
    """Full location rows in a franchise_owner's scope (empty for full-access roles)."""
    if role in FULL_ACCESS_ROLES:
        return []
    cur.execute(
        """
        SELECT l.id, l.name, l.state, l.city, l.area
        FROM dashboard_user_scope_test s
        JOIN locations_test l ON l.id = s.location_id
        WHERE s.user_id = %s
        ORDER BY l.state, l.city, l.area
        """,
        (user_id,),
    )
    return [ScopeLocationOut(**r) for r in cur.fetchall()]


def _authenticate_credentials(cur, username: str, password: str) -> Dict[str, Any]:
    """Shared credential + active + expiry check. Raises HTTPException on failure."""
    cur.execute(
        """
        SELECT u.id, u.username, u.role, u.active, u.expiry_date, u.is_dev,
               (u.password_hash = crypt(%s, u.password_hash)) AS password_ok
        FROM cart_users_test u
        WHERE u.username = %s
        """,
        (password, username),
    )
    row = cur.fetchone()
    if not row or not row["password_ok"]:
        raise HTTPException(401, "Invalid username or password")
    if not row["active"]:
        raise HTTPException(403, "This account is disabled. Contact admin.")
    if row["expiry_date"] and _is_past_grace(row["expiry_date"], _grace_period_days(cur)):
        raise HTTPException(403, "This account has expired. Contact admin.")
    return dict(row)


def require_dashboard_session(authorization: Annotated[Optional[str], Header()] = None) -> Dict[str, Any]:
    """Resolve a dashboard session token to {user_id, username, role, allowed_ids}.
    Rejects the shared API_TOKEN and any non-dashboard role (e.g. 'cart')."""
    token = _extract_bearer(authorization)
    if token == API_TOKEN:
        raise HTTPException(401, "Dashboard session token required, not shared API token")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id AS user_id, u.username, u.role, u.active, u.is_dev
            FROM cart_sessions_test s
            JOIN cart_users_test u ON u.id = s.user_id
            WHERE s.token = %s AND s.revoked = FALSE
            """,
            (token,),
        )
        row = cur.fetchone()
        if not row or not row["active"]:
            raise HTTPException(401, "Invalid or revoked token")
        crole = _custom_role(cur, row["role"])
        if row["role"] not in DASHBOARD_ROLES and not (crole and crole.get("active")):
            raise HTTPException(403, "This account cannot access the dashboard")
        allowed_ids = _dashboard_scope_ids(cur, row["user_id"], row["role"], row["is_dev"], row["username"])
        cur.execute(
            "UPDATE cart_sessions_test SET last_used_at = NOW() WHERE token = %s",
            (token,),
        )
        conn.commit()
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "role": row["role"],
        "is_dev": row["is_dev"],
        "allowed_ids": allowed_ids,   # None = all (admin78)
        # Custom-role module map {key:{r,w}} ({} for fixed roles); drives write
        # enforcement + lets the client hide ungranted actions.
        "modules": _clean_modules(crole.get("modules")) if crole else {},
    }


# ─── Tab access manager (admin toggles which tabs owners/franchise see) ─
# Owner/franchise-facing tabs. 'sales' is always on. admin78 sees everything.
# Every non-admin, non-IM tab lives here (including recipes/procurement/expenses,
# previously hardcoded per-role) so Access Manager can grant/hide ANY of them for
# ANY audience — that's the whole point of the cart_owner audience existing.
TOGGLEABLE_TABS = ["profits", "sales", "insights", "map", "inventory", "recipes",
                    "variance", "procurement", "catalog", "cart_stock", "expenses", "assistant", "cashflow", "payroll"]

# ── Custom-role module registry (RBAC) ──────────────────────────────────
# Single source of assignable modules. Adding an entry here makes it appear in
# the role builder (unchecked) and grantable to custom roles automatically.
# Keys mirror the dashboard tab keys so _tabs_for + the client tab list align.
# Administration + Logs are deliberately absent — they stay admin78-only.
MODULE_REGISTRY = [
    {"key": "profits", "label": "Profits"},   {"key": "sales", "label": "Sales"},
    {"key": "insights", "label": "Insights"}, {"key": "map", "label": "Map"},
    {"key": "inventory", "label": "Inventory"}, {"key": "recipes", "label": "Recipes"},
    {"key": "variance", "label": "Variance"}, {"key": "procurement", "label": "Procurement"},
    {"key": "catalog", "label": "Catalog"},   {"key": "cart_stock", "label": "Cart stock"},
    {"key": "expenses", "label": "Expenses"}, {"key": "assistant", "label": "Assistant"},
    {"key": "cashflow", "label": "Cashflow"}, {"key": "payroll", "label": "Payroll"},
    {"key": "offers", "label": "Offers"},     {"key": "menu", "label": "Menu"},
    {"key": "staff", "label": "Staff"},
    {"key": "item_sales", "label": "Item Sales"},
]
MODULE_KEYS = {m["key"] for m in MODULE_REGISTRY}


def _clean_modules(mods: Any) -> Dict[str, Dict[str, bool]]:
    """Keep only known module keys; coerce each to {'r':bool,'w':bool}. Write
    implies read (can't edit what you can't see)."""
    out: Dict[str, Dict[str, bool]] = {}
    if isinstance(mods, dict):
        for k, v in mods.items():
            if k in MODULE_KEYS and isinstance(v, dict):
                r, w = bool(v.get("r")), bool(v.get("w"))
                if r or w:
                    out[k] = {"r": r or w, "w": w}
    return out


def _custom_role(cur, slug: str) -> Optional[Dict[str, Any]]:
    if not slug:
        return None
    cur.execute("SELECT slug, name, modules, active FROM dashboard_roles_test WHERE slug = %s", (slug,))
    r = cur.fetchone()
    if not r:
        return None
    return r if isinstance(r, dict) else {"slug": r[0], "name": r[1], "modules": r[2], "active": r[3]}


def _is_custom_role(cur, slug: str) -> bool:
    r = _custom_role(cur, slug)
    return bool(r and r.get("active"))


_TAB_ACCESS_FLAG = "owner_tab_access"

TAB_AUDIENCES = ["owner", "franchise_owner", "cart_owner", "dev"]

def _tab_access(cur) -> Dict[str, Dict[str, bool]]:
    """{tab: {owner, franchise_owner, cart_owner, dev}} visibility. Defaults all on."""
    cur.execute("SELECT value FROM system_flags_test WHERE key = %s", (_TAB_ACCESS_FLAG,))
    row = cur.fetchone()
    stored = (row["value"] if isinstance(row, dict) else (row[0] if row else None)) or {}
    out = {}
    for t in TOGGLEABLE_TABS:
        cell = stored.get(t)
        if isinstance(cell, dict):
            out[t] = {a: bool(cell.get(a, True)) for a in TAB_AUDIENCES}
        else:
            # legacy shape was {tab: bool} — apply to all audiences
            v = True if cell is None else bool(cell)
            out[t] = {a: v for a in TAB_AUDIENCES}
    return out

def _tabs_for(cur, role: str, is_dev: bool = False) -> List[str]:
    if role == "admin78":
        return TOGGLEABLE_TABS + ["administration", "logs"]
    cr = _custom_role(cur, role)
    if cr:
        mods = cr.get("modules") or {}
        # Tabs the role can READ, in registry order.
        return [m["key"] for m in MODULE_REGISTRY
                if isinstance(mods.get(m["key"]), dict) and mods[m["key"]].get("r")]
    audience = "dev" if is_dev else role   # 'owner' | 'franchise_owner' | 'dev'
    access = _tab_access(cur)
    return [t for t in TOGGLEABLE_TABS if access.get(t, {}).get(audience, True)]


def require_dashboard_admin(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    """Only admin78 may manage accounts, carts, locations, logs and tab access.
    owner/franchise_owner are sales-only."""
    if caller["role"] != "admin78":
        raise HTTPException(403, "Admin role required")
    return caller


def _has_module(caller: Dict[str, Any], module: str, mode: str = "r") -> bool:
    """True if a CUSTOM role was granted `module` (mode 'r' or 'w'). Fixed roles
    return False here — they're governed by their own legacy role checks."""
    cell = (caller.get("modules") or {}).get(module)
    return bool(isinstance(cell, dict) and cell.get(mode))


def require_module_write(module: str):
    """Dependency: allow the request only if the caller may WRITE `module`.
    admin78 and fixed roles keep their existing capabilities (not module-gated
    here); custom roles must have modules[module].w = true. Read-only custom
    roles are rejected."""
    def _dep(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
        if caller["role"] == "admin78" or caller["role"] in DASHBOARD_ROLES:
            return caller
        cell = (caller.get("modules") or {}).get(module)
        if not (isinstance(cell, dict) and cell.get("w")):
            raise HTTPException(403, f"Your role has no write access to '{module}'")
        return caller
    return _dep


# ─── Custom roles (RBAC) — admin78 builds named roles with per-module R/W ──
class RoleIn(BaseModel):
    name: str
    modules: Dict[str, Dict[str, bool]] = Field(default_factory=dict)
    active: Optional[bool] = True


@app.get("/v1/dashboard/modules")
def dashboard_list_modules(_: Dict[str, Any] = Depends(require_dashboard_admin)):
    """The module registry for the role builder. New modules appear here
    automatically (unchecked in the builder)."""
    return MODULE_REGISTRY


@app.get("/v1/dashboard/roles")
def dashboard_list_roles(_: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT slug, name, modules, active, created_at::text FROM dashboard_roles_test ORDER BY name")
        roles = [dict(r) for r in cur.fetchall()]
        # attach account counts so the UI can warn before delete
        cur.execute("SELECT role, COUNT(*) AS n FROM cart_users_test GROUP BY role")
        counts = {r["role"]: r["n"] for r in cur.fetchall()}
    for r in roles:
        r["account_count"] = counts.get(r["slug"], 0)
    return roles


@app.post("/v1/dashboard/roles")
def dashboard_create_role(body: RoleIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Role name is required")
    slug = _slugify(name)
    if slug in DASHBOARD_ROLES or slug == "admin78":
        raise HTTPException(409, f"'{slug}' collides with a built-in role")
    mods = _clean_modules(body.modules)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cur.execute(
                "INSERT INTO dashboard_roles_test (slug, name, modules, active) "
                "VALUES (%s, %s, %s::jsonb, %s) RETURNING slug, name, modules, active",
                (slug, name, json.dumps(mods), bool(body.active if body.active is not None else True)),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"Role '{slug}' already exists")
        row = cur.fetchone()
        conn.commit()
    return dict(row)


@app.put("/v1/dashboard/roles/{slug}")
def dashboard_update_role(slug: str, body: RoleIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    mods = _clean_modules(body.modules)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE dashboard_roles_test SET name = COALESCE(NULLIF(%s,''), name), "
            "modules = %s::jsonb, active = %s, updated_at = NOW() WHERE slug = %s "
            "RETURNING slug, name, modules, active",
            ((body.name or '').strip(), json.dumps(mods),
             bool(body.active if body.active is not None else True), slug),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Role not found")
        conn.commit()
    return dict(row)


@app.delete("/v1/dashboard/roles/{slug}")
def dashboard_delete_role(slug: str, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM cart_users_test WHERE role = %s", (slug,))
        n = cur.fetchone()[0]
        if n:
            raise HTTPException(409, f"{n} account(s) still use this role — reassign or delete them first")
        cur.execute("DELETE FROM dashboard_roles_test WHERE slug = %s", (slug,))
        conn.commit()
    return {"ok": True}


@app.post("/v1/dashboard/login", response_model=DashboardLoginOut)
def dashboard_login(body: DashboardLoginIn, request: Request):
    """Authenticate a dashboard user (admin78 / owner / franchise_owner) and issue
    a session token. cart-only accounts are rejected."""
    _login_rate_limit(f"{body.username}|{request.client.host if request.client else '?'}")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        user = _authenticate_credentials(cur, body.username, body.password)
        crole = _custom_role(cur, user["role"])
        if user["role"] not in DASHBOARD_ROLES and not (crole and crole.get("active")):
            raise HTTPException(403, "This account cannot access the dashboard")
        if demo_seed.is_demo_username(user["username"]):
            # Perpetual freshness: shift the demo dataset forward if real "today"
            # has moved past the last time anyone opened it. No scheduler needed.
            demo_seed.roll_forward_if_stale(cur)
        token = "cs_" + secrets.token_urlsafe(32)
        cur.execute(
            "INSERT INTO cart_sessions_test (token, user_id) VALUES (%s, %s)",
            (token, user["id"]),
        )
        scope = _scope_locations(cur, user["id"], user["role"])
        tabs = _tabs_for(cur, user["role"], user.get("is_dev", False))
        conn.commit()
    return DashboardLoginOut(
        session_token=token,
        username=user["username"],
        role=user["role"],
        role_name=crole["name"] if crole else None,
        modules=_clean_modules(crole.get("modules")) if crole else {},
        scope_all=user["role"] in FULL_ACCESS_ROLES,
        scope=scope,
        tabs=tabs,
        server_flags=_load_server_flags(),
    )


@app.get("/v1/dashboard/me", response_model=DashboardLoginOut)
def dashboard_me(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if demo_seed.is_demo_username(caller["username"]):
            demo_seed.roll_forward_if_stale(cur)
            conn.commit()
        scope = _scope_locations(cur, caller["user_id"], caller["role"])
        tabs = _tabs_for(cur, caller["role"], caller.get("is_dev", False))
        crole = _custom_role(cur, caller["role"])
    return DashboardLoginOut(
        session_token="",
        username=caller["username"],
        role=caller["role"],
        role_name=crole["name"] if crole else None,
        modules=_clean_modules(crole.get("modules")) if crole else {},
        scope_all=caller["role"] in FULL_ACCESS_ROLES,
        scope=scope,
        tabs=tabs,
        server_flags=_load_server_flags(),
    )


class AssistantAskIn(BaseModel):
    question: str

@app.get("/v1/dashboard/assistant/info")
def dashboard_assistant_info(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Lightweight info for the Assistant UI (the 'as of' date for the disclaimer)."""
    return {"as_of": assistant.as_of_iso(), "as_of_label": assistant.as_of_label()}

@app.post("/v1/dashboard/assistant/ask")
def dashboard_assistant_ask(body: AssistantAskIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """NL question → guarded read-only SQL (Gemini) → table + spoken answer.
    POC: full-access roles only (owner/admin78), PLUS the demo accounts (the
    demo FOs are franchise_owner-scoped but the assistant should work in every
    demo tab). Franchise scoping in general needs RLS/views on the read-only
    role before it can be exposed cross-tenant safely."""
    is_demo = demo_seed.is_demo_username(caller["username"])
    if caller["role"] not in FULL_ACCESS_ROLES and not is_demo:
        raise HTTPException(403, "The assistant is currently available to owner/admin accounts only.")
    try:
        # Demo FO: scope to its own dev-realm carts (never None — it must never
        # see the rest of the world). Full-access roles (incl. the demo owner):
        # unrestricted.
        allowed_ids = caller["allowed_ids"] if is_demo else None
        return assistant.answer_question(body.question, allowed_ids)
    except assistant.GuardError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Assistant error: {str(e).splitlines()[0]}")


@app.get("/v1/dashboard/tab-access")
def dashboard_get_tab_access(caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        return {"tabs": TOGGLEABLE_TABS, "audiences": TAB_AUDIENCES, "access": _tab_access(cur)}


class TabAccessIn(BaseModel):
    access: Dict[str, Dict[str, bool]]

@app.post("/v1/dashboard/tab-access")
def dashboard_set_tab_access(body: TabAccessIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    clean = {}
    for t in TOGGLEABLE_TABS:
        cell = body.access.get(t) or {}
        clean[t] = {a: bool(cell.get(a, True)) for a in TAB_AUDIENCES}
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO system_flags_test (key, value, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
            (_TAB_ACCESS_FLAG, json.dumps(clean)),
        )
        conn.commit()
    return {"ok": True, "access": clean}


@app.get("/v1/dashboard/locations", response_model=List[ScopeLocationOut])
def dashboard_locations(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    allowed = caller["allowed_ids"]
    cols = "id, name, state, city, area, is_dev, is_demo, lat, lng, map_active"
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if allowed is None:
            # admin78 (unscoped) — demo carts belong to the demo accounts only,
            # never to admin, so they're excluded from EVERY admin tab at source.
            cur.execute(
                f"SELECT {cols} FROM locations_test WHERE NOT is_demo ORDER BY is_dev, state, city, area"
            )
        else:
            if not allowed:
                return []
            cur.execute(
                f"SELECT {cols} FROM locations_test WHERE id = ANY(%s) ORDER BY state, city, area",
                (allowed,),
            )
        return [dict(r) for r in cur.fetchall()]


class LocationMapIn(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    map_active: bool = True

@app.post("/v1/dashboard/locations/{loc_id}/map", response_model=ScopeLocationOut)
def dashboard_set_location_map(
    loc_id: int, body: LocationMapIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)
):
    """Admin-only: set a cart's map coordinates + visibility. lat/lng null clears them."""
    lat, lng = body.lat, body.lng
    if (lat is None) != (lng is None):
        raise HTTPException(400, "Provide both latitude and longitude, or neither")
    if lat is not None and (not -90 <= lat <= 90 or not -180 <= lng <= 180):
        raise HTTPException(400, "Coordinates out of range")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE locations_test SET lat = %s, lng = %s, map_active = %s WHERE id = %s "
            "RETURNING id, name, state, city, area, is_dev, lat, lng, map_active",
            (lat, lng, body.map_active, loc_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Location not found")
        conn.commit()
    return dict(row)


@app.get("/v1/dashboard/item-sales")
def dashboard_item_sales(
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    location_id: Optional[int] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Item + count sold over a date (range), scoped to the caller's carts.
    No price/cost — a stripped sales view for limited roles (grant the
    'item_sales' module). Aggregates qty from each order's items JSONB."""
    if caller["role"] not in DASHBOARD_ROLES and not _has_module(caller, "item_sales", "r"):
        raise HTTPException(403, "Your role has no access to item sales")
    allowed = caller["allowed_ids"]
    where = ["1=1"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return {"from": from_date, "to": to_date, "items": []}
        where.append("o.location_id = ANY(%s)")
        params.append(allowed)
    if location_id:
        if allowed is not None and location_id not in allowed:
            raise HTTPException(403, "Location is outside your scope")
        where.append("o.location_id = %s")
        params.append(location_id)
    if from_date:
        where.append("o.ist_date >= %s")
        params.append(from_date)
    if to_date:
        where.append("o.ist_date <= %s")
        params.append(to_date)
    where_sql = " AND ".join(where)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            SELECT it->>'menu_item_id' AS menu_item_id,
                   COALESCE(MAX(m.name), MAX(it->>'name')) AS name,
                   COALESCE(SUM((it->>'qty')::numeric), 0) AS qty
            FROM orders_test o
            CROSS JOIN LATERAL jsonb_array_elements(o.items) it
            LEFT JOIN menu_prices_test m ON m.menu_item_id = it->>'menu_item_id'
            WHERE {where_sql}
            GROUP BY 1
            ORDER BY qty DESC, name
        """, params)
        rows = [{"menu_item_id": r["menu_item_id"], "name": r["name"], "qty": float(r["qty"])}
                for r in cur.fetchall()]
    return {"from": from_date, "to": to_date, "items": rows}


@app.get("/v1/dashboard/orders")
def dashboard_orders(
    location_id: Optional[int] = None,
    location_ids: Optional[str] = None,   # CSV of cart ids (State/City selection)
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    limit: int = 200,
    before_ts: Optional[str] = None,   # keyset cursor: created_at of last row seen
    before_id: Optional[str] = None,   # keyset cursor: id of last row seen
    qr: Optional[str] = None,          # UPI-QR key filter ('__cash__' = cash orders)
    prod: bool = True, dev: bool = True, demo: bool = False,   # admin realm toggle (demo excluded by default)
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    if limit > MAX_ORDERS_LIMIT:
        limit = MAX_ORDERS_LIMIT
    if limit < 1:
        limit = 1
    allowed = caller["allowed_ids"]

    where = ["1=1"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return []
        where.append("o.location_id = ANY(%s)")
        params.append(allowed)
    elif not (prod and dev and demo):
        # admin (unscoped) narrowing by realm — filtered server-side so the
        # excluded realms' rows are never even sent over the wire. Default
        # prod=dev=demo=True is a no-op (today's unfiltered behavior).
        where.append(
            "o.location_id IN (SELECT id FROM locations_test WHERE "
            "(is_dev = FALSE AND %s) OR (is_dev = TRUE AND is_demo = FALSE AND %s) "
            "OR (is_dev = TRUE AND is_demo = TRUE AND %s))"
        )
        params.extend([prod, dev, demo])
    if location_id:
        # a scoped user may only narrow *within* their own scope
        if allowed is not None and location_id not in allowed:
            raise HTTPException(403, "Location is outside your scope")
        where.append("o.location_id = %s")
        params.append(location_id)
    if location_ids:
        # multi-cart narrowing (State/City selection → all its carts). Intersect
        # with the caller's scope so it can only ever narrow, never widen.
        ids = [int(x) for x in location_ids.split(",") if x.strip().lstrip("-").isdigit()]
        if allowed is not None:
            ids = [i for i in ids if i in set(allowed)]
        if not ids:
            return []
        where.append("o.location_id = ANY(%s)")
        params.append(ids)
    if from_date:
        where.append("o.ist_date >= %s")
        params.append(from_date)
    if to_date:
        where.append("o.ist_date <= %s")
        params.append(to_date)
    if qr == "__cash__":
        where.append("o.cash_amount > 0")
    elif qr:
        where.append("o.upi_amount > 0 AND COALESCE(NULLIF(o.qr_nickname, ''), RIGHT(o.qr_id, 6), 'unknown') = %s")
        params.append(qr)
    # Keyset pagination: fetch the page strictly "older" than the cursor. Ordered
    # by (created_at, id) so there are no skips or duplicates across pages, which
    # lets the client pull an entire date range in batches with no row cap.
    if before_ts and before_id:
        where.append("(o.created_at, o.id) < (%s, %s)")
        params.extend([before_ts, before_id])
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            SELECT
                o.id, o.location_id, o.created_at, o.ist_date,
                o.items, o.total, o.payment_method,
                o.qr_id, o.qr_nickname,
                o.discount_pct,
                o.cash_amount, o.upi_amount, o.subtotal, o.contact,
                o.payment_txn_id, o.upi_verification,
                l.name  AS location_name,
                l.state AS location_state,
                l.city  AS location_city,
                l.area  AS location_area
            FROM orders_test o
            LEFT JOIN locations_test l ON l.id = o.location_id
            WHERE {where_sql}
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT %s
        """, params + [limit])
        return [dict(r) for r in cur.fetchall()]


@app.get("/v1/dashboard/sales/global")
def dashboard_sales_global(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """All-time totals + per-location breakdown, restricted to the caller's scope."""
    allowed = caller["allowed_ids"]
    scope_sql = ""
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return {"global": {"order_count": 0, "revenue": 0, "cash_revenue": 0,
                               "upi_revenue": 0, "cash_orders": 0, "upi_orders": 0},
                    "by_location": []}
        scope_sql = "WHERE location_id = ANY(%s)"
        params = [allowed]

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            SELECT
                COUNT(*) AS order_count,
                COALESCE(SUM(total), 0) AS revenue,
                COALESCE(SUM(cash_amount), 0) AS cash_revenue,
                COALESCE(SUM(upi_amount),  0) AS upi_revenue,
                COUNT(*) FILTER (WHERE cash_amount > 0) AS cash_orders,
                COUNT(*) FILTER (WHERE upi_amount  > 0) AS upi_orders
            FROM orders_test {scope_sql}
        """, params)
        global_row = dict(cur.fetchone())

        loc_where = "WHERE l.id = ANY(%s)" if allowed is not None else ""
        cur.execute(f"""
            SELECT
                l.id   AS location_id,
                l.name AS location_name,
                COUNT(o.id) AS order_count,
                COALESCE(SUM(o.total), 0) AS revenue
            FROM locations_test l
            LEFT JOIN orders_test o ON o.location_id = l.id
            {loc_where}
            GROUP BY l.id, l.name
            ORDER BY revenue DESC NULLS LAST
        """, params)
        by_location = [dict(r) for r in cur.fetchall()]

    return {"global": global_row, "by_location": by_location}


@app.get("/v1/dashboard/sales/summary")
def dashboard_sales_summary(
    range: str = "today",
    location_id: Optional[int] = None,
    location_ids: Optional[str] = None,   # CSV of cart ids (State/City selection)
    qr: Optional[str] = None,
    prod: bool = True, dev: bool = True, demo: bool = False,   # admin realm toggle
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Sales-tab summary (cards, trend, per-location, top-item, QR list) computed
    from the daily rollups (+ today live) instead of downloading every order.
    Scope/realm resolved here to a concrete list of location ids; the heavy
    lifting is in sales_agg.summary()."""
    if range not in ("today", "yesterday", "week", "month", "all"):
        raise HTTPException(400, "invalid range")
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if allowed is not None:
            scope_ids = list(allowed)
        else:
            # admin — realm-filtered, demo always excluded (mirrors realmLocIds)
            cur.execute(
                "SELECT id FROM locations_test WHERE (is_dev = FALSE AND %s) "
                "OR (is_dev = TRUE AND is_demo = FALSE AND %s)",
                (prod, dev),
            )
            scope_ids = [r["id"] for r in cur.fetchall()]
        # Narrow to the picked cart(s) — single id or a State/City list — always
        # intersected with scope so it can only narrow, never widen.
        narrow = None
        if location_id is not None:
            narrow = {location_id}
        elif location_ids:
            narrow = {int(x) for x in location_ids.split(",") if x.strip().lstrip("-").isdigit()}
        if narrow is not None:
            scope_ids = [i for i in scope_ids if i in narrow]
        result = sales_agg.summary(cur, scope_ids, range, qr or None)
        conn.commit()   # persist any self-heal rollups sales_agg did for the window
        return result


@app.post("/v1/dashboard/users", response_model=DashboardUserOut)
def dashboard_create_user(
    body: CreateDashboardUserIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """admin78 creates owner, franchise_owner, cart_owner, inventory_manager, or
    any custom role. Custom roles (and franchise/cart_owner) are location-scoped
    and require at least one mapped cart."""
    role = body.role
    username = body.username.strip()
    if not username or not body.password:
        raise HTTPException(400, "username and password are required")
    _validate_password(body.password)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        fixed = role in ({"owner", IM_ROLE} | FRANCHISE_LIKE_ROLES)
        custom = (not fixed) and _is_custom_role(cur, role)
        if not fixed and not custom:
            raise HTTPException(400, "Unknown role — pick a built-in role or an existing custom role")
        # franchise/cart_owner AND every custom role are per-account location-scoped.
        scoped = (role in FRANCHISE_LIKE_ROLES) or custom
        if scoped and not body.location_ids:
            raise HTTPException(400, f"A {role} needs at least one mapped cart/location")
        if body.location_ids:
            cur.execute("SELECT id FROM locations_test WHERE id = ANY(%s)", (body.location_ids,))
            found = {r["id"] for r in cur.fetchall()}
            missing = [i for i in body.location_ids if i not in found]
            if missing:
                raise HTTPException(400, f"Unknown location_ids: {missing}")
        try:
            cur.execute(
                """
                INSERT INTO cart_users_test (username, password_hash, location_id, role, expiry_date, is_dev)
                VALUES (%s, crypt(%s, gen_salt('bf')), NULL, %s, %s, %s)
                RETURNING id, username, role, active,
                          expiry_date::text AS expiry_date, created_at::text AS created_at
                """,
                (username, body.password, role, body.expiry_date, body.is_dev),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, "Username already exists")
        new = cur.fetchone()
        if scoped:
            for lid in body.location_ids:
                cur.execute(
                    "INSERT INTO dashboard_user_scope_test (user_id, location_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (new["id"], lid),
                )
        scope = _scope_locations(cur, new["id"], role)
        conn.commit()

    return DashboardUserOut(
        id=new["id"], username=new["username"], role=new["role"],
        active=new["active"], expiry_date=new["expiry_date"],
        created_at=new["created_at"], scope=scope,
    )


@app.get("/v1/dashboard/users", response_model=List[DashboardUserOut])
def dashboard_list_users(caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT id, username, role, active,
                   expiry_date::text AS expiry_date, created_at::text AS created_at, is_dev
            FROM cart_users_test
            WHERE role IN ('owner', 'franchise_owner', 'cart_owner', 'inventory_manager')
               OR role IN (SELECT slug FROM dashboard_roles_test)
            ORDER BY role, username
            """
        )
        users = [dict(r) for r in cur.fetchall()]
        for u in users:
            u["scope"] = _scope_locations(cur, u["id"], u["role"])
    return users


@app.post("/v1/dashboard/users/{user_id}/scope")
def dashboard_set_scope(
    user_id: int,
    body: SetScopeIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT role FROM cart_users_test WHERE id = %s", (user_id,))
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "User not found")
        if r["role"] not in FRANCHISE_LIKE_ROLES and not _is_custom_role(cur, r["role"]):
            raise HTTPException(400, "Scope only applies to franchise_owner/cart_owner or custom-role accounts")
        if not body.location_ids:
            raise HTTPException(400, f"A {r['role']} needs at least one mapped location")
        cur.execute("SELECT id FROM locations_test WHERE id = ANY(%s)", (body.location_ids,))
        found = {row["id"] for row in cur.fetchall()}
        missing = [i for i in body.location_ids if i not in found]
        if missing:
            raise HTTPException(400, f"Unknown location_ids: {missing}")
        cur.execute("DELETE FROM dashboard_user_scope_test WHERE user_id = %s", (user_id,))
        for lid in body.location_ids:
            cur.execute(
                "INSERT INTO dashboard_user_scope_test (user_id, location_id) "
                "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (user_id, lid),
            )
        scope = _scope_locations(cur, user_id, r["role"])
        conn.commit()
    return {"user_id": user_id, "scope": [s.model_dump() for s in scope]}


_ASSIGNABLE_ROLES = {"owner", IM_ROLE} | FRANCHISE_LIKE_ROLES   # admin78 excluded — not self-service


class ChangeRoleIn(BaseModel):
    role: str
    # Optional: replace the account's location scope in the same call. If
    # omitted, existing dashboard_user_scope_test rows are left EXACTLY as they
    # are — this is what makes demoting a franchise_owner to cart_owner (or
    # promoting back) a no-op on their data: same id, same username/password,
    # same scope, only the role label (and therefore which tabs they see) changes.
    location_ids: Optional[List[int]] = None


@app.post("/v1/dashboard/users/{user_id}/role")
def dashboard_change_role(
    user_id: int,
    body: ChangeRoleIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Change an existing account's role in place. Only the role column moves —
    id, username, password_hash and (unless location_ids is explicitly passed)
    scope are untouched. This is the whole point: an admin can move an account
    between franchise_owner and cart_owner (or any other role) whenever they
    like, purely to control tab visibility, without disrupting that account's
    data or forcing a recreate."""
    role = body.role
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        custom = _is_custom_role(cur, role)
        if role not in _ASSIGNABLE_ROLES and not custom:
            raise HTTPException(400, f"role must be one of {sorted(_ASSIGNABLE_ROLES)} or a custom role")
        scoped = (role in FRANCHISE_LIKE_ROLES) or custom
        cur.execute("SELECT id, role FROM cart_users_test WHERE id = %s", (user_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Account not found")
        if row["role"] == "admin78":
            raise HTTPException(400, "The admin account's role can't be changed here")
        cur.execute("UPDATE cart_users_test SET role = %s WHERE id = %s", (role, user_id))
        if body.location_ids is not None:
            if scoped and not body.location_ids:
                raise HTTPException(400, f"A {role} needs at least one mapped location")
            cur.execute("SELECT id FROM locations_test WHERE id = ANY(%s)", (body.location_ids,))
            found = {r["id"] for r in cur.fetchall()}
            missing = [i for i in body.location_ids if i not in found]
            if missing:
                raise HTTPException(400, f"Unknown location_ids: {missing}")
            cur.execute("DELETE FROM dashboard_user_scope_test WHERE user_id = %s", (user_id,))
            for lid in body.location_ids:
                cur.execute(
                    "INSERT INTO dashboard_user_scope_test (user_id, location_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (user_id, lid),
                )
        scope = _scope_locations(cur, user_id, role)
        conn.commit()
    return {"ok": True, "user_id": user_id, "role": role, "scope": [s.model_dump() for s in scope]}


def _slug(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum()) or "cart"


@app.post("/v1/dashboard/locations", response_model=CreateLocationOut)
def dashboard_create_location(
    body: CreateLocationIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Create a new State > City > Area location and its POS cart login in one step.
    Idempotent on (state, city, area): if the area already exists, returns it and
    does NOT mint a second cart."""
    state = body.state.strip()
    city = body.city.strip()
    area = body.area.strip()
    if not (state and city and area):
        raise HTTPException(400, "state, city and area are all required")
    if body.cart_password:
        _validate_password(body.cart_password)   # auto-generated ones are already strong

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, name, state, city, area FROM locations_test "
            "WHERE state = %s AND city = %s AND area = %s",
            (state, city, area),
        )
        existing = cur.fetchone()
        if existing:
            return CreateLocationOut(location=ScopeLocationOut(**existing), created=False)

        cur.execute("SELECT id FROM shops_test ORDER BY id LIMIT 1")
        shop = cur.fetchone()
        if not shop:
            raise HTTPException(500, "No shop configured")

        name = f"{city} > {area}"
        try:
            cur.execute(
                "INSERT INTO locations_test (shop_id, name, state, city, area, is_dev) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, name, state, city, area",
                (shop["id"], name, state, city, area, body.is_dev),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"A location named '{name}' already exists")
        loc = cur.fetchone()

        cart_username = (body.cart_username or _slug(area)).strip()
        cart_password = body.cart_password or secrets.token_urlsafe(9)
        cur.execute("SELECT 1 FROM cart_users_test WHERE username = %s", (cart_username,))
        if cur.fetchone():
            cart_username = f"{cart_username}{loc['id']}"   # keep it unique
        cur.execute(
            "INSERT INTO cart_users_test (username, password_hash, location_id, role, is_dev) "
            "VALUES (%s, crypt(%s, gen_salt('bf')), %s, 'cart', %s)",
            (cart_username, cart_password, loc["id"], body.is_dev),
        )
        conn.commit()

    return CreateLocationOut(
        location=ScopeLocationOut(**loc),
        created=True,
        cart_username=cart_username,
        cart_password=cart_password,
    )


# ─── Menu prices / costs ──────────────────────────────────────────
@app.get("/v1/dashboard/menu", response_model=List[MenuItemOut])
def dashboard_menu(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT menu_item_id, name, price, cost, item_cost, category, active, "
            "bg, text_color AS text, sort_order, assignable FROM menu_prices_test "
            "ORDER BY active DESC, sort_order, category, name"
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/menu", response_model=MenuItemOut)
def dashboard_create_menu(
    body: MenuItemCreateIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    item_id = body.menu_item_id.strip()
    name = body.name.strip()
    if not item_id or not name:
        raise HTTPException(400, "menu_item_id and name are required")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cur.execute(
                "INSERT INTO menu_prices_test (menu_item_id, name, price, cost, category, active, bg, text_color, sort_order, assignable) "
                "VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s, COALESCE(%s, 0), COALESCE(%s, FALSE)) "
                "RETURNING menu_item_id, name, price, cost, item_cost, category, active, bg, text_color AS text, sort_order, assignable",
                (item_id, name, body.price, body.cost, body.category, body.bg, body.text, body.sort_order, body.assignable),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"Menu item '{item_id}' already exists")
        row = cur.fetchone()
        cur.execute(
            "INSERT INTO menu_price_history_test (menu_item_id, price, cost, effective_from) "
            "VALUES (%s, %s, %s, NULL)",
            (item_id, body.price, body.cost),
        )
        conn.commit()
    return dict(row)


def _recompute_menu_current(cur, item_id):
    """Set menu_prices_test snapshot to the price/cost effective as of NOW,
    from the separate price- and cost-history tables. The `id DESC` tiebreak
    makes this agree with profits.js priceAt when two versions share an
    effective_from (e.g. two NULL baselines) — the newest row wins on both sides."""
    cur.execute(
        """
        UPDATE menu_prices_test m SET price = v.price, updated_at = NOW()
        FROM (
          SELECT price FROM menu_price_history_test
          WHERE menu_item_id = %s AND (effective_from IS NULL OR effective_from <= NOW())
          ORDER BY effective_from DESC NULLS LAST, id DESC LIMIT 1
        ) v
        WHERE m.menu_item_id = %s
        """,
        (item_id, item_id),
    )
    cur.execute(
        """
        UPDATE menu_prices_test m SET cost = v.cost, updated_at = NOW()
        FROM (
          SELECT cost FROM menu_cost_history_test
          WHERE menu_item_id = %s AND (effective_from IS NULL OR effective_from <= NOW())
          ORDER BY effective_from DESC NULLS LAST, id DESC LIMIT 1
        ) v
        WHERE m.menu_item_id = %s
        """,
        (item_id, item_id),
    )


@app.put("/v1/dashboard/menu/{item_id}", response_model=MenuItemOut)
def dashboard_update_menu(
    item_id: str,
    body: MenuItemUpdateIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE menu_prices_test SET price = %s, cost = %s, "
            "name = COALESCE(NULLIF(%s, ''), name), "
            "category = COALESCE(%s, category), "
            "bg = COALESCE(%s, bg), text_color = COALESCE(%s, text_color), "
            "sort_order = COALESCE(%s, sort_order), assignable = COALESCE(%s, assignable), updated_at = NOW() "
            "WHERE menu_item_id = %s "
            "RETURNING menu_item_id, name, price, cost, item_cost, category, active, bg, text_color AS text, sort_order, assignable",
            (body.price, body.cost, (body.name or '').strip(), body.category,
             body.bg, body.text, body.sort_order, body.assignable, item_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Menu item not found")
        conn.commit()
    return dict(row)


@app.post("/v1/dashboard/menu/{item_id}/active", response_model=MenuItemOut)
def dashboard_set_menu_active(
    item_id: str,
    body: MenuActiveIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Soft-delete / restore a menu item. Inactive = hidden from the cart menu
    (once the cart fetches dynamically) but kept for history."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE menu_prices_test SET active = %s WHERE menu_item_id = %s "
            "RETURNING menu_item_id, name, price, cost, item_cost, category, active, bg, text_color AS text, sort_order, assignable",
            (body.active, item_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Menu item not found")
        conn.commit()
    return dict(row)


# ─── Menu PRICE history (display + forward scheduling; no past edits) ─
def _price_date_error(effective_from: Optional[str]) -> Optional[str]:
    """Return an error string if a price effective_from is missing/invalid/past,
    else None. Shared by the single-version endpoint and the bulk editor."""
    if not effective_from:
        return "Price change needs an effective date/time (no 'from beginning')"
    try:
        when = datetime.fromisoformat(effective_from.replace("Z", "+00:00"))
    except ValueError:
        return "Invalid effective_from"
    now = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if when < now - timedelta(minutes=1):
        return "Price changes can't be back-dated — use cost history for retroactive edits"
    return None


def _reject_past(effective_from: Optional[str]):
    err = _price_date_error(effective_from)
    if err:
        raise HTTPException(400, err)


@app.get("/v1/dashboard/menu/history")
def dashboard_menu_history(
    item_id: Optional[str] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Price versions (menu display + scheduling)."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        base = ("SELECT id, menu_item_id, price, effective_from::text AS effective_from "
                "FROM menu_price_history_test")
        if item_id:
            cur.execute(base + " WHERE menu_item_id = %s ORDER BY effective_from ASC NULLS FIRST, id ASC", (item_id,))
        else:
            cur.execute(base + " ORDER BY menu_item_id, effective_from ASC NULLS FIRST, id ASC")
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/menu/{item_id}/price")
def dashboard_add_price_version(
    item_id: str,
    body: PriceVersionIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    _reject_past(body.effective_from)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (item_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Menu item not found")
        cur.execute(
            "INSERT INTO menu_price_history_test (menu_item_id, price, effective_from) "
            "VALUES (%s, %s, %s) RETURNING id",
            (item_id, body.price, body.effective_from),
        )
        vid = cur.fetchone()["id"]
        _recompute_menu_current(cur, item_id)
        conn.commit()
    return {"ok": True, "id": vid}


@app.put("/v1/dashboard/menu/price/{version_id}")
def dashboard_update_price_version(
    version_id: int,
    body: PriceVersionIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT effective_from FROM menu_price_history_test WHERE id = %s", (version_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Price version not found")
        # baseline (NULL) may be edited in place; dated versions must stay future
        if body.effective_from:
            _reject_past(body.effective_from)
        cur.execute(
            "UPDATE menu_price_history_test SET price=%s, effective_from=%s "
            "WHERE id=%s RETURNING menu_item_id",
            (body.price, body.effective_from, version_id),
        )
        r = cur.fetchone()
        _recompute_menu_current(cur, r["menu_item_id"])
        conn.commit()
    return {"ok": True}


@app.delete("/v1/dashboard/menu/price/{version_id}")
def dashboard_delete_price_version(
    version_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT menu_item_id FROM menu_price_history_test WHERE id = %s", (version_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Price version not found")
        item_id = row["menu_item_id"]
        cur.execute("SELECT COUNT(*) AS n FROM menu_price_history_test WHERE menu_item_id = %s", (item_id,))
        if cur.fetchone()["n"] <= 1:
            raise HTTPException(400, "Cannot delete the only price version; edit it instead")
        cur.execute("DELETE FROM menu_price_history_test WHERE id = %s", (version_id,))
        _recompute_menu_current(cur, item_id)
        conn.commit()
    return {"ok": True}


# ─── Menu COST history (profit-critical; bidirectional edits) ─────
def _insert_cost_version(cur, item_id, cost, effective_from):
    """Insert a cost version and return its id. A NULL effective_from is a
    'from beginning' RESET: it first drops ALL prior cost versions for the item,
    collapsing history to this single baseline. This guarantees there's never
    more than one NULL baseline (which previously made the menu snapshot and
    Profits disagree on ties) and matches the expectation that a from-beginning
    cost supersedes the old ones."""
    if effective_from is None:
        cur.execute("DELETE FROM menu_cost_history_test WHERE menu_item_id = %s", (item_id,))
    cur.execute(
        "INSERT INTO menu_cost_history_test (menu_item_id, cost, effective_from) "
        "VALUES (%s, %s, %s) RETURNING id",
        (item_id, cost, effective_from),
    )
    return cur.fetchone()["id"]


@app.get("/v1/dashboard/menu/cost-history")
def dashboard_cost_history(
    item_id: Optional[str] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Cost versions. Resolved per order by effective_from for profit."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        base = ("SELECT id, menu_item_id, cost, effective_from::text AS effective_from "
                "FROM menu_cost_history_test")
        if item_id:
            cur.execute(base + " WHERE menu_item_id = %s ORDER BY effective_from ASC NULLS FIRST, id ASC", (item_id,))
        else:
            cur.execute(base + " ORDER BY menu_item_id, effective_from ASC NULLS FIRST, id ASC")
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/menu/{item_id}/cost")
def dashboard_add_cost_version(
    item_id: str,
    body: CostVersionIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (item_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Menu item not found")
        vid = _insert_cost_version(cur, item_id, body.cost, body.effective_from or None)
        _recompute_menu_current(cur, item_id)
        conn.commit()
    return {"ok": True, "id": vid}


@app.put("/v1/dashboard/menu/cost/{version_id}")
def dashboard_update_cost_version(
    version_id: int,
    body: CostVersionIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE menu_cost_history_test SET cost=%s, effective_from=%s "
            "WHERE id=%s RETURNING menu_item_id",
            (body.cost, body.effective_from or None, version_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Cost version not found")
        _recompute_menu_current(cur, row["menu_item_id"])
        conn.commit()
    return {"ok": True}


@app.delete("/v1/dashboard/menu/cost/{version_id}")
def dashboard_delete_cost_version(
    version_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT menu_item_id FROM menu_cost_history_test WHERE id = %s", (version_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Cost version not found")
        item_id = row["menu_item_id"]
        cur.execute("SELECT COUNT(*) AS n FROM menu_cost_history_test WHERE menu_item_id = %s", (item_id,))
        if cur.fetchone()["n"] <= 1:
            raise HTTPException(400, "Cannot delete the only cost version; edit it instead")
        cur.execute("DELETE FROM menu_cost_history_test WHERE id = %s", (version_id,))
        _recompute_menu_current(cur, item_id)
        conn.commit()
    return {"ok": True}


# ─── Per-location (city-level) cost overrides ──────────────────────────────
class CostOverrideIn(BaseModel):
    menu_item_id: str
    city: str
    cost: float
    effective_from: Optional[str] = None      # NULL/absent = from the beginning


@app.get("/v1/dashboard/menu/cost-overrides")
def dashboard_list_cost_overrides(_: Dict[str, Any] = Depends(require_dashboard_session)):
    """All cost overrides + their location's city — feeds the client profit
    engine (resolve by order.location_id) and the Menu city-cost editor."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT o.menu_item_id, o.location_id, o.cost, o.effective_from::text AS effective_from, "
            "l.city, l.name AS location_name "
            "FROM menu_cost_overrides_test o JOIN locations_test l ON l.id = o.location_id "
            "ORDER BY o.menu_item_id, l.city"
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/menu/cost-override")
def dashboard_set_cost_override(body: CostOverrideIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Set a city-wide cost override for an item: writes one row per cart in the
    city (effective_from NULL = from the beginning). Delete-when-equal: if the
    cost matches the item's base cost, the override is removed instead."""
    city = (body.city or "").strip()
    if not city:
        raise HTTPException(400, "city is required")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT cost FROM menu_prices_test WHERE menu_item_id = %s", (body.menu_item_id,))
        base = cur.fetchone()
        if not base:
            raise HTTPException(404, "Menu item not found")
        base_cost = float(base["cost"]) if base["cost"] is not None else None
        cur.execute("SELECT id FROM locations_test WHERE city = %s", (city,))
        loc_ids = [r["id"] for r in cur.fetchall()]
        if not loc_ids:
            raise HTTPException(404, f"No carts found in city '{city}'")
        same_as_base = (base_cost is not None and float(body.cost) == base_cost)
        n = 0
        for lid in loc_ids:
            # Replace any existing override for this (item, location).
            cur.execute("DELETE FROM menu_cost_overrides_test WHERE menu_item_id = %s AND location_id = %s",
                        (body.menu_item_id, lid))
            if not same_as_base:
                cur.execute(
                    "INSERT INTO menu_cost_overrides_test (menu_item_id, location_id, cost, effective_from) "
                    "VALUES (%s, %s, %s, %s)",
                    (body.menu_item_id, lid, body.cost, body.effective_from),
                )
                n += 1
        conn.commit()
    return {"ok": True, "city": city, "carts": len(loc_ids), "overrides_written": n,
            "removed_equal_to_base": same_as_base}


@app.delete("/v1/dashboard/menu/cost-override")
def dashboard_delete_cost_override(menu_item_id: str, city: str,
                                   _: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Clear a city's override for an item (revert those carts to base cost)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM menu_cost_overrides_test WHERE menu_item_id = %s AND location_id IN "
            "(SELECT id FROM locations_test WHERE city = %s)",
            (menu_item_id, city),
        )
        n = cur.rowcount
        conn.commit()
    return {"ok": True, "removed": n}


# ─── Bulk menu editor: many CRUD edits in ONE transaction ─────────
class BulkMenuOp(BaseModel):
    type: str                               # menu_update|price_add|price_update|price_delete|cost_add|cost_update|cost_delete|recipe_set
    item_id: Optional[str] = None
    version_id: Optional[int] = None
    price: Optional[float] = None
    cost: Optional[float] = None
    name: Optional[str] = None
    category: Optional[str] = None
    effective_from: Optional[str] = None
    lines: Optional[List[RecipeLineIn]] = None   # recipe_set: full ingredient+packaging line set (empty = clear)


class BulkMenuEditIn(BaseModel):
    ops: List[BulkMenuOp] = Field(default_factory=list)


_BULK_OP_TYPES = {"menu_update", "price_add", "price_update", "price_delete",
                  "cost_add", "cost_update", "cost_delete", "recipe_set"}


def _validate_bulk_op(i: int, op: BulkMenuOp) -> Optional[str]:
    """Pure (no-DB) validation so ALL client mistakes come back at once."""
    if op.type not in _BULK_OP_TYPES:
        return f"row {i}: unknown edit type '{op.type}'"
    if op.type == "menu_update" and not op.item_id:
        return f"row {i}: menu_update needs item_id"
    if op.type == "price_add":
        if not op.item_id or op.price is None:
            return f"row {i}: price_add needs item_id and price"
        e = _price_date_error(op.effective_from)
        if e:
            return f"row {i} ({op.item_id}): {e}"
    if op.type == "price_update":
        if not op.version_id or op.price is None:
            return f"row {i}: price_update needs version_id and price"
        if op.effective_from:   # baseline (null) may stay null; a dated version must be future
            e = _price_date_error(op.effective_from)
            if e:
                return f"row {i}: {e}"
    if op.type == "cost_add" and not op.item_id:
        return f"row {i}: cost_add needs item_id"
    if op.type == "recipe_set" and not (op.item_id or op.category):
        return f"row {i}: recipe_set needs item_id or category"
    if op.type in ("price_update", "price_delete", "cost_update", "cost_delete") and not op.version_id:
        return f"row {i}: {op.type} needs version_id"
    return None


@app.post("/v1/dashboard/menu/bulk-edit")
def dashboard_menu_bulk_edit(
    body: BulkMenuEditIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Apply many menu/price/cost edits atomically. Either every op commits or
    none does (single transaction), so the client can safely cache the staged
    batch and retry on failure. Price versions stay future-only; cost is
    bidirectional. Returns the item_ids whose current snapshot was recomputed."""
    if not body.ops:
        raise HTTPException(400, "No changes to save")
    # admin78 may do everything. 'owner' may edit RECIPES only (Recipes tab) —
    # never prices / costs / menu CRUD. Everyone else is blocked.
    if caller["role"] != "admin78":
        if caller["role"] != "owner":
            raise HTTPException(403, "Not permitted to edit the menu")
        if any(op.type != "recipe_set" for op in body.ops):
            raise HTTPException(403, "Owners may only edit recipes here, not prices or menu items")

    # Pass 1 — pure validation, collect ALL errors so the UI can highlight rows.
    errors = [e for i, op in enumerate(body.ops) if (e := _validate_bulk_op(i, op))]
    if errors:
        raise HTTPException(400, "; ".join(errors))

    touched: set = set()
    recipe_touched: set = set()   # menu items whose recipe changed → recompute item_cost
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for i, op in enumerate(body.ops):
            if op.type == "menu_update":
                cur.execute(
                    "UPDATE menu_prices_test SET name = COALESCE(NULLIF(%s,''), name), "
                    "category = COALESCE(%s, category), updated_at = NOW() WHERE menu_item_id = %s",
                    ((op.name or ''), op.category, op.item_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, f"row {i}: menu item '{op.item_id}' not found")
            elif op.type == "price_add":
                cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (op.item_id,))
                if not cur.fetchone():
                    raise HTTPException(404, f"row {i}: menu item '{op.item_id}' not found")
                cur.execute("INSERT INTO menu_price_history_test (menu_item_id, price, effective_from) VALUES (%s,%s,%s)",
                            (op.item_id, op.price, op.effective_from))
                touched.add(op.item_id)
            elif op.type == "price_update":
                cur.execute("UPDATE menu_price_history_test SET price=%s, effective_from=%s WHERE id=%s RETURNING menu_item_id",
                            (op.price, op.effective_from, op.version_id))
                r = cur.fetchone()
                if not r:
                    raise HTTPException(404, f"row {i}: price version {op.version_id} not found")
                touched.add(r["menu_item_id"])
            elif op.type == "price_delete":
                cur.execute("SELECT menu_item_id FROM menu_price_history_test WHERE id=%s", (op.version_id,))
                r = cur.fetchone()
                if not r:
                    raise HTTPException(404, f"row {i}: price version {op.version_id} not found")
                cur.execute("SELECT COUNT(*) AS n FROM menu_price_history_test WHERE menu_item_id=%s", (r["menu_item_id"],))
                if cur.fetchone()["n"] <= 1:
                    raise HTTPException(400, f"row {i}: cannot delete the only price version for {r['menu_item_id']}")
                cur.execute("DELETE FROM menu_price_history_test WHERE id=%s", (op.version_id,))
                touched.add(r["menu_item_id"])
            elif op.type == "cost_add":
                cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (op.item_id,))
                if not cur.fetchone():
                    raise HTTPException(404, f"row {i}: menu item '{op.item_id}' not found")
                _insert_cost_version(cur, op.item_id, op.cost, op.effective_from or None)
                touched.add(op.item_id)
            elif op.type == "cost_update":
                cur.execute("UPDATE menu_cost_history_test SET cost=%s, effective_from=%s WHERE id=%s RETURNING menu_item_id",
                            (op.cost, op.effective_from or None, op.version_id))
                r = cur.fetchone()
                if not r:
                    raise HTTPException(404, f"row {i}: cost version {op.version_id} not found")
                touched.add(r["menu_item_id"])
            elif op.type == "cost_delete":
                cur.execute("SELECT menu_item_id FROM menu_cost_history_test WHERE id=%s", (op.version_id,))
                r = cur.fetchone()
                if not r:
                    raise HTTPException(404, f"row {i}: cost version {op.version_id} not found")
                cur.execute("SELECT COUNT(*) AS n FROM menu_cost_history_test WHERE menu_item_id=%s", (r["menu_item_id"],))
                if cur.fetchone()["n"] <= 1:
                    raise HTTPException(400, f"row {i}: cannot delete the only cost version for {r['menu_item_id']}")
                cur.execute("DELETE FROM menu_cost_history_test WHERE id=%s", (op.version_id,))
                touched.add(r["menu_item_id"])
            elif op.type == "recipe_set":
                # Target: an explicit item_id, or every active item in a category
                # (category-wide bulk). lines=[] clears the recipe.
                if op.item_id:
                    targets = [op.item_id]
                else:
                    cur.execute("SELECT menu_item_id FROM menu_prices_test "
                                "WHERE lower(category) = lower(%s) AND active = TRUE", (op.category,))
                    targets = [r["menu_item_id"] for r in cur.fetchall()]
                lines = op.lines or []
                for mid in targets:
                    cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (mid,))
                    if not cur.fetchone():
                        raise HTTPException(404, f"row {i}: menu item '{mid}' not found")
                    cur.execute("DELETE FROM recipes_test WHERE menu_item_id = %s", (mid,))
                    for ln in lines:
                        if ln.qty <= 0:
                            raise HTTPException(400, f"row {i}: recipe qty must be > 0")
                        cur.execute(
                            "INSERT INTO recipes_test (menu_item_id, ingredient_id, qty, recipe_unit, to_stock_factor) "
                            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (menu_item_id, ingredient_id) DO UPDATE "
                            "SET qty=EXCLUDED.qty, recipe_unit=EXCLUDED.recipe_unit, to_stock_factor=EXCLUDED.to_stock_factor",
                            (mid, ln.ingredient_id, ln.qty, (ln.recipe_unit or "").strip() or "count", ln.to_stock_factor),
                        )
                    recipe_touched.add(mid)

        for item_id in touched:
            _recompute_menu_current(cur, item_id)
        for mid in recipe_touched:
            _recompute_item_cost(cur, mid)
        conn.commit()
    return {"ok": True, "applied": len(body.ops),
            "recomputed": sorted(touched), "recipes_set": sorted(recipe_touched)}
@app.get("/v1/dashboard/ingredients", response_model=List[IngredientOut])
def dashboard_ingredients(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, stock_unit, stock_key, active, category, purchase_unit, pack_size, waste_pct, code, unit_cost FROM ingredients_test ORDER BY category, active DESC, name")
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/ingredients", response_model=IngredientOut)
def dashboard_create_ingredient(
    body: IngredientIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    name = body.name.strip()
    unit = body.stock_unit.strip()
    if not name or not unit:
        raise HTTPException(400, "name and stock_unit are required")
    category = (body.category or "consumable").strip().lower()
    if category not in ("consumable", "packaging"):
        raise HTTPException(400, "category must be 'consumable' or 'packaging'")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cur.execute(
                "INSERT INTO ingredients_test (name, stock_unit, stock_key, active, category, purchase_unit, pack_size, waste_pct) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id, name, stock_unit, stock_key, active, category, purchase_unit, pack_size, waste_pct",
                (name, unit, body.stock_key or None, body.active, category,
                 (body.purchase_unit or None), body.pack_size or 1, body.waste_pct),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"Ingredient '{name}' already exists")
        row = cur.fetchone()
        conn.commit()
    return dict(row)


# Canonical Layer-B ingredient seed for dynamic inventory. Real consumables the
# recipes decrement (NOT menu-item SKUs). Tuple:
#   (stock_key, name, stock_unit, category, purchase_unit, pack_size)
#   stock_unit    = base unit recipes consume (mL, g, pcs)
#   purchase_unit = orderable pack franchise allocates in (L, kg, pack)
#   pack_size     = base units per ONE purchase unit (1 L pack = 1000 mL)
# pack_size for L/kg is the fixed 1000 conversion; packaging pack_size is a
# placeholder 1 until the client confirms how many pcs per pack they buy.
SEED_INGREDIENTS = [
    # ── Consumables (from ingredients_mapping.md) ──
    ("instant_coffee",   "Instant Coffee",         "g",    "consumable", "kg", 1000),
    ("milk",             "Milk",                   "mL",   "consumable", "L",  1000),
    ("ice",              "Ice",                    "g",    "consumable", "kg", 1000),
    ("sugar_syrup",      "Sugar Syrup",            "mL",   "consumable", "L",  1000),
    ("vanilla_syrup",    "Vanilla Syrup",          "mL",   "consumable", "L",  1000),
    ("hazelnut_syrup",   "Hazelnut Syrup",         "mL",   "consumable", "L",  1000),
    ("chocolate_syrup",  "Chocolate Syrup",        "mL",   "consumable", "L",  1000),
    ("condensed_milk",   "Condensed Milk",         "mL",   "consumable", "L",  1000),
    ("cinnamon_powder",  "Cinnamon Powder",        "g",    "consumable", "kg", 1000),
    ("orange_juice",     "Orange Juice",           "mL",   "consumable", "L",  1000),
    ("coconut_water",    "Coconut Water",          "mL",   "consumable", "L",  1000),
    ("filter_decoction", "Filter Coffee Decoction","mL",   "consumable", "L",  1000),
    # ── Packaging items (pack_size = pcs per pack; client to confirm) ──
    ("cup_big",     "Big Cup",     "pcs",  "packaging", "pack", 1),
    ("cup_small",   "Small Cup",   "pcs",  "packaging", "pack", 1),
    ("straw",       "Straw",       "pcs",  "packaging", "pack", 1),
    ("tissue",      "Tissue",      "pcs",  "packaging", "pack", 1),
    ("gloves",      "Gloves",      "pair", "packaging", "box",  1),
    ("dessert_box", "Dessert Box", "pcs",  "packaging", "pack", 1),
]

@app.post("/v1/dashboard/ingredients/seed")
def dashboard_seed_ingredients(caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Bulk-create the canonical Layer-B ingredients (consumables + packaging).
    Idempotent: skips any whose stock_key or name already exists."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT stock_key FROM ingredients_test WHERE stock_key IS NOT NULL")
        have = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT lower(name) FROM ingredients_test")
        have_names = {r[0] for r in cur.fetchall()}
        added = 0
        for key, name, unit, category, purchase_unit, pack_size in SEED_INGREDIENTS:
            if key in have or name.lower() in have_names:
                continue
            cur.execute(
                "INSERT INTO ingredients_test (name, stock_unit, stock_key, active, category, purchase_unit, pack_size) "
                "VALUES (%s, %s, %s, TRUE, %s, %s, %s) ON CONFLICT (name) DO NOTHING",
                (name, unit, key, category, purchase_unit, pack_size),
            )
            added += 1
        conn.commit()
    return {"ok": True, "added": added}


@app.put("/v1/dashboard/ingredients/{ing_id}", response_model=IngredientOut)
def dashboard_update_ingredient(
    ing_id: int,
    body: IngredientIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    name = body.name.strip()
    unit = body.stock_unit.strip()
    if not name or not unit:
        raise HTTPException(400, "name and stock_unit are required")
    category = (body.category or "consumable").strip().lower()
    if category not in ("consumable", "packaging"):
        raise HTTPException(400, "category must be 'consumable' or 'packaging'")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cur.execute(
                "UPDATE ingredients_test SET name=%s, stock_unit=%s, stock_key=%s, active=%s, "
                "category=%s, purchase_unit=%s, pack_size=%s, waste_pct=%s "
                "WHERE id=%s "
                "RETURNING id, name, stock_unit, stock_key, active, category, purchase_unit, pack_size, waste_pct",
                (name, unit, body.stock_key or None, body.active, category,
                 (body.purchase_unit or None), body.pack_size or 1, body.waste_pct, ing_id),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"Ingredient '{name}' already exists")
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Ingredient not found")
        conn.commit()
    return dict(row)


@app.delete("/v1/dashboard/ingredients/{ing_id}")
def dashboard_delete_ingredient(
    ing_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM ingredients_test WHERE id = %s RETURNING id", (ing_id,))  # cascades recipes
        if not cur.fetchone():
            raise HTTPException(404, "Ingredient not found")
        conn.commit()
    return {"ok": True, "deleted_ingredient_id": ing_id}


@app.post("/v1/dashboard/inventory/backfill")
def dashboard_inventory_backfill(
    force: bool = False,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Replay historical orders through recipes to build 'sale' ledger rows.
    Default: only fills orders not yet decremented (idempotent). force=true wipes
    all sale rows and rebuilds — use after recipe changes to re-cost history."""
    with get_conn() as conn:
        cur = conn.cursor()
        if force:
            cur.execute("DELETE FROM stock_ledger_test WHERE kind = 'sale'")
        cur.execute("SELECT id, location_id, items, created_at FROM orders_test ORDER BY created_at")
        rows = cur.fetchall()
        processed = 0
        for oid, loc, items, ts in rows:
            items_list = items if isinstance(items, list) else (json.loads(items) if items else [])
            if _decrement_stock_for_order(cur, oid, loc, items_list, ts):
                processed += 1
        conn.commit()
    return {"ok": True, "orders_scanned": len(rows), "orders_with_usage": processed, "forced": force}


DEFAULT_INV_CONFIG = {"waste_pct_default": 10, "rate_window_days": 7, "cover_days": 7, "safety_pct": 20, "lead_days": 1}


def _inventory_config() -> Dict[str, Any]:
    """Global forecast config from the inventory_config flag, merged over defaults."""
    cfg = dict(DEFAULT_INV_CONFIG)
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT value FROM system_flags_test WHERE key = 'inventory_config'")
            row = cur.fetchone()
            if row and isinstance(row[0], dict):
                for k in cfg:
                    if k in row[0] and row[0][k] is not None:
                        cfg[k] = row[0][k]
    except Exception:
        pass
    return cfg


def _compute_stock_rows(cur, loc_ids: List[int], locs: Dict[int, Any], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Per-cart × ingredient stock + forecast rows. Shared by the stock endpoint
    and the digest. `locs` maps location_id → a dict with name/state/city/area
    (is_dev optional). Ingredients never stocked and never used at a cart are
    skipped to declutter."""
    window = int(cfg["rate_window_days"]) or 7
    horizon = float(cfg["cover_days"]) + float(cfg["lead_days"])
    safety = float(cfg["safety_pct"]) / 100.0
    waste_default = float(cfg["waste_pct_default"])

    cur.execute("SELECT id, name, stock_unit, purchase_unit, pack_size, category, waste_pct "
                "FROM ingredients_test WHERE active = TRUE ORDER BY category, name")
    ings = {r["id"]: r for r in cur.fetchall()}

    cur.execute("SELECT location_id, ingredient_id, COALESCE(SUM(delta), 0) AS stock "
                "FROM stock_ledger_test WHERE location_id = ANY(%s) GROUP BY 1, 2", (loc_ids,))
    stock = {(r["location_id"], r["ingredient_id"]): float(r["stock"]) for r in cur.fetchall()}

    cur.execute("SELECT location_id, ingredient_id, COALESCE(SUM(-delta), 0) AS used "
                "FROM stock_ledger_test WHERE kind = 'sale' AND location_id = ANY(%s) "
                "AND ts >= NOW() - make_interval(days => %s) GROUP BY 1, 2", (loc_ids, window))
    used = {(r["location_id"], r["ingredient_id"]): float(r["used"]) for r in cur.fetchall()}

    from_date = (datetime.fromisoformat(_ist_today_date()).date() - timedelta(days=window - 1)).isoformat()
    cur.execute("SELECT location_id, COUNT(DISTINCT ist_date) AS days FROM orders_test "
                "WHERE location_id = ANY(%s) AND ist_date >= %s GROUP BY 1", (loc_ids, from_date))
    op_days = {r["location_id"]: int(r["days"]) for r in cur.fetchall()}

    rows: List[Dict[str, Any]] = []
    for lid, loc in locs.items():
        days = op_days.get(lid, 0)
        for ing_id, ing in ings.items():
            cur_stock = stock.get((lid, ing_id), 0.0)
            u = used.get((lid, ing_id), 0.0)
            if cur_stock == 0 and u == 0:
                continue
            per_day = (u / days) if days > 0 else 0.0
            waste = float(ing["waste_pct"]) if ing["waste_pct"] is not None else waste_default
            eff_per_day = per_day * (1 + waste / 100.0)
            days_left = (cur_stock / eff_per_day) if eff_per_day > 0 else None
            pack_size = float(ing["pack_size"] or 1) or 1
            need = eff_per_day * horizon * (1 + safety)
            reorder_units = max(0.0, need - cur_stock)
            reorder_packs = math.ceil(reorder_units / pack_size) if reorder_units > 0 else 0
            rows.append({
                "location_id": lid, "location_name": loc.get("name"),
                "state": loc.get("state"), "city": loc.get("city"), "area": loc.get("area"),
                "is_dev": loc.get("is_dev", False), "is_demo": loc.get("is_demo", False),
                "ingredient_id": ing_id, "name": ing["name"], "category": ing["category"],
                "stock_unit": ing["stock_unit"], "purchase_unit": ing["purchase_unit"] or ing["stock_unit"],
                "pack_size": pack_size, "waste_pct": waste,
                "current_stock": round(cur_stock, 2), "per_day": round(per_day, 3),
                "operating_days": days,
                "days_left": (round(days_left, 1) if days_left is not None else None),
                "reorder_units": round(reorder_units, 2), "reorder_packs": reorder_packs,
            })
    return rows


@app.get("/v1/dashboard/inventory/stock")
def dashboard_inventory_stock(
    location_id: Optional[int] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Per-cart × ingredient live stock (= SUM of ledger deltas) + forecast:
    consumption rate over the config window ÷ operating cart-days, waste-adjusted
    days-left, and reorder quantity rounded UP to whole purchase-units (packs).
    Scoped to the caller; admin sees all realms (client filters dev/prod)."""
    allowed = caller["allowed_ids"]
    cfg = _inventory_config()

    loc_where = ["1=1"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return {"config": cfg, "rows": []}
        loc_where.append("id = ANY(%s)"); params.append(allowed)
    if location_id:
        if allowed is not None and location_id not in allowed:
            raise HTTPException(403, "Location is outside your scope")
        loc_where.append("id = %s"); params.append(location_id)
    loc_sql = " AND ".join(loc_where)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"SELECT id, name, state, city, area, is_dev, is_demo FROM locations_test WHERE {loc_sql}", params)
        locs = {r["id"]: r for r in cur.fetchall()}
        if not locs:
            return {"config": cfg, "rows": []}
        rows = _compute_stock_rows(cur, list(locs.keys()), locs, cfg)
    return {"config": cfg, "rows": rows}


class AllocationLineIn(BaseModel):
    ingredient_id: int
    qty: float = 0                      # count of packs (× pack.base_qty or pack_size); floats ok
    pack_id: Optional[int] = None       # if set: base delta = qty × pack.base_qty, cost = qty × pack.price
    base_qty: Optional[float] = None    # raw base-unit override (bypasses pack/pack_size); cost = base_qty × unit_cost


class AllocationIn(BaseModel):
    location_id: Optional[int] = None            # single cart (back-compat)
    location_ids: Optional[List[int]] = None     # bulk: allocate the same lines to many carts
    lines: List[AllocationLineIn] = Field(default_factory=list)
    note: Optional[str] = None


@app.post("/v1/dashboard/inventory/allocate")
def dashboard_inventory_allocate(
    body: AllocationIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Append allocation movements to one or many carts. A line resolves its base
    (stock-unit) delta three ways, in priority order: an explicit base_qty; a
    pack_id (qty × pack.base_qty, ₹ = qty × pack.price); or the legacy pack_size
    (qty packs × pack_size, ₹ = base × unit_cost). Append-only — no edit-back.
    Returns the total allocated ₹ (a later change books this as an expense)."""
    allowed = caller["allowed_ids"]
    targets = body.location_ids if body.location_ids else ([body.location_id] if body.location_id else [])
    targets = [t for t in targets if t]
    if not targets:
        raise HTTPException(400, "No cart selected")
    if allowed is not None:
        for t in targets:
            if t not in allowed:
                raise HTTPException(403, "A selected location is outside your scope")

    ids = list({l.ingredient_id for l in body.lines})
    if not ids:
        raise HTTPException(400, "No lines entered")
    pack_ids = list({l.pack_id for l in body.lines if l.pack_id})
    batch = "alloc_" + secrets.token_hex(6)
    added = 0
    total_cost = 0.0
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, pack_size, unit_cost FROM ingredients_test WHERE id = ANY(%s) AND active = TRUE", (ids,))
        ings = {r["id"]: r for r in cur.fetchall()}
        packmap = {}
        if pack_ids:
            cur.execute("SELECT id, ingredient_id, base_qty, price FROM ingredient_packs_test WHERE id = ANY(%s)", (pack_ids,))
            packmap = {r["id"]: r for r in cur.fetchall()}

        def resolve(line):
            """→ (base_units, cost) or None to skip."""
            ing = ings.get(line.ingredient_id)
            if not ing:
                return None
            uc = float(ing["unit_cost"]) if ing["unit_cost"] is not None else 0.0
            if line.base_qty is not None and float(line.base_qty) > 0:
                b = float(line.base_qty)
                return b, b * uc
            if not line.qty or float(line.qty) <= 0:
                return None
            q = float(line.qty)
            if line.pack_id and line.pack_id in packmap and packmap[line.pack_id]["ingredient_id"] == line.ingredient_id:
                p = packmap[line.pack_id]
                return q * float(p["base_qty"]), q * float(p["price"])
            b = q * float(ing["pack_size"] or 1)
            return b, b * uc

        for loc in targets:
            for line in body.lines:
                res = resolve(line)
                if not res:
                    continue
                base_units, cost = res
                cur.execute(
                    "INSERT INTO stock_ledger_test (location_id, ingredient_id, delta, kind, ref, note, created_by) "
                    "VALUES (%s, %s, %s, 'allocation', %s, %s, %s)",
                    (loc, line.ingredient_id, base_units, batch, body.note, caller["username"]),
                )
                added += 1
                total_cost += cost
        conn.commit()
    return {"ok": True, "batch": batch, "lines_added": added,
            "carts": len(targets), "total_cost": round(total_cost, 2)}


class CountLineIn(BaseModel):
    ingredient_id: int
    counted_qty: float                  # actual on-hand, in stock (base) units


class CountIn(BaseModel):
    location_id: int
    lines: List[CountLineIn] = Field(default_factory=list)
    note: Optional[str] = None


@app.post("/v1/dashboard/inventory/count")
def dashboard_inventory_count(
    body: CountIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Physical count: re-base a cart's stock to the counted on-hand. Records the
    variance (counted − computed = waste/theft/recipe error) for audit and injects
    a 'count_adjust' ledger row so SUM(delta) equals the count afterwards. Only the
    lines sent are re-based; consumption rate (sale rows) is untouched."""
    allowed = caller["allowed_ids"]
    if allowed is not None and body.location_id not in allowed:
        raise HTTPException(403, "Location is outside your scope")
    ids = [l.ingredient_id for l in body.lines]
    if not ids:
        raise HTTPException(400, "No counts entered")
    recorded = 0
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT ingredient_id, COALESCE(SUM(delta), 0) AS s FROM stock_ledger_test "
                    "WHERE location_id = %s AND ingredient_id = ANY(%s) GROUP BY 1",
                    (body.location_id, ids))
        computed = {r["ingredient_id"]: float(r["s"]) for r in cur.fetchall()}
        cur.execute("SELECT id FROM ingredients_test WHERE id = ANY(%s) AND active = TRUE", (ids,))
        valid = {r["id"] for r in cur.fetchall()}
        for line in body.lines:
            if line.ingredient_id not in valid:
                continue
            comp = computed.get(line.ingredient_id, 0.0)
            counted = float(line.counted_qty)
            variance = counted - comp
            cur.execute(
                "INSERT INTO stock_counts_test (location_id, ingredient_id, counted_qty, computed_qty, variance, created_by, note) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (body.location_id, line.ingredient_id, counted, comp, variance, caller["username"], body.note),
            )
            if abs(variance) > 1e-9:
                cur.execute(
                    "INSERT INTO stock_ledger_test (location_id, ingredient_id, delta, kind, ref, note, created_by) "
                    "VALUES (%s, %s, %s, 'count_adjust', %s, %s, %s)",
                    (body.location_id, line.ingredient_id, variance, "count", body.note, caller["username"]),
                )
            recorded += 1
        conn.commit()
    return {"ok": True, "counts_recorded": recorded}


# ─── Variance / red-flag engine ───────────────────────────────────
# Compares theoretical closing (OS + AS − usage) against the CM's counted CS,
# per cart per ingredient per IST day, and classifies packet-aware bands. See
# the VARIANCE block in schema.sql. Everything here is computed on read from
# source tables — no cron, no persisted balances, so it can never double-count.
VARIANCE_WINDOW_DAYS = 7          # trailing window for the micro-shrinkage signal
SHRINKAGE_PACK_FRACTION = 0.30    # forgiven waste > 30% of a pack over the window → flag


def _classify_variance(v: float, csize: float, tau: float) -> str:
    """v = theoretical − actual (positive = shortfall). csize = pack base_qty."""
    if abs(v) <= tau:
        return "GREEN"
    if v < 0:
        return "SURPLUS"                     # counted MORE than expected → recipe error, not theft
    if v <= csize + tau:
        return "WASTE"                       # one uncounted/discarded open pack + minor waste
    return "ALARM"                           # a whole extra pack short → theft/loss


def _variance_meta(cur, is_dev: bool) -> Dict[int, Dict[str, Any]]:
    """Per-ingredient metadata: name, unit, category, Csize (default pack base_qty,
    else largest active pack), τ (explicit override else 10% of Csize), has_recipe."""
    cur.execute(
        "SELECT id, name, stock_unit, category, variance_tolerance_base "
        "FROM ingredients_test WHERE active = TRUE AND is_dev = %s", (is_dev,))
    meta = {}
    for r in cur.fetchall():
        meta[r["id"]] = {
            "name": r["name"], "stock_unit": r["stock_unit"], "category": r["category"],
            "tol_override": None if r["variance_tolerance_base"] is None else float(r["variance_tolerance_base"]),
            "csize": 0.0, "has_recipe": False,
        }
    if not meta:
        return meta
    ids = list(meta.keys())
    # Csize: prefer the default pack, else the largest active pack.
    cur.execute("SELECT ingredient_id, base_qty, is_default FROM ingredient_packs_test "
                "WHERE active = TRUE AND ingredient_id = ANY(%s)", (ids,))
    for r in cur.fetchall():
        m = meta.get(r["ingredient_id"])
        if m is None:
            continue
        bq = float(r["base_qty"])
        if r["is_default"] or bq > m["csize"]:
            m["csize"] = bq
    cur.execute("SELECT DISTINCT ingredient_id FROM recipes_test WHERE ingredient_id = ANY(%s)", (ids,))
    for r in cur.fetchall():
        if r["ingredient_id"] in meta:
            meta[r["ingredient_id"]]["has_recipe"] = True
    return meta


def _tau_for(m: Dict[str, Any]) -> float:
    if m["tol_override"] is not None:
        return m["tol_override"]
    return round(0.10 * m["csize"], 4)      # default: 10% of a pack (0 if no pack known)


def _compute_variance_cart(cur, cart_id: int, ist_date: str, meta: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One cart, one day. Pulls OS (prior day's CS) + AS (VERIFIED GRN) + theoretical
    usage (orders×recipes) + CS_actual (today's count) and classifies each ingredient.
    Also sums forgiven WASTE over the trailing VARIANCE_WINDOW_DAYS for the shrinkage
    signal. Rows whose CS isn't submitted yet come back band='AWAITING_CS'."""
    win_start = (datetime.fromisoformat(ist_date).date() - timedelta(days=VARIANCE_WINDOW_DAYS)).isoformat()
    yday = (datetime.fromisoformat(ist_date).date() - timedelta(days=1)).isoformat()

    # Daily CS/OS snapshots across [win_start .. ist_date] (one row per day).
    cur.execute("SELECT date::text AS d, items FROM inventory_days_test "
                "WHERE location_id = %s AND date BETWEEN %s AND %s", (cart_id, win_start, ist_date))
    days = {r["d"]: (r["items"] or {}) for r in cur.fetchall()}

    def cs_of(day: str, ing_id: int):
        v = (days.get(day, {}).get(str(ing_id)) or {}).get("closing")
        return None if v is None else float(v)

    # AS (VERIFIED GRN receipts) per day per ingredient across the window.
    cur.execute("SELECT ist_date::text AS d, ingredient_id, COALESCE(SUM(qty_received), 0) AS added "
                "FROM grn_ledger_test WHERE cart_id = %s AND status = 'VERIFIED' "
                "AND ist_date BETWEEN %s AND %s GROUP BY 1, 2", (cart_id, win_start, ist_date))
    as_map = {(r["d"], r["ingredient_id"]): float(r["added"]) for r in cur.fetchall()}

    # Theoretical usage (orders × recipes) per day per ingredient across the window.
    cur.execute(
        "SELECT o.ist_date::text AS d, r.ingredient_id, "
        "SUM((elem->>'qty')::numeric * r.qty * r.to_stock_factor) AS u "
        "FROM orders_test o CROSS JOIN LATERAL jsonb_array_elements(o.items) elem "
        "JOIN recipes_test r ON r.menu_item_id = elem->>'menu_item_id' "
        "WHERE o.location_id = %s AND o.ist_date BETWEEN %s AND %s "
        "AND elem->>'qty' ~ '^[0-9]+(\\.[0-9]+)?$' GROUP BY 1, 2",
        (cart_id, win_start, ist_date))
    use_map = {(r["d"], r["ingredient_id"]): float(r["u"]) for r in cur.fetchall()}

    window_days = [(datetime.fromisoformat(ist_date).date() - timedelta(days=n)).isoformat()
                   for n in range(VARIANCE_WINDOW_DAYS)]   # ist_date .. ist_date-6

    def day_variance(day: str, ing_id: int):
        """Returns (V, forgiven) for a day, or (None, 0) if that day's CS is missing."""
        cs = cs_of(day, ing_id)
        if cs is None:
            return None, 0.0
        prev = (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()
        os_val = cs_of(prev, ing_id) or 0.0
        added = as_map.get((day, ing_id), 0.0)
        usage = use_map.get((day, ing_id), 0.0)
        v = (os_val + added - usage) - cs
        m = meta[ing_id]
        forgiven = v if (0 < v <= m["csize"] + _tau_for(m)) else 0.0
        return v, forgiven

    rows = []
    for ing_id, m in meta.items():
        csize, tau = m["csize"], _tau_for(m)
        rolling = sum(day_variance(d, ing_id)[1] for d in window_days)
        shrink = csize > 0 and rolling > SHRINKAGE_PACK_FRACTION * csize

        cs = cs_of(ist_date, ing_id)
        if cs is None:
            rows.append({
                "ingredient_id": ing_id, "name": m["name"], "stock_unit": m["stock_unit"],
                "category": m["category"], "band": "AWAITING_CS", "mapped": m["has_recipe"],
                "opening": None, "added": None, "usage_theo": None, "cs_theo": None,
                "cs_actual": None, "variance": None, "csize": csize, "tolerance": tau,
                "forgiven_waste": 0.0, "rolling_forgiven": round(rolling, 4), "shrinkage": shrink,
            })
            continue
        os_val = cs_of(yday, ing_id) or 0.0
        added = as_map.get((ist_date, ing_id), 0.0)
        usage = use_map.get((ist_date, ing_id), 0.0)
        cs_theo = os_val + added - usage
        v = cs_theo - cs
        band = _classify_variance(v, csize, tau)
        rows.append({
            "ingredient_id": ing_id, "name": m["name"], "stock_unit": m["stock_unit"],
            "category": m["category"], "band": band, "mapped": m["has_recipe"],
            "opening": round(os_val, 4), "added": round(added, 4), "usage_theo": round(usage, 4),
            "cs_theo": round(cs_theo, 4), "cs_actual": round(cs, 4), "variance": round(v, 4),
            "csize": csize, "tolerance": tau,
            "forgiven_waste": round(v, 4) if band == "WASTE" else 0.0,
            "rolling_forgiven": round(rolling, 4), "shrinkage": shrink,
        })
    # Most actionable first: ALARM, then SURPLUS, then shrinkage, then the rest.
    order = {"ALARM": 0, "SURPLUS": 1, "WASTE": 2, "GREEN": 3, "AWAITING_CS": 4}
    rows.sort(key=lambda r: (order.get(r["band"], 5), 0 if r["shrinkage"] else 1, r["name"]))
    return rows


@app.get("/v1/dashboard/variance")
def dashboard_variance(
    date: Optional[str] = None,
    cart_id: Optional[int] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Red-flag report: theoretical-vs-counted variance per cart per ingredient for
    an IST day (default today). Scoped by the caller's allowed carts. Read-only."""
    _require_erp_v2()
    ist_date = date or _ist_today_date()
    is_dev = bool(caller.get("is_dev", False))
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        q = "SELECT id, name, city, area FROM locations_test WHERE is_dev = %s"
        params: List[Any] = [is_dev]
        if cart_id is not None:
            if allowed is not None and cart_id not in allowed:
                raise HTTPException(403, "Location is outside your scope")
            q += " AND id = %s"; params.append(cart_id)
        elif allowed is not None:
            q += " AND id = ANY(%s)"; params.append(allowed)
        q += " ORDER BY city, area, name"
        cur.execute(q, tuple(params))
        carts = cur.fetchall()
        meta = _variance_meta(cur, is_dev)

        cart_ids = [c["id"] for c in carts]
        acked = set()
        if cart_ids:
            cur.execute("SELECT cart_id, ingredient_id FROM variance_ack_test "
                        "WHERE ist_date = %s AND cart_id = ANY(%s)", (ist_date, cart_ids))
            acked = {(r["cart_id"], r["ingredient_id"]) for r in cur.fetchall()}

        out = []
        for c in carts:
            rows = _compute_variance_cart(cur, c["id"], ist_date, meta)
            for r in rows:
                r["acked"] = (c["id"], r["ingredient_id"]) in acked
            flags = sum(1 for r in rows if r["band"] in ("ALARM", "SURPLUS") and not r["acked"])
            out.append({
                "cart_id": c["id"],
                "cart_name": (" › ".join(x for x in (c["city"], c["area"]) if x) or c["name"]),
                "open_flags": flags, "rows": rows,
            })
    out.sort(key=lambda c: (-c["open_flags"], c["cart_name"]))
    return {"ist_date": ist_date, "carts": out}


class VarianceAckIn(BaseModel):
    cart_id: int
    ingredient_id: int
    ist_date: str
    band: str = ""
    variance_base: float = 0
    note: Optional[str] = None


@app.post("/v1/dashboard/variance/ack")
def dashboard_variance_ack(body: VarianceAckIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Mark a (cart, ingredient, day) flag reviewed so it leaves the open list.
    Audit-only — never changes the computed variance."""
    _require_erp_v2()
    allowed = caller["allowed_ids"]
    if allowed is not None and body.cart_id not in allowed:
        raise HTTPException(403, "Location is outside your scope")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "INSERT INTO variance_ack_test (cart_id, ingredient_id, ist_date, band, variance_base, acked_by, note) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (cart_id, ingredient_id, ist_date) DO UPDATE "
            "SET band = EXCLUDED.band, variance_base = EXCLUDED.variance_base, "
            "acked_by = EXCLUDED.acked_by, acked_at = NOW(), note = EXCLUDED.note",
            (body.cart_id, body.ingredient_id, body.ist_date, body.band, body.variance_base,
             caller["user_id"], body.note),
        )
        conn.commit()
    return {"ok": True}


# ─── Recipes (menu item → ingredient lines) ───────────────────────
@app.get("/v1/dashboard/recipes/{item_id}")
def dashboard_get_recipe(item_id: str, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT r.ingredient_id, r.qty, r.recipe_unit, r.to_stock_factor,
                   i.name AS ingredient_name, i.stock_unit
            FROM recipes_test r JOIN ingredients_test i ON i.id = r.ingredient_id
            WHERE r.menu_item_id = %s ORDER BY i.name
            """,
            (item_id,),
        )
        return [dict(r) for r in cur.fetchall()]


@app.put("/v1/dashboard/recipes/{item_id}")
def dashboard_set_recipe(
    item_id: str,
    body: RecipeSetIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Replace the full ingredient list for a menu item (applies to all locations)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM menu_prices_test WHERE menu_item_id = %s", (item_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Menu item not found")
        cur.execute("DELETE FROM recipes_test WHERE menu_item_id = %s", (item_id,))
        for ln in body.lines:
            if ln.qty <= 0:
                raise HTTPException(400, "Recipe qty must be > 0")
            cur.execute(
                "INSERT INTO recipes_test (menu_item_id, ingredient_id, qty, recipe_unit, to_stock_factor) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (menu_item_id, ingredient_id) DO UPDATE "
                "SET qty = EXCLUDED.qty, recipe_unit = EXCLUDED.recipe_unit, to_stock_factor = EXCLUDED.to_stock_factor",
                (item_id, ln.ingredient_id, ln.qty, ln.recipe_unit.strip(), ln.to_stock_factor),
            )
        conn.commit()
    return {"ok": True, "menu_item_id": item_id, "lines": len(body.lines)}


@app.get("/v1/dashboard/recipes")
def dashboard_all_recipes(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """All recipe lines joined with ingredient info — for client-side consumption math."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT r.menu_item_id, r.ingredient_id, r.qty, r.recipe_unit, r.to_stock_factor,
                   i.name AS ingredient_name, i.stock_unit, i.stock_key
            FROM recipes_test r JOIN ingredients_test i ON i.id = r.ingredient_id
            """
        )
        return [dict(r) for r in cur.fetchall()]


# ═══════════════════════════════════════════════════════════════════════
# INVENTORY PLATFORM — dynamic Ingredients / Packaging / Menu / Allocate
# ═══════════════════════════════════════════════════════════════════════
# See handovers/inventory_platform_spec.md. Every entity has a case-insensitive
# unique slug `code` (like the menu's s1/h1 ids); the server proposes the next
# free slug pulled from the DB and re-validates on save. Costs flow:
#   pack (price/base_qty) → ingredient.unit_cost → menu item_cost (COGS).

def _slugify_code(s: str) -> str:
    """name → lowercase [a-z0-9_] slug, e.g. 'Coffee Powder' → 'coffee_powder'."""
    slug = re.sub(r"[^a-z0-9]+", "_", (s or "").strip().lower()).strip("_")
    return slug or "item"


def _valid_code(s: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9_]+", s or ""))


def _propose_code_from(existing: Dict[str, Any], base: str) -> str:
    """Next free slug given the set/dict of codes already taken (case-insensitive
    keys). Appends _2, _3… on collision so it never repeats within a batch."""
    slug = _slugify_code(base)
    if slug not in existing:
        return slug
    n = 2
    while f"{slug}_{n}" in existing:
        n += 1
    return f"{slug}_{n}"


def _sync_unit_cost_from_default_pack(cur, ingredient_id: int):
    """Auto-set unit_cost = default-pack price / base_qty (₹ per base unit). Used
    for ingredients that don't carry an explicit unit_cost override; no-op if the
    ingredient has no active pack."""
    cur.execute(
        "SELECT price, base_qty FROM ingredient_packs_test "
        "WHERE ingredient_id = %s AND active = TRUE "
        "ORDER BY is_default DESC, id ASC LIMIT 1",
        (ingredient_id,),
    )
    row = cur.fetchone()
    if not row or not row["base_qty"] or float(row["base_qty"]) == 0:
        return
    uc = float(row["price"]) / float(row["base_qty"])
    cur.execute("UPDATE ingredients_test SET unit_cost = %s WHERE id = %s", (round(uc, 6), ingredient_id))


def _recompute_item_cost(cur, menu_item_id: str):
    """menu_prices_test.item_cost = Σ recipe lines (qty × to_stock_factor ×
    ingredient.unit_cost). NULL when the item has no recipe (bought desserts /
    sachets) so profit keeps using the manual `cost`. This is ADDITIVE — the old
    `cost` column is untouched until the client flips profit over to item_cost."""
    cur.execute(
        """
        SELECT COUNT(*) AS n,
               COALESCE(SUM(r.qty * r.to_stock_factor * COALESCE(i.unit_cost, 0)), 0) AS cogs
        FROM recipes_test r JOIN ingredients_test i ON i.id = r.ingredient_id
        WHERE r.menu_item_id = %s
        """,
        (menu_item_id,),
    )
    row = cur.fetchone()
    item_cost = None if not row or row["n"] == 0 else round(float(row["cogs"]), 2)
    cur.execute("UPDATE menu_prices_test SET item_cost = %s WHERE menu_item_id = %s", (item_cost, menu_item_id))
    return item_cost


@app.get("/v1/dashboard/inventory/ingredients")
def dashboard_inventory_ingredients(
    category: Optional[str] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Ingredients (or packaging) + their pack options — the view + edit source
    for the Inventory platform. `codes` lists every slug in use so the client can
    propose a fresh, non-colliding default for new rows; the server re-validates
    on save."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # Realm-scoped: the caller only sees their own realm's catalog (dev vs prod).
        where = ["is_dev = %s"]
        params: List[Any] = [bool(caller.get("is_dev", False))]
        if category:
            where.append("category = %s")
            params.append(category.strip().lower())
        cur.execute(
            "SELECT id, code, name, stock_unit, stock_key, active, category, "
            "purchase_unit, pack_size, waste_pct, unit_cost FROM ingredients_test "
            "WHERE " + " AND ".join(where) + " ORDER BY category, active DESC, name",
            params,
        )
        rows = [dict(r) for r in cur.fetchall()]
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            r["packs"] = []
        if by_id:
            cur.execute(
                "SELECT id, ingredient_id, label, base_qty, price, is_default, active "
                "FROM ingredient_packs_test WHERE ingredient_id = ANY(%s) "
                "ORDER BY is_default DESC, id",
                (list(by_id.keys()),),
            )
            for p in cur.fetchall():
                if p["ingredient_id"] in by_id:
                    by_id[p["ingredient_id"]]["packs"].append(dict(p))
        cur.execute("SELECT lower(code) AS c FROM ingredients_test WHERE code IS NOT NULL AND is_dev = %s",
                    (bool(caller.get("is_dev", False)),))
        codes = sorted({r["c"] for r in cur.fetchall()})
    return {"rows": rows, "codes": codes}


class InvBulkOp(BaseModel):
    type: str                                  # ingredient_upsert|ingredient_delete|pack_upsert|pack_delete
    # ── ingredient fields ──
    id: Optional[int] = None                   # present → update; absent → insert
    ref: Optional[str] = None                  # client temp key so new packs can link a new ingredient
    code: Optional[str] = None                 # editable slug; auto-proposed if blank on insert
    name: Optional[str] = None
    category: Optional[str] = None
    stock_unit: Optional[str] = None
    stock_key: Optional[str] = None
    unit_cost: Optional[float] = None          # explicit ₹/base-unit override; blank = auto from default pack
    purchase_unit: Optional[str] = None
    pack_size: Optional[float] = None
    waste_pct: Optional[float] = None
    active: Optional[bool] = None
    # ── pack fields ──
    pack_id: Optional[int] = None              # present → update; absent → insert
    ingredient_id: Optional[int] = None        # existing ingredient this pack belongs to
    ingredient_ref: Optional[str] = None       # …or a ref to an ingredient upserted in this batch
    label: Optional[str] = None
    base_qty: Optional[float] = None           # in the ingredient's base unit (already resolved from kg/L)
    price: Optional[float] = None
    is_default: Optional[bool] = None


class InvBulkIn(BaseModel):
    ops: List[InvBulkOp] = Field(default_factory=list)


@app.post("/v1/dashboard/inventory/ingredients/bulk")
def dashboard_inventory_ingredients_bulk(
    body: InvBulkIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Apply many ingredient/pack edits atomically (one transaction). Op types:
    ingredient_upsert | ingredient_delete | pack_upsert | pack_delete. New
    ingredients carry a client `ref`; a pack references `ingredient_ref` to link
    to an ingredient created in the SAME batch. unit_cost auto-derives from the
    default pack unless an explicit unit_cost is supplied. item_cost is recomputed
    for every menu item whose recipe uses a touched ingredient. Never trusts the
    client — slug charset + uniqueness re-checked here before commit."""
    # admin78 always allowed. The IM may edit the catalog too, but ONLY while the
    # 'auto_approve_im_edits' flag is on (default ON); when off, IM edits need
    # owner/admin approval — routing is a follow-up, for now they're blocked.
    role = caller["role"]
    if role in ("admin78", "owner"):
        pass
    elif role == IM_ROLE:
        if not bool(_load_server_flags().get("auto_approve_im_edits", True)):
            raise HTTPException(403, "IM catalog edits require approval (auto-approve is off)")
    else:
        raise HTTPException(403, "Not permitted to edit the inventory catalog")
    if not body.ops:
        raise HTTPException(400, "No changes to save")

    ref_to_id: Dict[str, int] = {}
    explicit_unit_cost: set = set()      # ingredient ids given a hand-set unit_cost this batch
    touched_ings: set = set()            # ingredient ids whose cost basis may have changed
    realm = bool(caller.get("is_dev", False))   # edits land in the caller's realm
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, lower(code) AS c FROM ingredients_test WHERE code IS NOT NULL AND is_dev = %s", (realm,))
        code_owner: Dict[str, int] = {r["c"]: r["id"] for r in cur.fetchall()}

        def claim_code(code: str, self_id: Optional[int]):
            owner = code_owner.get(code)
            if owner is not None and owner != self_id:
                raise HTTPException(409, f"Code '{code}' is already used by another item")
            code_owner[code] = self_id if self_id is not None else -1

        # ── Pass 1: ingredient upserts (so packs can resolve refs) ──
        for i, op in enumerate(body.ops):
            if op.type != "ingredient_upsert":
                continue
            name = (op.name or "").strip()
            if not name:
                raise HTTPException(400, f"row {i}: ingredient needs a name")
            unit = (op.stock_unit or "").strip() or "count"
            category = (op.category or "consumable").strip().lower()
            if category not in ("consumable", "packaging"):
                raise HTTPException(400, f"row {i}: category must be 'consumable' or 'packaging'")
            code = (op.code or "").strip().lower()
            if code and not _valid_code(code):
                raise HTTPException(400, f"row {i}: code must be lowercase letters, digits and underscore only")
            if not code and op.id is None:
                code = _propose_code_from(code_owner, name)
            pack_size = float(op.pack_size) if op.pack_size is not None else 1.0
            active = op.active if op.active is not None else True
            if op.id is None:
                claim_code(code, None)
                try:
                    cur.execute(
                        "INSERT INTO ingredients_test (name, stock_unit, stock_key, active, category, "
                        "purchase_unit, pack_size, waste_pct, code, unit_cost, is_dev) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                        (name, unit, (op.stock_key or None), active, category,
                         (op.purchase_unit or None), pack_size, op.waste_pct, code, op.unit_cost, realm),
                    )
                except psycopg2.errors.UniqueViolation:
                    raise HTTPException(409, f"row {i}: ingredient '{name}' or code '{code}' already exists")
                new_id = cur.fetchone()["id"]
                if op.ref:
                    ref_to_id[op.ref] = new_id
                if op.unit_cost is not None:
                    explicit_unit_cost.add(new_id)
                touched_ings.add(new_id)
            else:
                if code:
                    claim_code(code, op.id)
                try:
                    cur.execute(
                        "UPDATE ingredients_test SET name=%s, stock_unit=%s, stock_key=%s, active=%s, "
                        "category=%s, purchase_unit=%s, pack_size=%s, waste_pct=%s, "
                        "code=COALESCE(NULLIF(%s,''), code), unit_cost=%s WHERE id=%s RETURNING id",
                        (name, unit, (op.stock_key or None), active, category,
                         (op.purchase_unit or None), pack_size, op.waste_pct, code, op.unit_cost, op.id),
                    )
                except psycopg2.errors.UniqueViolation:
                    raise HTTPException(409, f"row {i}: name '{name}' or code '{code}' already exists")
                if not cur.fetchone():
                    raise HTTPException(404, f"row {i}: ingredient id {op.id} not found")
                if op.ref:
                    ref_to_id[op.ref] = op.id
                if op.unit_cost is not None:
                    explicit_unit_cost.add(op.id)
                touched_ings.add(op.id)

        def resolve_ing(op: InvBulkOp, i: int) -> int:
            if op.ingredient_id is not None:
                return op.ingredient_id
            if op.ingredient_ref is not None and op.ingredient_ref in ref_to_id:
                return ref_to_id[op.ingredient_ref]
            raise HTTPException(400, f"row {i}: pack has no valid ingredient reference")

        # ── Pass 2: pack upserts ──
        for i, op in enumerate(body.ops):
            if op.type != "pack_upsert":
                continue
            ing_id = resolve_ing(op, i)
            label = (op.label or "").strip()
            if not label:
                raise HTTPException(400, f"row {i}: pack needs a label")
            if op.base_qty is None or float(op.base_qty) <= 0:
                raise HTTPException(400, f"row {i}: pack base_qty must be > 0")
            if op.price is None or float(op.price) < 0:
                raise HTTPException(400, f"row {i}: pack price must be >= 0")
            is_default = bool(op.is_default)
            pack_active = op.active if op.active is not None else True
            if is_default:
                cur.execute("UPDATE ingredient_packs_test SET is_default=FALSE WHERE ingredient_id=%s", (ing_id,))
            if op.pack_id is None:
                cur.execute(
                    "INSERT INTO ingredient_packs_test (ingredient_id, label, base_qty, price, is_default, active) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (ing_id, label, op.base_qty, op.price, is_default, pack_active),
                )
            else:
                cur.execute(
                    "UPDATE ingredient_packs_test SET ingredient_id=%s, label=%s, base_qty=%s, price=%s, "
                    "is_default=%s, active=%s WHERE id=%s RETURNING id",
                    (ing_id, label, op.base_qty, op.price, is_default, pack_active, op.pack_id),
                )
                if not cur.fetchone():
                    raise HTTPException(404, f"row {i}: pack id {op.pack_id} not found")
            touched_ings.add(ing_id)

        # ── Pass 3: pack deletes ──
        for i, op in enumerate(body.ops):
            if op.type != "pack_delete":
                continue
            if op.pack_id is None:
                raise HTTPException(400, f"row {i}: pack_delete needs pack_id")
            cur.execute("DELETE FROM ingredient_packs_test WHERE id=%s RETURNING ingredient_id", (op.pack_id,))
            r = cur.fetchone()
            if r:
                touched_ings.add(r["ingredient_id"])

        # ── Pass 4: ingredient deletes (cascades packs + recipes) ──
        for i, op in enumerate(body.ops):
            if op.type != "ingredient_delete":
                continue
            if op.id is None:
                raise HTTPException(400, f"row {i}: ingredient_delete needs id")
            # Constraint: can't delete an item that still has warehouse (godown)
            # stock. Deactivate it instead, or dispatch/zero the stock first.
            cur.execute("SELECT quantity_available FROM city_inventory_test WHERE ingredient_id = %s AND is_dev = %s", (op.id, realm))
            gd = cur.fetchone()
            if gd and float(gd["quantity_available"]) > 0:
                raise HTTPException(409, f"row {i}: cannot delete — item still has {gd['quantity_available']} in the warehouse. Deactivate it instead, or clear the stock first.")
            cur.execute("SELECT DISTINCT menu_item_id FROM recipes_test WHERE ingredient_id=%s", (op.id,))
            affected_menu = [r["menu_item_id"] for r in cur.fetchall()]
            cur.execute("DELETE FROM ingredients_test WHERE id=%s RETURNING id", (op.id,))
            if not cur.fetchone():
                raise HTTPException(404, f"row {i}: ingredient id {op.id} not found")
            touched_ings.discard(op.id)
            for mid in affected_menu:
                _recompute_item_cost(cur, mid)

        # unit_cost auto-derive from the default pack (skips explicit overrides)
        for ing_id in list(touched_ings):
            if ing_id not in explicit_unit_cost:
                _sync_unit_cost_from_default_pack(cur, ing_id)

        # recompute item_cost for every menu item whose recipe uses a touched ingredient
        if touched_ings:
            cur.execute("SELECT DISTINCT menu_item_id FROM recipes_test WHERE ingredient_id = ANY(%s)",
                        (list(touched_ings),))
            for r in cur.fetchall():
                _recompute_item_cost(cur, r["menu_item_id"])

        conn.commit()
    return {"ok": True, "applied": len(body.ops)}


# ═══════════════════════════════════════════════════════════════════════
# VERSION 2 — PROCUREMENT PIPELINE (PR → PO → GRN)  [Phase 1, dashboard-only]
# ═══════════════════════════════════════════════════════════════════════
# See handovers/version_2_erp_spec.md. Consignment model: fillcoff owns all
# stock; the FO (a franchise_owner user) raises the PR, the IM (inventory_manager)
# dispatches (PO) + logs travel cost, and the GRN is signed on receipt. In Phase 1
# the CM/GRN side is simulated from the dashboard (an IM/admin button) — no APK.
# Everything is gated behind the erp_v2_enabled flag and role-checked server-side.

def _erp_v2_enabled() -> bool:
    """Feature flag: the whole V2 surface stays dark until admin flips this."""
    return bool(_load_server_flags().get("erp_v2_enabled") is True)


def _require_erp_v2():
    if not _erp_v2_enabled():
        raise HTTPException(403, "V2 ERP is not enabled")


def _fo_carts(cur, fo_user_id: int) -> List[int]:
    """The location_ids a franchise_owner owns (his dashboard_user_scope_test rows)."""
    cur.execute(
        "SELECT location_id FROM dashboard_user_scope_test WHERE user_id = %s",
        (fo_user_id,),
    )
    return [r["location_id"] for r in cur.fetchall()]


def _fo_for_cart(cur, cart_id: int) -> Optional[int]:
    """Resolve the franchise_owner user_id that owns a cart. If several map to it
    (shouldn't happen in practice), the lowest id wins deterministically."""
    cur.execute(
        "SELECT s.user_id FROM dashboard_user_scope_test s "
        "JOIN cart_users_test u ON u.id = s.user_id "
        "WHERE s.location_id = %s AND u.role IN ('franchise_owner', 'cart_owner') "
        "ORDER BY s.user_id LIMIT 1",
        (cart_id,),
    )
    r = cur.fetchone()
    return r["user_id"] if r else None


def _assert_cart_in_scope(caller: Dict[str, Any], cart_id: int):
    """Server-side data firewall: a scoped caller may only touch carts in scope.
    admin78 (allowed_ids None) and central roles pass. FO must own the cart."""
    allowed = caller["allowed_ids"]
    if allowed is not None and cart_id not in allowed:
        raise HTTPException(403, "Cart is outside your scope")


class ProcurementLineIn(BaseModel):
    ingredient_id: int
    qty: float                              # requested (PR) or dispatched (PO), per stage
    unit_cost_base: Optional[float] = None  # ₹/base unit; IM sets at dispatch
    reason: Optional[str] = None            # dispatch reduction reason (IM), when qty < requested
    pack_id: Optional[int] = None           # pack the CM/FO picked (for exact "N pkt × size")


class ProcurementApproveIn(BaseModel):
    """FO approves a CM-raised PR (PENDING_FO_APPROVAL → PR_RAISED). The FO may
    edit lines before approving; if `lines` is given it replaces the requested set."""
    procurement_id: int
    lines: Optional[List[ProcurementLineIn]] = None
    note: Optional[str] = None


class CityStockAddIn(BaseModel):
    """IM adds stock to the central warehouse (add-only). qty is in base units."""
    ingredient_id: int
    qty_added: float
    note: Optional[str] = None


class OpexLineIn(BaseModel):
    expense_type: str                       # free text (FO can add new categories)
    comment: str                            # mandatory
    amount: float                           # floating rupees
    date: Optional[str] = None              # YYYY-MM-DD; defaults to today (IST)
    cart_id: Optional[int] = None           # which cart; NULL = franchise-wide (shared)
    fo_share_pct: Optional[float] = None    # 0-100 (fractions ok); None → FO's default


class OpexBulkIn(BaseModel):
    """FO logs running operational expenses. One transactional append per line."""
    lines: List[OpexLineIn] = Field(default_factory=list)


class ProcurementRaiseIn(BaseModel):
    """FO raises a PR for one cart. client_uuid makes the raise idempotent.
    cart_id is required for the dashboard (FO) raise; the cart (CM) endpoint
    ignores it and uses the session's own location, so it's optional here."""
    cart_id: Optional[int] = None
    lines: List[ProcurementLineIn] = Field(default_factory=list)
    client_uuid: Optional[str] = None
    note: Optional[str] = None


class ProcurementDispatchIn(BaseModel):
    """IM confirms items + travel cost and dispatches (PO)."""
    procurement_id: int
    lines: List[ProcurementLineIn] = Field(default_factory=list)  # dispatched qty + unit_cost
    travel_cost_base: float = 0
    travel_billing_strategy: str = "FULLY_FO"
    note: Optional[str] = None
    photo_b64: Optional[str] = None          # inventory_rev_2 #4: dispatch proof photo (required — enforced in handler)


class GrnLineIn(BaseModel):
    ingredient_id: int
    qty_received: float
    client_uuid: Optional[str] = None       # per-line idempotency (APK later)


class ProcurementReceiveIn(BaseModel):
    """CM (or dashboard sim) signs the GRN. Shortfalls → suspense + MISMATCH."""
    procurement_id: int
    lines: List[GrnLineIn] = Field(default_factory=list)
    device_ts: Optional[str] = None         # when physically signed (offline-safe)


class SuspenseResolveIn(BaseModel):
    suspense_id: int
    action: str                             # 'SETTLED' | 'WRITTEN_OFF'
    note: Optional[str] = None


_BILLING_STRATEGIES = {"FULLY_HQ", "FULLY_FO", "SPLIT_50_50"}


@app.post("/v1/dashboard/procurement/pr")
def procurement_raise_pr(
    body: ProcurementRaiseIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """FO / IM / owner (or admin78) raises a Purchase Request for a cart. Creates a
    procurements_test header in PR_RAISED with one grn_ledger_test line per item
    holding qty_requested. Idempotent by client_uuid (a re-POST returns the
    existing PR, never a duplicate). IM/owner may raise directly (inventory_rev_2 #1)."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78", "owner", IM_ROLE} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "procurement", "w"):
        raise HTTPException(403, "Not permitted to raise a PR")
    if not body.cart_id:
        raise HTTPException(400, "cart_id is required")
    _assert_cart_in_scope(caller, body.cart_id)
    lines = [l for l in body.lines if l.qty and l.qty > 0]
    if not lines:
        raise HTTPException(400, "No items requested")
    ist_date = _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # Idempotency: a repeated client_uuid returns the existing PR untouched.
        if body.client_uuid:
            cur.execute("SELECT id, status FROM procurements_test WHERE client_uuid = %s",
                        (body.client_uuid,))
            existing = cur.fetchone()
            if existing:
                return {"ok": True, "procurement_id": existing["id"],
                        "status": existing["status"], "idempotent": True}
        fo_id = _fo_for_cart(cur, body.cart_id)
        if fo_id is None:
            # admin78 raising for an unmapped cart: attribute to self if FO, else NULL.
            fo_id = caller["user_id"] if caller["role"] in FRANCHISE_LIKE_ROLES else None
        if fo_id is None:
            raise HTTPException(400, "This cart has no franchise owner mapped")
        cur.execute(
            """
            INSERT INTO procurements_test
                (client_uuid, franchise_id, cart_id, status, requested_by, approved_by, approved_by_fo_at, ist_date, note)
            VALUES (%s, %s, %s, 'PR_RAISED', %s, %s, NOW(), %s, %s)
            RETURNING id
            """,
            (body.client_uuid, fo_id, body.cart_id, caller["user_id"], caller["user_id"],
             ist_date, body.note),
        )
        pid = cur.fetchone()["id"]
        for l in lines:
            cur.execute(
                """
                INSERT INTO grn_ledger_test
                    (procurement_id, cart_id, ingredient_id, qty_requested, pack_id, ist_date)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (pid, body.cart_id, l.ingredient_id, l.qty, l.pack_id, ist_date),
            )
        conn.commit()
    return {"ok": True, "procurement_id": pid, "status": "PR_RAISED", "lines": len(lines)}


@app.post("/v1/dashboard/procurement/dispatch")
def procurement_dispatch(
    body: ProcurementDispatchIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """IM (or admin78) dispatches a PR (→ PO_DISPATCHED). research_4 rules:
    - qty_dispatched may NOT exceed qty_requested (400 if it does).
    - qty_dispatched may NOT exceed city-warehouse stock (400 if it does).
    - If dispatched < requested AND stock was the limit → auto-reason 'Out of stock'.
    - If dispatched < requested but stock was sufficient (manual IM reduction) →
      a reason is mandatory (400 if missing).
    - City warehouse stock is decremented by qty_dispatched (audited).
    unit_cost defaults to the ingredient's current unit_cost. Only PR_RAISED
    procurements can be dispatched. The IM/owner MAY add items not on the PR —
    each is flagged added_at_dispatch for audit (inventory_rev_2)."""
    _require_erp_v2()
    if caller["role"] not in ("admin78", "owner", IM_ROLE) and not _has_module(caller, "procurement", "w"):
        raise HTTPException(403, "Only an inventory manager or admin may dispatch")
    if body.travel_billing_strategy not in _BILLING_STRATEGIES:
        raise HTTPException(400, "Invalid travel_billing_strategy")
    # Dispatch-proof photo is MANDATORY (inventory_rev_2 #4). Reject early.
    if not body.photo_b64 or not body.photo_b64.strip():
        raise HTTPException(400, "A dispatch photo is required to dispatch")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT p.id, p.cart_id, p.status, l.name AS cart_name "
                    "FROM procurements_test p JOIN locations_test l ON l.id = p.cart_id "
                    "WHERE p.id = %s FOR UPDATE OF p", (body.procurement_id,))
        proc = cur.fetchone()
        if not proc:
            raise HTTPException(404, "Procurement not found")
        _assert_cart_in_scope(caller, proc["cart_id"])
        if proc["status"] != "PR_RAISED":
            raise HTTPException(409, f"Cannot dispatch a procurement in status {proc['status']}")
        # Store the mandatory dispatch-proof photo → its own Drive folder
        # (inventory_dispatches), named <cim_name>_<to_location>.png. This runs
        # before any ledger write, so if the upload fails we reject the whole
        # dispatch (transaction rolls back) rather than recording photoless
        # proof. inventory_rev_2 #4.
        try:
            from dispatch_drive import upload_photo, photo_name
            photo_nm = photo_name(caller["username"], proc["cart_name"], body.procurement_id)
            photo_id = upload_photo(body.photo_b64, photo_nm)
        except Exception:
            raise HTTPException(502, "Dispatch photo upload failed — please retry")
        # Existing PR lines (ingredient_id → requested qty). Lines NOT here are new
        # items the IM/owner is adding at dispatch (audited via added_at_dispatch).
        cur.execute(
            "SELECT ingredient_id, qty_requested FROM grn_ledger_test WHERE procurement_id = %s",
            (body.procurement_id,),
        )
        requested = {r["ingredient_id"]: float(r["qty_requested"] or 0) for r in cur.fetchall()}
        # Default unit costs + warehouse availability for EVERY line (requested + added).
        line_ings = [l.ingredient_id for l in body.lines]
        costs, avail = {}, {}
        if line_ings:
            cur.execute("SELECT id, unit_cost FROM ingredients_test WHERE id = ANY(%s)", (line_ings,))
            costs = {r["id"]: (float(r["unit_cost"]) if r["unit_cost"] is not None else 0.0)
                     for r in cur.fetchall()}
            cur.execute("SELECT ingredient_id, quantity_available FROM city_inventory_test WHERE ingredient_id = ANY(%s) AND is_dev = %s", (line_ings, bool(caller.get("is_dev", False))))
            avail = {r["ingredient_id"]: float(r["quantity_available"]) for r in cur.fetchall()}
        for l in body.lines:
            disp = float(l.qty or 0)
            if disp < 0:
                raise HTTPException(400, "Dispatch quantity cannot be negative")
            have = avail.get(l.ingredient_id, 0.0)
            if disp > have + 1e-9:
                raise HTTPException(400, f"Only {have:g} in warehouse for ingredient {l.ingredient_id}")
            uc = l.unit_cost_base if l.unit_cost_base is not None else costs.get(l.ingredient_id, 0.0)
            if l.ingredient_id not in requested:
                # NEW item added at dispatch by IM/owner — audited, no requested cap.
                if disp <= 0:
                    continue
                cur.execute(
                    "INSERT INTO grn_ledger_test (procurement_id, cart_id, ingredient_id, qty_dispatched, "
                    "unit_cost_base, pack_id, added_at_dispatch, ist_date) "
                    "VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s) "
                    "ON CONFLICT (procurement_id, ingredient_id) DO UPDATE "
                    "SET qty_dispatched = EXCLUDED.qty_dispatched, unit_cost_base = EXCLUDED.unit_cost_base, "
                    "pack_id = EXCLUDED.pack_id, added_at_dispatch = TRUE",
                    (body.procurement_id, proc["cart_id"], l.ingredient_id, disp, uc, l.pack_id, _ist_today_date()),
                )
            else:
                req = requested[l.ingredient_id]
                if disp > req + 1e-9:
                    raise HTTPException(400, f"Cannot dispatch more than requested for ingredient {l.ingredient_id}")
                reason = (l.reason or "").strip() or None
                if disp < req - 1e-9:
                    if have < req - 1e-9:
                        reason = reason or "Out of stock"     # stock was the limiter
                    elif not reason:
                        raise HTTPException(400, "A reason is mandatory for reduced dispatches.")
                cur.execute(
                    """
                    UPDATE grn_ledger_test
                       SET qty_dispatched = %s, unit_cost_base = %s, dispatch_reduction_reason = %s
                     WHERE procurement_id = %s AND ingredient_id = %s
                    """,
                    (disp, uc, reason, body.procurement_id, l.ingredient_id),
                )
            # Decrement the city warehouse + audit (only when something ships).
            if disp > 0:
                cur.execute(
                    """
                    INSERT INTO city_inventory_test (ingredient_id, is_dev, quantity_available, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (ingredient_id, is_dev) DO UPDATE
                       SET quantity_available = city_inventory_test.quantity_available - EXCLUDED.quantity_available,
                           updated_at = NOW()
                    """,
                    (l.ingredient_id, bool(caller.get("is_dev", False)), disp),
                )
                # Guard: the upsert above inserts -disp on a first-ever row; correct
                # only when a row already existed (checked have>=disp). For a missing
                # row have=0 so disp>have already 400'd, so we never insert negative.
                cur.execute(
                    "INSERT INTO city_inventory_ledger_test (ingredient_id, delta, kind, ref, logged_by, is_dev) "
                    "VALUES (%s, %s, 'dispatch', %s, %s, %s)",
                    (l.ingredient_id, -disp, str(body.procurement_id), caller["user_id"], bool(caller.get("is_dev", False))),
                )
        cur.execute(
            """
            UPDATE procurements_test
               SET status = 'PO_DISPATCHED', dispatched_by = %s, dispatched_at = NOW(),
                   travel_cost_base = %s, travel_billing_strategy = %s,
                   dispatch_photo_drive_id = COALESCE(%s, dispatch_photo_drive_id),
                   dispatch_photo_name = COALESCE(%s, dispatch_photo_name),
                   note = COALESCE(%s, note), updated_at = NOW()
             WHERE id = %s
            """,
            (caller["user_id"], body.travel_cost_base, body.travel_billing_strategy,
             photo_id, photo_nm, body.note, body.procurement_id),
        )
        conn.commit()
    return {"ok": True, "procurement_id": body.procurement_id, "status": "PO_DISPATCHED"}


@app.post("/v1/dashboard/inventory/city/add")
def city_inventory_add(
    body: CityStockAddIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """IM (or admin78) adds stock to the central warehouse. ADD-ONLY: qty must be
    > 0 (no manual reductions — removes untraceable shrinkage). Upserts the balance
    and appends an audit row."""
    _require_erp_v2()
    if caller["role"] not in ("admin78", "owner", IM_ROLE) and not _has_module(caller, "inventory", "w"):
        raise HTTPException(403, "Only an inventory manager or admin may add city stock")
    if not body.qty_added or body.qty_added <= 0:
        raise HTTPException(400, "qty_added must be greater than 0")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        realm = bool(caller.get("is_dev", False))
        cur.execute("SELECT 1 FROM ingredients_test WHERE id = %s AND is_dev = %s", (body.ingredient_id, realm))
        if not cur.fetchone():
            raise HTTPException(404, "Unknown ingredient")
        cur.execute(
            """
            INSERT INTO city_inventory_test (ingredient_id, is_dev, quantity_available, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (ingredient_id, is_dev) DO UPDATE
               SET quantity_available = city_inventory_test.quantity_available + EXCLUDED.quantity_available,
                   updated_at = NOW()
            RETURNING quantity_available
            """,
            (body.ingredient_id, realm, body.qty_added),
        )
        bal = float(cur.fetchone()["quantity_available"])
        cur.execute(
            "INSERT INTO city_inventory_ledger_test (ingredient_id, delta, kind, logged_by, note, is_dev) "
            "VALUES (%s, %s, 'add', %s, %s, %s)",
            (body.ingredient_id, body.qty_added, caller["user_id"], body.note, realm),
        )
        conn.commit()
    return {"ok": True, "ingredient_id": body.ingredient_id, "quantity_available": bal}


class CityAddLineIn(BaseModel):
    ingredient_id: int
    qty_added: float                        # base units
    note: Optional[str] = None


class CityAddBulkIn(BaseModel):
    """Add several pack lines at once (e.g. milk 350 mL ×3 AND 1 L ×2)."""
    lines: List[CityAddLineIn] = Field(default_factory=list)


class CitySetIn(BaseModel):
    ingredient_id: int
    quantity: float                         # new absolute balance (base units)
    note: Optional[str] = None


@app.post("/v1/dashboard/inventory/city/add-bulk")
def city_inventory_add_bulk(body: CityAddBulkIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Add multiple warehouse lines in one transaction — one row per pack, so a
    single ingredient can receive two pack sizes at once. Each qty > 0 (add-only)."""
    _require_erp_v2()
    if caller["role"] not in ("admin78", "owner", IM_ROLE) and not _has_module(caller, "inventory", "w"):
        raise HTTPException(403, "Only an inventory manager or admin may add city stock")
    lines = [l for l in body.lines if l.qty_added and l.qty_added > 0]
    if not lines:
        raise HTTPException(400, "No stock to add")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        realm = bool(caller.get("is_dev", False))
        ids = list({l.ingredient_id for l in lines})
        cur.execute("SELECT id FROM ingredients_test WHERE id = ANY(%s) AND is_dev = %s", (ids, realm))
        known = {r["id"] for r in cur.fetchall()}
        for l in lines:
            if l.ingredient_id not in known:
                raise HTTPException(404, f"Unknown ingredient {l.ingredient_id}")
            cur.execute(
                """
                INSERT INTO city_inventory_test (ingredient_id, is_dev, quantity_available, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (ingredient_id, is_dev) DO UPDATE
                   SET quantity_available = city_inventory_test.quantity_available + EXCLUDED.quantity_available,
                       updated_at = NOW()
                """,
                (l.ingredient_id, realm, l.qty_added),
            )
            cur.execute(
                "INSERT INTO city_inventory_ledger_test (ingredient_id, delta, kind, logged_by, note, is_dev) "
                "VALUES (%s, %s, 'add', %s, %s, %s)",
                (l.ingredient_id, l.qty_added, caller["user_id"], l.note, realm),
            )
        conn.commit()
    return {"ok": True, "added": len(lines)}


@app.post("/v1/dashboard/inventory/city/set")
def city_inventory_set(body: CitySetIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """IM (or admin) edits a warehouse count to an absolute value. The change is
    still audited: a signed 'adjust' ledger row records (new − old), so a manual
    correction is traceable even though it can decrease the balance."""
    _require_erp_v2()
    if caller["role"] not in ("admin78", "owner", IM_ROLE) and not _has_module(caller, "inventory", "w"):
        raise HTTPException(403, "Only an inventory manager or admin may edit city stock")
    if body.quantity is None or body.quantity < 0:
        raise HTTPException(400, "quantity must be 0 or more")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        realm = bool(caller.get("is_dev", False))
        cur.execute("SELECT 1 FROM ingredients_test WHERE id = %s AND is_dev = %s", (body.ingredient_id, realm))
        if not cur.fetchone():
            raise HTTPException(404, "Unknown ingredient")
        cur.execute("SELECT quantity_available FROM city_inventory_test WHERE ingredient_id = %s AND is_dev = %s", (body.ingredient_id, realm))
        row = cur.fetchone()
        old = float(row["quantity_available"]) if row else 0.0
        delta = float(body.quantity) - old
        cur.execute(
            """
            INSERT INTO city_inventory_test (ingredient_id, is_dev, quantity_available, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (ingredient_id, is_dev) DO UPDATE SET quantity_available = EXCLUDED.quantity_available, updated_at = NOW()
            """,
            (body.ingredient_id, realm, body.quantity),
        )
        if abs(delta) > 1e-9:
            cur.execute(
                "INSERT INTO city_inventory_ledger_test (ingredient_id, delta, kind, logged_by, note, is_dev) "
                "VALUES (%s, %s, 'adjust', %s, %s, %s)",
                (body.ingredient_id, delta, caller["user_id"], body.note or "manual count edit", realm),
            )
        conn.commit()
    return {"ok": True, "ingredient_id": body.ingredient_id, "quantity_available": float(body.quantity)}


@app.get("/v1/dashboard/inventory/city")
def city_inventory_list(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Central-warehouse balances per ingredient. Read for the IM Inventory tab and
    the FO's Raise-PR availability display. Visible to admin/IM/FO (read-only)."""
    _require_erp_v2()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        realm = bool(caller.get("is_dev", False))
        cur.execute(
            """
            SELECT i.id AS ingredient_id, i.name, i.stock_unit,
                   COALESCE(c.quantity_available, 0) AS quantity_available
            FROM ingredients_test i
            LEFT JOIN city_inventory_test c ON c.ingredient_id = i.id AND c.is_dev = %s
            WHERE i.active = TRUE AND i.is_dev = %s
            ORDER BY i.name
            """,
            (realm, realm),
        )
        rows = [dict(r) for r in cur.fetchall()]
    return {"rows": rows}


# ── FO Operational Expenses (OPEX) — running expense log ──────────────────
# The FO records mid-month running costs (rent, repairs, ice, …). Free-text
# expense_type so they can add new categories; comment mandatory. This just
# appends to cart_operational_expenses_test; the cashflow wiring is separate.
_OPEX_SUGGESTED_TYPES = ["Rent", "Electricity", "Local repair", "Quick ice", "Salary", "Misc"]


@app.get("/v1/dashboard/opex")
def opex_list(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Recent expenses this FO logged + the distinct types seen so far (dropdown
    source, merged with a few suggested defaults). admin sees all, FO sees own."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78"} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "expenses", "r"):
        raise HTTPException(403, "Only a franchise owner or admin may view expenses")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        where, params = "1=1", []
        if caller["role"] in FRANCHISE_LIKE_ROLES:
            where = "e.franchise_id = %s"
            params = [caller["user_id"]]
        cur.execute(
            f"""
            SELECT e.id, e.expense_type, e.comment, e.amount, e.cart_id, e.fo_share_pct,
                   l.name AS cart_name, e.ist_date::text AS ist_date,
                   e.created_at::text AS created_at
            FROM cart_operational_expenses_test e
            LEFT JOIN locations_test l ON l.id = e.cart_id
            WHERE {where}
            ORDER BY e.created_at DESC
            LIMIT 200
            """,
            params,
        )
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            r["amount"] = float(r["amount"]) if r["amount"] is not None else 0.0
            r["fo_share_pct"] = float(r["fo_share_pct"]) if r["fo_share_pct"] is not None else 100.0
        cur.execute("SELECT DISTINCT expense_type FROM cart_operational_expenses_test ORDER BY expense_type")
        seen = [r["expense_type"] for r in cur.fetchall() if r["expense_type"]]
        # The caller's stored default share (fully-on-FO = 100 unless they changed it).
        cur.execute("SELECT default_expense_share FROM cart_users_test WHERE id = %s", (caller["user_id"],))
        drow = cur.fetchone()
        default_share = float(drow["default_expense_share"]) if drow and drow["default_expense_share"] is not None else 100.0
    # merge suggested + seen, preserve order, de-dup case-insensitively
    types, lower = [], set()
    for t in _OPEX_SUGGESTED_TYPES + seen:
        if t.lower() not in lower:
            types.append(t); lower.add(t.lower())
    return {"rows": rows, "types": types, "default_share": default_share}


@app.post("/v1/dashboard/opex")
def opex_add(body: OpexBulkIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """FO (or admin) appends one or more running expenses in a single transaction.
    Each line needs a non-empty expense_type + comment and an amount > 0."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78"} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "expenses", "w"):
        raise HTTPException(403, "Only a franchise owner or admin may add expenses")
    allowed = caller["allowed_ids"]   # cart-scope firewall (None = admin, all)
    clean = []
    today = _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT default_expense_share FROM cart_users_test WHERE id = %s", (caller["user_id"],))
        drow = cur.fetchone()
        default_share = float(drow[0]) if drow and drow[0] is not None else 100.0
        for l in body.lines:
            etype = (l.expense_type or "").strip()
            comment = (l.comment or "").strip()
            amt = float(l.amount or 0)
            if not etype:
                raise HTTPException(400, "Expense type is required")
            if not comment:
                raise HTTPException(400, "A comment is required for every expense")
            if amt <= 0:
                raise HTTPException(400, "Amount must be greater than 0")
            # FO share: use the line's value, else the FO's stored default. 0-100.
            share = default_share if l.fo_share_pct is None else float(l.fo_share_pct)
            if share < 0 or share > 100:
                raise HTTPException(400, "FO share must be between 0 and 100")
            # cart_id optional: a specific cart (must be in scope) or NULL = franchise-wide.
            cart_id = l.cart_id or None
            if cart_id is not None and allowed is not None and cart_id not in allowed:
                raise HTTPException(403, "That cart is outside your scope")
            # Date: use the row's date if it's a valid YYYY-MM-DD, else default to today.
            d = (l.date or "").strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                d = today
            clean.append((etype, comment, amt, d, cart_id, share))
        if not clean:
            raise HTTPException(400, "No expenses to add")
        for etype, comment, amt, d, cart_id, share in clean:
            cur.execute(
                """
                INSERT INTO cart_operational_expenses_test
                    (franchise_id, cart_id, expense_type, comment, amount, fo_share_pct,
                     logged_by, incurred_at, ist_date)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (caller["user_id"], cart_id, etype, comment, amt, share, caller["user_id"], d, d),
            )
        conn.commit()
    return {"ok": True, "added": len(clean)}


class OpexDefaultShareIn(BaseModel):
    share: float   # 0-100, fractions allowed


@app.post("/v1/dashboard/opex/default-share")
def opex_set_default_share(body: OpexDefaultShareIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """FO sets the default expense share (0-100) applied to new expenses. Stored
    on their own user row; editable anytime. Doesn't touch already-logged rows."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78"} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "expenses", "w"):
        raise HTTPException(403, "Only a franchise owner or admin may set this")
    share = float(body.share)
    if share < 0 or share > 100:
        raise HTTPException(400, "Share must be between 0 and 100")
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE cart_users_test SET default_expense_share = %s WHERE id = %s",
                    (share, caller["user_id"]))
        conn.commit()
    return {"ok": True, "default_share": share}


@app.post("/v1/dashboard/procurement/approve")
def procurement_approve(
    body: ProcurementApproveIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """FO / IM / owner (or admin78) approves a PR (PENDING_FO_APPROVAL → PR_RAISED),
    optionally editing the requested lines first. The IM may self-approve so they
    don't wait on the FO (inventory_rev_2 #1); approved_by + approved_by_fo_at record
    WHO approved and WHEN for audit. Once PR_RAISED it's visible to dispatch."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78", "owner", IM_ROLE} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "procurement", "w"):
        raise HTTPException(403, "Not permitted to approve a PR")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, cart_id, status FROM procurements_test WHERE id = %s FOR UPDATE",
                    (body.procurement_id,))
        proc = cur.fetchone()
        if not proc:
            raise HTTPException(404, "Procurement not found")
        _assert_cart_in_scope(caller, proc["cart_id"])
        if proc["status"] != "PENDING_FO_APPROVAL":
            raise HTTPException(409, f"Cannot approve a procurement in status {proc['status']}")
        # Optional edit: replace the requested line set before approving.
        if body.lines is not None:
            lines = [l for l in body.lines if l.qty and l.qty > 0]
            cur.execute("DELETE FROM grn_ledger_test WHERE procurement_id = %s", (body.procurement_id,))
            for l in lines:
                cur.execute(
                    "INSERT INTO grn_ledger_test (procurement_id, cart_id, ingredient_id, qty_requested, pack_id, ist_date) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (body.procurement_id, proc["cart_id"], l.ingredient_id, l.qty, l.pack_id, _ist_today_date()),
                )
        cur.execute(
            "UPDATE procurements_test SET status = 'PR_RAISED', approved_by = %s, "
            "approved_by_fo_at = NOW(), note = COALESCE(%s, note), updated_at = NOW() WHERE id = %s",
            (caller["user_id"], body.note, body.procurement_id),
        )
        conn.commit()
    return {"ok": True, "procurement_id": body.procurement_id, "status": "PR_RAISED"}


@app.post("/v1/cart/procurement/raise")
def cart_procurement_raise(
    body: ProcurementRaiseIn,
    caller: Dict[str, Any] = Depends(require_cart_session),
):
    """CM raises a request from the POS app → PENDING_FO_APPROVAL (their FO must
    approve before it reaches the IM). Pinned to the CM's own cart. Idempotent by
    client_uuid so an offline retry never duplicates."""
    _require_erp_v2()
    cart_id = caller["location_id"]
    lines = [l for l in body.lines if l.qty and l.qty > 0]
    if not lines:
        raise HTTPException(400, "No items requested")
    ist_date = _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if body.client_uuid:
            cur.execute("SELECT id, status FROM procurements_test WHERE client_uuid = %s", (body.client_uuid,))
            existing = cur.fetchone()
            if existing:
                return {"ok": True, "procurement_id": existing["id"],
                        "status": existing["status"], "idempotent": True}
        fo_id = _fo_for_cart(cur, cart_id)
        if fo_id is None:
            raise HTTPException(400, "This cart has no franchise owner mapped — ask admin to set one")
        cur.execute(
            "INSERT INTO procurements_test (client_uuid, franchise_id, cart_id, status, requested_by, ist_date, note) "
            "VALUES (%s, %s, %s, 'PENDING_FO_APPROVAL', %s, %s, %s) RETURNING id",
            (body.client_uuid, fo_id, cart_id, caller["user_id"], ist_date, body.note),
        )
        pid = cur.fetchone()["id"]
        for l in lines:
            cur.execute(
                "INSERT INTO grn_ledger_test (procurement_id, cart_id, ingredient_id, qty_requested, pack_id, ist_date) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (pid, cart_id, l.ingredient_id, l.qty, l.pack_id, ist_date),
            )
        conn.commit()
    return {"ok": True, "procurement_id": pid, "status": "PENDING_FO_APPROVAL", "lines": len(lines)}



def _perform_procurement_receive(
    cur,
    procurement_id: int,
    lines: List["GrnLineIn"],
    device_ts: Optional[str],
    actor_username: str,
    cart_id_hint: Optional[int] = None,
) -> Dict[str, Any]:
    """Core GRN-receive logic. Shared by dashboard sim + cart-scoped APK endpoint.
    `cart_id_hint` — when set (cart-token path), enforces that the procurement
    belongs to that location. When None (dashboard path), scope has already been
    checked upstream. Assumes an active connection; caller commits.

    Per-line idempotency: if a line's client_uuid already matches the stored one
    on the row, we skip re-processing that line (retry safe)."""
    cur.execute(
        "SELECT id, cart_id, status FROM procurements_test WHERE id = %s FOR UPDATE",
        (procurement_id,),
    )
    proc = cur.fetchone()
    if not proc:
        raise HTTPException(404, "Procurement not found")
    if cart_id_hint is not None and proc["cart_id"] != cart_id_hint:
        raise HTTPException(403, "Procurement belongs to a different cart")
    if proc["status"] not in ("PO_DISPATCHED", "GRN_PARTIAL"):
        raise HTTPException(409, f"Cannot receive a procurement in status {proc['status']}")

    recv_by_ing = {l.ingredient_id: l for l in lines}
    cur.execute(
        "SELECT id, ingredient_id, qty_dispatched, qty_received, unit_cost_base, client_uuid, status "
        "FROM grn_ledger_test WHERE procurement_id = %s",
        (procurement_id,),
    )
    grn_rows = cur.fetchall()
    any_mismatch = False
    for row in grn_rows:
        line = recv_by_ing.get(row["ingredient_id"])
        if line is None:
            continue   # not signed this pass
        # Already signed (partial GRN): never re-process — that would duplicate the
        # suspense row and the 'grn' stock movement. Reflect an existing mismatch.
        if row["qty_received"] is not None:
            if row.get("status") == "MISMATCH":
                any_mismatch = True
            continue
        # Per-line idempotency (APK retry): a repeat client_uuid → skip re-processing.
        if line.client_uuid and row.get("client_uuid") == line.client_uuid:
            if row.get("status") == "MISMATCH":
                any_mismatch = True
            continue
        dispatched = float(row["qty_dispatched"] or 0)
        received = float(line.qty_received or 0)
        status = "VERIFIED" if received >= dispatched else "MISMATCH"
        cur.execute(
            """
            UPDATE grn_ledger_test
               SET qty_received = %s, status = %s, device_ts = %s,
                   server_ts = NOW(), client_uuid = COALESCE(client_uuid, %s)
             WHERE id = %s
            """,
            (received, status, device_ts, line.client_uuid, row["id"]),
        )
        # Verified qty (up to received) enters cart inventory. Idempotent by ref.
        if received > 0:
            cur.execute(
                "INSERT INTO stock_ledger_test (location_id, ingredient_id, delta, kind, ref, created_by) "
                "VALUES (%s, %s, %s, 'grn', %s, %s) "
                "ON CONFLICT DO NOTHING",
                (proc["cart_id"], row["ingredient_id"], received,
                 f"grn_{row['id']}", actor_username),
            )
        if status == "MISMATCH":
            any_mismatch = True
            cur.execute(
                """
                INSERT INTO inventory_suspense_ledger_test
                    (grn_ledger_id, cart_id, ingredient_id, qty_missing, status)
                VALUES (%s, %s, %s, %s, 'OPEN')
                """,
                (row["id"], proc["cart_id"], row["ingredient_id"], dispatched - received),
            )
    # Header status: any line still un-received → GRN_PARTIAL, else GRN_CLOSED.
    cur.execute(
        "SELECT COUNT(*) AS pending FROM grn_ledger_test "
        "WHERE procurement_id = %s AND qty_received IS NULL",
        (procurement_id,),
    )
    pending = cur.fetchone()["pending"]
    new_status = "GRN_PARTIAL" if pending > 0 else "GRN_CLOSED"
    # Stamp received_at when the delivery fully closes (per-line receipt times live
    # on grn_ledger_test.device_ts/server_ts). inventory_rev_2 #8.
    cur.execute(
        "UPDATE procurements_test SET status = %s, updated_at = NOW(), "
        "received_at = CASE WHEN %s = 'GRN_CLOSED' THEN NOW() ELSE received_at END "
        "WHERE id = %s",
        (new_status, new_status, procurement_id),
    )
    return {"ok": True, "procurement_id": procurement_id,
            "status": new_status, "mismatch": any_mismatch}


@app.post("/v1/dashboard/procurement/receive")
def procurement_receive(
    body: ProcurementReceiveIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """GRN sign-off. Records qty_received per line; a shortfall (received <
    dispatched) marks the line MISMATCH and routes the missing qty to the suspense
    ledger for the IM to resolve. Verified qty enters cart inventory as a 'grn'
    stock_ledger row (idempotent by ref). qty_received is authoritative for billing
    (Gap 2). Only PO_DISPATCHED procurements can be received."""
    _require_erp_v2()
    if caller["role"] not in ({"admin78"} | FRANCHISE_LIKE_ROLES) and not _has_module(caller, "procurement", "w"):
        raise HTTPException(403, "Only the franchise owner (or the cart on the app) may sign a GRN")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT cart_id FROM procurements_test WHERE id = %s",
                    (body.procurement_id,))
        r = cur.fetchone()
        if r:
            _assert_cart_in_scope(caller, r["cart_id"])
        result = _perform_procurement_receive(
            cur, body.procurement_id, body.lines, body.device_ts,
            caller["username"], cart_id_hint=None,
        )
        conn.commit()
    return result


@app.post("/v1/dashboard/procurement/suspense/resolve")
def procurement_suspense_resolve(
    body: SuspenseResolveIn,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """IM (or admin78) closes a suspense row — SETTLED (found/redelivered) or
    WRITTEN_OFF (transit loss, fillcoff's cost). Phase 1 records the decision; the
    heavy audit workflow (video/manual review) is parked for a later phase."""
    _require_erp_v2()
    if caller["role"] not in ("admin78", "owner", IM_ROLE) and not _has_module(caller, "procurement", "w"):
        raise HTTPException(403, "Only an inventory manager or admin may resolve suspense")
    if body.action not in ("SETTLED", "WRITTEN_OFF"):
        raise HTTPException(400, "action must be SETTLED or WRITTEN_OFF")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, cart_id, status FROM inventory_suspense_ledger_test WHERE id = %s FOR UPDATE",
                    (body.suspense_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Suspense entry not found")
        if row["status"] != "OPEN":
            raise HTTPException(409, f"Suspense entry already {row['status']}")
        _assert_cart_in_scope(caller, row["cart_id"])
        cur.execute(
            """
            UPDATE inventory_suspense_ledger_test
               SET status = %s, resolved_by = %s, resolved_at = NOW(), resolution_note = %s
             WHERE id = %s
            """,
            (body.action, caller["user_id"], body.note, body.suspense_id),
        )
        conn.commit()
    return {"ok": True, "suspense_id": body.suspense_id, "status": body.action}


@app.get("/v1/dashboard/drive-photo/{file_id}")
def dashboard_drive_photo(file_id: str, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Stream a dispatch/attendance proof photo's bytes from Google Drive.

    The uploaded proof files are private to the service account, so the
    dashboard can't link to drive.google.com directly — it fetches the image
    through here (authenticated) and renders it inline. We only serve ids that
    actually belong to a dispatch or attendance record, so an authenticated
    caller can't turn this into an open proxy for arbitrary Drive files."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT 1 FROM procurements_test WHERE dispatch_photo_drive_id = %s "
            "UNION ALL SELECT 1 FROM attendance_test WHERE photo_drive_id = %s LIMIT 1",
            (file_id, file_id),
        )
        if not cur.fetchone():
            raise HTTPException(404, "Photo not found")
    try:
        from archive import _drive_download
        content, mime = _drive_download(file_id)
    except Exception:
        raise HTTPException(502, "Could not fetch photo from Drive")
    if not mime.startswith("image/"):
        mime = "image/jpeg"   # proofs are always images; be defensive about odd headers
    return Response(content=content, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/v1/dashboard/procurement/list")
def procurement_list(
    cart_id: Optional[int] = None,
    status: Optional[str] = None,
    franchise_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Scope-enforced list of procurements with their line items. FO sees their
    carts; IM/owner/admin see all in realm. Filters (inventory_rev_2 #7): cart_id
    (location), franchise_id, and date_from/date_to on the business day. Each header
    carries the full audit trail (who raised/approved/dispatched + each transition's
    datetime, #8); each line carries its pack so the UI can show packets (#9)."""
    _require_erp_v2()
    allowed = caller["allowed_ids"]
    where = ["1=1"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return {"procurements": []}
        where.append("p.cart_id = ANY(%s)")
        params.append(allowed)
    if cart_id:
        _assert_cart_in_scope(caller, cart_id)
        where.append("p.cart_id = %s")
        params.append(cart_id)
    if franchise_id:
        where.append("p.franchise_id = %s")
        params.append(franchise_id)
    if date_from:
        where.append("p.ist_date >= %s")
        params.append(date_from)
    if date_to:
        where.append("p.ist_date <= %s")
        params.append(date_to)
    if status:
        where.append("p.status = %s")
        params.append(status)
    where_sql = " AND ".join(where)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            f"""
            SELECT p.id, p.cart_id, p.status, p.franchise_id, p.travel_cost_base,
                   p.travel_billing_strategy, p.ist_date::text AS ist_date,
                   p.created_at::text AS created_at,
                   p.approved_by_fo_at::text AS approved_at,
                   p.dispatched_at::text AS dispatched_at,
                   p.received_at::text AS received_at,
                   p.updated_at::text AS updated_at, p.note,
                   p.dispatch_photo_drive_id, p.dispatch_photo_name,
                   l.name AS cart_name,
                   fu.username AS franchise_name,
                   ru.username AS requested_by_name,
                   au.username AS approved_by_name, au.role AS approved_by_role,
                   du.username AS dispatched_by_name, du.role AS dispatched_by_role
            FROM procurements_test p
            JOIN locations_test l ON l.id = p.cart_id
            LEFT JOIN cart_users_test fu ON fu.id = p.franchise_id
            LEFT JOIN cart_users_test ru ON ru.id = p.requested_by
            LEFT JOIN cart_users_test au ON au.id = p.approved_by
            LEFT JOIN cart_users_test du ON du.id = p.dispatched_by
            WHERE {where_sql}
            ORDER BY p.created_at DESC
            LIMIT 500
            """,
            params,
        )
        procs = [dict(r) for r in cur.fetchall()]
        if procs:
            ids = [p["id"] for p in procs]
            cur.execute(
                """
                SELECT g.procurement_id, g.ingredient_id, i.name AS ingredient_name,
                       g.qty_requested, g.qty_dispatched, g.qty_received,
                       g.unit_cost_base, g.status, g.dispatch_reduction_reason,
                       g.pack_id, i.stock_unit,
                       g.added_at_dispatch,
                       pk.label AS pack_label, pk.base_qty AS pack_base_qty
                FROM grn_ledger_test g
                JOIN ingredients_test i ON i.id = g.ingredient_id
                LEFT JOIN ingredient_packs_test pk ON pk.id = g.pack_id
                WHERE g.procurement_id = ANY(%s)
                ORDER BY g.id
                """,
                (ids,),
            )
            by_proc: Dict[int, List[Dict[str, Any]]] = {}
            for r in cur.fetchall():
                by_proc.setdefault(r["procurement_id"], []).append(dict(r))
            for p in procs:
                p["lines"] = by_proc.get(p["id"], [])
    return {"procurements": procs}


@app.get("/v1/dashboard/inventory/carts")
def dashboard_cart_inventory(
    date: Optional[str] = None,
    cart_id: Optional[int] = None,
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Per-cart inventory across every cart in the caller's scope (inventory_rev_2
    #2/#11 — IM/owner see all carts). One row per ingredient per cart with OS
    (yesterday's CS), AS (today's VERIFIED GRN), CS (today's count, null until
    submitted) and the derived available. Also returns each ingredient's active
    packs so the reader can show packet breakdowns. Read-only, base units."""
    _require_erp_v2()
    ist_date = date or _ist_today_date()
    yday = (datetime.fromisoformat(ist_date).date() - timedelta(days=1)).isoformat()
    is_dev = bool(caller.get("is_dev", False))
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        q = "SELECT id, name, city, area FROM locations_test WHERE is_dev = %s"
        params: List[Any] = [is_dev]
        if cart_id is not None:
            if allowed is not None and cart_id not in allowed:
                raise HTTPException(403, "Location is outside your scope")
            q += " AND id = %s"; params.append(cart_id)
        elif allowed is not None:
            if not allowed:
                return {"date": ist_date, "carts": []}
            q += " AND id = ANY(%s)"; params.append(allowed)
        q += " ORDER BY city, area, name"
        cur.execute(q, tuple(params))
        carts = cur.fetchall()
        cart_ids = [c["id"] for c in carts]
        cur.execute("SELECT id, name, stock_unit, category FROM ingredients_test "
                    "WHERE active = TRUE AND is_dev = %s ORDER BY category, name", (is_dev,))
        ings = cur.fetchall()
        ing_ids = [i["id"] for i in ings]
        packs_by_ing: Dict[int, List[Dict[str, Any]]] = {}
        if ing_ids:
            cur.execute("SELECT ingredient_id, id, label, base_qty, is_default FROM ingredient_packs_test "
                        "WHERE active = TRUE AND ingredient_id = ANY(%s) ORDER BY base_qty", (ing_ids,))
            for r in cur.fetchall():
                packs_by_ing.setdefault(r["ingredient_id"], []).append(
                    {"pack_id": r["id"], "label": r["label"], "base_qty": float(r["base_qty"]), "is_default": r["is_default"]})
        if not cart_ids:
            return {"date": ist_date, "carts": []}
        cur.execute("SELECT location_id, date::text AS d, items FROM inventory_days_test "
                    "WHERE location_id = ANY(%s) AND date IN (%s, %s)", (cart_ids, yday, ist_date))
        days = {(r["location_id"], r["d"]): (r["items"] or {}) for r in cur.fetchall()}
        cur.execute("SELECT cart_id, ingredient_id, COALESCE(SUM(qty_received), 0) AS added "
                    "FROM grn_ledger_test WHERE cart_id = ANY(%s) AND ist_date = %s AND status = 'VERIFIED' "
                    "GROUP BY 1, 2", (cart_ids, ist_date))
        as_map = {(r["cart_id"], r["ingredient_id"]): float(r["added"]) for r in cur.fetchall()}
    out = []
    for c in carts:
        titems = days.get((c["id"], ist_date), {})
        yitems = days.get((c["id"], yday), {})
        cs_submitted = any((v or {}).get("closing") is not None for v in titems.values())
        rows = []
        for i in ings:
            key = str(i["id"])
            os_val = (yitems.get(key) or {}).get("closing")
            cs_val = (titems.get(key) or {}).get("closing")
            opening = float(os_val) if os_val is not None else 0
            added = as_map.get((c["id"], i["id"]), 0)
            closing = float(cs_val) if cs_val is not None else None
            rows.append({
                "ingredient_id": i["id"], "name": i["name"], "stock_unit": i["stock_unit"],
                "category": i["category"], "opening": opening, "added": added, "closing": closing,
                "available": closing if closing is not None else (opening + added),
                "closed": closing is not None, "packs": packs_by_ing.get(i["id"], []),
                # breakdown captured at close (packs+loose), if the CM app sent it
                "closing_packs": (titems.get(key) or {}).get("closing_packs"),
                "closing_loose": (titems.get(key) or {}).get("closing_loose"),
            })
        out.append({
            "cart_id": c["id"],
            "cart_name": (" › ".join(x for x in (c["city"], c["area"]) if x) or c["name"]),
            "cs_submitted": cs_submitted, "rows": rows,
        })
    return {"date": ist_date, "carts": out}


@app.get("/v1/dashboard/procurement/suspense")
def procurement_suspense_list(
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Open suspense (item-mismatch) queue for the IM. Scope-enforced."""
    _require_erp_v2()
    allowed = caller["allowed_ids"]
    where = ["s.status = 'OPEN'"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return {"suspense": []}
        where.append("s.cart_id = ANY(%s)")
        params.append(allowed)
    where_sql = " AND ".join(where)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            f"""
            SELECT s.id, s.cart_id, s.ingredient_id, i.name AS ingredient_name,
                   s.qty_missing, s.grn_ledger_id, s.opened_at::text AS opened_at,
                   l.name AS cart_name
            FROM inventory_suspense_ledger_test s
            JOIN ingredients_test i ON i.id = s.ingredient_id
            JOIN locations_test l ON l.id = s.cart_id
            WHERE {where_sql}
            ORDER BY s.opened_at DESC
            LIMIT 500
            """,
            params,
        )
        rows = [dict(r) for r in cur.fetchall()]
    return {"suspense": rows}


# ─── Cart-scoped procurement (APK v2) ─────────────────────────────
# These mirror the dashboard endpoints above but authenticate with the cart
# session token (not the dashboard token) and pin every action to the caller's
# own location_id. Consumed by APK v2's GRN Receive screen.

@app.get("/v1/cart/ingredients")
def cart_ingredients(caller: Dict[str, Any] = Depends(require_cart_session)):
    """Ingredient + pack catalog for the CM's PR form (APK). Cart-token scoped,
    read-only. Lets the app show packs (1 kg, 1 L, …) and convert packs → base
    units before POSTing /v1/cart/procurement/raise (which expects base units)."""
    _require_erp_v2()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, name, stock_unit, category, unit_cost FROM ingredients_test "
            "WHERE active = TRUE AND is_dev = %s ORDER BY category, name",
            (bool(caller.get("is_dev", False)),),
        )
        rows = [dict(r) for r in cur.fetchall()]
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            r["packs"] = []
        if by_id:
            cur.execute(
                "SELECT id, ingredient_id, label, base_qty, price, is_default "
                "FROM ingredient_packs_test WHERE ingredient_id = ANY(%s) AND active = TRUE "
                "ORDER BY is_default DESC, id",
                (list(by_id.keys()),),
            )
            for p in cur.fetchall():
                if p["ingredient_id"] in by_id:
                    by_id[p["ingredient_id"]]["packs"].append(dict(p))
    return {"rows": rows}


class CartCloseLineIn(BaseModel):
    """CS for one ingredient. Two ways to report (inventory_rev_2 #3/#10):
      • legacy: closing = a single base-unit number, OR
      • packs+loose: packs {pack_id: count} (unopened packets) + loose (the
        weighed remnant, in base units — g for solids, ml for liquids). The
        server derives closing_base = Σ(count × pack_base_qty) + loose.
    When packs/loose are given they win; closing is a fallback for old clients."""
    ingredient_id: int
    closing: Optional[float] = None
    packs: Optional[Dict[int, float]] = None       # pack_id → unopened count
    loose: Optional[float] = None                  # weighed remnant, base units


class CartCloseIn(BaseModel):
    """CM submits end-of-day closing stock (CS) — once per IST day."""
    lines: List[CartCloseLineIn] = Field(default_factory=list)
    device_ts: Optional[str] = None         # when the count was physically taken


@app.get("/v1/cart/inventory")
def cart_inventory(caller: Dict[str, Any] = Depends(require_cart_session)):
    """Server-authoritative inventory for the CM's Inventory tab, per ingredient:
      opening (OS) = yesterday's closing stock (carried forward on read — no cron),
      added   (AS) = today's VERIFIED GRN receipts (accumulated),
      closing (CS) = today's submitted count (null until submitted).
    `cs_submitted` gates the once-a-day close. Cart-token scoped, base units."""
    _require_erp_v2()
    cart_id = caller["location_id"]
    today = _ist_today_date()
    yday = _ist_yesterday_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, stock_unit, category FROM ingredients_test WHERE active = TRUE AND is_dev = %s ORDER BY category, name",
                    (bool(caller.get("is_dev", False)),))
        ings = cur.fetchall()
        cur.execute("SELECT items FROM inventory_days_test WHERE location_id = %s AND date = %s", (cart_id, yday))
        yr = cur.fetchone(); yitems = (yr["items"] if yr else {}) or {}
        cur.execute("SELECT items FROM inventory_days_test WHERE location_id = %s AND date = %s", (cart_id, today))
        tr = cur.fetchone(); titems = (tr["items"] if tr else {}) or {}
        cs_submitted = any((v or {}).get("closing") is not None for v in titems.values())
        cur.execute(
            "SELECT ingredient_id, COALESCE(SUM(qty_received), 0) AS added "
            "FROM grn_ledger_test WHERE cart_id = %s AND ist_date = %s AND status = 'VERIFIED' "
            "GROUP BY ingredient_id",
            (cart_id, today),
        )
        as_map = {r["ingredient_id"]: float(r["added"]) for r in cur.fetchall()}
        # Active packs per ingredient so the app can render packed+loose CS entry
        # (inventory_rev_2 #3/#10). Ordered smallest-first; is_default flagged.
        ing_ids = [i["id"] for i in ings]
        packs_by_ing: Dict[int, List[Dict[str, Any]]] = {}
        if ing_ids:
            cur.execute("SELECT ingredient_id, id, label, base_qty, is_default FROM ingredient_packs_test "
                        "WHERE active = TRUE AND ingredient_id = ANY(%s) ORDER BY base_qty", (ing_ids,))
            for r in cur.fetchall():
                packs_by_ing.setdefault(r["ingredient_id"], []).append(
                    {"pack_id": r["id"], "label": r["label"], "base_qty": float(r["base_qty"]), "is_default": r["is_default"]})
    rows = []
    for i in ings:
        key = str(i["id"])
        os_val = (yitems.get(key) or {}).get("closing")
        cs_val = (titems.get(key) or {}).get("closing")
        opening = float(os_val) if os_val is not None else 0
        added = as_map.get(i["id"], 0)
        closing = float(cs_val) if cs_val is not None else None
        rows.append({
            "ingredient_id": i["id"], "name": i["name"], "stock_unit": i["stock_unit"], "category": i["category"],
            "opening": opening,
            "added": added,
            "closing": closing,
            # available = the physical count once submitted, else theoretical on-hand.
            "available": closing if closing is not None else (opening + added),
            "closed": closing is not None,   # per-item lock: this item's CS is in
            "packs": packs_by_ing.get(i["id"], []),   # for packed+loose entry (#3/#10)
        })
    return {"rows": rows, "cs_submitted": cs_submitted, "ist_date": today}


@app.post("/v1/cart/inventory/close")
def cart_inventory_close(body: CartCloseIn, caller: Dict[str, Any] = Depends(require_cart_session)):
    """CM submits closing stock (CS) PER ITEM. Each submitted item locks; items not
    yet submitted stay open for later the same day (partial close). Re-submitting an
    already-closed item is ignored (per-item lock). Once IST midnight passes the
    endpoint targets the new day, so yesterday's unclosed items can't be edited —
    effectively finalized at 12 IST. Stored CS becomes tomorrow's OS (lazy on read)."""
    _require_erp_v2()
    cart_id = caller["location_id"]
    today = _resolve_cs_business_date(body.device_ts)
    # Opening = the day-BEFORE-the-resolved-date's closing, so a grace-window
    # packet written to yesterday reads the correct prior day (not server-today-1).
    yday = (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    # A line counts if it carries EITHER a base 'closing' or a packs/loose breakdown.
    lines = [l for l in body.lines
             if l.closing is not None or l.packs or l.loose is not None]
    if not lines:
        raise HTTPException(400, "No closing counts submitted")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # Resolve pack base_qty for every pack referenced, so we can turn packet
        # counts into base units (inventory_rev_2 #10).
        pack_ids = sorted({int(pid) for l in lines if l.packs for pid in l.packs})
        pack_base = {}
        if pack_ids:
            cur.execute("SELECT id, base_qty FROM ingredient_packs_test WHERE id = ANY(%s)", (pack_ids,))
            pack_base = {r["id"]: float(r["base_qty"]) for r in cur.fetchall()}
        # Merge into today's existing CS (don't overwrite already-closed items).
        cur.execute("SELECT items FROM inventory_days_test WHERE location_id = %s AND date = %s FOR UPDATE", (cart_id, today))
        row = cur.fetchone()
        items = dict(row["items"]) if row and row["items"] else {}
        cur.execute("SELECT items FROM inventory_days_test WHERE location_id = %s AND date = %s", (cart_id, yday))
        yr = cur.fetchone(); yitems = (yr["items"] if yr else {}) or {}
        added, locked = [], []
        for l in lines:
            key = str(l.ingredient_id)
            if (items.get(key) or {}).get("closing") is not None:
                locked.append(l.ingredient_id)          # already closed today → skip
                continue
            entry = {"opening": (yitems.get(key) or {}).get("closing")}
            # packs/loose take precedence and derive the canonical base 'closing'
            # (so all downstream math — variance, digests — stays base-unit).
            if l.packs or l.loose is not None:
                packs = {str(int(pid)): float(cnt) for pid, cnt in (l.packs or {}).items()}
                loose = float(l.loose or 0)
                base = sum(cnt * pack_base.get(int(pid), 0.0) for pid, cnt in packs.items()) + loose
                entry["closing"] = base
                entry["closing_packs"] = packs
                entry["closing_loose"] = loose
            else:
                entry["closing"] = float(l.closing)
            items[key] = entry
            added.append(l.ingredient_id)
        if not added:
            raise HTTPException(409, "Those items are already closed for today")
        cur.execute(
            """
            INSERT INTO inventory_days_test (location_id, date, items, updated_at, os_source, device_ts, server_received_at)
            VALUES (%s, %s, %s, NOW(), 'prior_cs', %s, NOW())
            ON CONFLICT (location_id, date) DO UPDATE
               SET items = EXCLUDED.items, updated_at = NOW(), device_ts = EXCLUDED.device_ts,
                   server_received_at = NOW()
            """,
            (cart_id, today, json.dumps(items), body.device_ts),
        )
        conn.commit()
    return {"ok": True, "date": today, "closed": added, "already_locked": locked}


@app.get("/v1/cart/procurement/incoming")
def cart_procurement_incoming(
    caller: Dict[str, Any] = Depends(require_cart_session),
):
    """Deliveries this cart still needs to physically sign off on."""
    _require_erp_v2()
    cart_id = caller["location_id"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT p.id, p.status, p.ist_date::text AS ist_date,
                   p.created_at::text AS created_at, p.note
              FROM procurements_test p
             WHERE p.cart_id = %s AND p.status IN ('PO_DISPATCHED','GRN_PARTIAL')
             ORDER BY p.created_at DESC
             LIMIT 100
            """,
            (cart_id,),
        )
        procs = [dict(r) for r in cur.fetchall()]
        if procs:
            ids = [p["id"] for p in procs]
            cur.execute(
                """
                SELECT g.procurement_id, g.ingredient_id, g.qty_dispatched,
                       g.qty_received, g.status, g.pack_id,
                       i.name AS ingredient_name, i.stock_unit
                  FROM grn_ledger_test g
                  JOIN ingredients_test i ON i.id = g.ingredient_id
                 WHERE g.procurement_id = ANY(%s)
                 ORDER BY g.id
                """,
                (ids,),
            )
            lines = [dict(r) for r in cur.fetchall()]
            # Resolve each line's pack for display: the pack stored at raise, else
            # the ingredient's default pack. Lets the CM see "2 pkt × 185 mL".
            ing_ids = list({l["ingredient_id"] for l in lines})
            packs_by_ing: Dict[int, List[Dict[str, Any]]] = {}
            pack_by_id: Dict[int, Dict[str, Any]] = {}
            if ing_ids:
                cur.execute(
                    "SELECT id, ingredient_id, label, base_qty, is_default FROM ingredient_packs_test "
                    "WHERE ingredient_id = ANY(%s) AND active = TRUE ORDER BY is_default DESC, id",
                    (ing_ids,),
                )
                for pk in cur.fetchall():
                    packs_by_ing.setdefault(pk["ingredient_id"], []).append(dict(pk))
                    pack_by_id[pk["id"]] = dict(pk)
            by_proc: Dict[int, List[Dict[str, Any]]] = {}
            for l in lines:
                pack = pack_by_id.get(l["pack_id"]) if l.get("pack_id") else None
                if pack is None:
                    plist = packs_by_ing.get(l["ingredient_id"]) or []
                    pack = plist[0] if plist else None   # default pack (is_default first)
                disp = float(l["qty_dispatched"] or 0)
                if pack and float(pack["base_qty"]) > 0:
                    n = disp / float(pack["base_qty"])
                    l["pack_count"] = int(n) if float(n).is_integer() else round(n, 2)
                    l["pack_label"] = pack["label"]
                    l["pack_base_qty"] = float(pack["base_qty"])   # APK: packs → base on receive
                else:
                    l["pack_count"] = None
                    l["pack_label"] = None
                    l["pack_base_qty"] = None
                by_proc.setdefault(l["procurement_id"], []).append(l)
            for p in procs:
                p["lines"] = by_proc.get(p["id"], [])
    return {"procurements": procs}


@app.post("/v1/cart/procurement/receive")
def cart_procurement_receive(
    body: ProcurementReceiveIn,
    caller: Dict[str, Any] = Depends(require_cart_session),
):
    """APK GRN sign-off — same core logic as the dashboard endpoint, but
    scoped to the caller's own cart. Idempotent per line via client_uuid."""
    _require_erp_v2()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        result = _perform_procurement_receive(
            cur, body.procurement_id, body.lines, body.device_ts,
            caller["username"], cart_id_hint=caller["location_id"],
        )
        conn.commit()
    return result


@app.get("/v1/dashboard/inventory")
def dashboard_inventory(
    location_id: Optional[int] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    caller: Dict[str, Any] = Depends(require_dashboard_session),
):
    """Per-location/day inventory records (opening/closing per item), scope-enforced."""
    allowed = caller["allowed_ids"]
    where = ["1=1"]
    params: List[Any] = []
    if allowed is not None:
        if not allowed:
            return []
        where.append("location_id = ANY(%s)")
        params.append(allowed)
    if location_id:
        if allowed is not None and location_id not in allowed:
            raise HTTPException(403, "Location is outside your scope")
        where.append("location_id = %s")
        params.append(location_id)
    if from_date:
        where.append("date >= %s")
        params.append(from_date)
    if to_date:
        where.append("date <= %s")
        params.append(to_date)
    where_sql = " AND ".join(where)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            f"SELECT location_id, date::text AS date, items FROM inventory_days_test "
            f"WHERE {where_sql} ORDER BY date DESC",
            params,
        )
        return [dict(r) for r in cur.fetchall()]


# ─── Location edit / delete (admin) ───────────────────────────────
@app.put("/v1/dashboard/locations/{loc_id}", response_model=ScopeLocationOut)
def dashboard_update_location(
    loc_id: int,
    body: LocationUpdateIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    state, city, area = body.state.strip(), body.city.strip(), body.area.strip()
    if not (state and city and area):
        raise HTTPException(400, "state, city and area are all required")
    name = f"{city} > {area}"
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cur.execute(
                "UPDATE locations_test SET state = %s, city = %s, area = %s, name = %s "
                "WHERE id = %s RETURNING id, name, state, city, area",
                (state, city, area, name, loc_id),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"A location named '{name}' already exists")
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Location not found")
        conn.commit()
    return dict(row)


@app.delete("/v1/dashboard/locations/{loc_id}")
def dashboard_delete_location(
    loc_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Permanently delete a location + its cart, orders, inventory and rollup.
    Keeps api_logs (audit). franchise_owner scope rows cascade automatically."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id FROM locations_test WHERE id = %s", (loc_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Location not found")

        cur.execute("SELECT id FROM cart_users_test WHERE location_id = %s", (loc_id,))
        uids = [r["id"] for r in cur.fetchall()]
        counts = {}
        if uids:
            cur.execute("DELETE FROM cart_sessions_test WHERE user_id = ANY(%s)", (uids,))
            counts["sessions"] = cur.rowcount
            # api_logs_test.user_id has no ON DELETE rule — unlink before deleting the cart users.
            cur.execute("UPDATE api_logs_test SET user_id = NULL WHERE user_id = ANY(%s)", (uids,))
        cur.execute("DELETE FROM orders_test WHERE location_id = %s", (loc_id,))
        counts["orders"] = cur.rowcount
        cur.execute("DELETE FROM inventory_days_test WHERE location_id = %s", (loc_id,))
        counts["inventory_days"] = cur.rowcount
        cur.execute("SELECT to_regclass('orders_monthly_rollup_test') AS t")
        if cur.fetchone()["t"] is not None:
            cur.execute("DELETE FROM orders_monthly_rollup_test WHERE location_id = %s", (loc_id,))
            counts["rollup"] = cur.rowcount
        cur.execute("DELETE FROM cart_users_test WHERE location_id = %s", (loc_id,))   # cascades fcm
        counts["cart_users"] = cur.rowcount
        cur.execute("DELETE FROM locations_test WHERE id = %s", (loc_id,))             # cascades scope
        counts["location"] = cur.rowcount
        conn.commit()
    return {"ok": True, "deleted": counts}


@app.get("/v1/dashboard/locations/{loc_id}/owners")
def dashboard_get_location_owners(loc_id: int, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Franchise owners whose scope includes this location."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT u.id, u.username FROM dashboard_user_scope_test s "
            "JOIN cart_users_test u ON u.id = s.user_id "
            "WHERE s.location_id = %s AND u.role IN ('franchise_owner', 'cart_owner') ORDER BY u.username",
            (loc_id,),
        )
        return [dict(r) for r in cur.fetchall()]


class LocationOwnersIn(BaseModel):
    user_ids: List[int] = Field(default_factory=list)

@app.post("/v1/dashboard/locations/{loc_id}/owners")
def dashboard_set_location_owners(
    loc_id: int, body: LocationOwnersIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Set exactly which franchise owners have this location in their scope."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM locations_test WHERE id = %s", (loc_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Location not found")
        # only accept franchise_owner user ids
        valid = []
        if body.user_ids:
            cur.execute("SELECT id FROM cart_users_test WHERE id = ANY(%s) AND role IN ('franchise_owner', 'cart_owner')", (body.user_ids,))
            valid = [r[0] for r in cur.fetchall()]
        cur.execute(
            "DELETE FROM dashboard_user_scope_test WHERE location_id = %s "
            "AND user_id IN (SELECT id FROM cart_users_test WHERE role IN ('franchise_owner', 'cart_owner'))",
            (loc_id,),
        )
        for uid in valid:
            cur.execute(
                "INSERT INTO dashboard_user_scope_test (user_id, location_id) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING", (uid, loc_id),
            )
        conn.commit()
    return {"ok": True, "location_id": loc_id, "owner_ids": valid}


# ─── Account delete / activate (admin) ────────────────────────────
@app.delete("/v1/dashboard/users/{user_id}")
def dashboard_delete_user(
    user_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    return _delete_dashboard_user(user_id)


# POST alias — some browsers/proxies block the DELETE method (preflight fails →
# the fetch never lands, surfacing as "Load failed"). The dashboard calls this.
@app.post("/v1/dashboard/users/{user_id}/delete")
def dashboard_delete_user_post(
    user_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    return _delete_dashboard_user(user_id)


def _delete_dashboard_user(user_id: int):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT role FROM cart_users_test WHERE id = %s", (user_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Account not found")
        if row["role"] not in ({"owner"} | FRANCHISE_LIKE_ROLES):
            raise HTTPException(400, "Only owner / franchise accounts can be deleted here")
        cur.execute("DELETE FROM cart_sessions_test WHERE user_id = %s", (user_id,))
        # api_logs_test.user_id has no ON DELETE rule — unlink (keep logs + username).
        cur.execute("UPDATE api_logs_test SET user_id = NULL WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM cart_users_test WHERE id = %s", (user_id,))   # cascades scope + fcm
        conn.commit()
    return {"ok": True, "deleted_user_id": user_id}


@app.post("/v1/dashboard/users/{user_id}/active")
def dashboard_set_user_active(
    user_id: int,
    body: UserActiveIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE cart_users_test SET active = %s "
            "WHERE id = %s AND role IN ('owner', 'franchise_owner', 'cart_owner') RETURNING id",
            (body.active, user_id),
        )
        if not cur.fetchone():
            raise HTTPException(404, "Account not found")
        if not body.active:
            cur.execute(
                "UPDATE cart_sessions_test SET revoked = TRUE WHERE user_id = %s AND revoked = FALSE",
                (user_id,),
            )
        conn.commit()
    return {"ok": True, "user_id": user_id, "active": body.active}


def require_admin78(authorization: Annotated[Optional[str], Header()] = None) -> Dict[str, Any]:
    """Reject unless the bearer is a session for a user with role='admin78'."""
    token = _extract_bearer(authorization)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id, u.username, u.role, u.active
            FROM cart_sessions_test s
            JOIN cart_users_test u ON u.id = s.user_id
            WHERE s.token = %s AND s.revoked = FALSE
            """,
            (token,),
        )
        row = cur.fetchone()
        if not row or not row["active"] or row["role"] != "admin78":
            raise HTTPException(403, "admin78 role required")
        cur.execute(
            "UPDATE cart_sessions_test SET last_used_at = NOW() WHERE token = %s",
            (token,),
        )
        conn.commit()
    return dict(row)


@app.post("/v1/admin/sales/rollup")
def admin_sales_rollup(full: bool = False, _: Dict[str, Any] = Depends(require_admin78)):
    """Rebuild sales rollups. full=false → nightly behaviour (rebuild last 3 days +
    fill any gaps); full=true → re-fill every missing past day (first-run backfill).
    Idempotent; 'today' is never rolled (served live)."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        res = sales_agg.rollup_recent(cur) if not full else {"rebuilt": [], **sales_agg.rollup_missing(cur)}
        conn.commit()
    return {"ok": True, **res}


@app.get("/v1/admin/carts", response_model=List[CartUserOut])
def admin_list_carts(_: Dict[str, Any] = Depends(require_admin78)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id, u.username, u.location_id, u.role, u.active,
                   u.expiry_date::text AS expiry_date,
                   u.created_at::text AS created_at,
                   u.is_dev,
                   l.name AS location_name
            FROM cart_users_test u
            LEFT JOIN locations_test l ON l.id = u.location_id
            WHERE u.role = 'cart'
            ORDER BY u.location_id NULLS LAST, u.username
            """
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/admin/carts/{cart_id}/active")
def admin_toggle_active(
    cart_id: int,
    body: CartToggleIn,
    _: Dict[str, Any] = Depends(require_admin78),
):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE cart_users_test SET active = %s WHERE id = %s AND role = 'cart' RETURNING id",
            (body.active, cart_id),
        )
        if not cur.fetchone():
            raise HTTPException(404, "Cart user not found")
        if not body.active:
            cur.execute(
                "UPDATE cart_sessions_test SET revoked = TRUE WHERE user_id = %s AND revoked = FALSE",
                (cart_id,),
            )
        conn.commit()
    return {"ok": True, "cart_id": cart_id, "active": body.active}


@app.post("/v1/admin/carts/{cart_id}/expiry")
def admin_set_expiry(
    cart_id: int,
    body: CartExpiryIn,
    caller: Dict[str, Any] = Depends(require_admin78),
):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE cart_users_test SET expiry_date = %s WHERE id = %s AND role = 'cart' RETURNING id",
            (body.expiry_date, cart_id),
        )
        if not cur.fetchone():
            raise HTTPException(404, "Cart user not found")
        # Log it so the ledger never drifts from the real expiry_date — this is
        # the plain Set/∞Forever editor, distinct from a Renew (no amount/period).
        cur.execute(
            "INSERT INTO cart_ledger_test (cart_id, entry_type, valid_to, note, created_by) "
            "VALUES (%s, 'manual_adjust', %s, %s, %s)",
            (cart_id, body.expiry_date, "Manual expiry edit" if body.expiry_date else "Set to Forever", caller["username"]),
        )
        conn.commit()
    return {"ok": True, "cart_id": cart_id, "expiry_date": body.expiry_date}


@app.get("/v1/admin/carts/{cart_id}/ledger", response_model=List[CartLedgerEntryOut])
def admin_cart_ledger(cart_id: int, _: Dict[str, Any] = Depends(require_admin78)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, cart_id, entry_type, amount, "
            "payment_date::text AS payment_date, valid_from::text AS valid_from, "
            "valid_to::text AS valid_to, note, created_by, created_at::text AS created_at "
            "FROM cart_ledger_test WHERE cart_id = %s ORDER BY created_at DESC",
            (cart_id,),
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/admin/carts/{cart_id}/renew", response_model=CartLedgerEntryOut)
def admin_renew_cart(
    cart_id: int,
    body: CartRenewIn,
    caller: Dict[str, Any] = Depends(require_admin78),
):
    """Extend a cart's validity + record the payment. New validity starts the
    day after the cart's CURRENT expiry (so an early renewal doesn't waste
    already-paid days) — unless that's already in the past, in which case it
    starts today. The grace period is NOT baked in here; it's applied
    dynamically at login from the global cart_grace_period_days flag."""
    if body.mode not in ("years", "months", "date"):
        raise HTTPException(400, "mode must be 'years', 'months', or 'date'")
    today = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT expiry_date FROM cart_users_test WHERE id = %s AND role = 'cart'", (cart_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Cart user not found")

        current_expiry = row["expiry_date"]
        start = max(today, current_expiry + timedelta(days=1)) if current_expiry else today

        if body.mode == "date":
            if not body.expiry_date:
                raise HTTPException(400, "expiry_date is required for mode 'date'")
            try:
                new_expiry = datetime.strptime(body.expiry_date, "%Y-%m-%d").date()
            except ValueError:
                raise HTTPException(400, "expiry_date must be 'YYYY-MM-DD'")
            if new_expiry < start:
                raise HTTPException(400, f"expiry_date must be on or after {start.isoformat()}")
        else:
            months = (body.years or 0) * 12 + (body.months or 0)
            if months <= 0:
                raise HTTPException(400, "Provide a positive number of years/months")
            new_expiry = _add_months(start, months)

        payment_date = body.payment_date or today.isoformat()
        try:
            datetime.strptime(payment_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "payment_date must be 'YYYY-MM-DD'")
        if body.amount is not None and body.amount < 0:
            raise HTTPException(400, "amount cannot be negative")

        cur.execute("UPDATE cart_users_test SET expiry_date = %s WHERE id = %s", (new_expiry, cart_id))
        cur.execute(
            "INSERT INTO cart_ledger_test "
            "(cart_id, entry_type, amount, payment_date, valid_from, valid_to, note, created_by) "
            "VALUES (%s, 'payment', %s, %s, %s, %s, %s, %s) "
            "RETURNING id, cart_id, entry_type, amount, payment_date::text AS payment_date, "
            "valid_from::text AS valid_from, valid_to::text AS valid_to, note, created_by, "
            "created_at::text AS created_at",
            (cart_id, body.amount, payment_date, start, new_expiry, body.note, caller["username"]),
        )
        entry = cur.fetchone()
        conn.commit()
    return dict(entry)


@app.post("/v1/admin/carts/{cart_id}/password")
def admin_reset_cart_password(
    cart_id: int,
    body: CartPasswordIn,
    _: Dict[str, Any] = Depends(require_admin78),
):
    """Reset a cart's POS password (in case the one-time credential was lost).
    Revokes existing cart sessions so the cart must re-login with the new one."""
    _validate_password(body.password)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE cart_users_test SET password_hash = crypt(%s, gen_salt('bf')) "
            "WHERE id = %s AND role = 'cart' RETURNING id",
            (body.password, cart_id),
        )
        if not cur.fetchone():
            raise HTTPException(404, "Cart user not found")
        cur.execute(
            "UPDATE cart_sessions_test SET revoked = TRUE WHERE user_id = %s AND revoked = FALSE",
            (cart_id,),
        )
        conn.commit()
    return {"ok": True, "cart_id": cart_id}


@app.post("/v1/admin/carts/{cart_id}/revoke-sessions")
def admin_revoke_cart_sessions(cart_id: int, _: Dict[str, Any] = Depends(require_admin78)):
    """Force a cart to re-login by revoking all its active sessions (without
    changing the password). Used to boot a device that logged into the wrong
    cart, or to reset a stuck/compromised session."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM cart_users_test WHERE id = %s", (cart_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Cart user not found")
        cur.execute(
            "UPDATE cart_sessions_test SET revoked = TRUE WHERE user_id = %s AND revoked = FALSE",
            (cart_id,),
        )
        n = cur.rowcount
        conn.commit()
    return {"ok": True, "cart_id": cart_id, "revoked": n}


@app.get("/v1/admin/flags")
def admin_list_flags(_: Dict[str, Any] = Depends(require_admin78)):
    return _load_server_flags()


@app.post("/v1/admin/demo/seed")
def admin_seed_demo(reset_password: bool = False, caller: Dict[str, Any] = Depends(require_admin78)):
    """(Re)build the demo: 1 Owner ("Rohan Verma") + 2 Franchise Owners ("Ananya
    Iyer"/"Karan Mehta") with 3 fully-simulated dev-realm carts each (wired Cashflow
    board per cart, inventory, ~35 days of realistic orders), PLUS ~20 lighter
    Owner-only map-filler carts across 10 more Indian cities so the Map tab has
    broad coverage. Safe to re-run — rebuilds only its own rows (usernames/
    locations it created), never touches prod. The demo Owner is scoped to
    exactly its own carts (not the whole dev realm), so it's isolated from any
    other ad-hoc dev-realm carts/accounts.
    passwords is only populated for accounts created just now, or ALL demo
    accounts when reset_password=true — copy them immediately, never shown again."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        result = demo_seed.seed_sql(cur, caller["username"], reset_password=reset_password)
        conn.commit()
    return {"ok": True, **result}


class FlagUpdateIn(BaseModel):
    value: Any


@app.post("/v1/admin/flags/{key}")
def admin_set_flag(
    key: str,
    body: FlagUpdateIn,
    _: Dict[str, Any] = Depends(require_admin78),
):
    if not key or len(key) > 64:
        raise HTTPException(400, "Invalid flag key")
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO system_flags_test (key, value, updated_at)
            VALUES (%s, %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE
            SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (key, json.dumps(body.value)),
        )
        conn.commit()
    return {"ok": True, "key": key, "value": body.value}


# ─── Archive endpoints ────────────────────────────────────────────

class ArchiveRunIn(BaseModel):
    month: Optional[str] = None  # 'YYYY-MM', defaults to previous IST month


@app.get("/v1/admin/archive/runs")
def admin_archive_runs(_: Dict[str, Any] = Depends(require_admin78)):
    from archive import list_recent_runs, ensure_archive_tables
    ensure_archive_tables(get_conn)
    return list_recent_runs(get_conn, limit=30)


@app.post("/v1/admin/archive/run")
def admin_archive_run(
    body: ArchiveRunIn,
    authorization: Annotated[Optional[str], Header()] = None,
):
    """Synchronously run archive+rollup+purge for the requested month.
    Auth: admin78 session OR shared API_TOKEN (cron job path).
    Fails loud — HTTP 500 with error detail if any step breaks."""
    token = _extract_bearer(authorization)
    if token == API_TOKEN:
        caller = {"username": "cron"}
    else:
        caller = require_admin78(authorization)
    from archive import run_archive, ArchiveError
    try:
        return run_archive(get_conn, month_str=body.month, triggered_by=f"admin:{caller.get('username', '?')}")
    except ArchiveError as e:
        raise HTTPException(500, f"archive failed: {e}")
    except Exception as e:
        raise HTTPException(500, f"archive failed: {e}")


# ─── Sync-pull (admin → carts via FCM) ────────────────────────────

class FcmTokenIn(BaseModel):
    token: str
    platform: Optional[str] = "android"
    device_id: Optional[str] = None
    app_version: Optional[str] = None


@app.post("/v1/cart/fcm-token")
def register_fcm_token(
    body: FcmTokenIn,
    caller: Dict[str, Any] = Depends(require_cart_session),
):
    """Cart app calls this after every successful login to register/refresh its FCM token.
    Bound to the calling cart user — one physical device typically maps to one user."""
    if not body.token or len(body.token) < 20:
        raise HTTPException(400, "Invalid FCM token")
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO cart_fcm_tokens_test (token, user_id, platform, device_id, app_version)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (token) DO UPDATE SET
                user_id      = EXCLUDED.user_id,
                platform     = EXCLUDED.platform,
                device_id    = EXCLUDED.device_id,
                app_version  = EXCLUDED.app_version,
                last_seen_at = NOW()
            """,
            (body.token, caller["user_id"], body.platform or "android",
             body.device_id, body.app_version),
        )
        conn.commit()
    return {"ok": True}


class SyncPullIn(BaseModel):
    cart_user_id: Optional[int] = None  # None = broadcast to all


@app.post("/v1/admin/sync-pull")
def admin_sync_pull(
    body: SyncPullIn,
    caller: Dict[str, Any] = Depends(require_admin78),
):
    """Fan-out a silent FCM data message telling every registered cart to runSyncNow().
    Pass cart_user_id to target a single cart; omit to broadcast to all."""
    from fcm import broadcast_sync, FcmError
    try:
        return broadcast_sync(
            get_conn,
            triggered_by=f"admin:{caller.get('username', '?')}",
            user_id=body.cart_user_id,
        )
    except FcmError as e:
        raise HTTPException(500, f"FCM send failed: {e}")



@app.get("/v1/admin/sync-pull/events")
def admin_sync_pull_events(_: Dict[str, Any] = Depends(require_admin78)):
    """Recent sync-pull audit rows for the admin panel."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT id, ts, triggered_by, target_scope,
                   tokens_total, tokens_sent, tokens_failed, error
            FROM sync_pull_events_test
            ORDER BY ts DESC LIMIT 30
            """
        )
        return [dict(r) for r in cur.fetchall()]


# ─── V2 ERP POC #2 — PR-suggestion notification engine ────────────────────
# Owns nothing globally; delegates to api/pr_suggestions.py. The seam
# `compute_live_stock(cur, cart_id, ist_date)` is what POC #1 will inject
# once its cache is wired. Until then the module uses a ledger-read fallback.

@app.post("/v1/admin/pr-suggestions/run")
def admin_run_pr_suggestions(caller: Dict[str, Any] = Depends(require_admin78)):
    """Scan every prod cart's live stock and push a PR-suggestion FCM to each
    cart's FO for any ingredient below threshold. No-spam by pr_suggestions_test
    OPEN rows — only re-pushes after the breach clears. Gated by erp_v2_enabled.

    Reads static reference data (recipes/ingredients/thresholds) from the ERP
    cache via the injected compute_live_stock seam. Returns 503 if the cache
    never hydrated (e.g. DB was down at boot) — run /v1/admin/cache-refresh."""
    _require_erp_v2()
    import erp_cache
    if not erp_cache.is_ready():
        raise HTTPException(503, "ERP cache not ready — POST /v1/admin/cache-refresh first")
    # Refresh once per run so a run always sees current recipes/thresholds; the
    # cache's win is that all carts in this run then share that one fetch rather
    # than each re-querying the static tables (as the DB fallback did).
    try:
        erp_cache.hydrate(get_conn)
    except Exception as e:
        sys.stderr.write(f"[pr-suggest] cache refresh failed, using last snapshot: {e}\n")
    from pr_suggestions import run_pr_suggestions
    try:
        return run_pr_suggestions(
            get_conn,
            triggered_by=f"admin:{caller.get('username', '?')}",
            compute_live_stock=erp_cache.compute_live_stock,
        )
    except Exception as e:
        raise HTTPException(500, f"PR-suggestion run failed: {e}")


@app.post("/v1/admin/cache-refresh")
def admin_cache_refresh(_: Dict[str, Any] = Depends(require_admin78)):
    """Re-hydrate the V2 ERP reference cache on demand (recipes/ingredients/
    thresholds). Mirrors the digest manual-trigger auth pattern; a cron can
    drive this later. Returns the post-refresh cache status."""
    import erp_cache
    try:
        return {"ok": True, **erp_cache.hydrate(get_conn)}
    except Exception as e:
        raise HTTPException(500, f"Cache refresh failed: {e}")


@app.get("/v1/admin/cache-status")
def admin_cache_status(_: Dict[str, Any] = Depends(require_admin78)):
    """Inspect the ERP cache: ready flag, worker PID, row counts."""
    import erp_cache
    return erp_cache.status()


@app.get("/v1/admin/fcm-tokens")
def admin_list_fcm_tokens(_: Dict[str, Any] = Depends(require_admin78)):
    """For the admin Carts tab — show which carts have a live FCM token."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT u.id AS user_id, u.username,
                   COUNT(t.token) AS token_count,
                   MAX(t.last_seen_at)::text AS last_seen_at
            FROM cart_users_test u
            LEFT JOIN cart_fcm_tokens_test t ON t.user_id = u.id
            WHERE u.role = 'cart'
            GROUP BY u.id, u.username
            ORDER BY u.username
            """
        )
        return [dict(r) for r in cur.fetchall()]


# ─── POC: cloud-driven menu (add/hide items + reprice, no APK rebuild) ─────
# FCM only nudges carts to refetch; the payload itself always rides HTTPS.
# Gated by menu_cloud_enabled — OFF by default so this ships inert.

def _menu_cloud_enabled() -> bool:
    return bool(_load_server_flags().get("menu_cloud_enabled") is True)


@app.get("/v1/menu")
def get_cloud_menu(caller: Dict[str, Any] = Depends(require_cart_session)):
    """Carts poll this after an FCM 'menu-changed' nudge, or opportunistically
    on each sync tick. Returns enabled=false (no payload) whenever the flag
    is off. Resolution: this cart's own published menu (menu_publications_test)
    wins; else the global staged menu (menu_config_test); else nothing (bundled)."""
    if not _menu_cloud_enabled():
        return {"enabled": False, "version": 0, "payload": None}
    loc_id = caller.get("location_id")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        row = None
        if loc_id is not None:
            cur.execute("SELECT version, payload FROM menu_publications_test WHERE location_id = %s", (loc_id,))
            row = cur.fetchone()
        if not row:
            cur.execute("SELECT version, payload FROM menu_config_test WHERE id = 1")
            row = cur.fetchone()
    if not row or row["payload"] is None:
        return {"enabled": True, "version": 0, "payload": None}
    return {"enabled": True, "version": row["version"], "payload": row["payload"]}




class MenuPublishIn(BaseModel):
    payload: Any


@app.post("/v1/admin/menu/publish")
def admin_publish_menu(
    body: MenuPublishIn,
    caller: Dict[str, Any] = Depends(require_admin78),
):
    """Store a new hand-authored menu JSON and bump its version. Only fires
    the FCM 'menu-changed' nudge if menu_cloud_enabled is on — while the
    flag is off this just stages the payload for later testing, no push."""
    if body.payload is None:
        raise HTTPException(400, "payload is required")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            UPDATE menu_config_test
            SET version = version + 1, payload = %s::jsonb,
                updated_at = NOW(), updated_by = %s
            WHERE id = 1
            RETURNING version
            """,
            (json.dumps(body.payload), caller.get("username", "?")),
        )
        new_version = cur.fetchone()["version"]
        conn.commit()

    pushed = False
    push_error = None
    if _menu_cloud_enabled():
        from fcm import broadcast_menu_changed, FcmError
        try:
            broadcast_menu_changed(get_conn, triggered_by=f"admin:{caller.get('username', '?')}", version=new_version)
            pushed = True
        except FcmError as e:
            push_error = str(e)

    return {"ok": True, "version": new_version, "pushed": pushed, "push_error": push_error}


@app.get("/v1/admin/menu/current")
def admin_get_current_menu(_: Dict[str, Any] = Depends(require_admin78)):
    """For the admin panel to show what's currently staged/published."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT version, payload, updated_at, updated_by FROM menu_config_test WHERE id = 1")
        row = cur.fetchone()
    return dict(row) if row else {"version": 0, "payload": None, "updated_at": None, "updated_by": None}


# ─── Menu-driven publish (task #118) ───────────────────────────────────────
# The Menu tab edits a flat catalog (categories + items). _build_menu_payload
# turns it into the one-scroll shape the POS renders (a single "menu" tab whose
# sections are the categories). Publishing to a scope writes a per-cart row and
# nudges only those carts.

def _build_menu_payload(cur) -> Dict[str, Any]:
    """Assemble the cloud-menu JSON from the live catalog: non-hidden categories
    (sorted) → sections, each holding that category's ACTIVE items (sorted).
    Items with no/unknown category fall into a trailing 'More' section so nothing
    silently disappears. `scroll: true` tells the POS to render one scrolling page."""
    cur.execute("SELECT id, name, sort_order, color FROM menu_categories_test WHERE hidden = FALSE ORDER BY sort_order, name")
    cats = [dict(r) for r in cur.fetchall()]
    cur.execute(
        "SELECT menu_item_id, name, price, category, bg, text_color, sort_order "
        "FROM menu_prices_test WHERE active = TRUE ORDER BY sort_order, name"
    )
    items = [dict(r) for r in cur.fetchall()]

    by_cat: Dict[Optional[str], List[Dict[str, Any]]] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append({
            "id": it["menu_item_id"], "name": it["name"], "price": float(it["price"]),
            "bg": it["bg"] or "#334155", "text": it["text_color"] or "#FFFFFF",
        })

    sections = []
    known_ids = set()
    for c in cats:
        known_ids.add(c["id"])
        rows = by_cat.get(c["id"], [])
        if not rows:
            continue
        sec = {"id": c["id"], "title": c["name"], "items": rows}
        if c.get("color"):
            sec["color"] = c["color"]
        sections.append(sec)
    # Orphans: items whose category isn't a known non-hidden category row.
    orphans = []
    for cat_key, rows in by_cat.items():
        if cat_key not in known_ids:
            orphans.extend(rows)
    if orphans:
        sections.append({"id": "_more", "title": "More", "items": orphans})

    return {"scroll": True, "tabs": [{"id": "menu", "title": "Menu", "sections": sections}]}


class MenuCategoryIn(BaseModel):
    id: Optional[str] = None      # slug; auto-derived from name on create if omitted
    name: str
    color: Optional[str] = None
    hidden: Optional[bool] = False


def _slugify(s: str) -> str:
    out = "".join(ch.lower() if ch.isalnum() else "-" for ch in (s or "").strip())
    out = "-".join(p for p in out.split("-") if p)
    return out[:40] or "cat"


@app.get("/v1/dashboard/menu/categories")
def dashboard_list_menu_categories(_: Dict[str, Any] = Depends(require_dashboard_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, sort_order, color, hidden FROM menu_categories_test ORDER BY sort_order, name")
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/menu/categories")
def dashboard_create_menu_category(body: MenuCategoryIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Category name is required")
    cat_id = (body.id or _slugify(name)).strip()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM menu_categories_test")
        nxt = cur.fetchone()["n"]
        try:
            cur.execute(
                "INSERT INTO menu_categories_test (id, name, sort_order, color, hidden) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id, name, sort_order, color, hidden",
                (cat_id, name, nxt, body.color, bool(body.hidden)),
            )
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(409, f"Category '{cat_id}' already exists")
        row = cur.fetchone()
        conn.commit()
    return dict(row)


@app.put("/v1/dashboard/menu/categories/{cat_id}")
def dashboard_update_menu_category(cat_id: str, body: MenuCategoryIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE menu_categories_test SET name = COALESCE(NULLIF(%s,''), name), "
            "color = %s, hidden = %s, updated_at = NOW() WHERE id = %s "
            "RETURNING id, name, sort_order, color, hidden",
            ((body.name or '').strip(), body.color, bool(body.hidden), cat_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Category not found")
        conn.commit()
    return dict(row)


@app.delete("/v1/dashboard/menu/categories/{cat_id}")
def dashboard_delete_menu_category(cat_id: str, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM menu_prices_test WHERE category = %s", (cat_id,))
        n = cur.fetchone()[0]
        if n:
            raise HTTPException(409, f"{n} item(s) still in this category — move or delete them first")
        cur.execute("DELETE FROM menu_categories_test WHERE id = %s", (cat_id,))
        conn.commit()
    return {"ok": True}


class ReorderIn(BaseModel):
    ids: List[str]


@app.post("/v1/dashboard/menu/categories/reorder")
def dashboard_reorder_menu_categories(body: ReorderIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    with get_conn() as conn:
        cur = conn.cursor()
        for i, cid in enumerate(body.ids):
            cur.execute("UPDATE menu_categories_test SET sort_order = %s WHERE id = %s", (i, cid))
        conn.commit()
    return {"ok": True, "count": len(body.ids)}


@app.post("/v1/dashboard/menu/items/reorder")
def dashboard_reorder_menu_items(body: ReorderIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Reorder items (within a category) — ids in the desired order."""
    with get_conn() as conn:
        cur = conn.cursor()
        for i, iid in enumerate(body.ids):
            cur.execute("UPDATE menu_prices_test SET sort_order = %s WHERE menu_item_id = %s", (i, iid))
        conn.commit()
    return {"ok": True, "count": len(body.ids)}


class MenuPublishScopedIn(BaseModel):
    location_ids: List[int]


@app.get("/v1/dashboard/menu/preview")
def dashboard_menu_preview(_: Dict[str, Any] = Depends(require_dashboard_session)):
    """The exact payload a publish would send — so the Menu tab can show a live
    preview of the scrolling page before publishing."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        return _build_menu_payload(cur)


@app.post("/v1/dashboard/menu/publish-scoped")
def dashboard_publish_menu_scoped(body: MenuPublishScopedIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Build the menu from the live catalog and publish it to the chosen carts
    (each location gets its own overriding row). Nudges only those carts via FCM
    if the cloud-menu flag is on. Returns per-cart delivery + the version."""
    loc_ids = sorted({int(x) for x in (body.location_ids or [])})
    if not loc_ids:
        raise HTTPException(400, "Pick at least one cart/location to publish to")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        payload = _build_menu_payload(cur)
        cur.execute("SELECT nextval('menu_pub_version_seq') AS v")
        version = int(cur.fetchone()["v"])
        for loc_id in loc_ids:
            cur.execute(
                "INSERT INTO menu_publications_test (location_id, version, payload, updated_at, updated_by) "
                "VALUES (%s, %s, %s::jsonb, NOW(), %s) "
                "ON CONFLICT (location_id) DO UPDATE SET version = EXCLUDED.version, "
                "payload = EXCLUDED.payload, updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                (loc_id, version, json.dumps(payload), caller.get("username", "?")),
            )
        # Cart logins at those locations, for the FCM nudge.
        cur.execute("SELECT id FROM cart_users_test WHERE role = 'cart' AND location_id = ANY(%s)", (loc_ids,))
        cart_ids = [r["id"] for r in cur.fetchall()]
        conn.commit()

    pushed = {"tokens_sent": 0, "carts": []}
    push_error = None
    if _menu_cloud_enabled():
        from fcm import broadcast_menu_changed_to_carts, FcmError
        try:
            pushed = broadcast_menu_changed_to_carts(
                get_conn, triggered_by=f"menu:{caller.get('username', '?')}",
                cart_user_ids=cart_ids, version=version, scope_tag=f"menu:{caller.get('username','?')}")
        except FcmError as e:
            push_error = str(e)
    return {"ok": True, "version": version, "locations": loc_ids,
            "flag_on": _menu_cloud_enabled(), "push_error": push_error,
            "carts": pushed.get("carts", []), "tokens_sent": pushed.get("tokens_sent", 0)}


# ─── Direct-assign item stock (item-level, parallel to ingredient inventory) ──
ITEM_ASSIGN_ROLES = {"admin78", "owner", "franchise_owner", "cart_owner"}

# Hardcoded direct-assign items (owner assigns, CM enters CS). Deliberately NOT
# tied to the menu / sales — pure stock in/out. Can be routed to sales later.
ASSIGN_ITEMS = [
    {"menu_item_id": "ai_bomboloni", "name": "Bomboloni"},
    {"menu_item_id": "ai_tiramisu",  "name": "Tiramisu"},
    {"menu_item_id": "ai_korean_bun", "name": "Korean Bun"},
    {"menu_item_id": "ai_brownie",   "name": "Brownie"},
    {"menu_item_id": "ai_croissant", "name": "Croissant"},
    {"menu_item_id": "ai_ice_cream", "name": "Ice Cream"},
]
ASSIGN_ITEM_IDS = {i["menu_item_id"] for i in ASSIGN_ITEMS}


def _item_stock_rows(cur, location_id: int, ist_date: str) -> List[Dict[str, Any]]:
    """Per assign-item for one cart+day: opening (prior day's CS, carry-over),
    assigned (Σ today), closing (CM entry, None if unset), and
    missing = OS + AS − CS (None until CS entered). No sales linkage."""
    ids = [i["menu_item_id"] for i in ASSIGN_ITEMS]
    yday = (datetime.fromisoformat(ist_date) - timedelta(days=1)).date().isoformat()

    cur.execute("SELECT menu_item_id, COALESCE(SUM(qty),0) AS a FROM cart_item_assignments_test "
                "WHERE location_id=%s AND ist_date=%s AND menu_item_id = ANY(%s) GROUP BY 1",
                (location_id, ist_date, ids))
    assigned = {r["menu_item_id"]: float(r["a"]) for r in cur.fetchall()}
    cur.execute("SELECT menu_item_id, closing FROM cart_item_closing_test "
                "WHERE location_id=%s AND ist_date=%s AND menu_item_id = ANY(%s)",
                (location_id, yday, ids))
    opening = {r["menu_item_id"]: float(r["closing"]) for r in cur.fetchall()}
    cur.execute("SELECT menu_item_id, closing FROM cart_item_closing_test "
                "WHERE location_id=%s AND ist_date=%s AND menu_item_id = ANY(%s)",
                (location_id, ist_date, ids))
    closing = {r["menu_item_id"]: float(r["closing"]) for r in cur.fetchall()}

    rows = []
    for it in ASSIGN_ITEMS:
        mid = it["menu_item_id"]
        os_, a = opening.get(mid, 0.0), assigned.get(mid, 0.0)
        cs = closing.get(mid)
        rows.append({
            "menu_item_id": mid, "name": it["name"],
            "opening": os_, "assigned": a, "closing": cs,
            "available": os_ + a,                               # on hand for the day
            "missing": (os_ + a - cs) if cs is not None else None,
        })
    return rows
    

@app.get("/v1/dashboard/assignable-items")
def dashboard_assignable_items(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """The fixed direct-assign item list — the FO's assign picklist."""
    if caller["role"] not in ITEM_ASSIGN_ROLES and not _has_module(caller, "inventory", "w"):
        raise HTTPException(403, "Not allowed to assign items")
    return ASSIGN_ITEMS


class ItemAssignIn(BaseModel):
    location_id: int
    menu_item_id: str
    qty: float
    note: Optional[str] = None
    ist_date: Optional[str] = None      # defaults to today IST


@app.post("/v1/dashboard/item-assign")
def dashboard_item_assign(body: ItemAssignIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """FO/owner assigns a count of an assignable item to a cart (adds to AS).
    Scoped: non-admin can only assign to carts in their scope."""
    if caller["role"] not in ITEM_ASSIGN_ROLES and not _has_module(caller, "inventory", "w"):
        raise HTTPException(403, "Not allowed to assign items")
    _require_location_in_scope(caller, body.location_id)
    if body.qty == 0:
        raise HTTPException(400, "qty must be non-zero")
    ist_date = body.ist_date or _ist_today_date()
    if body.menu_item_id not in ASSIGN_ITEM_IDS:
        raise HTTPException(400, "Not an assignable item")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "INSERT INTO cart_item_assignments_test (location_id, menu_item_id, ist_date, qty, assigned_by, note) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (body.location_id, body.menu_item_id, ist_date, body.qty, caller["user_id"], body.note),
        )
        conn.commit()
    return {"ok": True, "location_id": body.location_id, "ist_date": ist_date}


@app.get("/v1/dashboard/item-stock")
def dashboard_item_stock(location_id: int, date: Optional[str] = None,
                         caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """EOD item status for one cart+day (opening/assigned/sold/closing/missing).
    Scoped to the caller's carts."""
    _require_location_in_scope(caller, location_id)
    ist_date = date or _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        rows = _item_stock_rows(cur, location_id, ist_date)
    return {"location_id": location_id, "date": ist_date, "items": rows}


@app.get("/v1/cart/item-stock")
def cart_item_stock(caller: Dict[str, Any] = Depends(require_cart_session)):
    """The cart's assignable-item stock for today (Items form in POS inventory)."""
    cart_id = caller["location_id"]
    ist_date = _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        rows = _item_stock_rows(cur, cart_id, ist_date)
    return {"date": ist_date, "items": rows}


class ItemClosingIn(BaseModel):
    lines: List[Dict[str, Any]]          # [{menu_item_id, closing}]
    device_ts: Optional[str] = None


@app.post("/v1/cart/item-closing")
def cart_item_closing(body: ItemClosingIn, caller: Dict[str, Any] = Depends(require_cart_session)):
    """CM submits item closing counts (CS). Keyed by device-ts business date so a
    just-before-midnight count that syncs late lands on the right day."""
    cart_id = caller["location_id"]
    ist_date = _resolve_cs_business_date(body.device_ts)
    saved = []
    with get_conn() as conn:
        cur = conn.cursor()
        for l in (body.lines or []):
            mid = l.get("menu_item_id")
            if not mid or l.get("closing") is None:
                continue
            try:
                cs = float(l["closing"])
            except (TypeError, ValueError):
                continue
            cur.execute(
                "INSERT INTO cart_item_closing_test (location_id, menu_item_id, ist_date, closing, updated_by, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, NOW()) "
                "ON CONFLICT (location_id, menu_item_id, ist_date) DO UPDATE "
                "SET closing = EXCLUDED.closing, updated_by = EXCLUDED.updated_by, updated_at = NOW()",
                (cart_id, mid, ist_date, cs, caller["user_id"]),
            )
            saved.append(mid)
        conn.commit()
    return {"ok": True, "date": ist_date, "saved": saved}


# ─── Dashboard scoped sync-pull ────────────────────────────────────────────
# When a dashboard user opens the app, nudge THEIR carts to sync now. Any
# dashboard role may call it; admin78 hits every cart, everyone else only the
# carts at their scoped locations. Debounced so a page refresh doesn't re-push;
# the manual Refresh button passes force=true. The hourly cart sync is separate
# and unaffected — this just gets fresher data the moment an owner is looking.

SYNC_PULL_DEBOUNCE_MIN = 10

@app.post("/v1/dashboard/sync-pull")
def dashboard_sync_pull(force: bool = False, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    allowed = caller["allowed_ids"]          # None = all locations (admin78/owner-full)
    scope_tag = f"dash:{caller['username']}"
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # Debounce: skip an auto-pull if this user pulled within the window.
        if not force:
            cur.execute(
                "SELECT MAX(ts) AS last, "
                "(MAX(ts) > NOW() - make_interval(mins => %s)) AS recent "
                "FROM sync_pull_events_test WHERE target_scope = %s",
                (SYNC_PULL_DEBOUNCE_MIN, scope_tag),
            )
            r = cur.fetchone()
            if r and r["recent"]:
                return {"ok": True, "skipped": True, "reason": "debounced",
                        "last_pull_at": r["last"].isoformat() if r["last"] else None,
                        "debounce_min": SYNC_PULL_DEBOUNCE_MIN, "carts": []}
        # Resolve the cart logins in scope.
        if allowed is None:
            cur.execute("SELECT id FROM cart_users_test WHERE role = 'cart' AND active = TRUE")
        elif not allowed:
            return {"ok": True, "skipped": False, "carts": [], "note": "no carts in your scope"}
        else:
            cur.execute(
                "SELECT id FROM cart_users_test "
                "WHERE role = 'cart' AND active = TRUE AND location_id = ANY(%s)",
                (allowed,),
            )
        cart_ids = [row["id"] for row in cur.fetchall()]

    from fcm import broadcast_sync_to_carts, FcmError
    try:
        res = broadcast_sync_to_carts(get_conn, triggered_by=scope_tag,
                                      cart_user_ids=cart_ids, scope_tag=scope_tag)
    except FcmError as e:
        raise HTTPException(502, f"FCM push failed: {e}")
    res["skipped"] = False
    return res


# ─── Discounts & offers ────────────────────────────────────────────────
# Owner/franchise/cart_owner/admin author offers scoped to their locations;
# carts pull the ones valid for their location. FCM only nudges a refetch.
# Applied offers land on orders as synthetic negative/zero-price line items
# (no orders_test schema change). See discounts_test in schema.sql.

OFFER_MANAGER_ROLES = {"admin78", "owner", "franchise_owner", "cart_owner"}
_OFFER_TYPES = {"PERCENTAGE", "FLAT", "BOGO"}
_OFFER_SCOPES = {"ORDER", "CATEGORY", "ITEM"}

# Columns returned to both dashboard and cart, with date/time cast to text
# so they serialize cleanly to JSON.
_OFFER_SELECT = """
    SELECT id, title, code, discount_type, discount_value, max_discount_amount,
           min_order_amount, applies_to, target_ids,
           bogo_buy_qty, bogo_reward_item_id, bogo_reward_name, bogo_reward_qty,
           location_ids,
           start_date::text AS start_date, end_date::text AS end_date,
           active_days, start_time::text AS start_time, end_time::text AS end_time,
           is_stackable, is_active, created_by_user_id, created_by,
           created_at::text AS created_at, updated_at::text AS updated_at
    FROM discounts_test
"""


def _discounts_enabled() -> bool:
    # Kill-switch (defaults ON). Lets us disable the whole engine in the field
    # without a deploy if a bad offer misbehaves.
    return _load_server_flags().get("discounts_enabled") is not False


def require_offer_manager(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    if caller["role"] not in OFFER_MANAGER_ROLES and not _has_module(caller, "offers", "w"):
        raise HTTPException(403, "You cannot manage offers")
    return caller


def _validate_offer_scope(caller: Dict[str, Any], location_ids: Optional[List[int]]) -> Optional[List[int]]:
    """Return the location_ids to store, enforcing the caller's scope.
    admin78/owner may set GLOBAL (None) or any subset they can see.
    franchise_owner/cart_owner MUST pick locations, all within their scope."""
    role = caller["role"]
    allowed = caller["allowed_ids"]   # None = unrestricted (admin78)
    clean = [int(x) for x in (location_ids or [])]
    if role in ("admin78", "owner"):
        if clean and allowed is not None:
            bad = [x for x in clean if x not in set(allowed)]
            if bad:
                raise HTTPException(403, f"Locations outside your scope: {bad}")
        return clean or None   # empty → GLOBAL
    # franchise_owner / cart_owner: must scope explicitly, within their carts
    if not clean:
        raise HTTPException(400, "Select at least one location for this offer")
    allowedset = set(allowed or [])
    bad = [x for x in clean if x not in allowedset]
    if bad:
        raise HTTPException(403, f"Locations outside your scope: {bad}")
    return clean


class OfferIn(BaseModel):
    title: str
    code: Optional[str] = None
    discount_type: str
    discount_value: float = 0
    max_discount_amount: Optional[float] = None
    min_order_amount: float = 0
    applies_to: str = "ORDER"
    target_ids: List[Any] = []
    bogo_buy_qty: Optional[int] = None
    bogo_reward_item_id: Optional[str] = None
    bogo_reward_name: Optional[str] = None
    bogo_reward_qty: Optional[int] = 1
    location_ids: Optional[List[int]] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    active_days: Optional[List[str]] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    is_stackable: bool = False
    is_active: bool = True


def _validate_offer_body(body: OfferIn):
    if not (body.title or "").strip():
        raise HTTPException(400, "Title is required")
    if body.discount_type not in _OFFER_TYPES:
        raise HTTPException(400, f"discount_type must be one of {sorted(_OFFER_TYPES)}")
    if body.applies_to not in _OFFER_SCOPES:
        raise HTTPException(400, f"applies_to must be one of {sorted(_OFFER_SCOPES)}")
    if body.discount_type == "BOGO":
        if not body.bogo_buy_qty or body.bogo_buy_qty < 1:
            raise HTTPException(400, "BOGO needs bogo_buy_qty >= 1")
        if not body.bogo_reward_item_id:
            raise HTTPException(400, "BOGO needs a reward item")
    else:
        if body.discount_value is None or body.discount_value <= 0:
            raise HTTPException(400, "discount_value must be > 0")
        if body.discount_type == "PERCENTAGE" and body.discount_value > 100:
            raise HTTPException(400, "Percentage cannot exceed 100")
    if body.applies_to in ("CATEGORY", "ITEM") and not body.target_ids:
        raise HTTPException(400, f"{body.applies_to} discount needs target_ids")


def _offer_insert_params(body: OfferIn, caller: Dict[str, Any], location_ids: Optional[List[int]]):
    return (
        body.title.strip(), (body.code or None), body.discount_type, body.discount_value,
        body.max_discount_amount, body.min_order_amount, body.applies_to,
        json.dumps(body.target_ids or []),
        body.bogo_buy_qty, body.bogo_reward_item_id, body.bogo_reward_name, body.bogo_reward_qty,
        (json.dumps(location_ids) if location_ids is not None else None),
        (body.start_date or None), (body.end_date or None),
        (json.dumps([d.lower() for d in body.active_days]) if body.active_days else None),
        (body.start_time or None), (body.end_time or None),
        bool(body.is_stackable), bool(body.is_active),
    )


@app.get("/v1/discounts")
def get_cart_discounts(caller: Dict[str, Any] = Depends(require_cart_session)):
    """Carts pull offers valid for their location. Time/day/min-order/cart-item
    eligibility is evaluated client-side against the device clock + cart, so this
    returns every ACTIVE offer scoped to the cart's location; the client filters."""
    if not _discounts_enabled():
        return {"enabled": False, "discounts": []}
    loc_id = caller.get("location_id")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # GLOBAL (location_ids NULL/empty) OR array contains this cart's location.
        cur.execute(
            _OFFER_SELECT + """
            WHERE is_active = TRUE
              AND (location_ids IS NULL
                   OR jsonb_array_length(location_ids) = 0
                   OR (%s IS NOT NULL AND location_ids @> %s::jsonb))
            ORDER BY id
            """,
            (loc_id, json.dumps([loc_id]) if loc_id is not None else "[]"),
        )
        rows = [dict(r) for r in cur.fetchall()]
    return {"enabled": True, "discounts": rows}


@app.get("/v1/dashboard/discounts")
def dashboard_list_discounts(caller: Dict[str, Any] = Depends(require_offer_manager)):
    """admin78/owner see all offers; franchise_owner/cart_owner see only the
    ones they created (so they can't edit global/admin offers)."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if caller["role"] in ("admin78", "owner"):
            cur.execute(_OFFER_SELECT + " ORDER BY is_active DESC, id DESC")
        else:
            cur.execute(_OFFER_SELECT + " WHERE created_by_user_id = %s ORDER BY is_active DESC, id DESC",
                        (caller["user_id"],))
        return [dict(r) for r in cur.fetchall()]


def _notify_discounts_changed(caller: Dict[str, Any]) -> Dict[str, Any]:
    if not _discounts_enabled():
        return {"pushed": False, "push_error": None}
    from fcm import broadcast_discounts_changed, FcmError
    try:
        broadcast_discounts_changed(get_conn, triggered_by=f"{caller['role']}:{caller.get('username', '?')}")
        return {"pushed": True, "push_error": None}
    except FcmError as e:
        return {"pushed": False, "push_error": str(e)}


@app.post("/v1/dashboard/discounts")
def dashboard_create_discount(body: OfferIn, caller: Dict[str, Any] = Depends(require_offer_manager)):
    _validate_offer_body(body)
    location_ids = _validate_offer_scope(caller, body.location_ids)
    params = _offer_insert_params(body, caller, location_ids)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            INSERT INTO discounts_test
              (title, code, discount_type, discount_value, max_discount_amount,
               min_order_amount, applies_to, target_ids,
               bogo_buy_qty, bogo_reward_item_id, bogo_reward_name, bogo_reward_qty,
               location_ids, start_date, end_date, active_days, start_time, end_time,
               is_stackable, is_active, created_by_user_id, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            params + (caller["user_id"], caller.get("username")),
        )
        new_id = cur.fetchone()["id"]
        conn.commit()
    return {"ok": True, "id": new_id, **_notify_discounts_changed(caller)}


def _load_offer_for_write(cur, offer_id: int, caller: Dict[str, Any]) -> Dict[str, Any]:
    cur.execute("SELECT id, created_by_user_id FROM discounts_test WHERE id = %s", (offer_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Offer not found")
    if caller["role"] not in ("admin78", "owner") and row["created_by_user_id"] != caller["user_id"]:
        raise HTTPException(403, "You can only edit offers you created")
    return row


@app.put("/v1/dashboard/discounts/{offer_id}")
def dashboard_update_discount(offer_id: int, body: OfferIn, caller: Dict[str, Any] = Depends(require_offer_manager)):
    _validate_offer_body(body)
    location_ids = _validate_offer_scope(caller, body.location_ids)
    params = _offer_insert_params(body, caller, location_ids)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_offer_for_write(cur, offer_id, caller)
        cur.execute(
            """
            UPDATE discounts_test SET
              title=%s, code=%s, discount_type=%s, discount_value=%s, max_discount_amount=%s,
              min_order_amount=%s, applies_to=%s, target_ids=%s::jsonb,
              bogo_buy_qty=%s, bogo_reward_item_id=%s, bogo_reward_name=%s, bogo_reward_qty=%s,
              location_ids=%s::jsonb, start_date=%s, end_date=%s, active_days=%s::jsonb,
              start_time=%s, end_time=%s, is_stackable=%s, is_active=%s, updated_at=NOW()
            WHERE id=%s
            """,
            params + (offer_id,),
        )
        conn.commit()
    return {"ok": True, "id": offer_id, **_notify_discounts_changed(caller)}


@app.delete("/v1/dashboard/discounts/{offer_id}")
def dashboard_delete_discount(offer_id: int, caller: Dict[str, Any] = Depends(require_offer_manager)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_offer_for_write(cur, offer_id, caller)
        cur.execute("DELETE FROM discounts_test WHERE id = %s", (offer_id,))
        conn.commit()
    return {"ok": True, "id": offer_id, **_notify_discounts_changed(caller)}


# ─── Attendance: staff roster, day maps, absences, clock in/out ────────────
# See handovers/attendance/attendance_spec.md. Photos → Google Drive
# (attendance_drive.py); only the Drive id + robust name land on the row.

ATTENDANCE_RADIUS_M = 100          # geofence radius, metres
ATTENDANCE_MAX_AGE_S = 300         # photo freshness window (see note below)
STAFF_ROLES = {"manager", "barista", "others"}
ATTENDANCE_EVENTS = {"in", "out"}


def _haversine_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres (WGS-84 mean radius)."""
    R = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dlmb = math.radians(float(lng2) - float(lng1))
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def require_attendance_manager(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    # Same audience as offers: admin78 / owner / franchise_owner / cart_owner.
    if caller["role"] not in OFFER_MANAGER_ROLES:
        raise HTTPException(403, "You cannot manage staff")
    return caller


# Per-module gates for custom roles: granting the module = full access to it.
# Staff and payroll are kept SEPARATE so a staff-only role never reaches salary
# data (and vice-versa). Fixed offer-manager roles keep access to both.
def require_staff_access(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    if caller["role"] in OFFER_MANAGER_ROLES or _has_module(caller, "staff", "r"):
        return caller
    raise HTTPException(403, "You cannot manage staff")


def require_payroll_access(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    if caller["role"] in OFFER_MANAGER_ROLES or _has_module(caller, "payroll", "r"):
        return caller
    raise HTTPException(403, "You cannot access payroll")


def require_staff_or_payroll(caller: Dict[str, Any] = Depends(require_dashboard_session)) -> Dict[str, Any]:
    if (caller["role"] in OFFER_MANAGER_ROLES
            or _has_module(caller, "staff", "r") or _has_module(caller, "payroll", "r")):
        return caller
    raise HTTPException(403, "Not allowed")


def _require_location_in_scope(caller: Dict[str, Any], location_id: int):
    allowed = caller["allowed_ids"]      # None = admin78 (unrestricted)
    if allowed is not None and location_id not in set(allowed):
        raise HTTPException(403, "Location outside your scope")


def _effective_map_date(cur, location_id: int, on_date: str) -> Optional[str]:
    """Latest date <= on_date that has a roster for this cart (carry-forward)."""
    cur.execute(
        "SELECT MAX(ist_date)::text AS d FROM staff_day_map_test "
        "WHERE location_id = %s AND ist_date <= %s",
        (location_id, on_date),
    )
    row = cur.fetchone()
    return row["d"] if row and row["d"] else None


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


# ── Cart-facing ──────────────────────────────────────────────────────────

@app.get("/v1/attendance/roster")
def attendance_roster(caller: Dict[str, Any] = Depends(require_cart_session)):
    """Staff mapped to this cart today (carry-forward applied) + each one's
    clock in/out status for today."""
    loc_id = caller.get("location_id")
    if not loc_id:
        return {"date": _ist_today_date(), "staff": []}
    today = _ist_today_date()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        map_date = _effective_map_date(cur, loc_id, today)
        if not map_date:
            return {"date": today, "staff": []}
        cur.execute(
            """
            SELECT s.id AS staff_id, s.name, s.role,
                   to_char(ai.captured_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS') AS in_at,
                   ai.within_geofence AS in_ok,
                   to_char(ao.captured_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS') AS out_at,
                   ao.within_geofence AS out_ok
            FROM staff_day_map_test m
            JOIN staff_test s ON s.id = m.staff_id AND s.active = TRUE
            LEFT JOIN attendance_test ai ON ai.staff_id = s.id AND ai.ist_date = %s AND ai.event = 'in'
            LEFT JOIN attendance_test ao ON ao.staff_id = s.id AND ao.ist_date = %s AND ao.event = 'out'
            WHERE m.location_id = %s AND m.ist_date = %s
            ORDER BY s.role, s.name
            """,
            (today, today, loc_id, map_date),
        )
        return {"date": today, "carry_forward": map_date != today, "staff": [dict(r) for r in cur.fetchall()]}


class ClockIn(BaseModel):
    staff_id: int
    event: str
    captured_at: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    accuracy: Optional[float] = None
    photo_b64: Optional[str] = None
    app_version: Optional[str] = None


def _process_clock(cur, caller: Dict[str, Any], item: ClockIn) -> Dict[str, Any]:
    """Validate + persist one clock event. Returns a result dict. Raises
    HTTPException for permanent rejects (bad shape / future timestamp / staff
    not on this cart's roster) so the client can drop them from its queue."""
    loc_id = caller.get("location_id")
    if item.event not in ATTENDANCE_EVENTS:
        raise HTTPException(422, f"event must be one of {sorted(ATTENDANCE_EVENTS)}")
    cap = _parse_ts(item.captured_at)
    if not cap:
        raise HTTPException(422, "captured_at is not a valid timestamp")
    now = datetime.now(timezone.utc)
    delta = (now - cap).total_seconds()
    # Reject only clearly-tampered FUTURE timestamps hard. A stale PAST photo is
    # allowed through (offline sync can arrive hours later) but flagged
    # within_freshness=false. Live-camera-only capture is what actually blocks
    # gallery/old images; this flag surfaces anything suspicious on the dash.
    if delta < -ATTENDANCE_MAX_AGE_S:
        raise HTTPException(422, "captured_at is in the future")
    within_freshness = abs(delta) <= ATTENDANCE_MAX_AGE_S

    today = _ist_today_date()
    map_date = _effective_map_date(cur, loc_id, today)
    cur.execute(
        "SELECT s.name, s.id FROM staff_day_map_test m JOIN staff_test s ON s.id = m.staff_id "
        "WHERE m.location_id = %s AND m.ist_date = %s AND s.id = %s AND s.active = TRUE",
        (loc_id, map_date, item.staff_id),
    )
    srow = cur.fetchone()
    if not srow:
        raise HTTPException(422, "Staff is not on this cart's roster today")
    if _period_locked(cur, item.staff_id, today):
        raise HTTPException(409, "This day's pay period is locked (already paid).")
    staff_name = srow["name"]

    # Geofence against the cart's configured coords.
    cur.execute("SELECT name, lat, lng FROM locations_test WHERE id = %s", (loc_id,))
    loc = cur.fetchone()
    distance_m, within = None, False
    if loc and loc["lat"] is not None and loc["lng"] is not None and item.lat is not None and item.lng is not None:
        distance_m = round(_haversine_m(loc["lat"], loc["lng"], item.lat, item.lng), 2)
        within = distance_m <= ATTENDANCE_RADIUS_M

    # Upload photo → Drive (best-effort; attendance is still recorded if Drive
    # isn't configured yet, with photo_drive_id NULL + a warning).
    photo_id, photo_nm, photo_warn = None, None, None
    if item.photo_b64:
        from attendance_drive import upload_photo, photo_name, AttendanceUploadError
        photo_nm = photo_name(loc["name"] if loc else str(loc_id), today, staff_name, item.event)
        try:
            photo_id = upload_photo(item.photo_b64, photo_nm)
        except AttendanceUploadError as e:
            photo_warn = str(e)

    # Retake = hard replace (no version trace).
    cur.execute(
        "DELETE FROM attendance_test WHERE staff_id = %s AND ist_date = %s AND event = %s",
        (item.staff_id, today, item.event),
    )
    cur.execute(
        """
        INSERT INTO attendance_test
          (staff_id, location_id, ist_date, event, captured_at, lat, lng, accuracy,
           distance_m, within_geofence, photo_drive_id, photo_name, app_version)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (item.staff_id, loc_id, today, item.event, item.captured_at, item.lat, item.lng,
         item.accuracy, distance_m, within, photo_id, photo_nm, item.app_version),
    )
    new_id = cur.fetchone()["id"]
    return {
        "id": new_id, "staff_id": item.staff_id, "event": item.event,
        "distance_m": float(distance_m) if distance_m is not None else None,
        "within_geofence": within, "within_freshness": within_freshness,
        "photo_uploaded": photo_id is not None, "photo_warning": photo_warn,
    }


@app.post("/v1/attendance/clock")
def attendance_clock(item: ClockIn, caller: Dict[str, Any] = Depends(require_cart_session)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        res = _process_clock(cur, caller, item)
        conn.commit()
    return {"ok": True, **res}


class ClockBulk(BaseModel):
    events: List[ClockIn]


@app.post("/v1/attendance/bulk")
def attendance_bulk(body: ClockBulk, caller: Dict[str, Any] = Depends(require_cart_session)):
    """Offline drain. Each event committed independently; permanent rejects
    (4xx) are reported as dropped so the client clears them from its queue."""
    accepted, dropped = [], []
    for ev in body.events:
        try:
            with get_conn() as conn:
                cur = conn.cursor(cursor_factory=RealDictCursor)
                res = _process_clock(cur, caller, ev)
                conn.commit()
            accepted.append(res)
        except HTTPException as e:
            dropped.append({"staff_id": ev.staff_id, "event": ev.event, "status": e.status_code, "detail": e.detail})
    return {"accepted": accepted, "dropped": dropped}


# ── Dashboard staff roster CRUD ────────────────────────────────────────────

class StaffIn(BaseModel):
    name: str
    phone: Optional[str] = None
    role: str = "others"
    active: bool = True
    franchise_id: Optional[int] = None       # owner/admin may set; FO forced to self
    monthly_salary: Optional[float] = None
    daily_rate: Optional[float] = None
    ot_rate_per_hour: Optional[float] = None
    paid_leaves_per_month: float = 0


def _staff_scope_clause(caller: Dict[str, Any], alias: str = "s"):
    """WHERE fragment + params limiting staff to the caller's franchise pool.
    admin78 → all; owner → their realm (is_dev=false); FO/cart_owner → own;
    custom role → the staff of the franchise(s) that own the carts in this
    role's scope (staff are franchise-pooled, so map the role's locations back
    to their franchise owners)."""
    role = caller["role"]
    if role == "admin78":
        return "TRUE", {}
    if role == "owner":
        return f"{alias}.is_dev = FALSE", {}
    if role in FRANCHISE_LIKE_ROLES:
        return f"{alias}.franchise_id = %(fr)s", {"fr": caller["user_id"]}
    allowed = caller.get("allowed_ids")
    if not allowed:
        return "FALSE", {}
    return (
        f"{alias}.franchise_id IN ("
        f"SELECT sc.user_id FROM dashboard_user_scope_test sc "
        f"JOIN cart_users_test cu ON cu.id = sc.user_id "
        f"WHERE cu.role = 'franchise_owner' AND sc.location_id = ANY(%(locs)s))",
        {"locs": allowed},
    )


def _resolve_staff_franchise(cur, caller: Dict[str, Any], requested: Optional[int]) -> int:
    """Which franchise a staff belongs to. FO/cart_owner are pinned to
    themselves; owner/admin may assign (and later reassign) any dashboard user."""
    if caller["role"] in FRANCHISE_LIKE_ROLES:
        return caller["user_id"]
    if requested is None:
        return caller["user_id"]
    cur.execute("SELECT role FROM cart_users_test WHERE id = %s", (requested,))
    r = cur.fetchone()
    if not r or r["role"] not in DASHBOARD_ROLES:
        raise HTTPException(400, "franchise_id must be a valid dashboard (owner/franchise) user")
    return requested


def _validate_staff_pay(body: "StaffIn"):
    has_daily = body.daily_rate is not None and body.daily_rate > 0
    has_monthly = body.monthly_salary is not None and body.monthly_salary > 0
    if not (has_daily or has_monthly):
        raise HTTPException(400, "Set a monthly salary or a day-wise rate (at least one)")
    if body.paid_leaves_per_month is not None and body.paid_leaves_per_month < 0:
        raise HTTPException(400, "Paid leaves cannot be negative")


@app.get("/v1/dashboard/franchises")
def dashboard_list_franchises(caller: Dict[str, Any] = Depends(require_staff_or_payroll)):
    """Dashboard users a staff pool can belong to (for the owner/admin franchise
    picker). FO/cart_owner just get themselves."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if caller["role"] in ("admin78", "owner"):
            cur.execute(
                "SELECT id, username, role FROM cart_users_test "
                "WHERE role IN ('owner','franchise_owner','cart_owner') AND active = TRUE ORDER BY username"
            )
            return [dict(r) for r in cur.fetchall()]
        return [{"id": caller["user_id"], "username": caller.get("username"), "role": caller["role"]}]


@app.get("/v1/dashboard/staff")
def dashboard_list_staff(caller: Dict[str, Any] = Depends(require_staff_access)):
    frag, params = _staff_scope_clause(caller)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            f"SELECT s.id, s.franchise_id, fu.username AS franchise_name, s.name, s.phone, "
            f"s.role, s.active, s.monthly_salary, s.daily_rate, s.ot_rate_per_hour, "
            f"s.paid_leaves_per_month FROM staff_test s "
            f"LEFT JOIN cart_users_test fu ON fu.id = s.franchise_id "
            f"WHERE {frag} ORDER BY s.role, s.name",
            params,
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/staff")
def dashboard_create_staff(body: StaffIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    if not body.name.strip():
        raise HTTPException(400, "Name is required")
    if body.role not in STAFF_ROLES:
        raise HTTPException(400, f"role must be one of {sorted(STAFF_ROLES)}")
    _validate_staff_pay(body)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        fr = _resolve_staff_franchise(cur, caller, body.franchise_id)
        cur.execute(
            "INSERT INTO staff_test (name, phone, role, active, franchise_id, is_dev, "
            "monthly_salary, daily_rate, ot_rate_per_hour, paid_leaves_per_month, "
            "created_by_user_id, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (body.name.strip(), body.phone, body.role, body.active, fr, bool(caller.get("is_dev")),
             body.monthly_salary, body.daily_rate, body.ot_rate_per_hour, body.paid_leaves_per_month or 0,
             caller["user_id"], caller.get("username")),
        )
        new_id = cur.fetchone()["id"]
        # Baseline rate version (effective from the beginning) for per-day resolution.
        cur.execute(
            "INSERT INTO staff_rate_history_test (staff_id, effective_from, daily_rate, monthly_salary, created_by) "
            "VALUES (%s, NULL, %s, %s, %s)",
            (new_id, body.daily_rate, body.monthly_salary, caller.get("username")),
        )
        conn.commit()
    return {"ok": True, "id": new_id}


def _record_rate_change(cur, staff_id, daily_rate, monthly_salary, when, by):
    """Upsert a rate version effective `when` (a YYYY-MM-DD str). Replacing an
    existing same-date version keeps history clean on repeated same-day edits."""
    cur.execute("DELETE FROM staff_rate_history_test WHERE staff_id = %s AND effective_from = %s",
                (staff_id, when))
    cur.execute(
        "INSERT INTO staff_rate_history_test (staff_id, effective_from, daily_rate, monthly_salary, created_by) "
        "VALUES (%s,%s,%s,%s,%s)",
        (staff_id, when, daily_rate, monthly_salary, by),
    )


def _load_staff_in_scope(cur, staff_id: int, caller: Dict[str, Any]) -> Dict[str, Any]:
    cur.execute("SELECT id, franchise_id, is_dev FROM staff_test WHERE id = %s", (staff_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Staff not found")
    role = caller["role"]
    if role == "admin78":
        return row
    if role == "owner":
        if row["is_dev"]:
            raise HTTPException(403, "Staff outside your realm")
        return row
    if role in FRANCHISE_LIKE_ROLES:
        if row["franchise_id"] != caller["user_id"]:
            raise HTTPException(403, "Staff outside your franchise")
        return row
    # Custom role: allow if the staff's franchise owns a cart in this role's scope.
    allowed = caller.get("allowed_ids") or []
    if allowed:
        cur.execute(
            "SELECT 1 FROM dashboard_user_scope_test sc "
            "JOIN cart_users_test cu ON cu.id = sc.user_id "
            "WHERE cu.id = %s AND cu.role = 'franchise_owner' AND sc.location_id = ANY(%s) LIMIT 1",
            (row["franchise_id"], allowed),
        )
        if cur.fetchone():
            return row
    raise HTTPException(403, "Staff outside your franchise")


@app.put("/v1/dashboard/staff/{staff_id}")
def dashboard_update_staff(staff_id: int, body: StaffIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    if body.role not in STAFF_ROLES:
        raise HTTPException(400, f"role must be one of {sorted(STAFF_ROLES)}")
    _validate_staff_pay(body)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        # If the rate changed, record a version effective today (rev 4 —
        # mid-period rate changes apply per-day from their effective date).
        cur.execute("SELECT daily_rate, monthly_salary FROM staff_test WHERE id = %s", (staff_id,))
        old = cur.fetchone()
        rate_changed = (float(old["daily_rate"] or 0) != float(body.daily_rate or 0)
                        or float(old["monthly_salary"] or 0) != float(body.monthly_salary or 0))
        # owner/admin may reassign the franchise (move staff across franchises);
        # FO/cart_owner cannot — franchise stays theirs.
        fr = _resolve_staff_franchise(cur, caller, body.franchise_id)
        cur.execute(
            "UPDATE staff_test SET name=%s, phone=%s, role=%s, active=%s, franchise_id=%s, "
            "monthly_salary=%s, daily_rate=%s, ot_rate_per_hour=%s, paid_leaves_per_month=%s WHERE id=%s",
            (body.name.strip(), body.phone, body.role, body.active, fr,
             body.monthly_salary, body.daily_rate, body.ot_rate_per_hour, body.paid_leaves_per_month or 0, staff_id),
        )
        if rate_changed:
            _record_rate_change(cur, staff_id, body.daily_rate, body.monthly_salary, _ist_today_date(), caller.get("username"))
        conn.commit()
    return {"ok": True, "id": staff_id}


@app.delete("/v1/dashboard/staff/{staff_id}")
def dashboard_delete_staff(staff_id: int, caller: Dict[str, Any] = Depends(require_staff_access)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute("DELETE FROM staff_test WHERE id = %s", (staff_id,))
        conn.commit()
    return {"ok": True, "id": staff_id}


class AbsenceIn(BaseModel):
    start_date: str
    end_date: str
    reason: Optional[str] = None


@app.post("/v1/dashboard/staff/{staff_id}/absence")
def dashboard_mark_absence(staff_id: int, body: AbsenceIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    if not _parse_ts(body.start_date + "T00:00:00") or not _parse_ts(body.end_date + "T00:00:00"):
        raise HTTPException(400, "Dates must be YYYY-MM-DD")
    if body.end_date < body.start_date:
        raise HTTPException(400, "end_date is before start_date")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute(
            "INSERT INTO staff_absence_test (staff_id, start_date, end_date, reason, created_by) "
            "VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (staff_id, body.start_date, body.end_date, body.reason, caller.get("username")),
        )
        aid = cur.fetchone()["id"]
        conn.commit()
    return {"ok": True, "id": aid}


# ── Day maps + free pool + auto-assign ─────────────────────────────────────

def _free_pool(cur, caller: Dict[str, Any], on_date: str) -> List[Dict[str, Any]]:
    """Active staff in the caller's franchise pool, not absent on `on_date`,
    not already mapped that day to any cart."""
    frag, params = _staff_scope_clause(caller)
    params["d"] = on_date
    cur.execute(
        f"""
        SELECT s.id, s.name, s.role
        FROM staff_test s
        WHERE s.active = TRUE AND {frag}
          AND NOT EXISTS (SELECT 1 FROM staff_absence_test a
                          WHERE a.staff_id = s.id AND %(d)s BETWEEN a.start_date AND a.end_date)
          AND NOT EXISTS (SELECT 1 FROM staff_day_map_test m
                          WHERE m.staff_id = s.id AND m.ist_date = %(d)s)
        ORDER BY s.role, s.name
        """,
        params,
    )
    return [dict(r) for r in cur.fetchall()]


@app.get("/v1/dashboard/staff-day")
def dashboard_staff_day(date: str, caller: Dict[str, Any] = Depends(require_staff_access)):
    if not _parse_ts(date + "T00:00:00"):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        scope_sql = "" if allowed is None else "AND m.location_id = ANY(%(ids)s)"
        cur.execute(
            f"""
            SELECT m.location_id, l.area AS location_name, s.id AS staff_id, s.name, s.role
            FROM staff_day_map_test m
            JOIN staff_test s ON s.id = m.staff_id
            JOIN locations_test l ON l.id = m.location_id
            WHERE m.ist_date = %(d)s {scope_sql}
            ORDER BY l.area, s.role, s.name
            """,
            {"ids": allowed, "d": date},
        )
        mapped = [dict(r) for r in cur.fetchall()]
        free = _free_pool(cur, caller, date)
    return {"date": date, "mapped": mapped, "free": free}


class StaffDaySetIn(BaseModel):
    location_id: int
    date: str
    staff_ids: List[int]


@app.post("/v1/dashboard/staff-day")
def dashboard_set_staff_day(body: StaffDaySetIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    """Replace one cart's roster for a day. Staff must be free that day (not
    mapped elsewhere) — the UNIQUE(ist_date, staff_id) constraint is the
    backstop against double-booking."""
    _require_location_in_scope(caller, body.location_id)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # each staff must be in the caller's franchise pool
        for sid in body.staff_ids:
            _load_staff_in_scope(cur, sid, caller)
        cur.execute("DELETE FROM staff_day_map_test WHERE location_id = %s AND ist_date = %s",
                    (body.location_id, body.date))
        for sid in body.staff_ids:
            # someone already mapped to ANOTHER cart that day → conflict
            cur.execute("SELECT 1 FROM staff_day_map_test WHERE staff_id = %s AND ist_date = %s", (sid, body.date))
            if cur.fetchone():
                conn.rollback()
                raise HTTPException(409, f"Staff {sid} is already mapped to another cart on {body.date}")
            cur.execute(
                "INSERT INTO staff_day_map_test (location_id, ist_date, staff_id, created_by) VALUES (%s,%s,%s,%s)",
                (body.location_id, body.date, sid, caller.get("username")),
            )
        conn.commit()
    return {"ok": True, "location_id": body.location_id, "date": body.date, "count": len(body.staff_ids)}


class AutoAssignCart(BaseModel):
    location_id: int
    counts: Dict[str, int] = {}      # {'manager':1,'barista':2,'others':0}
    preselected: List[int] = []      # staff pinned into this cart first


class AutoAssignIn(BaseModel):
    date: str
    carts: List[AutoAssignCart]
    absentee_ids: List[int] = []     # marked absent for `date` in the popup


@app.post("/v1/dashboard/staff-day/auto-assign")
def dashboard_auto_assign(body: AutoAssignIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    """Fill every cart in the request from the shared free pool, by role,
    randomly. Preselected staff are pinned first; remaining slots filled from
    the pool. A role that can't be fully satisfied is flagged and left
    UNASSIGNED (no partial) so the setter can free staff and re-run. Never
    double-books. Absentees are recorded as a one-day absence for `date`."""
    import random
    for c in body.carts:
        _require_location_in_scope(caller, c.location_id)
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # 1) mark absentees for the day (in-scope only)
        for sid in body.absentee_ids:
            _load_staff_in_scope(cur, sid, caller)
            cur.execute(
                "INSERT INTO staff_absence_test (staff_id, start_date, end_date, reason, created_by) "
                "VALUES (%s,%s,%s,'auto-assign',%s)",
                (sid, body.date, body.date, caller.get("username")),
            )
        # 2) build the free pool (excludes absentees just added + already-mapped)
        pool = _free_pool(cur, caller, body.date)
        by_role: Dict[str, List[Dict[str, Any]]] = {r: [] for r in STAFF_ROLES}
        for s in pool:
            by_role.setdefault(s["role"], []).append(s)
        for r in by_role:
            random.shuffle(by_role[r])
        pool_ids = {s["id"] for s in pool}

        assignments, shortages = [], []
        for c in body.carts:
            chosen: List[int] = []
            # pin preselected (must be free + in pool + in scope)
            for sid in c.preselected:
                if sid in pool_ids:
                    chosen.append(sid)
                    pool_ids.discard(sid)
                    for r in by_role:
                        by_role[r] = [s for s in by_role[r] if s["id"] != sid]
            # fill remaining per role
            pre_roles = {}
            if c.preselected:
                cur.execute("SELECT id, role FROM staff_test WHERE id = ANY(%s)", (c.preselected,))
                pre_roles = {r["id"]: r["role"] for r in cur.fetchall()}
            for role, want in (c.counts or {}).items():
                if role not in STAFF_ROLES:
                    continue
                have = sum(1 for sid in chosen if pre_roles.get(sid) == role)
                need = int(want) - have
                if need <= 0:
                    continue
                avail = by_role.get(role, [])
                if len(avail) < need:
                    shortages.append({"location_id": c.location_id, "role": role, "need": need, "available": len(avail)})
                    continue   # block this role — no partial assign
                take = avail[:need]
                by_role[role] = avail[need:]
                for s in take:
                    chosen.append(s["id"])
                    pool_ids.discard(s["id"])
            # persist this cart's chosen (replace existing map for the day)
            cur.execute("DELETE FROM staff_day_map_test WHERE location_id = %s AND ist_date = %s",
                        (c.location_id, body.date))
            for sid in chosen:
                cur.execute(
                    "INSERT INTO staff_day_map_test (location_id, ist_date, staff_id, created_by) "
                    "VALUES (%s,%s,%s,%s) ON CONFLICT (ist_date, staff_id) DO NOTHING",
                    (c.location_id, body.date, sid, caller.get("username")),
                )
            assignments.append({"location_id": c.location_id, "staff_ids": chosen})
        conn.commit()
    return {"ok": True, "date": body.date, "assignments": assignments, "shortages": shortages}


class StaffDayResetIn(BaseModel):
    date: str


@app.post("/v1/dashboard/staff-day/reset")
def dashboard_reset_staff_day(body: StaffDayResetIn, caller: Dict[str, Any] = Depends(require_staff_access)):
    """Clear the day's mappings for carts in the caller's scope only."""
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if allowed is None:
            cur.execute("DELETE FROM staff_day_map_test WHERE ist_date = %s", (body.date,))
        elif allowed:
            cur.execute("DELETE FROM staff_day_map_test WHERE ist_date = %s AND location_id = ANY(%s)",
                        (body.date, allowed))
        n = cur.rowcount
        conn.commit()
    return {"ok": True, "date": body.date, "cleared": n}


@app.get("/v1/dashboard/attendance")
def dashboard_attendance(date: str, caller: Dict[str, Any] = Depends(require_staff_access)):
    """Per-cart attended/unattended for a date: everyone mapped, with their
    clock in/out (photo, distance, geofence flag) where present."""
    if not _parse_ts(date + "T00:00:00"):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        scope_sql = "" if allowed is None else "AND m.location_id = ANY(%(ids)s)"
        cur.execute(
            f"""
            SELECT m.location_id, l.area AS location_name, s.id AS staff_id, s.name, s.role,
                   to_char(ai.captured_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS') AS in_at, ai.distance_m AS in_dist, ai.within_geofence AS in_geo,
                   ai.photo_drive_id AS in_photo, ai.within_geofence IS NOT NULL AS clocked_in,
                   to_char(ao.captured_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS') AS out_at, ao.distance_m AS out_dist, ao.within_geofence AS out_geo,
                   ao.photo_drive_id AS out_photo
            FROM staff_day_map_test m
            JOIN staff_test s ON s.id = m.staff_id
            JOIN locations_test l ON l.id = m.location_id
            LEFT JOIN attendance_test ai ON ai.staff_id = s.id AND ai.ist_date = m.ist_date AND ai.event = 'in'
            LEFT JOIN attendance_test ao ON ao.staff_id = s.id AND ao.ist_date = m.ist_date AND ao.event = 'out'
            WHERE m.ist_date = %(d)s {scope_sql}
            ORDER BY l.area, s.role, s.name
            """,
            {"ids": allowed, "d": date},
        )
        rows = [dict(r) for r in cur.fetchall()]
    # group by cart with attended/unattended tallies
    carts: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        c = carts.setdefault(r["location_id"], {
            "location_id": r["location_id"], "location_name": r["location_name"],
            "mapped": 0, "attended": 0, "unattended": 0, "staff": [],
        })
        c["mapped"] += 1
        attended = r["in_at"] is not None
        c["attended" if attended else "unattended"] += 1
        c["staff"].append(r)
    return {"date": date, "carts": list(carts.values())}


# ─── Payroll ───────────────────────────────────────────────────────────────
# Attendance → present days + shift hours over a pay period → gross; ± period
# adjustments → net. Mark-as-paid locks a payout row and posts ONE aggregated
# SALARY expense per cart into cart_operational_expenses_test (Cashflow's
# ledger), so salaries count exactly once. See handovers/attendance_rev_2.txt.

PAYROLL_BASE_HOURS = 9.25          # standard shift; OT threshold
PAYROLL_HALF_DAY_HOURS = 4.0       # shift < 4h → 0.5 day
PAYROLL_MONTHLY_DIVISOR = 30.0     # monthly salary → daily equivalent
_ADJ_TYPES = {"ADVANCE", "BONUS", "DEDUCTION", "PENALTY"}


def _valid_date(s: str) -> bool:
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", s or ""))


def _daily_equiv(daily_rate, monthly_salary):
    """A rate version → its daily-equivalent rupees. Daily wins; else monthly/30."""
    if daily_rate is not None and float(daily_rate) > 0:
        return float(daily_rate)
    if monthly_salary is not None and float(monthly_salary) > 0:
        return float(monthly_salary) / PAYROLL_MONTHLY_DIVISOR
    return 0.0


def _resolve_rate_for_day(versions, day, fallback):
    """versions: list of {effective_from(str|None), daily_rate, monthly_salary}
    sorted ascending (NULL first). Returns the daily-equivalent rate active on
    `day`, else the fallback (staff current)."""
    chosen = None
    for v in versions:
        ef = v["effective_from"]
        if ef is None or ef <= day:
            chosen = v
        else:
            break
    if chosen is None:
        return fallback
    return _daily_equiv(chosen["daily_rate"], chosen["monthly_salary"])


def _compute_payroll_rows(cur, caller, start: str, end: str, franchise_id: Optional[int]):
    """Per-staff payroll over [start, end] for the caller's franchise pool.
    Rate = daily_rate if set, else monthly_salary/30. Present days from
    attendance (½ if shift <4h; missing clock-out assumes base hrs). Paid
    leaves auto-cover rostered absences up to each staff's monthly allowance.
    OT paid at the staff's ot_rate_per_hour. Staff are NOT cart-bound."""
    frag, params = _staff_scope_clause(caller)
    params.update({"start": start, "end": end})
    extra = ""
    if franchise_id is not None:
        extra = "AND s.franchise_id = %(fr_filter)s"
        params["fr_filter"] = franchise_id
    cur.execute(
        f"SELECT s.id, s.name, s.role, s.franchise_id, fu.username AS franchise_name, "
        f"s.daily_rate, s.monthly_salary, s.ot_rate_per_hour, s.paid_leaves_per_month "
        f"FROM staff_test s LEFT JOIN cart_users_test fu ON fu.id = s.franchise_id "
        f"WHERE s.active = TRUE AND {frag} {extra} ORDER BY s.role, s.name",
        params,
    )
    staff = [dict(r) for r in cur.fetchall()]
    if not staff:
        return []
    staff_ids = [s["id"] for s in staff]

    # Attendance events, paired in/out per (staff, date).
    cur.execute(
        "SELECT staff_id, ist_date::text AS d, event, captured_at "
        "FROM attendance_test WHERE staff_id = ANY(%s) AND ist_date BETWEEN %s AND %s",
        (staff_ids, start, end),
    )
    ev: Dict[Any, Dict[str, Any]] = {}
    for r in cur.fetchall():
        ev.setdefault((r["staff_id"], r["d"]), {})[r["event"]] = r["captured_at"]

    # Rostered dates (day-map) per staff → absences = rostered w/o a clock-in.
    cur.execute(
        "SELECT staff_id, ist_date::text AS d FROM staff_day_map_test "
        "WHERE staff_id = ANY(%s) AND ist_date BETWEEN %s AND %s",
        (staff_ids, start, end),
    )
    rostered: Dict[int, set] = {}
    for r in cur.fetchall():
        rostered.setdefault(r["staff_id"], set()).add(r["d"])

    # Effective-dated rate history (rev 4): per-day rate resolves against this.
    cur.execute(
        "SELECT staff_id, effective_from::text AS effective_from, daily_rate, monthly_salary "
        "FROM staff_rate_history_test WHERE staff_id = ANY(%s) "
        "ORDER BY staff_id, effective_from ASC NULLS FIRST, id ASC",
        (staff_ids,),
    )
    rate_hist: Dict[int, List[Dict[str, Any]]] = {}
    for r in cur.fetchall():
        rate_hist.setdefault(r["staff_id"], []).append(dict(r))

    cur.execute(
        "SELECT staff_id, type, amount FROM payroll_adjustments_test "
        "WHERE staff_id = ANY(%s) AND period_start BETWEEN %s AND %s",
        (staff_ids, start, end),
    )
    adj_by_staff: Dict[int, Dict[str, float]] = {}
    for r in cur.fetchall():
        d = adj_by_staff.setdefault(r["staff_id"], {"ADVANCE": 0.0, "BONUS": 0.0, "DEDUCTION": 0.0, "PENALTY": 0.0})
        d[r["type"]] += float(r["amount"])

    cur.execute(
        "SELECT staff_id FROM payroll_payouts_test "
        "WHERE staff_id = ANY(%s) AND period_start = %s AND period_end = %s",
        (staff_ids, start, end),
    )
    paid_ids = {r["staff_id"] for r in cur.fetchall()}

    rows = []
    for s in staff:
        # Current (cached) daily-equivalent — the fallback + what's shown.
        cur_rate = _daily_equiv(s["daily_rate"], s["monthly_salary"])
        rate_basis = "daily" if (s["daily_rate"] and float(s["daily_rate"]) > 0) else (
            "monthly" if (s["monthly_salary"] and float(s["monthly_salary"]) > 0) else "unset")
        versions = rate_hist.get(s["id"], [])
        rate_missing = cur_rate <= 0 and not versions
        rate_dated = len(versions) > (1 if any(v["effective_from"] is None for v in versions) else 0)

        # Per PRESENT day: credit (½ if <4h) valued at THAT day's rate.
        present_days = 0.0
        base_present = 0.0
        ot_hours = 0.0
        unverified = 0
        present_dates = set()
        for (sid, d), pair in ev.items():
            if sid != s["id"] or "in" not in pair:
                continue
            present_dates.add(d)
            t_in, t_out = pair["in"], pair.get("out")
            if t_out:
                hours = max(0.0, (t_out - t_in).total_seconds() / 3600.0)
            else:
                hours = PAYROLL_BASE_HOURS
                unverified += 1
            credit = 0.5 if hours < PAYROLL_HALF_DAY_HOURS else 1.0
            present_days += credit
            base_present += credit * _resolve_rate_for_day(versions, d, cur_rate)
            ot_hours += max(0.0, hours - PAYROLL_BASE_HOURS)

        # Paid leaves: rostered dates w/o a clock-in, covered up to allowance,
        # valued at the current rate.
        rost = rostered.get(s["id"], set())
        absent_dates = rost - present_dates
        allowance = float(s["paid_leaves_per_month"] or 0)
        paid_leave_days = min(len(absent_dates), allowance)

        ot_rate = float(s["ot_rate_per_hour"] or 0)
        ot_pay = ot_hours * ot_rate
        gross = base_present + paid_leave_days * cur_rate + ot_pay

        a = adj_by_staff.get(s["id"], {"ADVANCE": 0.0, "BONUS": 0.0, "DEDUCTION": 0.0, "PENALTY": 0.0})
        adj_total = a["BONUS"] - (a["ADVANCE"] + a["DEDUCTION"] + a["PENALTY"])
        raw_net = gross + adj_total
        # Negative-net safeguard (rev 4 A3): floor payout to 0, flag the row.
        deductions_exceed = raw_net < 0
        net = max(0.0, raw_net)

        rows.append({
            "staff_id": s["id"], "name": s["name"], "role": s["role"],
            "franchise_id": s["franchise_id"], "franchise_name": s["franchise_name"],
            "rate": round(cur_rate, 2), "rate_basis": rate_basis, "rate_missing": rate_missing,
            "rate_dated": rate_dated,
            "ot_rate_per_hour": round(ot_rate, 2),
            "present_days": round(present_days, 1),
            "paid_leave_days": round(paid_leave_days, 1),
            "absent_days": len(absent_dates),
            "paid_leaves_allowance": allowance,
            "ot_hours": round(ot_hours, 2), "unverified_days": unverified,
            "gross_pay": round(gross, 2),
            "bonus": round(a["BONUS"], 2),
            "deductions": round(a["ADVANCE"] + a["DEDUCTION"] + a["PENALTY"], 2),
            "adjustments_total": round(adj_total, 2),
            "raw_net": round(raw_net, 2),
            "deductions_exceed": deductions_exceed,
            "net_pay": round(net, 2),
            "paid": s["id"] in paid_ids,
        })
    return rows


@app.get("/v1/dashboard/payroll")
def dashboard_payroll(start: str, end: str, franchise_id: Optional[int] = None,
                      caller: Dict[str, Any] = Depends(require_payroll_access)):
    if not _valid_date(start) or not _valid_date(end):
        raise HTTPException(400, "start and end must be YYYY-MM-DD")
    if end < start:
        raise HTTPException(400, "end is before start")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        rows = _compute_payroll_rows(cur, caller, start, end, franchise_id)
    return {"start": start, "end": end, "rows": rows}


class PayrollAdjIn(BaseModel):
    staff_id: int
    period_start: str
    period_end: str
    type: str
    amount: float
    note: Optional[str] = None


@app.get("/v1/dashboard/payroll/adjustments")
def dashboard_list_adjustments(staff_id: int, caller: Dict[str, Any] = Depends(require_payroll_access)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute(
            "SELECT id, staff_id, period_start::text, period_end::text, type, amount, note, created_at::text "
            "FROM payroll_adjustments_test WHERE staff_id = %s ORDER BY period_start DESC, id DESC",
            (staff_id,),
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/payroll/adjustments")
def dashboard_create_adjustment(body: PayrollAdjIn, caller: Dict[str, Any] = Depends(require_payroll_access)):
    if body.type not in _ADJ_TYPES:
        raise HTTPException(400, f"type must be one of {sorted(_ADJ_TYPES)}")
    if not _valid_date(body.period_start) or not _valid_date(body.period_end):
        raise HTTPException(400, "period dates must be YYYY-MM-DD")
    if body.amount <= 0:
        raise HTTPException(400, "amount must be > 0")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, body.staff_id, caller)
        if _period_locked(cur, body.staff_id, body.period_start):
            raise HTTPException(409, "That pay period is locked (already paid). Unlock it first.")
        cur.execute(
            "INSERT INTO payroll_adjustments_test (staff_id, period_start, period_end, type, amount, note, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (body.staff_id, body.period_start, body.period_end, body.type, body.amount, body.note, caller.get("username")),
        )
        aid = cur.fetchone()["id"]
        conn.commit()
    return {"ok": True, "id": aid}


@app.delete("/v1/dashboard/payroll/adjustments/{adj_id}")
def dashboard_delete_adjustment(adj_id: int, caller: Dict[str, Any] = Depends(require_payroll_access)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT staff_id FROM payroll_adjustments_test WHERE id = %s", (adj_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Adjustment not found")
        _load_staff_in_scope(cur, row["staff_id"], caller)
        cur.execute("DELETE FROM payroll_adjustments_test WHERE id = %s", (adj_id,))
        conn.commit()
    return {"ok": True, "id": adj_id}


class MarkPaidIn(BaseModel):
    start: str
    end: str
    staff_ids: List[int]


@app.post("/v1/dashboard/payroll/mark-paid")
def dashboard_mark_paid(body: MarkPaidIn, caller: Dict[str, Any] = Depends(require_payroll_access)):
    """Lock a payout per staff for [start,end] and post one aggregated SALARY
    expense per FRANCHISE into cart_operational_expenses_test (cart_id NULL,
    franchise-wide — staff aren't cart-bound). Idempotent per staff+period."""
    if not _valid_date(body.start) or not _valid_date(body.end):
        raise HTTPException(400, "start and end must be YYYY-MM-DD")
    if not body.staff_ids:
        raise HTTPException(400, "No staff selected")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        rows = _compute_payroll_rows(cur, caller, body.start, body.end, None)
        by_id = {r["staff_id"]: r for r in rows}
        paid, skipped, by_franchise = [], [], {}
        for sid in body.staff_ids:
            r = by_id.get(sid)
            if not r:
                skipped.append({"staff_id": sid, "reason": "not in scope / not active"})
                continue
            if r["paid"]:
                skipped.append({"staff_id": sid, "reason": "already paid for this period"})
                continue
            cur.execute(
                "INSERT INTO payroll_payouts_test (staff_id, location_id, period_start, period_end, "
                "present_days, ot_hours, gross_pay, adjustments_total, net_pay, paid_by) "
                "VALUES (%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (staff_id, period_start, period_end) DO NOTHING RETURNING id",
                (sid, body.start, body.end, r["present_days"], r["ot_hours"],
                 r["gross_pay"], r["adjustments_total"], r["net_pay"], caller.get("username")),
            )
            got = cur.fetchone()
            if not got:
                skipped.append({"staff_id": sid, "reason": "already paid (race)"})
                continue
            paid.append({"staff_id": sid, "payout_id": got["id"], "net_pay": r["net_pay"], "franchise_id": r["franchise_id"]})
            by_franchise.setdefault(r["franchise_id"], 0.0)
            by_franchise[r["franchise_id"]] += float(r["net_pay"])

        # One aggregated franchise-wide SALARY expense (cart_id NULL) → Cashflow.
        expense_ids = {}
        for fr_id, total in by_franchise.items():
            if total <= 0:
                continue
            cur.execute(
                "INSERT INTO cart_operational_expenses_test "
                "(franchise_id, cart_id, expense_type, comment, amount, fo_share_pct, logged_by, incurred_at, ist_date) "
                "VALUES (%s, NULL, 'SALARY', %s, %s, 100, %s, %s, %s) RETURNING id",
                (fr_id or caller["user_id"], f"Payroll {body.start}→{body.end}", total,
                 caller["user_id"], body.end, body.end),
            )
            expense_ids[fr_id] = cur.fetchone()["id"]
        for p in paid:
            eid = expense_ids.get(p["franchise_id"])
            if eid:
                cur.execute("UPDATE payroll_payouts_test SET expense_id = %s WHERE id = %s", (eid, p["payout_id"]))
        conn.commit()
    return {"ok": True, "paid": paid, "skipped": skipped, "expenses_posted": len(expense_ids)}


class StaffRateIn(BaseModel):
    daily_rate: Optional[float] = None       # null → use monthly salary
    monthly_salary: Optional[float] = None


@app.post("/v1/dashboard/staff/{staff_id}/rate")
def dashboard_update_staff_rate(staff_id: int, body: StaffRateIn, caller: Dict[str, Any] = Depends(require_payroll_access)):
    """Inline rate edit from the Payroll table (no round-trip to the Staff tab).
    Sets daily and/or monthly; day-wise wins when both present."""
    if body.daily_rate is not None and body.daily_rate < 0:
        raise HTTPException(400, "rate cannot be negative")
    if body.monthly_salary is not None and body.monthly_salary < 0:
        raise HTTPException(400, "salary cannot be negative")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute("UPDATE staff_test SET daily_rate = %s, monthly_salary = %s WHERE id = %s",
                    (body.daily_rate, body.monthly_salary, staff_id))
        # Record the change effective today (per-day rate resolution).
        _record_rate_change(cur, staff_id, body.daily_rate, body.monthly_salary, _ist_today_date(), caller.get("username"))
        conn.commit()
    return {"ok": True, "id": staff_id}


# ── Rate history + period lock/unlock (rev 4) ──────────────────────────────

class RateVersionIn(BaseModel):
    effective_from: str            # YYYY-MM-DD
    daily_rate: Optional[float] = None
    monthly_salary: Optional[float] = None


@app.get("/v1/dashboard/staff/{staff_id}/rates")
def dashboard_list_rates(staff_id: int, caller: Dict[str, Any] = Depends(require_payroll_access)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute(
            "SELECT id, effective_from::text AS effective_from, daily_rate, monthly_salary, created_at::text "
            "FROM staff_rate_history_test WHERE staff_id = %s ORDER BY effective_from ASC NULLS FIRST, id ASC",
            (staff_id,),
        )
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/staff/{staff_id}/rates")
def dashboard_add_rate_version(staff_id: int, body: RateVersionIn, caller: Dict[str, Any] = Depends(require_payroll_access)):
    if not _valid_date(body.effective_from):
        raise HTTPException(400, "effective_from must be YYYY-MM-DD")
    has_daily = body.daily_rate is not None and body.daily_rate > 0
    has_monthly = body.monthly_salary is not None and body.monthly_salary > 0
    if not (has_daily or has_monthly):
        raise HTTPException(400, "Set a monthly salary or a day-wise rate")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        _record_rate_change(cur, staff_id, body.daily_rate, body.monthly_salary, body.effective_from, caller.get("username"))
        # Keep staff_test current in sync when the newest version is today/earlier.
        if body.effective_from <= _ist_today_date():
            cur.execute("UPDATE staff_test SET daily_rate=%s, monthly_salary=%s WHERE id=%s",
                        (body.daily_rate, body.monthly_salary, staff_id))
        conn.commit()
    return {"ok": True}


@app.delete("/v1/dashboard/staff/{staff_id}/rates/{version_id}")
def dashboard_delete_rate_version(staff_id: int, version_id: int, caller: Dict[str, Any] = Depends(require_payroll_access)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute("DELETE FROM staff_rate_history_test WHERE id = %s AND staff_id = %s AND effective_from IS NOT NULL",
                    (version_id, staff_id))
        conn.commit()
    return {"ok": True}


def _period_locked(cur, staff_id: int, on_date: str) -> bool:
    """True if a paid (locked) payout covers `on_date` for this staff."""
    cur.execute(
        "SELECT 1 FROM payroll_payouts_test WHERE staff_id = %s AND %s BETWEEN period_start AND period_end LIMIT 1",
        (staff_id, on_date),
    )
    return cur.fetchone() is not None


class UnlockIn(BaseModel):
    start: str
    end: str
    staff_ids: List[int]


@app.post("/v1/dashboard/payroll/unlock")
def dashboard_unlock_period(body: UnlockIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Admin-only: reverse a Mark-Paid for a period — delete the payout locks
    AND the SALARY expense rows they posted, so the period is editable again."""
    if not _valid_date(body.start) or not _valid_date(body.end) or not body.staff_ids:
        raise HTTPException(400, "start, end (YYYY-MM-DD) and staff_ids are required")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, expense_id FROM payroll_payouts_test "
            "WHERE staff_id = ANY(%s) AND period_start = %s AND period_end = %s",
            (body.staff_ids, body.start, body.end),
        )
        payouts = cur.fetchall()
        expense_ids = {p["expense_id"] for p in payouts if p["expense_id"]}
        cur.execute(
            "DELETE FROM payroll_payouts_test WHERE staff_id = ANY(%s) AND period_start = %s AND period_end = %s",
            (body.staff_ids, body.start, body.end),
        )
        # Drop the posted SALARY expenses only if no other payout still references them.
        removed_expenses = 0
        for eid in expense_ids:
            cur.execute("SELECT 1 FROM payroll_payouts_test WHERE expense_id = %s LIMIT 1", (eid,))
            if not cur.fetchone():
                cur.execute("DELETE FROM cart_operational_expenses_test WHERE id = %s", (eid,))
                removed_expenses += 1
        conn.commit()
    return {"ok": True, "unlocked": len(payouts), "expenses_removed": removed_expenses}


@app.get("/v1/dashboard/payroll/days")
def dashboard_payroll_days(staff_id: int, start: str, end: str,
                           caller: Dict[str, Any] = Depends(require_payroll_access)):
    """Per-date clock in/out + computed hours for one staff over [start,end] —
    powers the 'Days' audit drawer before Mark Paid."""
    if not _valid_date(start) or not _valid_date(end):
        raise HTTPException(400, "start and end must be YYYY-MM-DD")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        _load_staff_in_scope(cur, staff_id, caller)
        cur.execute(
            "SELECT ist_date::text AS d, event, captured_at, within_geofence "
            "FROM attendance_test WHERE staff_id = %s AND ist_date BETWEEN %s AND %s "
            "ORDER BY ist_date",
            (staff_id, start, end),
        )
        by_date: Dict[str, Dict[str, Any]] = {}
        for r in cur.fetchall():
            by_date.setdefault(r["d"], {})[r["event"]] = r
    days = []
    for d in sorted(by_date):
        pair = by_date[d]
        t_in, t_out = pair.get("in"), pair.get("out")
        hours, unverified = None, False
        if t_in:
            if t_out:
                hours = round(max(0.0, (t_out["captured_at"] - t_in["captured_at"]).total_seconds() / 3600.0), 2)
            else:
                hours = PAYROLL_BASE_HOURS
                unverified = True
        days.append({
            "date": d,
            "in_at": t_in["captured_at"].astimezone(_IST).isoformat() if t_in else None,
            "out_at": t_out["captured_at"].astimezone(_IST).isoformat() if t_out else None,
            "in_geo": t_in["within_geofence"] if t_in else None,
            "hours": hours, "unverified": unverified,
        })
    return {"staff_id": staff_id, "start": start, "end": end, "days": days}


@app.get("/v1/admin/logs")
def admin_logs(
    since_hours: int = 24,
    username: Optional[str] = None,
    location_id: Optional[int] = None,
    status: Optional[int] = None,
    min_status: Optional[int] = None,
    path_prefix: Optional[str] = None,
    limit: int = 500,
    _: Dict[str, Any] = Depends(require_admin78),
):
    """Recent API request logs, filtered."""
    if limit > 2000:
        limit = 2000
    where = ["ts >= NOW() - (%s || ' hours')::interval"]
    params: List[Any] = [str(since_hours)]
    if username:
        where.append("username = %s")
        params.append(username)
    if location_id:
        where.append("location_id = %s")
        params.append(location_id)
    if status:
        where.append("status = %s")
        params.append(status)
    if min_status:
        where.append("status >= %s")
        params.append(min_status)
    if path_prefix:
        where.append("path LIKE %s")
        params.append(path_prefix + "%")
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            f"""
            SELECT id, ts, method, path, status, elapsed_ms,
                   username, location_id, session_prefix, client_ip, error
            FROM api_logs_test
            WHERE {where_sql}
            ORDER BY ts DESC
            LIMIT %s
            """,
            params + [limit],
        )
        rows = cur.fetchall()

        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status >= 500) AS errors_5xx,
                COUNT(*) FILTER (WHERE status = 401 OR status = 403) AS auth_denied,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS success,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%') AS partial_rejects
            FROM api_logs_test
            WHERE {where_sql}
            """,
            params,
        )
        counts = dict(cur.fetchone())

    return {"counts": counts, "rows": [dict(r) for r in rows]}


@app.get("/v1/admin/metrics")
def admin_metrics(
    since_hours: int = 24,
    _: Dict[str, Any] = Depends(require_admin78),
):
    """Aggregated telemetry for admin Overview tab. Cheap to compute — one query per widget."""
    if since_hours < 1: since_hours = 1
    if since_hours > 720: since_hours = 720

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        # KPI row
        cur.execute(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS success,
                COUNT(*) FILTER (WHERE status >= 500) AS errors_5xx,
                COUNT(*) FILTER (WHERE status = 401 OR status = 403) AS auth_denied,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%') AS partial_rejects
            FROM api_logs_test
            WHERE ts >= NOW() - (%s || ' hours')::interval
            """,
            (str(since_hours),),
        )
        kpi = dict(cur.fetchone())

        # Timeline: bucket by minute or hour depending on span
        bucket = "minute" if since_hours <= 6 else "hour"
        cur.execute(
            f"""
            SELECT
                date_trunc(%s, ts) AS bucket,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS ok,
                COUNT(*) FILTER (WHERE status BETWEEN 400 AND 499) AS c4xx,
                COUNT(*) FILTER (WHERE status >= 500) AS c5xx
            FROM api_logs_test
            WHERE ts >= NOW() - (%s || ' hours')::interval
            GROUP BY 1
            ORDER BY 1
            """,
            (bucket, str(since_hours)),
        )
        timeline = [
            {
                "bucket": r["bucket"].isoformat(),
                "ok": r["ok"], "c4xx": r["c4xx"], "c5xx": r["c5xx"],
            }
            for r in cur.fetchall()
        ]

        # Pie: requests by cart username (non-null only)
        cur.execute(
            """
            SELECT COALESCE(username, 'anon') AS name, COUNT(*) AS n
            FROM api_logs_test
            WHERE ts >= NOW() - (%s || ' hours')::interval
            GROUP BY 1
            ORDER BY n DESC
            LIMIT 10
            """,
            (str(since_hours),),
        )
        by_user = [dict(r) for r in cur.fetchall()]

        # Pie: top endpoints by hit count
        cur.execute(
            """
            SELECT path AS name, COUNT(*) AS n
            FROM api_logs_test
            WHERE ts >= NOW() - (%s || ' hours')::interval
            GROUP BY 1
            ORDER BY n DESC
            LIMIT 5
            """,
            (str(since_hours),),
        )
        by_path = [dict(r) for r in cur.fetchall()]

        # Bar: login attempts per cart, success vs failure
        cur.execute(
            """
            SELECT
                COALESCE(username, 'anon') AS name,
                COUNT(*) FILTER (WHERE status = 200) AS ok,
                COUNT(*) FILTER (WHERE status = 401 OR status = 403) AS fail
            FROM api_logs_test
            WHERE ts >= NOW() - (%s || ' hours')::interval
              AND path = '/v1/cart/login'
            GROUP BY 1
            ORDER BY (COUNT(*) FILTER (WHERE status = 200) + COUNT(*) FILTER (WHERE status = 401 OR status = 403)) DESC
            LIMIT 10
            """,
            (str(since_hours),),
        )
        login_bar = [dict(r) for r in cur.fetchall()]

    return {
        "since_hours": since_hours,
        "kpi": kpi,
        "timeline": timeline,
        "timeline_bucket": bucket,
        "by_user": by_user,
        "by_path": by_path,
        "login_bar": login_bar,
    }


@app.get("/v1/admin/telemetry")
def admin_telemetry(
    since_seconds: int = 3600,
    bucket_seconds: Optional[int] = None,
    location_id: Optional[int] = None,
    username: Optional[str] = None,
    min_status: Optional[int] = None,
    path_prefix: Optional[str] = None,
    tail_limit: int = 100,
    _: Dict[str, Any] = Depends(require_admin78),
):
    """Single-call telemetry payload for live admin Overview.
    since_seconds: window size, default 1h. bucket_seconds: auto if omitted.
    Rest are filter narrowings (all optional). Returns kpi/timeline/by_loc/by_cart/tail."""
    if since_seconds < 30: since_seconds = 30
    if since_seconds > 30 * 24 * 3600: since_seconds = 30 * 24 * 3600
    if bucket_seconds is None:
        if since_seconds <= 15 * 60:      bucket_seconds = 30
        elif since_seconds <= 60 * 60:    bucket_seconds = 60
        elif since_seconds <= 6 * 3600:   bucket_seconds = 5 * 60
        elif since_seconds <= 24 * 3600:  bucket_seconds = 15 * 60
        elif since_seconds <= 72 * 3600:  bucket_seconds = 60 * 60
        else:                             bucket_seconds = 3 * 60 * 60
    if tail_limit > 500: tail_limit = 500

    where = ["ts >= NOW() - (%s || ' seconds')::interval"]
    params: List[Any] = [str(since_seconds)]
    if location_id is not None:
        where.append("location_id = %s"); params.append(location_id)
    if username:
        where.append("username = %s"); params.append(username)
    if min_status is not None:
        where.append("status >= %s"); params.append(min_status)
    if path_prefix:
        where.append("path LIKE %s"); params.append(path_prefix + "%")
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        # KPI
        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS success,
                COUNT(*) FILTER (WHERE status BETWEEN 400 AND 499 AND status NOT IN (401, 403)) AS c4xx,
                COUNT(*) FILTER (WHERE status >= 500) AS c5xx,
                COUNT(*) FILTER (WHERE status IN (401, 403)) AS auth_denied,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%') AS partial_rejects,
                COALESCE(ROUND(AVG(elapsed_ms))::int, 0) AS avg_ms,
                COALESCE(MAX(elapsed_ms), 0) AS max_ms
            FROM api_logs_test WHERE {where_sql}
            """,
            params,
        )
        kpi = dict(cur.fetchone())

        # Timeline — bucket by dynamic interval, stacked series
        cur.execute(
            f"""
            SELECT
                to_timestamp(floor(EXTRACT(epoch FROM ts) / %s) * %s) AS bucket,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS ok,
                COUNT(*) FILTER (WHERE status IN (401, 403))       AS auth,
                COUNT(*) FILTER (WHERE status BETWEEN 400 AND 499 AND status NOT IN (401, 403)) AS c4xx,
                COUNT(*) FILTER (WHERE status >= 500)              AS c5xx,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%')    AS partial,
                COALESCE(MAX(elapsed_ms), 0)                       AS max_ms
            FROM api_logs_test WHERE {where_sql}
            GROUP BY 1 ORDER BY 1
            """,
            [bucket_seconds, bucket_seconds] + params,
        )
        timeline = [
            {
                "bucket": r["bucket"].isoformat(),
                "ok": r["ok"], "auth": r["auth"], "c4xx": r["c4xx"], "c5xx": r["c5xx"],
                "partial": r["partial"], "max_ms": r["max_ms"],
            }
            for r in cur.fetchall()
        ]

        # By location
        cur.execute(
            f"""
            SELECT
                location_id,
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS ok,
                COUNT(*) FILTER (WHERE status IN (401, 403)) AS auth,
                COUNT(*) FILTER (WHERE status BETWEEN 400 AND 499 AND status NOT IN (401, 403)) AS c4xx,
                COUNT(*) FILTER (WHERE status >= 500) AS c5xx,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%') AS partial
            FROM api_logs_test WHERE {where_sql}
            GROUP BY 1 ORDER BY total DESC LIMIT 30
            """,
            params,
        )
        by_loc = [dict(r) for r in cur.fetchall()]

        # By cart (username)
        cur.execute(
            f"""
            SELECT
                COALESCE(username, 'anon') AS name,
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status BETWEEN 200 AND 299) AS ok,
                COUNT(*) FILTER (WHERE status IN (401, 403)) AS auth,
                COUNT(*) FILTER (WHERE status BETWEEN 400 AND 499 AND status NOT IN (401, 403)) AS c4xx,
                COUNT(*) FILTER (WHERE status >= 500) AS c5xx,
                COUNT(*) FILTER (WHERE error LIKE 'skipped=%%') AS partial
            FROM api_logs_test WHERE {where_sql}
            GROUP BY 1 ORDER BY total DESC LIMIT 30
            """,
            params,
        )
        by_cart = [dict(r) for r in cur.fetchall()]

        # Tail — recent events, prioritise non-2xx
        cur.execute(
            f"""
            SELECT id, ts, method, path, status, elapsed_ms,
                   username, location_id, client_ip, error
            FROM api_logs_test WHERE {where_sql}
            ORDER BY (status BETWEEN 200 AND 299) ASC, ts DESC
            LIMIT %s
            """,
            params + [tail_limit],
        )
        tail = [dict(r) for r in cur.fetchall()]

        # Locations lookup for labels
        cur.execute("SELECT id, name, state, city, area FROM locations_test")
        locations = [dict(r) for r in cur.fetchall()]

    return {
        "server_now": datetime.now(timezone.utc).isoformat(),
        "since_seconds": since_seconds,
        "bucket_seconds": bucket_seconds,
        "kpi": kpi,
        "timeline": timeline,
        "by_loc": by_loc,
        "by_cart": by_cart,
        "tail": tail,
        "locations": locations,
    }


@app.get("/v1/health")
def health(authorized: bool = Depends(verify_token)):
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
        return {"db": "ok"}
    except Exception as e:
        raise HTTPException(503, f"db error: {e}")


@app.get("/v1/locations")
def list_locations(authorized: bool = Depends(verify_token)):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT id, name, shop_id, state, city, area
            FROM locations_test
            ORDER BY shop_id, state NULLS LAST, city NULLS LAST, area NULLS LAST, name
        """)
        return [dict(r) for r in cur.fetchall()]


def _load_server_flags() -> Dict[str, Any]:
    """All system_flags_test rows as {key: value}. Cart apps cache this on each sync.
    Plus one computed key: phonepe_sandbox_location_ids (dev-realm carts that
    get the PhonePe sandbox QR — see _pay_sandbox_location_ids)."""
    try:
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("SELECT key, value FROM system_flags_test")
            flags = {r["key"]: r["value"] for r in cur.fetchall()}
            flags["phonepe_sandbox_location_ids"] = _pay_sandbox_location_ids(cur)
            # Per-cart UPI QR (v2.8.1): options + which one each cart shows.
            if not isinstance(flags.get("upi_qr_options"), list):
                flags["upi_qr_options"] = _DEFAULT_UPI_QR_OPTIONS
            if not isinstance(flags.get("cart_qr_mode"), dict):
                flags["cart_qr_mode"] = {}
            return flags
    except Exception:
        return {}


# Unauthenticated public projection of server_flags. The LoginScreen
# calls this on mount so a FRESH install (never logged in → no cached
# flags) can still render the Continue-as-guest button. Only whitelisted
# keys are exposed to keep this from leaking sensitive config.
_PUBLIC_FLAG_KEYS = {"guest_mode_enabled"}

@app.get("/v1/public-flags")
def public_flags():
    all_flags = _load_server_flags()
    return {k: v for k, v in all_flags.items() if k in _PUBLIC_FLAG_KEYS}


def _decrement_stock_for_order(cur, order_id, location_id, items, created_at):
    """Explode an order's items through recipes into ONE aggregated 'sale' ledger
    row per ingredient (negative delta, in the ingredient's stock_unit), stamped
    at the order's own time. Aggregating per ingredient (not per recipe line) means
    an order with the same ingredient in two drinks debits the sum, not just one.
    Idempotent via the partial unique index (ref, ingredient_id) WHERE kind='sale'.
    Items without a recipe are silently skipped (unknown consumption)."""
    qty_by_item = {}
    for it in (items or []):
        mid = it.get("menu_item_id")
        if not mid:
            continue
        try:
            q = float(it.get("qty") or 0)
        except (TypeError, ValueError):
            q = 0
        if q > 0:
            qty_by_item[mid] = qty_by_item.get(mid, 0) + q
    if not qty_by_item:
        return 0
    cur.execute(
        "SELECT menu_item_id, ingredient_id, qty, to_stock_factor "
        "FROM recipes_test WHERE menu_item_id = ANY(%s)",
        (list(qty_by_item.keys()),),
    )
    usage = {}   # ingredient_id -> base units consumed
    for mid, ing_id, rqty, factor in cur.fetchall():
        usage[ing_id] = usage.get(ing_id, 0) + qty_by_item[mid] * float(rqty) * float(factor)
    n = 0
    for ing_id, base_units in usage.items():
        if base_units <= 0:
            continue
        cur.execute(
            "INSERT INTO stock_ledger_test (location_id, ingredient_id, ts, delta, kind, ref) "
            "VALUES (%s, %s, %s, %s, 'sale', %s) "
            "ON CONFLICT (ref, ingredient_id) WHERE kind = 'sale' DO NOTHING",
            (location_id, ing_id, created_at, -base_units, order_id),
        )
        n += 1
    return n


@app.post("/v1/orders/bulk")
def bulk_orders(
    request: Request,
    body: BulkOrders,
    authorization: Annotated[Optional[str], Header()] = None,
):
    """Cart pushes orders for its own location. Shared API_TOKEN can push any
    location (used by future admin/backfill scripts). Cart session tokens are
    pinned to their user.location_id — mismatched orders are rejected."""
    token = _extract_bearer(authorization)
    enforced_location_id: Optional[int] = None
    if token == API_TOKEN:
        pass
    else:
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                """
                SELECT u.location_id, u.active
                FROM cart_sessions_test s
                JOIN cart_users_test u ON u.id = s.user_id
                WHERE s.token = %s AND s.revoked = FALSE
                """,
                (token,),
            )
            row = cur.fetchone()
            if not row or not row["active"]:
                raise HTTPException(401, "Invalid or revoked token")
            enforced_location_id = row["location_id"]

    if not body.orders:
        return {"accepted": [], "skipped": []}

    accepted: List[str] = []
    skipped: List[Dict[str, str]] = []
    to_decrement: List[tuple] = []   # (order_id, location_id, items, created_at) for newly-inserted orders

    with get_conn() as conn:
        cur = conn.cursor()
        for order in body.orders:
            if enforced_location_id is not None and order.location_id != enforced_location_id:
                skipped.append({"id": order.id, "reason": f"location mismatch: session pinned to {enforced_location_id}"})
                continue
            try:
                items_payload = [item.model_dump() for item in order.items]
                # Backfill split-payment columns for pre-2.0.2 clients that only
                # send payment_method+total. New clients send both amounts
                # explicitly (mix orders have both > 0).
                if order.cash_amount is None and order.upi_amount is None:
                    cash_amt = order.total if order.payment_method == 'cash' else 0
                    upi_amt  = order.total if order.payment_method == 'upi'  else 0
                else:
                    cash_amt = float(order.cash_amount or 0)
                    upi_amt  = float(order.upi_amount  or 0)
                # Backfill subtotal for pre-2.0.7 clients. Derive from total +
                # discount_pct where possible; else fall back to total (0% off).
                if order.subtotal is not None:
                    subtotal_val = float(order.subtotal)
                else:
                    disc = float(order.discount_pct or 0)
                    if 0 < disc < 100:
                        subtotal_val = round(float(order.total) / (1 - disc / 100.0), 2)
                    else:
                        subtotal_val = float(order.total)
                # PhonePe QR: the server decides what the UPI part is worth
                # (confirmed / marked paid / manual QR). Skipped on re-sync of
                # an order we already hold, so anomalies aren't logged twice.
                pay_txn, upi_ver = None, None
                if order.payment_txn_id or order.upi_verification:
                    cur.execute("SELECT 1 FROM orders_test WHERE id = %s", (order.id,))
                    if cur.fetchone() is None:
                        pay_txn, upi_ver = _pay_resolve_order(
                            conn.cursor(cursor_factory=RealDictCursor), order, upi_amt)
                cur.execute("""
                    INSERT INTO orders_test (
                        id, location_id, created_at, ist_date,
                        items, total, payment_method,
                        cash_given, change_returned,
                        qr_id, qr_nickname, app_version,
                        discount_pct, taken_as_guest,
                        cash_amount, upi_amount, subtotal, contact,
                        payment_txn_id, upi_verification, server_received_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s,
                        %s, %s, %s,
                        %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, NOW()
                    )
                    ON CONFLICT (id) DO NOTHING
                """, (
                    order.id, order.location_id, order.created_at, order.ist_date,
                    json.dumps(items_payload),
                    order.total, order.payment_method,
                    order.cash_given, order.change_returned,
                    order.qr_id, order.qr_nickname, order.app_version,
                    order.discount_pct or 0,
                    bool(order.taken_as_guest),
                    cash_amt, upi_amt, subtotal_val,
                    (order.contact or None),
                    pay_txn, upi_ver,
                ))
                if cur.rowcount == 1:   # newly inserted (not a re-sync duplicate)
                    to_decrement.append((order.id, order.location_id, items_payload, order.created_at))
                accepted.append(order.id)
            except Exception as e:
                skipped.append({"id": order.id, "reason": str(e)})
        conn.commit()

    # Auto-decrement stock for newly-accepted orders. Decoupled from order save:
    # a separate connection, committed per order, so an inventory hiccup (e.g. a
    # bad recipe) never blocks or loses an order. Missing rows are recovered by
    # the backfill endpoint.
    if to_decrement:
        try:
            with get_conn() as conn2:
                cur2 = conn2.cursor()
                for oid, loc, its, ts in to_decrement:
                    try:
                        _decrement_stock_for_order(cur2, oid, loc, its, ts)
                        conn2.commit()
                    except Exception as e:
                        conn2.rollback()
                        sys.stderr.write(f"[decrement] order={oid} failed: {e}\n")
        except Exception as e:
            sys.stderr.write(f"[decrement] batch failed: {e}\n")

    if skipped:
        request.state.skipped_count = len(skipped)
        request.state.skipped_reasons = ";".join(
            sorted({s["reason"].split(":")[0] for s in skipped})
        )[:200]
        sys.stderr.write(
            f"[bulk_orders] session={enforced_location_id} accepted={len(accepted)} "
            f"skipped={len(skipped)} reasons={request.state.skipped_reasons}\n"
        )
        sys.stderr.flush()

    return {"accepted": accepted, "skipped": skipped, "server_flags": _load_server_flags()}


@app.get("/v1/orders")
def list_orders(
    location_id: Optional[int] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    limit: int = 200,
    authorized: bool = Depends(verify_token)
):
    # Cap the row limit so a client can't request an unbounded scan.
    if limit > MAX_ORDERS_LIMIT:
        limit = MAX_ORDERS_LIMIT
    if limit < 1:
        limit = 1

    where_clauses = ["1=1"]
    params: List[Any] = []
    if location_id:
        where_clauses.append("o.location_id = %s")
        params.append(location_id)
    # from/to filter on ist_date (YYYY-MM-DD), inclusive on both ends.
    if from_date:
        where_clauses.append("o.ist_date >= %s")
        params.append(from_date)
    if to_date:
        where_clauses.append("o.ist_date <= %s")
        params.append(to_date)
    where_sql = " AND ".join(where_clauses)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            SELECT
                o.id, o.location_id, o.created_at, o.ist_date,
                o.items, o.total, o.payment_method,
                o.cash_given, o.change_returned,
                o.qr_id, o.qr_nickname, o.app_version,
                o.discount_pct, o.server_received_at,
                o.cash_amount, o.upi_amount, o.subtotal,
                o.payment_txn_id, o.upi_verification,
                l.name  AS location_name,
                l.state AS location_state,
                l.city  AS location_city,
                l.area  AS location_area
            FROM orders_test o
            LEFT JOIN locations_test l ON l.id = o.location_id
            WHERE {where_sql}
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT %s
        """, params + [limit])
        return [dict(r) for r in cur.fetchall()]


@app.get("/v1/sales/global")
def sales_global(authorized: bool = Depends(verify_token)):
    """All-time totals + per-location breakdown."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT
                COUNT(*) AS order_count,
                COALESCE(SUM(total), 0) AS revenue,
                COALESCE(SUM(cash_amount), 0) AS cash_revenue,
                COALESCE(SUM(upi_amount),  0) AS upi_revenue,
                COUNT(*) FILTER (WHERE cash_amount > 0) AS cash_orders,
                COUNT(*) FILTER (WHERE upi_amount  > 0) AS upi_orders
            FROM orders_test
        """)
        global_row = dict(cur.fetchone())

        cur.execute("""
            SELECT
                l.id   AS location_id,
                l.name AS location_name,
                COUNT(o.id) AS order_count,
                COALESCE(SUM(o.total), 0) AS revenue
            FROM locations_test l
            LEFT JOIN orders_test o ON o.location_id = l.id
            GROUP BY l.id, l.name
            ORDER BY revenue DESC NULLS LAST
        """)
        by_location = [dict(r) for r in cur.fetchall()]

    return {"global": global_row, "by_location": by_location}


@app.post("/v1/inventory/bulk")
def bulk_inventory(body: BulkInventory, authorized: bool = Depends(verify_token)):
    if not body.inventory_days:
        return {"accepted": [], "skipped": []}

    accepted: List[str] = []
    skipped: List[Dict[str, str]] = []

    with get_conn() as conn:
        cur = conn.cursor()
        for inv in body.inventory_days:
            key = f"{inv.location_id}_{inv.date}"
            try:
                cur.execute("""
                    INSERT INTO inventory_days_test (
                        location_id, date, items, updated_at, app_version, server_received_at
                    ) VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (location_id, date) DO UPDATE SET
                        items = EXCLUDED.items,
                        updated_at = EXCLUDED.updated_at,
                        app_version = EXCLUDED.app_version,
                        server_received_at = NOW()
                    WHERE EXCLUDED.updated_at > inventory_days_test.updated_at
                """, (
                    inv.location_id, inv.date, json.dumps(inv.items),
                    inv.updated_at, inv.app_version,
                ))
                accepted.append(key)
            except Exception as e:
                skipped.append({"key": key, "reason": str(e)})
        conn.commit()

    return {"accepted": accepted, "skipped": skipped}


# ─── Daily email digest ──────────────────────────────────────────

INVENTORY_LABELS = {
    "cups_big": "Big Cups",
    "cups_small": "Small Cups",
    "milk_qty": "Milk (raw)",
    "milk_made": "Milk (made)",
    "coffee_bottles": "Coffee Bottles",
    "orange_juice": "Orange Juice",
    "coconut_water": "Coconut Water",
    "chocolate_syrup": "Chocolate Syrup",
    "ice": "Ice",
    "tissue": "Tissue Paper",
    "black_coffee": "Black Coffee",
    "sugar_packet": "Sugar Packets",
    "gloves": "Hand Gloves",
    "straws": "Straws",
    "babaloni_cups": "Babaloni Cups",
    "coffee_vanilla": "Coffee Vanilla",
    "coffee_original": "Coffee Original",
    "coffee_hazelnut": "Coffee Hazelnut",
    "coffee_caramel": "Coffee Caramel",
    "espresso": "Espresso",
    "fillcoff_premium": "Fillcoff Premium",
}


def _ist_yesterday_date():
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = datetime.now(timezone.utc) + ist_offset
    return (now_ist - timedelta(days=1)).date().isoformat()

def _ist_today_date():
    ist_offset = timedelta(hours=5, minutes=30)
    return (datetime.now(timezone.utc) + ist_offset).date().isoformat()


def _resolve_cs_business_date(device_ts: Optional[str]) -> str:
    """Which business date a closing-stock (CS) packet writes to.

    Default is the server's IST date — which finalizes yesterday at IST
    midnight. But a count physically taken just before midnight can sync AFTER
    it (offline drain), and would then land in the wrong day's slot. So honor
    the device timestamp's IST date ONLY when it is *yesterday* AND the server
    is still inside the 00:00–02:59 IST grace window. Any other case (arbitrary
    backdating, normal same-day close) stays locked to the server date, keeping
    the finalize-at-midnight guard intact.
    (handovers/inventory/inventory_CS_reserch_1.txt — Option 1.)"""
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = datetime.now(timezone.utc) + ist_offset
    server_date = now_ist.date().isoformat()
    if not device_ts:
        return server_date
    try:
        dt = datetime.fromisoformat(str(device_ts).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return server_date
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)   # APK sends UTC (toISOString)
    dev_date = (dt.astimezone(timezone.utc) + ist_offset).date().isoformat()
    yesterday = (now_ist - timedelta(days=1)).date().isoformat()
    if dev_date == yesterday and now_ist.hour < 3:
        return dev_date
    return server_date


def _ist_auto_digest_date(configured_hour: int = 23):
    """Date the unscheduled auto-digest should cover. GitHub Actions cron
    can fire late (runner queue congestion) — if 'now' hasn't reached the
    configured hour yet, this tick is still catching up on last night's
    digest (rolled past midnight), so report yesterday. Once past the
    configured hour, report today."""
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = datetime.now(timezone.utc) + ist_offset
    if now_ist.hour < configured_hour:
        return (now_ist - timedelta(days=1)).date().isoformat()
    return now_ist.date().isoformat()


def _digest_payments_html(pay: Optional[Dict[str, Any]]) -> str:
    """PhonePe QR exceptions block for the digest — omitted when the cart had
    none (carts not on the PhonePe QR never show it)."""
    if not pay or not any(pay.get(k) for k in ("manual_qr_cnt", "marked_unverified_cnt", "late_cnt", "anomaly_cnt")):
        return ""
    row = lambda label, val, warn=False: (
        f'<tr><td style="padding:6px 12px;border-bottom:1px solid #eee">{label}</td>'
        f'<td style="padding:6px 12px;border-bottom:1px solid #eee;text-align:right;font-weight:600;'
        f'color:{"#b42318" if warn else "#3e2723"}">{val}</td></tr>')
    return (
        '<h2 style="margin:0 0 8px;font-size:14px;color:#4a2711">Payment exceptions (check at EOD)</h2>'
        '<table style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e8d5bc;margin-bottom:24px">'
        + row("PhonePe-confirmed UPI", f"Rs.{int(pay['phonepe_amt']):,} ({pay['phonepe_cnt']})")
        + row("Manual QR bills", f"Rs.{int(pay['manual_qr_amt']):,} ({pay['manual_qr_cnt']})", pay["manual_qr_cnt"] > 0)
        + row("Marked paid, not confirmed", f"Rs.{int(pay['marked_unverified_amt']):,} ({pay['marked_unverified_cnt']})",
              pay["marked_unverified_cnt"] > 0)
        + row("Late payments on closed bills", pay["late_cnt"], pay["late_cnt"] > 0)
        + row("Other anomalies", pay["anomaly_cnt"], pay["anomaly_cnt"] > 0)
        + "</table>")


def _build_digest_html(location: str, date_str: str, sales: Dict[str, Any], inv_rows: List[Dict[str, Any]],
                       payments: Optional[Dict[str, Any]] = None) -> str:
    inv_html = "".join(
        f'<tr><td style="padding:6px 12px;border-bottom:1px solid #eee">{r["label"]}</td>'
        f'<td style="padding:6px 12px;border-bottom:1px solid #eee;text-align:right;font-weight:600">{r["closing"]}</td></tr>'
        for r in inv_rows
    ) or '<tr><td colspan="2" style="padding:8px 12px;color:#888">No inventory recorded.</td></tr>'

    return f"""\
<!doctype html>
<html><body style="margin:0;padding:0;background:#f5f1ec;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#3e2723">
  <div style="max-width:560px;margin:0 auto;padding:24px;background:#fff;border-radius:8px;margin-top:24px;border:1px solid #e8d5bc">
    <h1 style="margin:0 0 4px;font-size:22px;color:#4a2711">Fillcoff Daily Digest</h1>
    <p style="margin:0 0 24px;color:#8b6f4a;font-size:13px">
      {location} · business day {date_str}
    </p>

    <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:24px">
      <tr><td style="padding:8px 12px;color:#666">Revenue</td>
          <td style="padding:8px 12px;text-align:right;font-weight:700;font-size:18px">Rs.{int(sales['revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666;border-top:1px solid #eee">Cash</td>
          <td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">Rs.{int(sales['cash_revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666">UPI</td>
          <td style="padding:8px 12px;text-align:right">Rs.{int(sales['upi_revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666;border-top:1px solid #eee">Orders</td>
          <td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">{sales['order_count']}</td></tr>
      <tr><td style="padding:8px 12px;color:#666">Items sold</td>
          <td style="padding:8px 12px;text-align:right">{int(sales['total_items_sold'])}</td></tr>
    </table>

    {_digest_payments_html(payments)}
    <h2 style="margin:0 0 8px;font-size:14px;color:#4a2711">Inventory remaining for tomorrow (top 5 lowest)</h2>
    <table style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e8d5bc;border-radius:6px;overflow:hidden">
      <thead>
        <tr style="background:#faf4ec">
          <th style="padding:8px 12px;text-align:left;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Item</th>
          <th style="padding:8px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Closing</th>
        </tr>
      </thead>
      <tbody>
        {inv_html}
      </tbody>
    </table>

    <p style="margin:28px 0 0;font-size:11px;color:#a89478;text-align:center">
      Automated. Do not reply.
    </p>
  </div>
</body></html>
"""


class DigestTriggerIn(BaseModel):
    date: Optional[str] = None  # 'YYYY-MM-DD' IST; defaults to today when omitted


@app.post("/v1/admin/digest/trigger")
def admin_trigger_digest(
    body: DigestTriggerIn = DigestTriggerIn(),
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Manually fire the digest for a given IST date (dev excluded). Email is sent by
    GitHub Actions (Render blocks SMTP), so this dispatches the workflow with the
    chosen date as input; the workflow marks a 'manual' run for that date which
    suppresses that day's automated digest."""
    date_str = (body.date or "").strip() or _ist_today_date()
    try:
        datetime.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(400, f"Invalid date '{date_str}', expected YYYY-MM-DD")
    # Render's secret UI doesn't always trim on paste — a stray trailing "\n"
    # makes GitHub reject the Bearer header with a 404.
    token = (os.environ.get("GH_DISPATCH_TOKEN") or "").strip()
    if not token:
        raise HTTPException(
            501,
            "Email is sent by GitHub Actions. Set GH_DISPATCH_TOKEN (a PAT with "
            "actions:write) on Render to enable this button, or run the 'Daily "
            "Digest' workflow manually from GitHub.",
        )
    url = "https://api.github.com/repos/stackfusionlabs/fillcoff-suite/actions/workflows/daily-digest.yml/dispatches"
    dispatch_body = json.dumps({
        "ref": "backend-integration",
        "inputs": {"date": date_str},
    }).encode()
    req = urllib.request.Request(url, data=dispatch_body, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "fillcoff-dashboard",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _ = resp.status
    except urllib.error.HTTPError as e:
        raise HTTPException(502, f"GitHub dispatch failed: {e.code} {e.read().decode()[:200]}")
    except urllib.error.URLError as e:
        raise HTTPException(502, f"GitHub dispatch failed: {e}")
    return {"ok": True, "date": date_str, "note": f"Digest workflow triggered for {date_str} — mail arrives shortly; that day's automated digest is suppressed."}


def _run_nightly_rollup_once():
    """Rebuild sales rollups at most once per IST day. Hooked into the daily
    digest cron (fires daily) — the flag guard makes repeat calls within a day
    no-ops. Never raises: a rollup hiccup must not break the digest."""
    try:
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            today = _ist_today()
            cur.execute("SELECT value FROM system_flags_test WHERE key = %s", ("sales_rollup_last",))
            row = cur.fetchone()
            if row and row["value"] == today:
                return
            sales_agg.rollup_recent(cur)
            cur.execute(
                "INSERT INTO system_flags_test (key, value, updated_at) VALUES (%s, %s::jsonb, NOW()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
                ("sales_rollup_last", json.dumps(today)),
            )
            conn.commit()
    except Exception as e:
        print(f"[nightly] sales rollup failed: {e}")


@app.get("/v1/admin/daily-digest")
def daily_digest(
    location: str = "Mysore",
    authorized: bool = Depends(verify_token)
):
    """Return the daily digest as JSON (subject + html_body).
    The GitHub Actions cron picks this up and sends the email itself —
    Render's free tier blocks outbound SMTP.
    """
    _run_nightly_rollup_once()   # daily cron also refreshes sales rollups (once/day)
    target_date = _ist_yesterday_date()

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name FROM locations_test WHERE name = %s", (location,))
        loc = cur.fetchone()
        if not loc:
            raise HTTPException(404, f"Location '{location}' not found")
        loc_id = loc["id"]

        cur.execute(
            """
            SELECT
                COUNT(*) AS order_count,
                COALESCE(SUM(total), 0) AS revenue,
                COALESCE(SUM(cash_amount), 0) AS cash_revenue,
                COALESCE(SUM(upi_amount),  0) AS upi_revenue,
                COALESCE((
                    SELECT SUM((item->>'qty')::int)
                    FROM orders_test o2, jsonb_array_elements(o2.items) item
                    WHERE o2.location_id = %s AND o2.ist_date = %s
                ), 0) AS total_items_sold
            FROM orders_test
            WHERE location_id = %s AND ist_date = %s
            """,
            (loc_id, target_date, loc_id, target_date),
        )
        sales = dict(cur.fetchone())

        cur.execute(
            """
            SELECT
                COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'phonepe'), 0)   AS phonepe_amt,
                COUNT(*) FILTER (WHERE o.upi_verification = 'phonepe')                          AS phonepe_cnt,
                COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'manual_qr'), 0) AS manual_qr_amt,
                COUNT(*) FILTER (WHERE o.upi_verification = 'manual_qr')                        AS manual_qr_cnt,
                COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'marked_paid'
                                                     AND p.status IS DISTINCT FROM 'SUCCESS'), 0) AS marked_unverified_amt,
                COUNT(*) FILTER (WHERE o.upi_verification = 'marked_paid'
                                   AND p.status IS DISTINCT FROM 'SUCCESS')                     AS marked_unverified_cnt
            FROM orders_test o
            LEFT JOIN payment_intents_test p ON p.merchant_txn_id = o.payment_txn_id
            WHERE o.location_id = %s AND o.ist_date = %s
            """,
            (loc_id, target_date),
        )
        payments = dict(cur.fetchone())
        cur.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE detail LIKE 'late_success%%')     AS late_cnt,
                COUNT(*) FILTER (WHERE detail NOT LIKE 'late_success%%') AS anomaly_cnt
            FROM payment_events_test
            WHERE kind = 'anomaly' AND location_id = %s
              AND (created_at AT TIME ZONE 'Asia/Kolkata')::date = %s
            """,
            (loc_id, target_date),
        )
        payments.update(dict(cur.fetchone()))

        cur.execute(
            "SELECT items FROM inventory_days_test WHERE location_id = %s AND date = %s",
            (loc_id, target_date),
        )
        inv_row = cur.fetchone()
        inv_items = (inv_row["items"] if inv_row else {}) or {}

    inv_list = []
    for item_id, vals in inv_items.items():
        closing = vals.get("closing") if isinstance(vals, dict) else None
        if closing is None:
            continue
        inv_list.append({
            "item_id": item_id,
            "label": INVENTORY_LABELS.get(item_id, item_id),
            "closing": closing,
        })
    inv_list.sort(key=lambda r: r["closing"])
    inv_top5 = inv_list[:5]

    subject = f"Fillcoff Daily — {location} — {target_date}  ·  Rs.{int(sales['revenue']):,}"
    html = _build_digest_html(location, target_date, sales, inv_top5, payments)

    return {
        "subject": subject,
        "html_body": html,
        "location": location,
        "date": target_date,
        "revenue": float(sales["revenue"]),
        "order_count": sales["order_count"],
    }


def _build_aggregate_html(scope_label: str, date_str: str, totals: Dict[str, Any], rows: List[Dict[str, Any]], reorder_by_loc: Optional[Dict[int, List[Dict[str, Any]]]] = None) -> str:
    row_html = "".join(
        f'<tr>'
        f'<td style="padding:8px 12px;border-top:1px solid #eee">{r["location_name"]}</td>'
        f'<td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">{r["order_count"]}</td>'
        f'<td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">Rs.{int(r["cash_revenue"]):,}</td>'
        f'<td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">Rs.{int(r["upi_revenue"]):,}</td>'
        f'<td style="padding:8px 12px;text-align:right;border-top:1px solid #eee;font-weight:700">Rs.{int(r["revenue"]):,}</td>'
        f'</tr>'
        for r in rows
    ) or '<tr><td colspan="5" style="padding:12px;color:#888;text-align:center">No locations in scope.</td></tr>'

    # Inventory-needed section: one block per cart with reorder items (rounded to packs).
    inv_section = ""
    if reorder_by_loc:
        name_by_id = {r["location_id"]: r["location_name"] for r in rows}
        blocks = []
        for lid, items in reorder_by_loc.items():
            if not items:
                continue
            item_rows = "".join(
                f'<tr>'
                f'<td style="padding:6px 12px;border-top:1px solid #eee">{it["name"]}</td>'
                f'<td style="padding:6px 12px;text-align:right;border-top:1px solid #eee;font-weight:700">{it["reorder_packs"]} {it["purchase_unit"]}</td>'
                f'<td style="padding:6px 12px;text-align:right;border-top:1px solid #eee;color:#8b6f4a">{"OUT" if (it["days_left"] is not None and it["days_left"] < 1) else (str(int(it["days_left"])) + "d left" if it["days_left"] is not None else "—")}</td>'
                f'</tr>'
                for it in sorted(items, key=lambda x: (x["days_left"] if x["days_left"] is not None else 1e9))
            )
            blocks.append(
                f'<h3 style="margin:16px 0 6px;font-size:13px;color:#4a2711">{name_by_id.get(lid, "Cart")}</h3>'
                f'<table style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e8d5bc;border-radius:6px;overflow:hidden">'
                f'<thead><tr style="background:#faf4ec">'
                f'<th style="padding:6px 12px;text-align:left;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Item</th>'
                f'<th style="padding:6px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Order</th>'
                f'<th style="padding:6px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Stock</th>'
                f'</tr></thead><tbody>{item_rows}</tbody></table>'
            )
        if blocks:
            inv_section = (
                '<h2 style="margin:24px 0 4px;font-size:14px;color:#4a2711">Inventory to send next</h2>'
                '<p style="margin:0 0 8px;color:#8b6f4a;font-size:12px">Quantities rounded up to whole packs, covering the reorder window incl. safety + waste.</p>'
                + "".join(blocks)
            )

    return f"""\
<!doctype html>
<html><body style="margin:0;padding:0;background:#f5f1ec;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#3e2723">
  <div style="max-width:640px;margin:0 auto;padding:24px;background:#fff;border-radius:8px;margin-top:24px;border:1px solid #e8d5bc">
    <h1 style="margin:0 0 4px;font-size:22px;color:#4a2711">Fillcoff Daily Digest</h1>
    <p style="margin:0 0 24px;color:#8b6f4a;font-size:13px">
      {scope_label} · business day {date_str}
    </p>

    <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:24px">
      <tr><td style="padding:8px 12px;color:#666">Total Revenue</td>
          <td style="padding:8px 12px;text-align:right;font-weight:700;font-size:18px">Rs.{int(totals['revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666;border-top:1px solid #eee">Cash</td>
          <td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">Rs.{int(totals['cash_revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666">UPI</td>
          <td style="padding:8px 12px;text-align:right">Rs.{int(totals['upi_revenue']):,}</td></tr>
      <tr><td style="padding:8px 12px;color:#666;border-top:1px solid #eee">Orders</td>
          <td style="padding:8px 12px;text-align:right;border-top:1px solid #eee">{totals['order_count']}</td></tr>
      <tr><td style="padding:8px 12px;color:#666">Items sold</td>
          <td style="padding:8px 12px;text-align:right">{int(totals['total_items_sold'])}</td></tr>
    </table>

    <h2 style="margin:0 0 8px;font-size:14px;color:#4a2711">Per Cart</h2>
    <table style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e8d5bc;border-radius:6px;overflow:hidden">
      <thead>
        <tr style="background:#faf4ec">
          <th style="padding:8px 12px;text-align:left;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Cart</th>
          <th style="padding:8px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Orders</th>
          <th style="padding:8px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Cash</th>
          <th style="padding:8px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">UPI</th>
          <th style="padding:8px 12px;text-align:right;color:#8b6f4a;text-transform:uppercase;font-size:11px;letter-spacing:0.4px">Revenue</th>
        </tr>
      </thead>
      <tbody>
        {row_html}
      </tbody>
    </table>

    {inv_section}

    <p style="margin:28px 0 8px;font-size:11px;color:#a89478;text-align:center">
      Automated. Do not reply.
    </p>
    <p style="margin:0;font-size:11px;color:#a89478;text-align:center">
      Powered by <a href="https://stackfusionlabs.com" style="color:#8b6f4a;text-decoration:none;font-weight:600">Stackfusion Labs</a>
    </p>
  </div>
</body></html>
"""


@app.get("/v1/admin/daily-digest-aggregate")
def daily_digest_aggregate(
    scope: str = "all",
    city: Optional[str] = None,
    occasion: str = "auto",           # 'auto' (cron) | 'manual' (admin button)
    date: Optional[str] = None,       # IST date 'YYYY-MM-DD'; defaults to today
    authorized: bool = Depends(verify_token),
):
    """Aggregated digest across a scope of locations (dev locations excluded).
    - scope=all  → every prod location
    - scope=city → every prod location whose city=<city>
    Covers the given IST date (defaults to today, or yesterday if an
    unscheduled auto run lands before the configured digest hour — see
    _ist_auto_digest_date). The cron ticks hourly; an 'auto' run with no
    explicit date only actually sends within [digest_hour_ist, +1h) IST
    (admin-configurable, default 23 i.e. 11pm) — see system_flags_test.
    Dedup: an 'auto' run returns {skip:true} if a 'manual' OR 'auto' digest
    already ran for the same date+scope, so re-checks within the grace
    window (or a manual trigger) don't double-send.
    """
    scope_key = scope if scope == "all" else f"city:{city}"
    if scope not in ("all", "city"):
        raise HTTPException(400, "scope must be 'all' or 'city'")
    if scope == "city" and not city:
        raise HTTPException(400, "city is required when scope='city'")

    flags = _load_server_flags()
    try:
        digest_hour = int(flags.get("digest_hour_ist", 23))
    except (TypeError, ValueError):
        digest_hour = 23
    digest_hour = max(0, min(23, digest_hour))

    is_auto_tick = occasion == "auto" and not (date or "").strip()
    if is_auto_tick:
        ist_offset = timedelta(hours=5, minutes=30)
        current_hour = (datetime.now(timezone.utc) + ist_offset).hour
        if current_hour not in (digest_hour, (digest_hour + 1) % 24):
            return {"skip": True, "subject": "", "html": "",
                    "reason": f"not digest hour yet — configured for {digest_hour}:00 IST"}

    target_date = (date or "").strip() or (
        _ist_auto_digest_date(digest_hour) if occasion == "auto" else _ist_today_date()
    )
    try:
        datetime.fromisoformat(target_date)
    except ValueError:
        raise HTTPException(400, f"Invalid date '{target_date}', expected YYYY-MM-DD")

    with get_conn() as conn2:
        c2 = conn2.cursor(cursor_factory=RealDictCursor)
        c2.execute(
            "SELECT 1 FROM digest_runs_test WHERE run_date = %s AND scope = %s "
            "AND kind IN ('manual', 'auto') LIMIT 1",
            (target_date, scope_key),
        )
        already_sent = c2.fetchone() is not None
    if occasion == "auto" and already_sent:
        return {"skip": True, "subject": "", "html": "", "reason": "digest already sent for this date"}

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if scope == "all":
            cur.execute(
                """
                SELECT id, name, state, city, area
                FROM locations_test
                WHERE is_dev = FALSE
                ORDER BY state NULLS LAST, city NULLS LAST, area NULLS LAST, name
                """
            )
            scope_label = "All locations"
        else:
            cur.execute(
                """
                SELECT id, name, state, city, area
                FROM locations_test
                WHERE LOWER(city) = LOWER(%s) AND is_dev = FALSE
                ORDER BY area NULLS LAST, name
                """,
                (city,),
            )
            scope_label = f"{city}"
        locs = [dict(r) for r in cur.fetchall()]

        if not locs:
            raise HTTPException(404, f"No locations for scope={scope} city={city}")

        loc_ids = [l["id"] for l in locs]

        cur.execute(
            """
            SELECT
                o.location_id,
                COUNT(*) AS order_count,
                COALESCE(SUM(o.total), 0) AS revenue,
                COALESCE(SUM(o.cash_amount), 0) AS cash_revenue,
                COALESCE(SUM(o.upi_amount),  0) AS upi_revenue,
                COALESCE((
                    SELECT SUM((item->>'qty')::int)
                    FROM orders_test o2, jsonb_array_elements(o2.items) item
                    WHERE o2.location_id = o.location_id AND o2.ist_date = %s
                ), 0) AS total_items_sold
            FROM orders_test o
            WHERE o.location_id = ANY(%s) AND o.ist_date = %s
            GROUP BY o.location_id
            """,
            (target_date, loc_ids, target_date),
        )
        per_loc_map = {row["location_id"]: dict(row) for row in cur.fetchall()}

        # Reorder forecast per cart (dev already excluded — these are prod locs).
        inv_cfg = _inventory_config()
        inv_stock_rows = _compute_stock_rows(cur, loc_ids, {l["id"]: l for l in locs}, inv_cfg)
        reorder_by_loc: Dict[int, List[Dict[str, Any]]] = {}
        for r in inv_stock_rows:
            if r["reorder_packs"] > 0:
                reorder_by_loc.setdefault(r["location_id"], []).append(r)

    rows: List[Dict[str, Any]] = []
    totals = {"order_count": 0, "revenue": 0.0, "cash_revenue": 0.0, "upi_revenue": 0.0, "total_items_sold": 0}
    for l in locs:
        m = per_loc_map.get(l["id"], {})
        row = {
            "location_id": l["id"],
            "location_name": l["name"],
            "order_count": int(m.get("order_count", 0)),
            "revenue": float(m.get("revenue", 0)),
            "cash_revenue": float(m.get("cash_revenue", 0)),
            "upi_revenue": float(m.get("upi_revenue", 0)),
            "total_items_sold": int(m.get("total_items_sold", 0)),
        }
        rows.append(row)
        totals["order_count"] += row["order_count"]
        totals["revenue"] += row["revenue"]
        totals["cash_revenue"] += row["cash_revenue"]
        totals["upi_revenue"] += row["upi_revenue"]
        totals["total_items_sold"] += row["total_items_sold"]

    subject = f"Fillcoff Daily — {scope_label} — {target_date}  ·  Rs.{int(totals['revenue']):,}"
    html = _build_aggregate_html(scope_label, target_date, totals, rows, reorder_by_loc)

    # Record this run so a later 'auto' tick can dedup against it.
    with get_conn() as conn3:
        c3 = conn3.cursor()
        c3.execute(
            "INSERT INTO digest_runs_test (run_date, kind, scope) VALUES (%s, %s, %s)",
            (target_date, "manual" if occasion == "manual" else "auto", scope_key),
        )
        conn3.commit()

    return {
        "skip": False,
        "subject": subject,
        "html_body": html,
        "scope": scope,
        "city": city,
        "date": target_date,
        "revenue": totals["revenue"],
        "order_count": totals["order_count"],
        "locations": rows,
    }


# ─── Cashflow: P&L distribution waterfall (admin78 "Cashflow" tab) ───────────
# All split logic lives in cashflow.py + the payout_rule table (server-side).
# The client only ever receives fully-computed Sankey geometry — never the rules.

_CASHFLOW_METHODS = {"percent", "remainder", "fixed"}
_CASHFLOW_SCOPES = {"global", "city", "cart"}


class PayoutRuleIn(BaseModel):
    rule_key: str
    scope_type: str
    scope_value: str = ""
    seq: int
    label: str
    drains_from: str
    pays_to: str
    method: str
    amount_basis: Optional[str] = None
    value: Optional[float] = None
    effective_from: Optional[str] = None   # ISO date; default = today (IST)
    from_beginning: bool = False           # WEF "from beginning" → NULL (always applies)


class PayoutRulesBatchIn(BaseModel):
    rules: List[PayoutRuleIn]


def _ist_today() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date().isoformat()


def _validate_payout_rule(r: PayoutRuleIn):
    if r.scope_type not in _CASHFLOW_SCOPES:
        raise HTTPException(400, f"scope_type must be one of {sorted(_CASHFLOW_SCOPES)}")
    if r.scope_type in ("city", "cart") and not (r.scope_value or "").strip():
        raise HTTPException(400, f"{r.scope_type} rule needs a scope_value")
    if r.method not in _CASHFLOW_METHODS:
        raise HTTPException(400, f"method must be one of {sorted(_CASHFLOW_METHODS)}")
    if r.method in ("percent", "fixed") and r.value is None:
        raise HTTPException(400, f"'{r.method}' rule '{r.rule_key}' needs a value")
    if not r.rule_key.strip() or not r.drains_from.strip() or not r.pays_to.strip():
        raise HTTPException(400, "rule_key, drains_from and pays_to are required")
    if r.drains_from == cashflow.NET_SALES:
        raise HTTPException(400, "drains_from cannot be 'net_sales' (it is a frozen reference)")


@app.get("/v1/dashboard/cashflow/rules")
def cashflow_list_rules(
    include_inactive: bool = False,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Every payout rule (all versions), for the management UI."""
    where = "" if include_inactive else "WHERE active"
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            SELECT id, rule_key, scope_type, scope_value, seq, label,
                   drains_from, pays_to, method, amount_basis,
                   value, effective_from::text AS effective_from, active, created_by
            FROM payout_rule
            {where}
            ORDER BY scope_type, scope_value, seq, effective_from DESC, id DESC
        """)
        return [dict(r) for r in cur.fetchall()]


@app.post("/v1/dashboard/cashflow/rules")
def cashflow_add_rules(
    body: PayoutRulesBatchIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Batch-insert rules (the multi-row form). Each row lands in seq order."""
    if not body.rules:
        raise HTTPException(400, "No rules supplied")
    for r in body.rules:
        _validate_payout_rule(r)
    today = _ist_today()
    inserted = []
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for r in body.rules:
            # WEF: "from beginning" → NULL (always-applied baseline); otherwise the
            # supplied date, or today if the row left it blank.
            eff = None if r.from_beginning else (r.effective_from or today)
            # Idempotent: superseding the same rule at the same scope+date replaces
            # it (deactivate first) instead of piling up duplicate active rows.
            cur.execute(
                """
                UPDATE payout_rule SET active = FALSE
                WHERE active AND rule_key = %s AND scope_type = %s
                  AND scope_value = %s AND effective_from IS NOT DISTINCT FROM %s
                """,
                (r.rule_key.strip(), r.scope_type, (r.scope_value or "").strip(), eff),
            )
            cur.execute(
                """
                INSERT INTO payout_rule
                    (rule_key, scope_type, scope_value, seq, label, drains_from,
                     pays_to, method, amount_basis, value, effective_from, created_by)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (r.rule_key.strip(), r.scope_type, (r.scope_value or "").strip(), r.seq,
                 r.label.strip(), r.drains_from.strip(), r.pays_to.strip(), r.method,
                 (r.amount_basis or None), r.value, eff,
                 caller["username"]),
            )
            inserted.append(cur.fetchone()["id"])
        conn.commit()
    return {"inserted": len(inserted), "ids": inserted}


@app.post("/v1/dashboard/cashflow/rules/{rule_id}/deactivate")
def cashflow_deactivate_rule(
    rule_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("UPDATE payout_rule SET active = FALSE WHERE id = %s RETURNING id", (rule_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Rule not found")
        conn.commit()
    return {"ok": True}


def _cost_at(versions, ts_ms, fallback):
    """WEF cost resolution — mirrors profits.js priceAt. `versions` sorted
    ascending (NULL effective_from first). Returns the cost effective at ts_ms,
    or `fallback` if unknown."""
    if not versions:
        return fallback
    chosen = None
    for v in versions:
        if v["ef_ms"] <= ts_ms:
            chosen = v
        else:
            break
    if chosen is None:
        chosen = versions[0]
    return chosen["cost"] if chosen["cost"] is not None else fallback


def _net_sales_and_cogs(cur, location_id, from_date, to_date):
    """Net sales (bill total) + WEF-resolved COGS for a cart over a date window."""
    where = ["location_id = %s"]
    params: List[Any] = [location_id]
    if from_date:
        where.append("ist_date >= %s"); params.append(from_date)
    if to_date:
        where.append("ist_date <= %s"); params.append(to_date)
    cur.execute(
        f"SELECT items, total, created_at FROM orders_test WHERE {' AND '.join(where)}",
        params,
    )
    orders = cur.fetchall()

    # Cost history keyed by item, ascending (NULL first) — same shape profits.js uses.
    cur.execute(
        "SELECT menu_item_id, cost, effective_from FROM menu_cost_history_test "
        "ORDER BY menu_item_id, effective_from ASC NULLS FIRST, id ASC"
    )
    hist: Dict[str, list] = defaultdict(list)
    for r in cur.fetchall():
        ef = r["effective_from"]
        hist[r["menu_item_id"]].append({
            "cost": (float(r["cost"]) if r["cost"] is not None else None),
            "ef_ms": (ef.timestamp() * 1000 if ef is not None else float("-inf")),
        })
    cur.execute("SELECT menu_item_id, cost FROM menu_prices_test")
    menu_cost = {r["menu_item_id"]: (float(r["cost"]) if r["cost"] is not None else None)
                 for r in cur.fetchall()}

    net_sales = 0.0
    cogs = 0.0
    for o in orders:
        net_sales += float(o["total"] or 0)
        ts_ms = o["created_at"].timestamp() * 1000
        for it in (o["items"] or []):
            mid = it.get("menu_item_id")
            qty = float(it.get("qty") or 0)
            cost = _cost_at(hist.get(mid), ts_ms, menu_cost.get(mid))
            if cost is not None:
                cogs += qty * cost
    return round(net_sales, 2), round(cogs, 2), len(orders)


def _resolve_rules(cur, location_id, city, as_of):
    """A cart's effective rule set = global + its city + its cart rows. Per
    rule_key the winner is the most specific scope (cart > city > global), then
    the latest effective_from <= as_of; a NULL effective_from is the "from
    beginning" baseline. So a cart-scoped row overrides an inherited global/city
    rule of the same key regardless of dates. Sorted by seq for evaluation."""
    cur.execute(
        """
        SELECT DISTINCT ON (rule_key)
               rule_key, seq, label, drains_from, pays_to, method, amount_basis, value
        FROM payout_rule
        WHERE active
          AND (effective_from IS NULL OR effective_from <= %s)
          AND ( scope_type = 'global'
             OR (scope_type = 'city' AND scope_value = %s)
             OR (scope_type = 'cart' AND scope_value = %s) )
        ORDER BY rule_key,
                 CASE scope_type WHEN 'cart' THEN 2 WHEN 'city' THEN 1 ELSE 0 END DESC,
                 effective_from DESC NULLS LAST, id DESC
        """,
        (as_of, city or "", str(location_id)),
    )
    rules = [dict(r) for r in cur.fetchall()]
    for r in rules:
        if r["value"] is not None:
            r["value"] = float(r["value"])
    rules.sort(key=lambda r: r["seq"])
    return rules


@app.get("/v1/dashboard/cashflow/compute")
def cashflow_compute(
    location_id: int,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    as_of: Optional[str] = None,
    expenses: float = 0.0,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Compute the full P&L waterfall for one cart + period and return render-ready
    Sankey geometry. Rules/method/values never leave the server."""
    as_of = as_of or _ist_today()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, city FROM locations_test WHERE id = %s", (location_id,))
        loc = cur.fetchone()
        if not loc:
            raise HTTPException(404, "Location not found")
        net_sales, cogs, order_count = _net_sales_and_cogs(cur, location_id, from_date, to_date)
        rules = _resolve_rules(cur, location_id, loc["city"], as_of)

    flow = cashflow.compute_flow(net_sales, cogs, expenses, rules)
    flow["cart"] = {"id": loc["id"], "name": loc["name"], "city": loc["city"]}
    flow["order_count"] = order_count
    flow["as_of"] = as_of
    flow["rule_count"] = len(rules)
    return flow


# ─── Graph canvas: node layout + live preview + clone (Phase-1, single cart) ──
# The wires/math stay in payout_rule; these endpoints add the node-and-wire UX
# on top without changing the split engine. Node positions are pure UI.

class CartLayoutIn(BaseModel):
    location_id: int
    layout: List[Dict[str, Any]] = []   # [{key, name, type, x, y}]


class PreviewWireIn(BaseModel):
    seq: int = 0
    label: str = ""
    drains_from: str
    pays_to: str
    method: str
    amount_basis: Optional[str] = None
    value: Optional[float] = None


class CashflowPreviewIn(BaseModel):
    location_id: int
    from_date: Optional[str] = None
    to_date: Optional[str] = None
    as_of: Optional[str] = None
    expenses: float = 0.0
    rules: List[PreviewWireIn] = []


class CashflowCloneIn(BaseModel):
    source_location_id: int
    target_location_id: int


@app.get("/v1/dashboard/cashflow/layout")
def cashflow_get_layout(
    location_id: int,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT layout_json FROM cart_flow_layout WHERE location_id = %s", (location_id,))
        row = cur.fetchone()
    return {"location_id": location_id, "layout": (row["layout_json"] if row else [])}


@app.put("/v1/dashboard/cashflow/layout")
def cashflow_put_layout(
    body: CartLayoutIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Upsert a cart's node layout (canvas positions/types/labels). Pure UI state."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            INSERT INTO cart_flow_layout (location_id, layout_json, updated_by, updated_at)
            VALUES (%s, %s::jsonb, %s, NOW())
            ON CONFLICT (location_id) DO UPDATE
              SET layout_json = EXCLUDED.layout_json,
                  updated_by  = EXCLUDED.updated_by,
                  updated_at  = NOW()
            """,
            (body.location_id, json.dumps(body.layout), caller["username"]),
        )
        conn.commit()
    return {"ok": True, "nodes": len(body.layout)}


@app.post("/v1/dashboard/cashflow/preview")
def cashflow_preview(
    body: CashflowPreviewIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Live, ephemeral compute for the canvas editor — runs the SAME server engine
    on an ad-hoc (unsaved) wire set so numbers stay authoritative and off the
    client, but nothing is persisted. This is the 'light preview' path."""
    for w in body.rules:
        if w.method not in _CASHFLOW_METHODS:
            raise HTTPException(400, f"method must be one of {sorted(_CASHFLOW_METHODS)}")
        if w.drains_from == cashflow.NET_SALES:
            raise HTTPException(400, "drains_from cannot be 'net_sales' (frozen reference)")
    as_of = body.as_of or _ist_today()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, city FROM locations_test WHERE id = %s", (body.location_id,))
        loc = cur.fetchone()
        if not loc:
            raise HTTPException(404, "Location not found")
        net_sales, cogs, order_count = _net_sales_and_cogs(cur, body.location_id, body.from_date, body.to_date)

    rules = sorted(
        [{
            "seq": w.seq, "label": w.label, "drains_from": w.drains_from.strip(),
            "pays_to": w.pays_to.strip(), "method": w.method,
            "amount_basis": (w.amount_basis or None),
            "value": (float(w.value) if w.value is not None else None),
        } for w in body.rules],
        key=lambda r: r["seq"],
    )
    flow = cashflow.compute_flow(net_sales, cogs, body.expenses, rules)
    flow["cart"] = {"id": loc["id"], "name": loc["name"], "city": loc["city"]}
    flow["order_count"] = order_count
    flow["as_of"] = as_of
    flow["rule_count"] = len(rules)
    return flow


@app.post("/v1/dashboard/cashflow/clone")
def cashflow_clone(
    body: CashflowCloneIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Clone one cart's setup into another: copy its cart-scoped wires + node
    layout to the target cart. Global/city rules already apply to the target by
    scope, so only the cart-specific rows are copied."""
    src, tgt = body.source_location_id, body.target_location_id
    if src == tgt:
        raise HTTPException(400, "Source and target carts must differ")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id FROM locations_test WHERE id IN (%s, %s)", (src, tgt))
        if len(cur.fetchall()) != 2:
            raise HTTPException(404, "Source or target cart not found")
        cur.execute(
            """
            INSERT INTO payout_rule
                (rule_key, scope_type, scope_value, seq, label, drains_from,
                 pays_to, method, amount_basis, value, effective_from, created_by)
            SELECT rule_key, 'cart', %s, seq, label, drains_from,
                   pays_to, method, amount_basis, value, effective_from, %s
            FROM payout_rule
            WHERE active AND scope_type = 'cart' AND scope_value = %s
            """,
            (str(tgt), caller["username"], str(src)),
        )
        copied = cur.rowcount
        cur.execute("SELECT layout_json FROM cart_flow_layout WHERE location_id = %s", (src,))
        lrow = cur.fetchone()
        if lrow:
            cur.execute(
                """
                INSERT INTO cart_flow_layout (location_id, layout_json, updated_by, updated_at)
                VALUES (%s, %s::jsonb, %s, NOW())
                ON CONFLICT (location_id) DO UPDATE
                  SET layout_json = EXCLUDED.layout_json,
                      updated_by  = EXCLUDED.updated_by,
                      updated_at  = NOW()
                """,
                (tgt, json.dumps(lrow["layout_json"]), caller["username"]),
            )
        conn.commit()
    return {"ok": True, "copied_rules": copied}


class CashflowKeyIn(BaseModel):
    location_id: int
    rule_key: str


@app.post("/v1/dashboard/cashflow/rules/deactivate-key")
def cashflow_deactivate_key(
    body: CashflowKeyIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Deactivate ALL active cart-scoped versions of one rule_key for a cart, so a
    delete on the canvas fully removes the wire (a single-id deactivate could
    leave older duplicate versions active and the wire would reappear)."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE payout_rule SET active = FALSE "
            "WHERE active AND scope_type = 'cart' AND scope_value = %s AND rule_key = %s",
            (str(body.location_id), body.rule_key),
        )
        n = cur.rowcount
        conn.commit()
    return {"ok": True, "deactivated": n}


class CashflowResetIn(BaseModel):
    location_id: int


@app.post("/v1/dashboard/cashflow/reset")
def cashflow_reset(
    body: CashflowResetIn,
    caller: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Reset a cart to a clean slate: deactivate every cart-scoped wire (kept as
    history — WEF-preserving, not hard-deleted) and clear its node layout.
    Inherited global/city rules are untouched."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE payout_rule SET active = FALSE "
            "WHERE active AND scope_type = 'cart' AND scope_value = %s",
            (str(body.location_id),),
        )
        n = cur.rowcount
        cur.execute("DELETE FROM cart_flow_layout WHERE location_id = %s", (body.location_id,))
        conn.commit()
    return {"ok": True, "deactivated": n}


# ═══════════════════════════════════════════════════════════════════════════
# Cashflow v2 — editable central-spine ("T-bone") waterfall (cf_* tables).
# Read/compute is scoped (admin/owner = all carts, FO = own). Editing (save) is
# admin78-only. The V1 payout_rule engine + canvas are untouched.
# ═══════════════════════════════════════════════════════════════════════════

_CF_EXPENSE_SOURCES = {"SUPPLIES", "OPEX", "TAX_RECOVERY"}
_CF_NODE_KINDS = {"net_sales", "pool", "stakeholder", "expense", "residual"}
_CF_METHODS = {"percent", "fixed", "remainder"}


def _cf_require_cart(caller: Dict[str, Any], cart_id: int):
    """Scope firewall: a franchise_owner may only touch carts in their scope;
    admin78/owner (allowed_ids is None) see everything."""
    allowed = caller["allowed_ids"]
    if allowed is not None and cart_id not in allowed:
        raise HTTPException(403, "That cart is outside your access")


def _cf_date_clause(col, from_date, to_date, params):
    parts = []
    if from_date:
        parts.append(f"{col} >= %s"); params.append(from_date)
    if to_date:
        parts.append(f"{col} <= %s"); params.append(to_date)
    return (" AND " + " AND ".join(parts)) if parts else ""


def _cf_net_sales(cur, cart_id, from_date, to_date) -> float:
    params = [cart_id]
    clause = _cf_date_clause("ist_date", from_date, to_date, params)
    cur.execute(f"SELECT COALESCE(SUM(total), 0) AS ns FROM orders_test WHERE location_id = %s{clause}", params)
    return float(cur.fetchone()["ns"] or 0)


def _cf_fo_for_cart(cur, cart_id):
    """The franchise_owner user id that owns this cart (via scope). None if unmapped."""
    cur.execute(
        "SELECT s.user_id FROM dashboard_user_scope_test s "
        "JOIN cart_users_test u ON u.id = s.user_id "
        "WHERE s.location_id = %s AND u.role IN ('franchise_owner', 'cart_owner') ORDER BY s.user_id LIMIT 1",
        (cart_id,),
    )
    r = cur.fetchone()
    return r["user_id"] if r else None


def _cf_use_grn(cur) -> bool:
    """Admin toggle (Admin > Logs > Settings): default FALSE → Supplies uses COGS
    (from orders); TRUE → Supplies uses GRN-received cost. Stored as a flag."""
    cur.execute("SELECT value FROM system_flags_test WHERE key = 'cashflow_use_grn'")
    r = cur.fetchone()
    return bool(r["value"]) if r and r["value"] is not None else False


def _cf_expense_amounts(cur, cart_id, from_date, to_date, tax_pct, net_sales, use_grn=False) -> Dict[str, Any]:
    """Data-driven expense amounts for a cart+period. Supplies = supply cost +
    travel, where supply cost = GRN-received (if use_grn) else COGS (from orders,
    the default while there are no active GRNs); OPEX = share-applied opex
    (cart-tagged direct + franchise-wide allocated pro-rata by sales); Tax
    Recovery = tax_pct% of net sales."""
    # ── Supply cost: GRN-received OR COGS (admin toggle) ──
    if use_grn:
        p = [cart_id]; c = _cf_date_clause("ist_date", from_date, to_date, p)
        cur.execute(f"SELECT COALESCE(SUM(line_cost), 0) AS v FROM v_grn_billing_test WHERE cart_id = %s{c}", p)
        supply = float(cur.fetchone()["v"] or 0)
        supply_label = "Supplies (GRN received)"
    else:
        _, supply, _ = _net_sales_and_cogs(cur, cart_id, from_date, to_date)
        supply = float(supply or 0)
        supply_label = "COGS (goods sold)"
    p = [cart_id]; c = _cf_date_clause("ist_date", from_date, to_date, p)
    cur.execute(f"SELECT COALESCE(SUM(travel_cost_base), 0) AS v FROM procurements_test WHERE cart_id = %s{c}", p)
    travel = float(cur.fetchone()["v"] or 0)

    # ── OPEX (share-applied), grouped by expense_type ──
    opex: Dict[str, float] = {}
    p = [cart_id]; c = _cf_date_clause("ist_date", from_date, to_date, p)
    cur.execute(
        f"SELECT expense_type, COALESCE(SUM(amount * fo_share_pct / 100.0), 0) AS v "
        f"FROM cart_operational_expenses_test WHERE cart_id = %s{c} GROUP BY expense_type", p)
    for r in cur.fetchall():
        opex[r["expense_type"]] = opex.get(r["expense_type"], 0.0) + float(r["v"] or 0)

    fo = _cf_fo_for_cart(cur, cart_id)
    if fo is not None:
        # franchise-wide (cart_id NULL) opex → allocate to this cart pro-rata by sales
        p = [fo]; c = _cf_date_clause("ist_date", from_date, to_date, p)
        cur.execute(
            f"SELECT expense_type, COALESCE(SUM(amount * fo_share_pct / 100.0), 0) AS v "
            f"FROM cart_operational_expenses_test WHERE franchise_id = %s AND cart_id IS NULL{c} "
            f"GROUP BY expense_type", p)
        fw = {r["expense_type"]: float(r["v"] or 0) for r in cur.fetchall()}
        if fw:
            cur.execute("SELECT location_id FROM dashboard_user_scope_test WHERE user_id = %s", (fo,))
            fo_carts = [r["location_id"] for r in cur.fetchall()] or [cart_id]
            p = [fo_carts]; c = _cf_date_clause("ist_date", from_date, to_date, p)
            cur.execute(f"SELECT COALESCE(SUM(total), 0) AS v FROM orders_test WHERE location_id = ANY(%s){c}", p)
            total_fo_sales = float(cur.fetchone()["v"] or 0)
            ratio = (net_sales / total_fo_sales) if total_fo_sales > 0 else (1.0 / len(fo_carts))
            for etype, amt in fw.items():
                opex[etype] = opex.get(etype, 0.0) + amt * ratio

    supplies_total = round(supply + travel, 2)
    opex_total = round(sum(opex.values()), 2)
    tax = round((float(tax_pct or 0) / 100.0) * float(net_sales or 0), 2)
    return {
        "SUPPLIES": supplies_total, "OPEX": opex_total, "TAX_RECOVERY": tax,
        "breakdowns": {
            "SUPPLIES": {supply_label: round(supply, 2), "Transport (travel)": round(travel, 2)},
            "OPEX": {k: round(v, 2) for k, v in sorted(opex.items(), key=lambda kv: -kv[1])},
            "TAX_RECOVERY": {"Tax Recovery": tax},
        },
    }


def _cf_resolve_snapshot(cur, cart_id, as_of):
    """The snapshot effective on as_of: greatest effective_from <= as_of, else the
    NULL 'from beginning' base. Returns the row or None."""
    cur.execute(
        """
        SELECT id, effective_from::text AS effective_from, label, tax_recovery_pct
        FROM cf_snapshot
        WHERE cart_id = %s AND (effective_from IS NULL OR effective_from <= %s)
        ORDER BY effective_from DESC NULLS LAST, id DESC
        LIMIT 1
        """,
        (cart_id, as_of),
    )
    return cur.fetchone()


def _cf_load(cur, snapshot_id):
    cur.execute(
        "SELECT node_key, kind, name, ref_user_id, expense_source, x, y "
        "FROM cf_node WHERE snapshot_id = %s", (snapshot_id,))
    nodes = [dict(r) for r in cur.fetchall()]
    for n in nodes:
        n["x"] = float(n["x"]) if n["x"] is not None else 0.0
        n["y"] = float(n["y"]) if n["y"] is not None else 0.0
    cur.execute(
        "SELECT source_key, target_key, method, value, level "
        "FROM cf_wire WHERE snapshot_id = %s ORDER BY level, id", (snapshot_id,))
    wires = [dict(r) for r in cur.fetchall()]
    for w in wires:
        w["value"] = float(w["value"]) if w["value"] is not None else None
    return nodes, wires


class CfNodeIn(BaseModel):
    node_key: str
    kind: str
    name: str
    ref_user_id: Optional[int] = None
    expense_source: Optional[str] = None
    x: float = 0
    y: float = 0


class CfWireIn(BaseModel):
    source_key: str
    target_key: str
    method: str
    value: Optional[float] = None
    level: int = 0


class CfSaveIn(BaseModel):
    cart_id: int
    effective_from: Optional[str] = None   # ISO date; else today
    from_beginning: bool = False           # wipe other snapshots, this = the base
    label: Optional[str] = None
    tax_recovery_pct: float = 5
    nodes: List[CfNodeIn] = Field(default_factory=list)
    wires: List[CfWireIn] = Field(default_factory=list)


@app.get("/v1/dashboard/cashflow2/stakeholder-users")
def cf_stakeholder_users(caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Accounts draggable as stakeholders: real owner/franchise_owner/cart_owner
    users only (excludes inventory_manager, dev, admin, cart)."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, username, role FROM cart_users_test "
            "WHERE role IN ('owner', 'franchise_owner', 'cart_owner') AND active AND NOT is_dev "
            "ORDER BY role, username")
        return [dict(r) for r in cur.fetchall()]


@app.get("/v1/dashboard/cashflow2/snapshots")
def cf_snapshots(cart_id: int, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """WEF versions for the cart (for the date selector)."""
    _cf_require_cart(caller, cart_id)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, effective_from::text AS effective_from, label, tax_recovery_pct, "
            "created_by, created_at::text AS created_at FROM cf_snapshot "
            "WHERE cart_id = %s ORDER BY effective_from DESC NULLS LAST, id DESC", (cart_id,))
        return [dict(r) for r in cur.fetchall()]


@app.get("/v1/dashboard/cashflow2/graph")
def cf_graph(cart_id: int, as_of: Optional[str] = None,
             caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """The snapshot effective on as_of (nodes + wires + tax %), for editing. If the
    cart has no snapshot yet, return a fresh scaffold (Net Sales + Residual)."""
    _cf_require_cart(caller, cart_id)
    as_of = as_of or _ist_today()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        snap = _cf_resolve_snapshot(cur, cart_id, as_of)
        if not snap:
            return {"snapshot_id": None, "effective_from": None, "tax_recovery_pct": 5,
                    "nodes": [
                        {"node_key": "net_sales", "kind": "net_sales", "name": "Net Sales", "x": 420, "y": 20},
                        {"node_key": "residual", "kind": "residual", "name": "Net Retained", "x": 420, "y": 560},
                    ], "wires": []}
        nodes, wires = _cf_load(cur, snap["id"])
    return {"snapshot_id": snap["id"], "effective_from": snap["effective_from"],
            "tax_recovery_pct": float(snap["tax_recovery_pct"]), "nodes": nodes, "wires": wires}


@app.put("/v1/dashboard/cashflow2/graph")
def cf_save(body: CfSaveIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Save the whole set as ONE snapshot (WEF). from_beginning wipes the cart's
    other snapshots so this becomes the single base; otherwise a same-dated
    snapshot is replaced (one snapshot per WEF date). Admin78 only."""
    for n in body.nodes:
        if n.kind not in _CF_NODE_KINDS:
            raise HTTPException(400, f"Bad node kind: {n.kind}")
        if n.kind == "expense" and n.expense_source not in _CF_EXPENSE_SOURCES:
            raise HTTPException(400, f"Expense node needs a valid source, got {n.expense_source}")
    for w in body.wires:
        if w.method not in _CF_METHODS:
            raise HTTPException(400, f"Bad wire method: {w.method}")
    # Guarantee exactly one net_sales + one residual.
    nodes = [n.model_dump() for n in body.nodes]
    if not any(n["kind"] == "net_sales" for n in nodes):
        nodes.append({"node_key": "net_sales", "kind": "net_sales", "name": "Net Sales",
                      "ref_user_id": None, "expense_source": None, "x": 420, "y": 20})
    if not any(n["kind"] == "residual" for n in nodes):
        nodes.append({"node_key": "residual", "kind": "residual", "name": "Net Retained",
                      "ref_user_id": None, "expense_source": None, "x": 420, "y": 560})
    eff = None if body.from_beginning else (body.effective_from or _ist_today())
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if body.from_beginning:
            cur.execute("DELETE FROM cf_snapshot WHERE cart_id = %s", (body.cart_id,))
        else:
            cur.execute("DELETE FROM cf_snapshot WHERE cart_id = %s AND effective_from IS NOT DISTINCT FROM %s",
                        (body.cart_id, eff))
        cur.execute(
            "INSERT INTO cf_snapshot (cart_id, effective_from, label, tax_recovery_pct, created_by) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (body.cart_id, eff, body.label, body.tax_recovery_pct, caller["username"]))
        sid = cur.fetchone()["id"]
        for n in nodes:
            cur.execute(
                "INSERT INTO cf_node (snapshot_id, node_key, kind, name, ref_user_id, expense_source, x, y) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (sid, n["node_key"], n["kind"], n["name"], n.get("ref_user_id"),
                 n.get("expense_source"), n.get("x", 0), n.get("y", 0)))
        for w in body.wires:
            cur.execute(
                "INSERT INTO cf_wire (snapshot_id, source_key, target_key, method, value, level) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (sid, w.source_key, w.target_key, w.method,
                 (None if w.method == "remainder" else w.value), w.level))
        conn.commit()
    return {"ok": True, "snapshot_id": sid, "effective_from": eff}


@app.get("/v1/dashboard/cashflow2/compute")
def cf_compute(cart_id: int, from_date: Optional[str] = Query(None, alias="from"),
               to_date: Optional[str] = Query(None, alias="to"), as_of: Optional[str] = None,
               caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Full T-bone compute for a cart + period: seeds net sales, pulls data-driven
    expense amounts, runs the snapshot's waterfall. All math server-side."""
    _cf_require_cart(caller, cart_id)
    as_of = as_of or _ist_today()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, name, city FROM locations_test WHERE id = %s", (cart_id,))
        loc = cur.fetchone()
        if not loc:
            raise HTTPException(404, "Cart not found")
        snap = _cf_resolve_snapshot(cur, cart_id, as_of)
        tax_pct = float(snap["tax_recovery_pct"]) if snap else 5.0
        nodes, wires = _cf_load(cur, snap["id"]) if snap else _cf_scaffold()
        net_sales = _cf_net_sales(cur, cart_id, from_date, to_date)
        ex = _cf_expense_amounts(cur, cart_id, from_date, to_date, tax_pct, net_sales, _cf_use_grn(cur))

    # Map each expense node to its data amount by source.
    expense_amounts = {n["node_key"]: ex.get(n.get("expense_source"), 0.0)
                       for n in nodes if n["kind"] == "expense"}
    result = cashflow2.evaluate(net_sales, nodes, wires, expense_amounts)
    result["breakdowns"] = ex["breakdowns"]
    result["expense_totals"] = {"SUPPLIES": ex["SUPPLIES"], "OPEX": ex["OPEX"], "TAX_RECOVERY": ex["TAX_RECOVERY"]}
    result["cart"] = {"id": loc["id"], "name": loc["name"], "city": loc["city"]}
    result["as_of"] = as_of
    result["tax_recovery_pct"] = tax_pct
    result["snapshot_id"] = snap["id"] if snap else None
    return result


class CfPreviewIn(BaseModel):
    cart_id: int
    from_date: Optional[str] = None
    to_date: Optional[str] = None
    as_of: Optional[str] = None
    tax_recovery_pct: float = 5
    nodes: List[CfNodeIn] = Field(default_factory=list)
    wires: List[CfWireIn] = Field(default_factory=list)


@app.post("/v1/dashboard/cashflow2/preview")
def cf_preview(body: CfPreviewIn, caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Live T-bone compute over an ad-hoc (unsaved) node/wire set — the editor's
    debounced preview path. Same server engine + data expenses; nothing persisted."""
    _cf_require_cart(caller, body.cart_id)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        net_sales = _cf_net_sales(cur, body.cart_id, body.from_date, body.to_date)
        ex = _cf_expense_amounts(cur, body.cart_id, body.from_date, body.to_date,
                                 body.tax_recovery_pct, net_sales, _cf_use_grn(cur))
    nodes = [n.model_dump() for n in body.nodes]
    wires = [w.model_dump() for w in body.wires]
    expense_amounts = {n["node_key"]: ex.get(n.get("expense_source"), 0.0)
                       for n in nodes if n["kind"] == "expense"}
    result = cashflow2.evaluate(net_sales, nodes, wires, expense_amounts)
    result["breakdowns"] = ex["breakdowns"]
    result["expense_totals"] = {"SUPPLIES": ex["SUPPLIES"], "OPEX": ex["OPEX"], "TAX_RECOVERY": ex["TAX_RECOVERY"]}
    result["tax_recovery_pct"] = body.tax_recovery_pct
    return result


class CfCopyVersionIn(BaseModel):
    source_cart_id: int
    snapshot_id: int          # the specific WEF version to copy
    target_cart_id: int


@app.post("/v1/dashboard/cashflow2/copy-version")
def cf_copy_version(body: CfCopyVersionIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Copy one cart's WEF snapshot (all its nodes + wires + tax %) to another
    cart at the SAME effective date — same numbers, new records. Replaces the
    target's same-dated snapshot if one exists. Admin78 only."""
    if body.source_cart_id == body.target_cart_id:
        raise HTTPException(400, "Source and target carts must differ")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT effective_from::text AS ef, label, tax_recovery_pct "
                    "FROM cf_snapshot WHERE id = %s AND cart_id = %s",
                    (body.snapshot_id, body.source_cart_id))
        snap = cur.fetchone()
        if not snap:
            raise HTTPException(404, "Source snapshot not found for that cart")
        cur.execute("SELECT id FROM locations_test WHERE id = %s", (body.target_cart_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Target cart not found")
        # one snapshot per (cart, effective_from): replace a same-dated target one
        cur.execute("DELETE FROM cf_snapshot WHERE cart_id = %s AND effective_from IS NOT DISTINCT FROM %s",
                    (body.target_cart_id, snap["ef"]))
        cur.execute("INSERT INTO cf_snapshot (cart_id, effective_from, label, tax_recovery_pct, created_by) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (body.target_cart_id, snap["ef"], snap["label"], snap["tax_recovery_pct"], caller["username"]))
        nid = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO cf_node (snapshot_id, node_key, kind, name, ref_user_id, expense_source, x, y) "
            "SELECT %s, node_key, kind, name, ref_user_id, expense_source, x, y FROM cf_node WHERE snapshot_id = %s",
            (nid, body.snapshot_id))
        cur.execute(
            "INSERT INTO cf_wire (snapshot_id, source_key, target_key, method, value, level) "
            "SELECT %s, source_key, target_key, method, value, level FROM cf_wire WHERE snapshot_id = %s",
            (nid, body.snapshot_id))
        conn.commit()
    return {"ok": True, "snapshot_id": nid, "effective_from": snap["ef"]}


def _cf_scaffold():
    """Default node/wire set for a cart with no saved snapshot: Net Sales →
    (Supplies, OPEX, Tax Recovery deductions) → Net Retained (mirrors the
    board's defaultScaffold). Lets compute/summary show real deductions before
    anything is configured."""
    nodes = [
        {"node_key": "net_sales", "kind": "net_sales", "name": "Net Sales"},
        {"node_key": "exp_supplies", "kind": "expense", "name": "Supplies", "expense_source": "SUPPLIES"},
        {"node_key": "exp_opex", "kind": "expense", "name": "OPEX", "expense_source": "OPEX"},
        {"node_key": "exp_tax_recovery", "kind": "expense", "name": "Tax Recovery", "expense_source": "TAX_RECOVERY"},
        {"node_key": "residual", "kind": "residual", "name": "Net Retained"},
    ]
    wires = [
        {"source_key": "net_sales", "target_key": "exp_supplies", "method": "fixed", "value": None, "level": 0},
        {"source_key": "net_sales", "target_key": "exp_opex", "method": "fixed", "value": None, "level": 1},
        {"source_key": "net_sales", "target_key": "exp_tax_recovery", "method": "fixed", "value": None, "level": 2},
        {"source_key": "net_sales", "target_key": "residual", "method": "remainder", "value": None, "level": 9},
    ]
    return nodes, wires


@app.get("/v1/dashboard/cashflow2/summary")
def cf_summary(location_id: Optional[int] = None, location_ids: Optional[str] = None,
               from_date: Optional[str] = Query(None, alias="from"),
               to_date: Optional[str] = Query(None, alias="to"), as_of: Optional[str] = None,
               caller: Dict[str, Any] = Depends(require_dashboard_session)):
    """Cashflow-derived P&L for the Profits tab: one cart (location_id) or the
    caller's carts aggregated. Returns net sales, the deduction totals + break-
    downs, and stakeholder shares. PRIVACY: owner/admin see every share; a
    franchise_owner sees only their own share + an 'others' rollup."""
    as_of = as_of or _ist_today()
    allowed = caller["allowed_ids"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if location_id is not None:
            carts = [location_id]
        elif location_ids:
            carts = [int(x) for x in location_ids.split(",") if x.strip().lstrip("-").isdigit()]
        elif allowed is None:
            cur.execute("SELECT id FROM locations_test WHERE NOT is_dev ORDER BY id")
            carts = [r["id"] for r in cur.fetchall()]
        else:
            carts = list(allowed)
        for cid in carts:
            _cf_require_cart(caller, cid)

        use_grn = _cf_use_grn(cur)
        agg_ns = agg_res = 0.0
        exp_totals: Dict[str, float] = defaultdict(float)
        exp_break: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        shares: Dict[Any, Dict[str, Any]] = {}
        cart_names = []
        for cid in carts:
            cur.execute("SELECT name FROM locations_test WHERE id = %s", (cid,))
            loc = cur.fetchone()
            if not loc:
                continue
            cart_names.append(loc["name"])
            snap = _cf_resolve_snapshot(cur, cid, as_of)
            tax_pct = float(snap["tax_recovery_pct"]) if snap else 5.0
            nodes, wires = _cf_load(cur, snap["id"]) if snap else _cf_scaffold()
            net_sales = _cf_net_sales(cur, cid, from_date, to_date)
            ex = _cf_expense_amounts(cur, cid, from_date, to_date, tax_pct, net_sales, use_grn)
            expense_amounts = {n["node_key"]: ex.get(n.get("expense_source"), 0.0)
                               for n in nodes if n["kind"] == "expense"}
            res = cashflow2.evaluate(net_sales, nodes, wires, expense_amounts)
            agg_ns += res["net_sales"]; agg_res += res["residual"]
            for n in res["nodes"]:
                if n["kind"] == "expense":
                    exp_totals[n.get("expense_source") or n["name"]] += n["amount"]
                elif n["kind"] == "stakeholder":
                    key = n.get("ref_user_id") or f"name:{n['name']}"
                    s = shares.setdefault(key, {"user_id": n.get("ref_user_id"), "name": n["name"], "amount": 0.0})
                    s["amount"] += n["amount"]
            for src, bd in ex["breakdowns"].items():
                for k, v in bd.items():
                    exp_break[src][k] += v

    uid = caller["user_id"]
    is_full = caller["role"] in ("admin78", "owner")
    your_share = round(sum(s["amount"] for s in shares.values() if s.get("user_id") == uid), 2)
    if is_full:
        out_shares = sorted(({"user_id": s["user_id"], "name": s["name"], "amount": round(s["amount"], 2),
                              "is_you": s.get("user_id") == uid} for s in shares.values()),
                            key=lambda x: -x["amount"])
        others_total = None
    else:
        out_shares = [{"user_id": uid, "name": "You", "amount": your_share, "is_you": True}]
        others_total = round(sum(s["amount"] for s in shares.values() if s.get("user_id") != uid), 2)
    return {
        "scope": "cart" if location_id is not None else "all",
        "cart_count": len(cart_names), "cart_names": cart_names,
        "net_sales": round(agg_ns, 2), "residual": round(agg_res, 2),
        "expense_totals": {k: round(v, 2) for k, v in exp_totals.items()},
        "expense_breakdowns": {k: {kk: round(vv, 2) for kk, vv in bd.items()} for k, bd in exp_break.items()},
        "shares": out_shares, "others_total": others_total, "your_share": your_share,
        "as_of": as_of,
    }


# ═══════════════════════════════════════════════════════════════════════════
# PhonePe dynamic QR — server-confirmed UPI payments
# ═══════════════════════════════════════════════════════════════════════════
# Flow: POS asks for a QR for one bill (or a mix bill's UPI part) → server
# creates a payment_intents_test row + PhonePe QR → POS shows it and listens on
# the SSE stream (polling as fallback) → PhonePe's webhook / our own status
# checks flip the intent to SUCCESS → POS closes the bill. Only the server ever
# writes an intent's status, and order sync re-derives upi_verification from
# that status instead of trusting the POS. See handovers/payment_automation/.
import asyncio
import threading
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

import phonepe

_PAY_CHECK_MIN_GAP_S = 3          # never hit PhonePe's status API more often than this per intent
_PAY_TRACK_HOURS = 24             # a still-PENDING intent is given up (EXPIRED) after this
_PAY_MAX_AMOUNT_PAISE = 50_000_00 # ₹50,000 ceiling per QR — a cart bill is never near this
_PAY_QR_RATE = (20, 60)           # max 20 QR creates per cart per 60s
_PAY_OUTCOMES = {"auto", "cash", "manual_qr", "marked_paid", "cancelled"}
_PAY_CLOSED_OTHERWISE = {"cash", "manual_qr", "cancelled"}   # SUCCESS on these = flag
_PAY_INSTRUMENT_KEYS = ("upi", "credit_card", "debit_card", "wallet", "netbanking", "credit_line_upi")
# PhonePe paymentInstrument.type values we treat as plain bank-account UPI.
_PAY_UPI_TYPES = {"UPI", "UPI_QR", "UPI_INTENT", "UPI_COLLECT"}
_pay_rate_hits: Dict[int, deque] = defaultdict(deque)
_pay_rate_lock = threading.Lock()


# Per-cart UPI QR (v2.8.1). Each cart shows ONE of:
#   'default' — the current QR (uploaded QR chips + the hardcoded VPA), i.e.
#               exactly today's behaviour; also what any unmapped cart gets
#   <option>  — a dynamic UPI QR for another VPA from upi_qr_options
#   'phonepe' — the server-confirmed PhonePe QR (see below)
# Stored in system_flags_test as cart_qr_mode = {"<location_id>": mode};
# only non-default entries are kept. 'default' itself isn't editable — it IS
# the current flow, which lives in the APK.
_DEFAULT_UPI_QR_OPTIONS = [
    {"id": "default", "label": "Current QR", "vpa": "Q249941739@ybl", "payee_name": "FILLCOFF on the go"},
    {"id": "yescred", "label": "9738353678@yescred", "vpa": "9738353678@yescred", "payee_name": "FILLCOFF on the go"},
]
_QR_MODE_DEFAULT, _QR_MODE_PHONEPE = "default", "phonepe"
_VPA_RE = re.compile(r"[A-Za-z0-9._-]{2,64}@[A-Za-z0-9.-]{2,32}")


def _qr_options(f: Dict[str, Any]) -> List[Dict[str, str]]:
    opts = f.get("upi_qr_options")
    return opts if isinstance(opts, list) and opts else _DEFAULT_UPI_QR_OPTIONS


def _cart_qr_mode(f: Dict[str, Any]) -> Dict[str, str]:
    m = f.get("cart_qr_mode")
    return {str(k): str(v) for k, v in m.items()} if isinstance(m, dict) else {}


def _pay_sandbox_location_ids(cur) -> List[int]:
    """While the server runs PhonePe's SANDBOX with keys set, every dev-realm
    cart gets the PhonePe QR automatically — test from a dev login without
    touching real carts. Empty in live mode or when keys are missing."""
    cfg = phonepe.config_summary()
    if cfg["env"] != "sandbox" or not cfg["configured"]:
        return []
    cur.execute("SELECT id FROM locations_test WHERE is_dev = TRUE")
    return [r["id"] if isinstance(r, dict) else r[0] for r in cur.fetchall()]


def _pay_flags() -> Dict[str, Any]:
    f = _load_server_flags()
    ids = f.get("phonepe_qr_location_ids")
    inst = f.get("phonepe_instruments")
    wait = f.get("phonepe_qr_wait_seconds")
    mode = _cart_qr_mode(f)
    # PhonePe carts = those mapped to 'phonepe' (+ the pre-2.8.1 checkbox list).
    pp_ids = {int(x) for x in ids} if isinstance(ids, list) else set()
    pp_ids |= {int(k) for k, v in mode.items() if v == _QR_MODE_PHONEPE and k.isdigit()}
    return {
        "location_ids": sorted(pp_ids),
        "qr_options": _qr_options(f),
        "cart_qr_mode": mode,
        "instruments": {k: bool((inst or {}).get(k, k == "upi")) for k in _PAY_INSTRUMENT_KEYS},
        "wait_seconds": int(wait) if isinstance(wait, (int, float)) and 30 <= wait <= 900 else 120,
        # Base URL the POS sends payment calls to (the always-on payments
        # service). Empty = the POS's normal API URL.
        "api_base_url": f.get("phonepe_api_base_url") if isinstance(f.get("phonepe_api_base_url"), str) else "",
        "sandbox_location_ids": [int(x) for x in (f.get("phonepe_sandbox_location_ids") or [])],
    }


def _pay_event(cur, kind: str, txn: Optional[str] = None, order_id: Optional[str] = None,
               location_id: Optional[int] = None, detail: Optional[str] = None, payload: Any = None):
    cur.execute(
        "INSERT INTO payment_events_test (merchant_txn_id, order_id, location_id, kind, detail, payload) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (txn, order_id, location_id, kind, (detail or None) and str(detail)[:500],
         json.dumps(payload, default=str) if payload is not None else None),
    )


def _pay_rate_ok(location_id: int) -> bool:
    limit, window = _PAY_QR_RATE
    now = time.time()
    with _pay_rate_lock:
        q = _pay_rate_hits[location_id]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def _pay_txn_prefix(cur, location_id: int) -> str:
    """Readable outlet prefix for the merchant transaction id — 'INF' for
    Infosys, 'CP' for Coles Park … Purely for humans reading PhonePe reports;
    reconciliation always joins on the full id."""
    cur.execute("SELECT area, name FROM locations_test WHERE id = %s", (location_id,))
    r = cur.fetchone()
    label = ((r and (r["area"] or r["name"])) or "").strip()
    words = [w for w in re.split(r"[^A-Za-z]+", label) if w]
    if len(words) >= 2:
        p = "".join(w[0] for w in words[:3])
    elif words:
        p = words[0][:3]
    else:
        p = ""
    return (p.upper() or "L") + str(location_id)


def _pay_new_txn_id(prefix: str) -> str:
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    return f"{prefix}_{ist.strftime('%y%m%d%H%M%S')}_{secrets.token_hex(3)}"   # ≤ 30 chars


def _pay_allowed_prices(cur, location_id: int) -> Dict[str, set]:
    """Every price an item may legitimately carry on this cart: its catalogue
    price plus whatever the cart's published (or global) menu shows. A cart on
    an older published menu is therefore not flagged just for lagging."""
    allowed: Dict[str, set] = defaultdict(set)
    cur.execute("SELECT menu_item_id, price FROM menu_prices_test")
    for r in cur.fetchall():
        allowed[r["menu_item_id"]].add(round(float(r["price"]), 2))
    payload = None
    cur.execute("SELECT payload FROM menu_publications_test WHERE location_id = %s", (location_id,))
    r = cur.fetchone()
    if r:
        payload = r["payload"]
    else:
        cur.execute("SELECT payload FROM menu_config_test WHERE id = 1")
        r = cur.fetchone()
        payload = r["payload"] if r else None

    def walk(node):
        if isinstance(node, dict):
            if "id" in node and "price" in node and isinstance(node.get("price"), (int, float)):
                allowed[str(node["id"])].add(round(float(node["price"]), 2))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(payload)
    return allowed


def _pay_check_prices(cur, location_id: int, items: List["OrderItem"], subtotal: float,
                      total: float, amount: float) -> Optional[str]:
    """None if the bill adds up against the server's own menu, else a short
    note of what didn't. Flag-only: the QR is still issued (offers are worked
    out on the device, so the final total can't be fully recomputed here)."""
    problems = []
    allowed = _pay_allowed_prices(cur, location_id)
    line_sum = 0.0
    for it in items:
        price = round(float(it.price), 2)
        line_sum += price * it.qty
        if it.menu_item_id:
            ok = allowed.get(it.menu_item_id)
            if not ok:
                problems.append(f"unknown item {it.menu_item_id}")
            elif price not in ok:
                problems.append(f"{it.menu_item_id} at ₹{price:g} (menu ₹{'/'.join(f'{p:g}' for p in sorted(ok))})")
        elif price != 0:
            problems.append(f"unlisted line '{it.name}' at ₹{price:g}")
    if abs(line_sum - subtotal) > 0.5:
        problems.append(f"lines add to ₹{line_sum:g}, subtotal says ₹{subtotal:g}")
    if total > subtotal + 0.5:
        problems.append(f"total ₹{total:g} above subtotal ₹{subtotal:g}")
    if amount > total + 0.5:
        problems.append(f"QR amount ₹{amount:g} above bill total ₹{total:g}")
    return "; ".join(problems)[:500] if problems else None


def _pay_intent_out(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "merchant_txn_id": r["merchant_txn_id"],
        "order_id": r["order_id"],
        "status": r["status"],
        "amount": r["amount_paise"] / 100.0,
        "qr_data": r.get("qr_data"),
        "display_until": r["display_until"].isoformat() if r.get("display_until") else None,
        "paid_at": r["paid_at"].isoformat() if r.get("paid_at") else None,
        "pos_outcome": r.get("pos_outcome"),
    }


def _pay_apply_result(cur, intent: Dict[str, Any], res: Dict[str, Any], source: str) -> str:
    """Fold one PhonePe status/callback result into the intent row (caller
    holds it FOR UPDATE). Only real transitions are written; SUCCESS is final.
    Returns the intent's status afterwards."""
    txn = intent["merchant_txn_id"]
    old = intent["status"]
    new = res["status"]
    params: List[Any] = []
    cols = ["raw_last = %s", "check_count = check_count + 1", "last_checked_at = NOW()", "updated_at = NOW()"]
    params.append(json.dumps(res.get("raw"), default=str))
    if res.get("provider_txn_id"):
        cols.append("provider_txn_id = %s"); params.append(res["provider_txn_id"])
    if res.get("instrument_type"):
        cols.append("instrument_type = %s"); params.append(res["instrument_type"])

    if new == phonepe.SUCCESS and old != "SUCCESS":
        if res.get("merchant_txn_id") and res["merchant_txn_id"] != txn:
            _pay_event(cur, "anomaly", txn, intent["order_id"], intent["location_id"],
                       f"{source}: PhonePe returned a different transaction id {res['merchant_txn_id']}")
            new = old
        elif res.get("amount_paise") is not None and res["amount_paise"] != intent["amount_paise"]:
            # Money arrived but not the bill's amount — never auto-close on it.
            _pay_event(cur, "anomaly", txn, intent["order_id"], intent["location_id"],
                       f"{source}: paid {res['amount_paise']} paise, QR was for {intent['amount_paise']}")
            new = "FAILED"
        else:
            cols.append("paid_at = NOW()")
            itype = (res.get("instrument_type") or "").upper()
            if itype and itype not in _PAY_UPI_TYPES:
                _pay_event(cur, "anomaly", txn, intent["order_id"], intent["location_id"],
                           f"{source}: paid via {itype}, which isn't plain UPI (gateway fee likely)")
            if intent.get("pos_outcome") in _PAY_CLOSED_OTHERWISE:
                _pay_event(cur, "anomaly", txn, intent["order_id"], intent["location_id"],
                           f"late_success: UPI arrived for a bill closed as {intent['pos_outcome']}")
    elif new == phonepe.FAILED and old == "PENDING":
        pass
    elif new != old:
        new = old   # no downgrades (SUCCESS→x, FAILED→PENDING, EXPIRED→PENDING)

    if new != old:
        cols.append("status = %s"); params.append(new)
        _pay_event(cur, source, txn, intent["order_id"], intent["location_id"], f"{old} → {new}")
    params.append(intent["id"])
    cur.execute(f"UPDATE payment_intents_test SET {', '.join(cols)} WHERE id = %s", params)
    return new


def _pay_refresh(txn: str, force: bool = False) -> Optional[Dict[str, Any]]:
    """Ask PhonePe for this intent's status (rate-limited per intent) and fold
    the answer in. Returns the fresh intent row. Network errors leave the row
    unchanged — the next check retries."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s", (txn,))
        row = cur.fetchone()
    if not row:
        return None
    if row["status"] in ("SUCCESS", "FAILED"):
        return dict(row)
    last = row["last_checked_at"]
    if not force and last and (datetime.now(timezone.utc) - last).total_seconds() < _PAY_CHECK_MIN_GAP_S:
        return dict(row)
    try:
        res = phonepe.get_provider().check_status(txn)
    except phonepe.PhonePeError as e:
        sys.stderr.write(f"[payments] status check {txn} failed: {e}\n")
        return dict(row)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s FOR UPDATE", (txn,))
        locked = cur.fetchone()
        if locked:
            _pay_apply_result(cur, dict(locked), res, "status")
        conn.commit()
        cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s", (txn,))
        return dict(cur.fetchone())


def _pay_cart_intent(cur, txn: str, caller: Dict[str, Any]) -> Dict[str, Any]:
    cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s", (txn,))
    row = cur.fetchone()
    if not row or row["location_id"] != caller["location_id"]:
        raise HTTPException(404, "Payment not found")
    return dict(row)


def _pay_hint(provider) -> Optional[str]:
    """Shown under the QR on the POS. In the sandbox the QR holds a link to
    PhonePe's simulator page instead of a real UPI QR."""
    if provider.env == "sandbox" and getattr(provider, "pay_mode", "upi_qr") == "checkout":
        return "Sandbox test: scan with a phone camera, open the link, tap Success."
    return None


class PaymentQrIn(BaseModel):
    order_id: str = Field(min_length=8, max_length=64)
    amount: float                    # rupees the QR asks for (whole bill, or a mix bill's UPI part)
    items: List[OrderItem]
    subtotal: float
    total: float
    discount_pct: Optional[float] = 0


@app.post("/v1/payments/qr")
def create_payment_qr(body: PaymentQrIn, caller: Dict[str, Any] = Depends(require_cart_session)):
    loc = caller["location_id"]
    flags = _pay_flags()
    if not loc or loc not in (set(flags["location_ids"]) | set(flags["sandbox_location_ids"])):
        raise HTTPException(409, "PhonePe QR is not enabled for this cart")
    if not flags["instruments"]["upi"]:
        raise HTTPException(409, "UPI is switched off in payment settings")
    amount_paise = int(round(body.amount * 100))
    if amount_paise <= 0 or amount_paise > _PAY_MAX_AMOUNT_PAISE:
        raise HTTPException(400, "QR amount out of range")
    if not _pay_rate_ok(loc):
        raise HTTPException(429, "Too many QR requests — wait a minute")
    try:
        provider = phonepe.get_provider()
    except phonepe.PhonePeNotConfigured as e:
        raise HTTPException(503, str(e))

    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        # Re-opening the same bill (modal closed + reopened) reuses its live QR.
        cur.execute(
            "SELECT * FROM payment_intents_test WHERE order_id = %s AND location_id = %s "
            "AND amount_paise = %s AND status = 'PENDING' AND display_until > NOW() AND qr_data IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (body.order_id, loc, amount_paise),
        )
        existing = cur.fetchone()
        if existing:
            return {**_pay_intent_out(dict(existing)), "wait_seconds": flags["wait_seconds"],
                    "hint": _pay_hint(provider)}
        note = _pay_check_prices(cur, loc, body.items, body.subtotal, body.total, body.amount)
        txn = _pay_new_txn_id(_pay_txn_prefix(cur, loc))
        cur.execute(
            "INSERT INTO payment_intents_test (merchant_txn_id, order_id, location_id, user_id, amount_paise, "
            "provider, env, price_mismatch, price_note, display_until) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (txn, body.order_id, loc, caller["user_id"], amount_paise, provider.version, provider.env,
             note is not None, note, now + timedelta(seconds=flags["wait_seconds"])),
        )
        intent = dict(cur.fetchone())
        _pay_event(cur, "create", txn, body.order_id, loc, note and f"price mismatch: {note}")
        conn.commit()   # committed before calling PhonePe so an early webhook finds the row

    try:
        res = provider.create_qr(txn, amount_paise, merchant_user_id=f"CART{loc}")
    except phonepe.PhonePeError as e:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE payment_intents_test SET status = 'FAILED', updated_at = NOW() WHERE id = %s",
                        (intent["id"],))
            _pay_event(cur, "create", txn, body.order_id, loc, f"PhonePe error: {e}")
            conn.commit()
        raise HTTPException(502, "PhonePe could not create the QR — use Cash or the manual QR")

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE payment_intents_test SET qr_data = %s, raw_create = %s, updated_at = NOW() "
            "WHERE id = %s RETURNING *",
            (res["qr_data"], json.dumps(res["raw"], default=str), intent["id"]),
        )
        intent = dict(cur.fetchone())
        conn.commit()
    return {**_pay_intent_out(intent), "wait_seconds": flags["wait_seconds"], "hint": _pay_hint(provider)}


@app.get("/v1/payments/{txn}/status")
def payment_status(txn: str, refresh: bool = False, caller: Dict[str, Any] = Depends(require_cart_session)):
    """Polling fallback. refresh=1 makes the server ask PhonePe right now —
    the POS uses it once before offering 'Mark paid'."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        row = _pay_cart_intent(cur, txn, caller)
    if row["status"] == "PENDING" or (refresh and row["status"] == "EXPIRED"):
        row = _pay_refresh(txn, force=refresh) or row
    return _pay_intent_out(row)


def _pay_read(txn: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s", (txn,))
        r = cur.fetchone()
        return dict(r) if r else None


@app.get("/v1/payments/{txn}/stream")
async def payment_stream(txn: str, caller: Dict[str, Any] = Depends(require_cart_session)):
    """Server-Sent Events: pushes the intent's status whenever it changes and a
    heartbeat every 15s (keeps Render's proxy from closing an idle stream).
    While pending it also nudges PhonePe's status API every ~5s, so a missed
    webhook still lands within seconds. Ends on SUCCESS/FAILED or after the
    wait window + 60s (the POS then falls back to polling)."""
    row = await run_in_threadpool(_pay_read, txn)
    if not row or row["location_id"] != caller["location_id"]:
        raise HTTPException(404, "Payment not found")

    async def gen():
        last_status = None
        last_ping = time.monotonic()
        last_nudge = 0.0
        deadline = time.monotonic() + max(60, (row["display_until"] - datetime.now(timezone.utc)).total_seconds() + 60)
        while time.monotonic() < deadline:
            cur_row = await run_in_threadpool(_pay_read, txn)
            if cur_row is None:
                return
            if cur_row["status"] == "PENDING" and time.monotonic() - last_nudge >= 5:
                last_nudge = time.monotonic()
                cur_row = await run_in_threadpool(_pay_refresh, txn) or cur_row
            if cur_row["status"] != last_status:
                last_status = cur_row["status"]
                yield f"event: status\ndata: {json.dumps(_pay_intent_out(cur_row))}\n\n"
                if last_status in ("SUCCESS", "FAILED"):
                    return
            if time.monotonic() - last_ping >= 15:
                last_ping = time.monotonic()
                yield ": ping\n\n"
            await asyncio.sleep(1.5)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class PaymentOutcomeIn(BaseModel):
    outcome: str


@app.post("/v1/payments/{txn}/outcome")
def payment_outcome(txn: str, body: PaymentOutcomeIn, caller: Dict[str, Any] = Depends(require_cart_session)):
    """POS reports what it did with the bill (best effort, online only — the
    order sync carries the same info for offline cases). 'auto' is only ever
    set by the server from a confirmed SUCCESS."""
    outcome = (body.outcome or "").strip()
    if outcome not in _PAY_OUTCOMES - {"auto"}:
        raise HTTPException(400, "Unknown outcome")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        row = _pay_cart_intent(cur, txn, caller)
        _pay_set_outcome(cur, row, outcome, "pos")
        conn.commit()
    return {"ok": True}


def _pay_set_outcome(cur, row: Dict[str, Any], outcome: str, source: str):
    """Record the bill's outcome on its intent. 'auto' is final; anything else
    may be replaced (e.g. backed out, then came back and paid)."""
    if row.get("pos_outcome") == "auto" or row.get("pos_outcome") == outcome:
        return
    cur.execute("UPDATE payment_intents_test SET pos_outcome = %s, updated_at = NOW() WHERE id = %s",
                (outcome, row["id"]))
    _pay_event(cur, "outcome", row["merchant_txn_id"], row["order_id"], row["location_id"],
               f"{source}: {outcome}")
    if row["status"] == "SUCCESS" and outcome in _PAY_CLOSED_OTHERWISE:
        _pay_event(cur, "anomaly", row["merchant_txn_id"], row["order_id"], row["location_id"],
                   f"late_success: UPI had already arrived, bill closed as {outcome}")


def _pay_handle_webhook(body: Dict[str, Any], headers: Dict[str, str], client_ip: str) -> int:
    try:
        provider = phonepe.get_provider()
    except phonepe.PhonePeNotConfigured:
        return 503
    cb = provider.parse_webhook(body, headers)
    if cb is None:
        with get_conn() as conn:
            cur = conn.cursor()
            _pay_event(cur, "webhook_rejected", detail=f"failed authentication from {client_ip}",
                       payload={"headers": {k: (v or "")[:80] for k, v in headers.items()
                                            if k in ("x-verify", "authorization", "content-type")},
                                "body": json.dumps(body, default=str)[:600]})
            conn.commit()
        return 401
    txn = cb.get("merchant_txn_id")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id FROM payment_intents_test WHERE merchant_txn_id = %s", (txn,))
        known = cur.fetchone()
        _pay_event(cur, "webhook", txn if known else None, detail=f"callback says {cb['status']} ({cb.get('code')})",
                   payload=cb.get("raw"))
        conn.commit()
    if not known:
        return 200
    # Never act on the callback body itself: re-ask PhonePe directly.
    _pay_refresh(txn, force=True)
    return 200


@app.post("/v1/payments/webhook")
async def payment_webhook(request: Request):
    """PhonePe server-to-server callback. Authenticated by the provider (v1:
    X-VERIFY checksum, v2: Authorization = SHA256(user:pass)), then
    re-confirmed against PhonePe's status API before anything changes.
    Duplicates are harmless — a settled intent never changes again."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    headers = {k.lower(): v for k, v in request.headers.items()}
    ip = request.client.host if request.client else "?"
    code = await run_in_threadpool(_pay_handle_webhook, body if isinstance(body, dict) else {}, headers, ip)
    if code == 401:
        raise HTTPException(401, "Invalid signature")
    if code == 503:
        raise HTTPException(503, "Payments not configured")
    return {"success": True}


def _pay_sweep(limit: int = 40) -> Dict[str, int]:
    """Re-check intents still PENDING on a back-off schedule — every 10s for
    the first 10 min, every 5 min up to 2h, every 30 min up to 24h, then
    EXPIRED. This is what turns a 'marked paid' bill into a verified one, and
    what catches a late payment on a bill closed some other way."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT merchant_txn_id, created_at FROM payment_intents_test
            WHERE status = 'PENDING' AND qr_data IS NOT NULL AND (
                last_checked_at IS NULL
             OR (created_at > NOW() - INTERVAL '10 minutes' AND last_checked_at < NOW() - INTERVAL '10 seconds')
             OR (created_at > NOW() - INTERVAL '2 hours'   AND last_checked_at < NOW() - INTERVAL '5 minutes')
             OR (last_checked_at < NOW() - INTERVAL '30 minutes')
            )
            ORDER BY last_checked_at NULLS FIRST LIMIT %s
            """,
            (limit,),
        )
        due = [dict(r) for r in cur.fetchall()]
    checked = expired = 0
    for d in due:
        row = _pay_refresh(d["merchant_txn_id"])
        checked += 1
        if row and row["status"] == "PENDING" and \
                datetime.now(timezone.utc) - d["created_at"] > timedelta(hours=_PAY_TRACK_HOURS):
            with get_conn() as conn:
                cur = conn.cursor()
                cur.execute("UPDATE payment_intents_test SET status = 'EXPIRED', updated_at = NOW() "
                            "WHERE merchant_txn_id = %s AND status = 'PENDING'", (d["merchant_txn_id"],))
                _pay_event(cur, "status", d["merchant_txn_id"], detail="PENDING → EXPIRED (no payment in 24h)")
                conn.commit()
            expired += 1
    return {"checked": checked, "expired": expired}


@app.post("/v1/payments/sweep")
def payment_sweep(authorized: bool = Depends(verify_token)):
    """Cron hook (shared API token) — same work as the in-process sweeper."""
    return _pay_sweep()


@app.on_event("startup")
def _start_payment_sweeper():
    """Runs only where PAYMENTS_SWEEPER=1 (the always-on payments service), so
    two services sharing one DB don't both poll PhonePe."""
    if os.environ.get("PAYMENTS_SWEEPER", "").strip() != "1":
        return

    def loop():
        while True:
            try:
                _pay_sweep()
            except Exception as e:
                sys.stderr.write(f"[payments] sweep failed: {e}\n")
            time.sleep(15)
    threading.Thread(target=loop, name="payment-sweeper", daemon=True).start()
    print("[startup] payment sweeper running every 15s")


def _pay_resolve_order(cur, order: "Order", upi_amt: float) -> tuple:
    """(payment_txn_id, upi_verification) to store for a synced order. The
    POS's claim is only a hint: 'phonepe' is kept only if the intent really is
    SUCCESS for this cart, this order and this amount; otherwise it becomes
    'marked_paid' and the mismatch is logged."""
    txn = (order.payment_txn_id or "").strip() or None
    claim = (order.upi_verification or "").strip() or None
    if claim not in (None, "phonepe", "marked_paid", "manual_qr"):
        claim = None
    if upi_amt <= 0:
        claim = None   # no UPI part → nothing to verify (e.g. switched to cash)
    intent = None
    if txn:
        cur.execute("SELECT * FROM payment_intents_test WHERE merchant_txn_id = %s FOR UPDATE", (txn,))
        r = cur.fetchone()
        if r and r["location_id"] == order.location_id and r["order_id"] == order.id:
            intent = dict(r)
        else:
            _pay_event(cur, "anomaly", txn, order.id, order.location_id,
                       "sync: order points at a payment that isn't this cart's/this order's")
            txn = None
    verification = claim
    if claim in ("phonepe", "marked_paid"):
        if not intent:
            verification = "marked_paid"
        elif intent["amount_paise"] != int(round(upi_amt * 100)):
            verification = "marked_paid"
            _pay_event(cur, "anomaly", txn, order.id, order.location_id,
                       f"sync: order UPI ₹{upi_amt:g} ≠ QR ₹{intent['amount_paise'] / 100:g}")
        elif intent["status"] == "SUCCESS":
            verification = "phonepe"
        else:
            verification = "marked_paid"
            if claim == "phonepe":
                _pay_event(cur, "anomaly", txn, order.id, order.location_id,
                           f"sync: POS said PhonePe-confirmed but the payment is {intent['status']}")
    if intent:
        outcome = {"phonepe": "auto", "marked_paid": "marked_paid", "manual_qr": "manual_qr"}.get(verification, "cash")
        _pay_set_outcome(cur, intent, outcome, "sync")
    return txn, verification


# ── Admin: payment settings, exceptions, settlement matching ────────────────

class QrOptionIn(BaseModel):
    id: str
    label: str
    vpa: str
    payee_name: Optional[str] = ""


class PaymentSettingsIn(BaseModel):
    location_ids: List[int] = Field(default_factory=list)       # pre-2.8.1 dashboards
    instruments: Dict[str, bool] = Field(default_factory=dict)
    wait_seconds: int = 120
    api_base_url: Optional[str] = ""
    qr_options: Optional[List[QrOptionIn]] = None               # extra UPI IDs ('default' is fixed)
    cart_qr_mode: Optional[Dict[str, str]] = None               # {"<location_id>": mode}


@app.get("/v1/dashboard/payments/settings")
def dashboard_payment_settings(_: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Admin78 only. app_versions = APK version on each cart's latest order in
    the last 14 days — the PhonePe QR only exists from v2.8.0, older APKs keep
    the old flow even when ticked."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT DISTINCT ON (location_id) location_id, app_version FROM orders_test "
            "WHERE created_at > NOW() - INTERVAL '14 days' ORDER BY location_id, created_at DESC"
        )
        versions = {r["location_id"]: r["app_version"] for r in cur.fetchall()}
    return {**_pay_flags(), "config": phonepe.config_summary(), "app_versions": versions,
            "sweeper_here": os.environ.get("PAYMENTS_SWEEPER", "").strip() == "1"}


@app.put("/v1/dashboard/payments/settings")
def dashboard_set_payment_settings(body: PaymentSettingsIn, caller: Dict[str, Any] = Depends(require_dashboard_admin)):
    if not 30 <= body.wait_seconds <= 900:
        raise HTTPException(400, "Wait time must be 30–900 seconds")
    inst = {k: bool(body.instruments.get(k, False)) for k in _PAY_INSTRUMENT_KEYS}
    base = (body.api_base_url or "").strip().rstrip("/")
    if base and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", base):
        raise HTTPException(400, "Payments server URL must look like https://host")
    # QR options: 'default' always first and fixed; the rest validated.
    options = [_DEFAULT_UPI_QR_OPTIONS[0]]
    if body.qr_options is not None:
        seen = {"default", _QR_MODE_PHONEPE}
        for o in body.qr_options:
            oid = re.sub(r"[^a-z0-9_-]", "", (o.id or "").lower())[:24]
            if oid == "default":
                continue
            vpa = (o.vpa or "").strip()
            if not oid or oid in seen:
                raise HTTPException(400, f"QR option id '{o.id}' is empty or used twice")
            if not _VPA_RE.fullmatch(vpa):
                raise HTTPException(400, f"'{vpa}' doesn't look like a UPI ID (name@bank)")
            seen.add(oid)
            options.append({"id": oid, "label": (o.label or vpa).strip()[:40] or vpa, "vpa": vpa,
                            "payee_name": (o.payee_name or "").strip()[:50] or "FILLCOFF on the go"})
        if len(options) > 10:
            raise HTTPException(400, "At most 10 QR options")
    else:
        options = _qr_options(_load_server_flags())
    valid_modes = {o["id"] for o in options} | {_QR_MODE_PHONEPE}
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM locations_test")
        known = {r[0] for r in cur.fetchall()}
        if body.cart_qr_mode is not None:
            mode = {}
            for k, v in body.cart_qr_mode.items():
                if not str(k).isdigit() or int(k) not in known:
                    continue
                if v not in valid_modes:
                    raise HTTPException(400, f"Unknown QR choice '{v}'")
                if v != _QR_MODE_DEFAULT:
                    mode[str(int(k))] = v
        else:
            mode = _cart_qr_mode(_load_server_flags())
            if "location_ids" in body.model_fields_set:
                # Pre-2.8.1 dashboard: its checkbox list is the PhonePe set.
                for k in [k for k, v in mode.items() if v == _QR_MODE_PHONEPE]:
                    del mode[k]
                mode.update({str(i): _QR_MODE_PHONEPE for i in sorted(set(body.location_ids) & known)})
        mode = {k: v for k, v in mode.items() if v in valid_modes}
        ids = sorted(int(k) for k, v in mode.items() if v == _QR_MODE_PHONEPE)
        for key, val in (("phonepe_qr_location_ids", ids), ("phonepe_instruments", inst),
                         ("phonepe_qr_wait_seconds", body.wait_seconds), ("phonepe_api_base_url", base),
                         ("upi_qr_options", options), ("cart_qr_mode", mode)):
            cur.execute(
                "INSERT INTO system_flags_test (key, value, updated_at) VALUES (%s, %s, NOW()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
                (key, json.dumps(val)),
            )
        _pay_event(cur, "settings", detail=f"by {caller.get('username')}",
                   payload={"cart_qr_mode": mode, "qr_options": options, "instruments": inst,
                            "wait_seconds": body.wait_seconds, "api_base_url": base})
        conn.commit()
    return _pay_flags()


@app.get("/v1/dashboard/payments/exceptions")
def dashboard_payment_exceptions(
    from_date: str = Query(..., alias="from"),
    to_date: str = Query(..., alias="to"),
    _: Dict[str, Any] = Depends(require_dashboard_admin),
):
    """Everything that needs a human at EOD, for an IST date range:
    manual-QR bills, marked-paid bills (verified once PhonePe confirms them),
    late payments on bills closed some other way, price mismatches, and every
    logged anomaly / rejected webhook. Plus a per-cart summary."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT o.id AS order_id, o.ist_date, o.created_at, o.location_id, l.area, l.city,
                   o.total, o.upi_amount, o.upi_verification, o.payment_txn_id,
                   p.status AS phonepe_status, p.paid_at
            FROM orders_test o
            JOIN locations_test l ON l.id = o.location_id
            LEFT JOIN payment_intents_test p ON p.merchant_txn_id = o.payment_txn_id
            WHERE o.ist_date BETWEEN %s AND %s AND o.upi_verification IN ('manual_qr', 'marked_paid')
            ORDER BY o.created_at
            """,
            (from_date, to_date),
        )
        overrides = []
        for r in cur.fetchall():
            d = dict(r)
            d["verified"] = d["upi_verification"] == "marked_paid" and d["phonepe_status"] == "SUCCESS"
            overrides.append(d)

        rng = ("(p.created_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN %s AND %s")
        cur.execute(
            f"""
            SELECT p.merchant_txn_id, p.order_id, p.location_id, l.area, l.city, p.amount_paise / 100.0 AS amount,
                   p.status, p.pos_outcome, p.paid_at, p.price_mismatch, p.price_note, p.instrument_type, p.created_at
            FROM payment_intents_test p JOIN locations_test l ON l.id = p.location_id
            WHERE {rng} AND (
                (p.status = 'SUCCESS' AND p.pos_outcome IN ('cash', 'manual_qr', 'cancelled'))
             OR p.price_mismatch
            )
            ORDER BY p.created_at
            """,
            (from_date, to_date),
        )
        flagged_intents = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT e.created_at, e.kind, e.merchant_txn_id, e.order_id, e.location_id, l.area, e.detail
            FROM payment_events_test e LEFT JOIN locations_test l ON l.id = e.location_id
            WHERE e.kind IN ('anomaly', 'webhook_rejected')
              AND (e.created_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN %s AND %s
            ORDER BY e.created_at DESC LIMIT 500
            """,
            (from_date, to_date),
        )
        events = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT o.location_id, l.area, l.city,
                   COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'phonepe'), 0)     AS phonepe_amt,
                   COUNT(*) FILTER (WHERE o.upi_verification = 'phonepe')                            AS phonepe_cnt,
                   COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'manual_qr'), 0)   AS manual_qr_amt,
                   COUNT(*) FILTER (WHERE o.upi_verification = 'manual_qr')                          AS manual_qr_cnt,
                   COUNT(*) FILTER (WHERE o.upi_verification = 'marked_paid' AND p.status = 'SUCCESS')  AS marked_verified_cnt,
                   COUNT(*) FILTER (WHERE o.upi_verification = 'marked_paid' AND p.status IS DISTINCT FROM 'SUCCESS') AS marked_unverified_cnt,
                   COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_verification = 'marked_paid' AND p.status IS DISTINCT FROM 'SUCCESS'), 0) AS marked_unverified_amt,
                   COALESCE(SUM(o.upi_amount) FILTER (WHERE o.upi_amount > 0 AND o.upi_verification IS NULL), 0) AS legacy_upi_amt
            FROM orders_test o
            JOIN locations_test l ON l.id = o.location_id
            LEFT JOIN payment_intents_test p ON p.merchant_txn_id = o.payment_txn_id
            WHERE o.ist_date BETWEEN %s AND %s
            GROUP BY 1, 2, 3 ORDER BY 2
            """,
            (from_date, to_date),
        )
        summary = [dict(r) for r in cur.fetchall()]
    return {"summary": summary, "overrides": overrides, "flagged_payments": flagged_intents, "events": events}


class SettlementRowIn(BaseModel):
    merchant_ref: str
    amount: float
    payment_type: Optional[str] = "PAYMENT"


class SettlementMatchIn(BaseModel):
    rows: List[SettlementRowIn]
    from_date: str
    to_date: str


@app.post("/v1/dashboard/payments/reconcile")
def dashboard_payment_reconcile(body: SettlementMatchIn, _: Dict[str, Any] = Depends(require_dashboard_admin)):
    """Match an uploaded PhonePe settlement report against our payments by the
    full merchant transaction id (the report's MerchantReferenceId). Gives
    per-cart settled totals, report rows we don't recognise (e.g. manual-QR
    payments to the old VPA), amount mismatches, and confirmed payments in the
    range that the report doesn't contain yet."""
    if len(body.rows) > 20000:
        raise HTTPException(400, "Too many rows")
    pay_rows = [r for r in body.rows if (r.payment_type or "PAYMENT").upper() == "PAYMENT"]
    refs = list({r.merchant_ref.strip() for r in pay_rows if r.merchant_ref.strip()})
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT p.merchant_txn_id, p.location_id, l.area, l.city, p.amount_paise, p.status "
            "FROM payment_intents_test p JOIN locations_test l ON l.id = p.location_id "
            "WHERE p.merchant_txn_id = ANY(%s)",
            (refs or [""],),
        )
        known = {r["merchant_txn_id"]: dict(r) for r in cur.fetchall()}
        cur.execute(
            "SELECT p.merchant_txn_id, p.location_id, l.area, p.amount_paise / 100.0 AS amount, p.paid_at "
            "FROM payment_intents_test p JOIN locations_test l ON l.id = p.location_id "
            "WHERE p.status = 'SUCCESS' AND (p.paid_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN %s AND %s",
            (body.from_date, body.to_date),
        )
        confirmed = {r["merchant_txn_id"]: dict(r) for r in cur.fetchall()}

    per_cart: Dict[int, Dict[str, Any]] = {}
    unmatched, amount_mismatch = [], []
    seen = set()
    for r in pay_rows:
        ref = r.merchant_ref.strip()
        k = known.get(ref)
        if not k:
            unmatched.append({"merchant_ref": ref, "amount": r.amount})
            continue
        seen.add(ref)
        if int(round(r.amount * 100)) != k["amount_paise"]:
            amount_mismatch.append({"merchant_ref": ref, "report_amount": r.amount,
                                    "our_amount": k["amount_paise"] / 100.0, "area": k["area"]})
        c = per_cart.setdefault(k["location_id"], {"location_id": k["location_id"], "area": k["area"],
                                                   "city": k["city"], "settled_amt": 0.0, "settled_cnt": 0})
        c["settled_amt"] += r.amount
        c["settled_cnt"] += 1
    missing = [v for t, v in confirmed.items() if t not in seen]
    return {
        "per_cart": sorted(per_cart.values(), key=lambda c: c["area"] or ""),
        "unmatched_rows": unmatched,
        "unmatched_total": round(sum(u["amount"] for u in unmatched), 2),
        "amount_mismatch": amount_mismatch,
        "confirmed_not_in_report": missing,
    }






import sdui
from sdui.notify import fillcoff_push, tables_push
from sdui import dining_tables, sync_state, code_push

from sdui.integration import cart_access, pooled_connections
from sdui import printers

sdui_conn = pooled_connections(app, DATABASE_URL)
sdui_cart = cart_access(sdui_conn, _extract_bearer, _is_past_grace, _grace_period_days)
sdui.mount(app, get_conn=sdui_conn, cart_dep=sdui_cart, admin_dep=require_dashboard_admin,
           push=fillcoff_push(sdui_conn))
dining_tables.mount(app, get_conn=sdui_conn, cart_dep=sdui_cart,
                    admin_dep=require_dashboard_admin, push=tables_push(sdui_conn))
sync_state.mount(app, get_conn=sdui_conn, cart_dep=sdui_cart)
printers.mount(app, get_conn=sdui_conn, cart_dep=sdui_cart)
mobile.mount(app, get_conn=sdui_conn, cart_dep=sdui_cart)
code_push.mount(app, get_conn=get_conn, api_token=API_TOKEN,
                extract_bearer=_extract_bearer, require_admin78=require_admin78)

import studio
studio.mount(app, get_conn=get_conn, admin_dep=require_admin78, push=fillcoff_push(sdui_conn))
