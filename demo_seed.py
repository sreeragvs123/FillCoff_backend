"""Demo dataset generator + perpetual-freshness roller.

Purpose: one always-available, fully-wired demo franchise so a client demo
never shows an empty dashboard — orders, a real owner/FO org chart with dummy
names, a working Cashflow board per cart, and inventory. It must feel "live"
forever: whenever anyone opens it, weeks or months from now, "Today" must mean
today.

Two tiers:
  - The REAL demo: 1 Owner + 2 Franchise Owners, 3 fully-simulated carts each
    (6 total) — full order volume, a wired Cashflow board, inventory. This is
    what Profits/Cashflow/Sales actually demonstrate.
  - Map fillers: ~20 lighter, Owner-only carts across 10 more Indian cities —
    a few orders/day and some inventory, no FO/cashflow — purely so the Map
    tab shows broad coverage without doubling the cost of the real demo.

How "today always shows today" works WITHOUT a nightly cron
-------------------------------------------------------------
Every demo order carries a real, absolute ist_date/created_at. At seed time we
write them relative to a stored anchor date. On every demo login, we compare
that stored anchor to the real current IST date; if it has drifted, we shift
EVERY demo order's ist_date/created_at forward by the gap in one SQL UPDATE,
then advance the anchor. So the dataset is always anchored to "now" as of the
last time anyone opened it — no scheduler, no separate infra.

Everything here is scoped to its own location_ids/usernames (all prefixed
demo_/Demo) so it can NEVER touch prod or the user's own separate dev-testing
carts/orders.
"""
import json
import random
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from psycopg2.extras import execute_values

DEMO_FLAG_KEY = "demo_anchor_date"     # system_flags_test.value = "YYYY-MM-DD" (a JSON string)
IST = timezone(timedelta(hours=5, minutes=30))

# ─── Org chart: 1 owner, 2 FOs, 3 carts each (6 total) ──────────────────────
# Fictional identities throughout — never a real name, never the client's
# brand. (username, display name).
DEMO_OWNER = ("demo_owner", "Rohan Verma")
DEMO_FOS = [
    ("demo_fo1", "Ananya Iyer"),
    ("demo_fo2", "Karan Mehta"),
]
# Each FO's 3 carts: (state, city, area, lat, lng). Real Indian cities so the
# Map tab has something to plot; grouped so each FO's 3 carts sit in the same
# metro (like a real regional franchise).
DEMO_CARTS_BY_FO = [
    [   # demo_fo1 — Bengaluru metro
        ("Karnataka", "Bengaluru", "Indiranagar", 12.9716, 77.6412),
        ("Karnataka", "Bengaluru", "Koramangala", 12.9352, 77.6245),
        ("Karnataka", "Bengaluru", "Whitefield", 12.9698, 77.7500),
    ],
    [   # demo_fo2 — Mumbai + nearby
        ("Maharashtra", "Mumbai", "Andheri", 19.1197, 72.8468),
        ("Maharashtra", "Mumbai", "Bandra", 19.0596, 72.8295),
        ("Maharashtra", "Pune", "Koregaon Park", 18.5362, 73.8938),
    ],
]

# Map-filler locations: Owner-only (neither FO's scope), lighter data — a
# handful of orders/day (not full per-cart simulation) + a bit of inventory —
# purely so the Map tab has real pins spread across India, without doubling
# the cost of the real 2-FO/6-cart demo. 10 cities x 2 areas = 20 locations.
MAP_FILLER_CITIES = [
    ("Karnataka", "Bengaluru", "Jayanagar", 12.9250, 77.5938),
    ("Karnataka", "Bengaluru", "Electronic City", 12.8452, 77.6602),
    ("Maharashtra", "Mumbai", "Powai", 19.1176, 72.9060),
    ("Maharashtra", "Mumbai", "Dadar", 19.0178, 72.8478),
    ("Delhi", "New Delhi", "Saket", 28.5245, 77.2066),
    ("Delhi", "New Delhi", "Karol Bagh", 28.6519, 77.1909),
    ("Telangana", "Hyderabad", "Banjara Hills", 17.4156, 78.4347),
    ("Telangana", "Hyderabad", "Secunderabad", 17.4399, 78.4983),
    ("Tamil Nadu", "Chennai", "T Nagar", 13.0418, 80.2341),
    ("Tamil Nadu", "Chennai", "Velachery", 12.9789, 80.2209),
    ("West Bengal", "Kolkata", "Park Street", 22.5535, 88.3517),
    ("West Bengal", "Kolkata", "Salt Lake", 22.5850, 88.4075),
    ("Maharashtra", "Pune", "Viman Nagar", 18.5679, 73.9143),
    ("Maharashtra", "Pune", "Hinjewadi", 18.5912, 73.7389),
    ("Gujarat", "Ahmedabad", "Satellite", 23.0304, 72.5148),
    ("Gujarat", "Ahmedabad", "Vastrapur", 23.0367, 72.5297),
    ("Rajasthan", "Jaipur", "C-Scheme", 26.9089, 75.8055),
    ("Rajasthan", "Jaipur", "Malviya Nagar", 26.8535, 75.8081),
    ("Uttar Pradesh", "Lucknow", "Hazratganj", 26.8508, 80.9463),
    ("Uttar Pradesh", "Lucknow", "Gomti Nagar", 26.8548, 81.0104),
]

# Small ingredient catalog for inventory dummy data (Inventory tab reads
# purely from stock_ledger_test — see _seed_inventory_for_cart). Dev-realm
# copies (is_dev=TRUE) never collide with any real prod ingredient of the
# same name/code (unique index is per-realm).
DEMO_INGREDIENTS = [
    # (code, name, stock_unit, category, purchase_unit, pack_size)
    # name is "Demo <X>" — ingredients_test.name is UNIQUE across the whole
    # table (not per-realm like code), and the real catalog already seeds
    # plain "Milk"/"Instant Coffee"/etc., so a same-named row would collide.
    ("demo_milk", "Demo Milk", "mL", "consumable", "L", 1000),
    ("demo_instant_coffee", "Demo Instant Coffee", "g", "consumable", "kg", 1000),
    ("demo_ice", "Demo Ice", "g", "consumable", "kg", 1000),
    ("demo_sugar_syrup", "Demo Sugar Syrup", "mL", "consumable", "L", 1000),
    ("demo_vanilla_syrup", "Demo Vanilla Syrup", "mL", "consumable", "L", 1000),
    ("demo_cup_big", "Demo Big Cup", "pcs", "packaging", "pack", 50),
    ("demo_cup_small", "Demo Small Cup", "pcs", "packaging", "pack", 50),
    ("demo_straw", "Demo Straw", "pcs", "packaging", "pack", 100),
]


ITEM_WEIGHT = {
    "s1": 6, "s2": 5, "s3": 5, "s4": 4,
    "h1": 8, "h2": 6, "h3": 5, "h4": 5, "h0": 9,
    "i1": 10, "i2": 8, "i3": 7, "i4": 6, "i5": 9, "i6": 5,
    "d1": 4, "d2": 3, "d3": 2, "d4": 3, "d5": 2,
}
DISCOUNT_CHANCE = 0.06     # ~6% of orders carry a small discount (realistic, not chaotic)
DISCOUNT_CHOICES = [5, 10, 15]
DEMO_DAYS = 35             # a bit over a month, so "This Month" always has a full month


def _rand_time_on(day, rng: random.Random) -> datetime:
    """A plausible order timestamp on `day` — coffee carts run ~7am-9pm, busier
    late morning and evening."""
    bucket = rng.choices(
        [(7, 10), (10, 13), (13, 16), (16, 19), (19, 21)],
        weights=[15, 30, 20, 25, 10],
    )[0]
    h = rng.uniform(*bucket)
    hour = int(h)
    minute = int((h - hour) * 60)
    second = rng.randint(0, 59)
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=IST)


def _order_items(rng: random.Random, menu: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    weights = [ITEM_WEIGHT.get(m["menu_item_id"], 1) for m in menu]
    n = rng.choices([1, 2, 3, 4], weights=[42, 32, 17, 9])[0]
    picks = rng.choices(menu, weights=weights, k=n)
    # ~10% of orders also throw in one UNIFORMLY-random item (every menu item,
    # sachets included, equal odds) — breaks the pattern of totals clustering
    # around the same handful of popular, similarly-priced drinks.
    if rng.random() < 0.10:
        picks.append(rng.choice(menu))
    # Fold duplicate picks into qty instead of two separate lines.
    by_id: Dict[str, Dict[str, Any]] = {}
    for m in picks:
        row = by_id.setdefault(m["menu_item_id"], {
            "menu_item_id": m["menu_item_id"], "name": m["name"],
            "price": float(m["price"]), "qty": 0,
        })
        row["qty"] += rng.choices([1, 2, 3], weights=[74, 19, 7])[0]
    return list(by_id.values())


def build_demo_orders(location_ids: List[int], menu: List[Dict[str, Any]],
                       anchor_date, seed: Any = None,
                       orders_per_day_range=(28, 55), id_prefix: str = "demo",
                       days: int = None) -> List[Dict[str, Any]]:
    """Order set for `days` (default DEMO_DAYS) ending on anchor_date, spread
    across every given location. Returns dicts ready for the same INSERT shape
    /v1/orders/bulk uses. seed=None (the default) means a fresh, OS-random
    dataset every time it's (re)generated — pass an explicit seed only for a
    reproducible test run. orders_per_day_range/id_prefix let the lighter
    map-filler carts reuse this exact generator at a smaller daily volume,
    with their own id namespace so a wipe never touches the other cart set."""
    days = days or DEMO_DAYS
    rng = random.Random(seed)
    orders: List[Dict[str, Any]] = []
    for loc_id in location_ids:
        # Each cart has its own footfall level and a Fri/Sat bump, like a real outlet.
        base_orders_per_day = rng.randint(*orders_per_day_range)
        for day_offset in range(days - 1, -1, -1):
            day = anchor_date - timedelta(days=day_offset)
            weekday_mult = 1.35 if day.weekday() in (4, 5) else 1.0
            n_orders = max(1, int(base_orders_per_day * weekday_mult * rng.uniform(0.85, 1.15)))
            for i in range(n_orders):
                items = _order_items(rng, menu)
                subtotal = round(sum(it["price"] * it["qty"] for it in items), 2)
                discount_pct = rng.choice(DISCOUNT_CHOICES) if rng.random() < DISCOUNT_CHANCE else 0
                total = round(subtotal * (1 - discount_pct / 100.0), 2)
                pm = rng.choices(["upi", "cash", "mix"], weights=[62, 30, 8])[0]
                if pm == "upi":
                    cash_amt, upi_amt = 0.0, total
                elif pm == "cash":
                    cash_amt, upi_amt = total, 0.0
                else:
                    cash_amt = round(total * rng.uniform(0.2, 0.6), 2)
                    upi_amt = round(total - cash_amt, 2)
                ts = _rand_time_on(day, rng)
                orders.append({
                    "id": f"{id_prefix}-{loc_id}-{day.isoformat()}-{i}",
                    "location_id": loc_id,
                    "created_at": ts,
                    "ist_date": day,
                    "items": items,
                    "total": total,
                    "subtotal": subtotal,
                    "discount_pct": discount_pct,
                    "payment_method": pm,
                    "cash_amount": cash_amt,
                    "upi_amount": upi_amt,
                })
    return orders


def _upsert_location(cur, state, city, area, lat, lng, shop_id):
    name = f"{city} > {area}"
    cur.execute(
        "SELECT id FROM locations_test WHERE state=%s AND city=%s AND area=%s",
        (state, city, area),
    )
    row = cur.fetchone()
    if row:
        loc_id = row["id"]
        cur.execute(
            "UPDATE locations_test SET is_dev=TRUE, is_demo=TRUE, lat=%s, lng=%s, map_active=TRUE WHERE id=%s",
            (lat, lng, loc_id),
        )
    else:
        cur.execute(
            "INSERT INTO locations_test (shop_id, name, state, city, area, is_dev, is_demo, lat, lng, map_active) "
            "VALUES (%s, %s, %s, %s, %s, TRUE, TRUE, %s, %s, TRUE) RETURNING id",
            (shop_id, name, state, city, area, lat, lng),
        )
        loc_id = cur.fetchone()["id"]
    return loc_id


def _upsert_user(cur, username, role, reset_password=False):
    """Returns (user_id, plaintext_password_or_None). Password is only minted
    (and returned) when the account is first created, or reset_password=True."""
    cur.execute("SELECT id FROM cart_users_test WHERE username=%s", (username,))
    row = cur.fetchone()
    if row:
        user_id = row["id"]
        cur.execute("UPDATE cart_users_test SET is_dev=TRUE, is_demo=TRUE, active=TRUE, role=%s WHERE id=%s",
                    (role, user_id))
        if not reset_password:
            return user_id, None
        password = secrets.token_urlsafe(10)
        cur.execute("UPDATE cart_users_test SET password_hash = crypt(%s, gen_salt('bf')) WHERE id=%s",
                    (password, user_id))
        return user_id, password
    password = secrets.token_urlsafe(10)
    cur.execute(
        "INSERT INTO cart_users_test (username, password_hash, location_id, role, is_dev, is_demo) "
        "VALUES (%s, crypt(%s, gen_salt('bf')), NULL, %s, TRUE, TRUE) RETURNING id",
        (username, password, role),
    )
    return cur.fetchone()["id"], password


def _seed_demo_ingredients(cur) -> List[Dict[str, Any]]:
    """Idempotent: creates the dev-realm demo ingredient catalog (Demo Milk,
    Demo Instant Coffee, ...) once. Returns [{id, code}] for use by callers that
    write stock_ledger_test rows. Distinct code/name from the real catalog (see
    DEMO_INGREDIENTS) so this can never collide with prod/real-dev ingredients."""
    out = []
    for code, name, unit, category, purchase_unit, pack_size in DEMO_INGREDIENTS:
        cur.execute("SELECT id FROM ingredients_test WHERE code=%s", (code,))
        row = cur.fetchone()
        if row:
            ing_id = row["id"]
        else:
            cur.execute(
                "INSERT INTO ingredients_test (name, stock_unit, code, active, category, "
                "purchase_unit, pack_size, is_dev) VALUES (%s, %s, %s, TRUE, %s, %s, %s, TRUE) "
                "RETURNING id",
                (name, unit, code, category, purchase_unit, pack_size),
            )
            ing_id = cur.fetchone()["id"]
        out.append({"id": ing_id, "code": code})
    return out


def _seed_inventory_for_cart(cur, cart_id, ingredients, rng, days_of_cover_range=(3, 12)):
    """One 'allocation' stock_ledger_test row per ingredient for this cart, sized
    to a random number of days of cover, so the Inventory tab shows plausible
    current_stock/days_left/reorder figures. Wiped and rebuilt each reseed
    (matched by ref prefix), so re-running never accumulates duplicate stock."""
    cur.execute(
        "DELETE FROM stock_ledger_test WHERE location_id=%s AND ref LIKE 'demo-alloc-%%'",
        (cart_id,),
    )
    # Rough per-day usage per ingredient (base units/day) — plausible for a
    # single cart's daily footfall; only needs to be sane, not exact.
    per_day_usage = {
        "demo_milk": 4000, "demo_instant_coffee": 600, "demo_ice": 3000,
        "demo_sugar_syrup": 800, "demo_vanilla_syrup": 300,
        "demo_cup_big": 60, "demo_cup_small": 40, "demo_straw": 70,
    }
    for ing in ingredients:
        base = per_day_usage.get(ing["code"], 500)
        cover_days = rng.uniform(*days_of_cover_range)
        qty = round(base * cover_days * rng.uniform(0.85, 1.15), 2)
        cur.execute(
            "INSERT INTO stock_ledger_test (location_id, ingredient_id, delta, kind, ref, note) "
            "VALUES (%s, %s, %s, 'allocation', %s, %s)",
            (cart_id, ing["id"], qty, f"demo-alloc-{cart_id}-{ing['id']}", "Demo seed allocation"),
        )


def _wire_cashflow(cur, cart_id, fo_username, fo_display, owner_username, owner_display, created_by):
    """A hand-built-looking T-bone for one demo cart: Net Sales → Supplies/OPEX/
    Tax Recovery (left flank, data-driven) → the remainder sweeps into a
    'Profit Pool' → the FO takes 70% of THAT pool, the Owner takes the rest —
    so Profits shows a real 'Ananya Iyer (Franchise Owner)' / 'Rohan Verma
    (Owner)' breakdown that's 70/30 of post-expense profit, not of the gross
    top-line (percent is % of the SOURCE node's own balance in this engine, so
    the split must run off a pool that only holds what's left after expenses —
    wiring the stakeholders straight off net_sales would compute 70% of the
    gross and then clamp down to whatever net_sales has left, which isn't the
    same number). One snapshot, from_beginning (NULL effective_from) so it's
    always the active version."""
    cur.execute("SELECT id FROM cart_users_test WHERE username=%s", (fo_username,))
    fo_row = cur.fetchone()
    fo_user_id = fo_row["id"] if fo_row else None
    cur.execute("SELECT id FROM cart_users_test WHERE username=%s", (owner_username,))
    owner_row = cur.fetchone()
    owner_user_id = owner_row["id"] if owner_row else None

    cur.execute("DELETE FROM cf_snapshot WHERE cart_id=%s", (cart_id,))
    cur.execute(
        "INSERT INTO cf_snapshot (cart_id, effective_from, label, tax_recovery_pct, created_by) "
        "VALUES (%s, NULL, %s, %s, %s) RETURNING id",
        (cart_id, "Demo setup", 5, created_by),
    )
    snap_id = cur.fetchone()["id"]

    nodes = [
        ("net_sales", "net_sales", "Net Sales", None, None, 440, 16),
        ("exp_supplies", "expense", "Supplies", None, "SUPPLIES", 110, 150),
        ("exp_opex", "expense", "OPEX", None, "OPEX", 110, 270),
        ("exp_tax_recovery", "expense", "Tax Recovery", None, "TAX_RECOVERY", 110, 390),
        ("profit_pool", "pool", "Profit Pool", None, None, 650, 510),
        ("stk_fo", "stakeholder", f"{fo_display} (Franchise Owner)", fo_user_id, None, 860, 150),
        ("stk_owner", "stakeholder", f"{owner_display} (Owner)", owner_user_id, None, 860, 270),
        ("residual", "residual", "Net Retained", None, None, 440, 750),
    ]
    for node_key, kind, name, ref_user_id, expense_source, x, y in nodes:
        cur.execute(
            "INSERT INTO cf_node (snapshot_id, node_key, kind, name, ref_user_id, expense_source, x, y) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (snap_id, node_key, kind, name, ref_user_id, expense_source, x, y),
        )
    wires = [
        ("net_sales", "exp_supplies", "fixed", None, 0),
        ("net_sales", "exp_opex", "fixed", None, 1),
        ("net_sales", "exp_tax_recovery", "fixed", None, 2),
        ("net_sales", "profit_pool", "remainder", None, 3),
        ("profit_pool", "stk_fo", "percent", 70, 0),
        ("profit_pool", "stk_owner", "remainder", None, 1),
        ("net_sales", "residual", "remainder", None, 9),
    ]
    for source_key, target_key, method, value, level in wires:
        cur.execute(
            "INSERT INTO cf_wire (snapshot_id, source_key, target_key, method, value, level) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (snap_id, source_key, target_key, method, value, level),
        )


def seed_sql(cur, admin_username: str, reset_password: bool = False) -> Dict[str, Any]:
    """Idempotent: creates (or reuses) 1 owner + 2 FOs + 6 fully-simulated carts
    (dummy names throughout, wired Cashflow board, full order volume + inventory
    per cart), PLUS ~20 lighter map-filler carts (Owner-only, no FO/cashflow,
    fewer orders/day) spread across 10 more Indian cities so the Map tab has
    real coverage without doubling the cost of the real demo. Safe to call more
    than once — rebuilds only its own rows, matched by username/location/id
    prefix, never touching anything else."""
    today = datetime.now(IST).date()
    rng = random.Random()   # OS-seeded; only used for inventory-cover sizing here

    cur.execute("SELECT id FROM shops_test ORDER BY id LIMIT 1")
    shop = cur.fetchone()
    if not shop:
        raise RuntimeError("No shop configured")
    shop_id = shop["id"]

    ingredients = _seed_demo_ingredients(cur)

    owner_username, owner_display = DEMO_OWNER
    owner_id, owner_pw = _upsert_user(cur, owner_username, "owner", reset_password)

    passwords: Dict[str, str] = {}
    if owner_pw:
        passwords[owner_username] = owner_pw

    all_location_ids: List[int] = []
    fo_infos = []
    for (fo_username, fo_display), carts in zip(DEMO_FOS, DEMO_CARTS_BY_FO):
        fo_id, fo_pw = _upsert_user(cur, fo_username, "franchise_owner", reset_password)
        if fo_pw:
            passwords[fo_username] = fo_pw
        cur.execute("DELETE FROM dashboard_user_scope_test WHERE user_id=%s", (fo_id,))

        cart_ids = []
        for state, city, area, lat, lng in carts:
            loc_id = _upsert_location(cur, state, city, area, lat, lng, shop_id)
            cart_ids.append(loc_id)
            all_location_ids.append(loc_id)
            cart_username = f"demo_cart_{loc_id}"
            cur.execute("SELECT id FROM cart_users_test WHERE username=%s", (cart_username,))
            existing_cart_user = cur.fetchone()
            if not existing_cart_user:
                cur.execute(
                    "INSERT INTO cart_users_test (username, password_hash, location_id, role, is_dev, is_demo) "
                    "VALUES (%s, crypt(%s, gen_salt('bf')), %s, 'cart', TRUE, TRUE)",
                    (cart_username, secrets.token_urlsafe(9), loc_id),
                )
            else:
                # Backfills accounts created before is_demo existed (default FALSE).
                cur.execute(
                    "UPDATE cart_users_test SET is_dev=TRUE, is_demo=TRUE WHERE id=%s",
                    (existing_cart_user["id"],),
                )
            cur.execute(
                "INSERT INTO dashboard_user_scope_test (user_id, location_id) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING", (fo_id, loc_id),
            )
            _wire_cashflow(cur, loc_id, fo_username, fo_display, owner_username, owner_display, admin_username)
            _seed_inventory_for_cart(cur, loc_id, ingredients, rng)
        fo_infos.append({"username": fo_username, "name": fo_display, "cart_ids": cart_ids})

    # The Owner is scoped too (main.py's _dashboard_scope_ids special-cases the
    # demo Owner username to read these rows instead of "all carts in the dev
    # realm") — isolates it from any other ad-hoc dev-realm carts/accounts.
    # Map-filler locations go ONLY into the Owner's scope (never an FO's) —
    # they exist purely so Sales/Map/Insights have broad coverage; the FOs'
    # Profits/Cashflow story stays exactly the original 3-carts-each.
    map_location_ids: List[int] = []
    for state, city, area, lat, lng in MAP_FILLER_CITIES:
        loc_id = _upsert_location(cur, state, city, area, lat, lng, shop_id)
        map_location_ids.append(loc_id)
        cart_username = f"demo_cart_{loc_id}"
        cur.execute("SELECT id FROM cart_users_test WHERE username=%s", (cart_username,))
        existing_cart_user = cur.fetchone()
        if not existing_cart_user:
            cur.execute(
                "INSERT INTO cart_users_test (username, password_hash, location_id, role, is_dev, is_demo) "
                "VALUES (%s, crypt(%s, gen_salt('bf')), %s, 'cart', TRUE, TRUE)",
                (cart_username, secrets.token_urlsafe(9), loc_id),
            )
        else:
            # Backfills accounts created before is_demo existed (default FALSE).
            cur.execute(
                "UPDATE cart_users_test SET is_dev=TRUE, is_demo=TRUE WHERE id=%s",
                (existing_cart_user["id"],),
            )
        _seed_inventory_for_cart(cur, loc_id, ingredients, rng)

    cur.execute("DELETE FROM dashboard_user_scope_test WHERE user_id=%s", (owner_id,))
    for loc_id in all_location_ids + map_location_ids:
        cur.execute(
            "INSERT INTO dashboard_user_scope_test (user_id, location_id) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING", (owner_id, loc_id),
        )

    # Fresh orders: wipe every "demo-" id (covers both the full-detail carts and
    # the "demo-map-" filler carts) across every demo location, then rebuild
    # anchored on today.
    all_ids = all_location_ids + map_location_ids
    cur.execute("DELETE FROM orders_test WHERE location_id = ANY(%s) AND id LIKE 'demo-%%'", (all_ids,))

    cur.execute("SELECT menu_item_id, name, price FROM menu_prices_test WHERE active")
    menu = [dict(r) for r in cur.fetchall()]
    if not menu:
        raise RuntimeError("No active menu items to seed orders from")

    orders = build_demo_orders(all_location_ids, menu, today)
    # Map fillers: far lighter volume (a few orders/day, not a full simulated
    # cart) — enough for Sales/Map pins to look real without tripling the
    # dataset's cost.
    orders += build_demo_orders(map_location_ids, menu, today,
                                orders_per_day_range=(4, 14), id_prefix="demo-map")

    execute_values(
        cur,
        """
        INSERT INTO orders_test (
            id, location_id, created_at, ist_date, items, total, payment_method,
            discount_pct, cash_amount, upi_amount, subtotal, server_received_at
        ) VALUES %s
        ON CONFLICT (id) DO NOTHING
        """,
        [(o["id"], o["location_id"], o["created_at"], o["ist_date"], json.dumps(o["items"]),
          o["total"], o["payment_method"], o["discount_pct"], o["cash_amount"], o["upi_amount"],
          o["subtotal"], datetime.now(IST)) for o in orders],
        template="(%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)",
    )

    cur.execute(
        "INSERT INTO system_flags_test (key, value, updated_at) VALUES (%s, %s::jsonb, NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
        (DEMO_FLAG_KEY, json.dumps(today.isoformat())),
    )

    return {
        "owner_id": owner_id, "location_ids": all_location_ids,
        "map_location_ids": map_location_ids,
        "fos": fo_infos, "orders_inserted": len(orders), "anchor_date": today.isoformat(),
        "passwords": passwords,   # {username: plaintext} — only present when created/reset
        "login_username": owner_username,
    }


def roll_forward_if_stale(cur) -> None:
    """Called on every demo login (owner or either FO). If real 'today' has
    moved past the stored anchor, shift every demo order forward by the gap in
    one UPDATE and advance the anchor — so 'Today'/'This Week'/'This Month' are
    always correct without a scheduled job. No-op on every login the same day."""
    today = datetime.now(IST).date()
    cur.execute("SELECT value FROM system_flags_test WHERE key = %s", (DEMO_FLAG_KEY,))
    row = cur.fetchone()
    if not row or not row["value"]:
        return   # never seeded yet — nothing to roll
    try:
        anchor = datetime.strptime(row["value"], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return
    gap_days = (today - anchor).days
    if gap_days <= 0:
        return

    cur.execute("UPDATE orders_test SET ist_date = ist_date + %s, created_at = created_at + %s "
                "WHERE id LIKE 'demo-%%'", (gap_days, timedelta(days=gap_days)))
    cur.execute(
        "INSERT INTO system_flags_test (key, value, updated_at) VALUES (%s, %s::jsonb, NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
        (DEMO_FLAG_KEY, json.dumps(today.isoformat())),
    )


def is_demo_username(username: str) -> bool:
    return username == DEMO_OWNER[0] or username in {u for u, _ in DEMO_FOS}
