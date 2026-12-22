-- Fillcoff Pilot — Postgres schema
-- All tables suffixed _test until promoted to production
-- Run once against the fillcoff_pilot database (or the postgres DB on the shuttle RDS).

CREATE TABLE IF NOT EXISTS shops_test (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS locations_test (
    id           SERIAL PRIMARY KEY,
    shop_id      INTEGER NOT NULL REFERENCES shops_test(id),
    name         TEXT NOT NULL,
    state        TEXT,
    city         TEXT,
    area         TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shop_id, name)
);

-- Idempotent migration for existing installs
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS state TEXT;
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS city TEXT;
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS area TEXT;
-- Dev realm: dev locations (and their orders) are sandbox data, invisible to prod accounts.
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
-- Demo realm: a sub-flag of is_dev (demo rows are ALWAYS is_dev=TRUE too, so
-- every existing "is_dev = false" prod check still excludes them for free).
-- Splits the admin's old prod/dev toggle into three: prod (is_dev=false),
-- dev (is_dev=true, is_demo=false — the admin's own ad-hoc test data), demo
-- (is_dev=true, is_demo=true — api/demo_seed.py's perpetual client-demo data).
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;

-- Map tab: per-cart coordinates + map visibility (admin-editable via Map → Settings).
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS lat NUMERIC(8, 4);
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS lng NUMERIC(8, 4);
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS map_active BOOLEAN NOT NULL DEFAULT TRUE;
-- Seed the coordinates previously hardcoded in web/src/map/outletCoords.js.
UPDATE locations_test SET lat = 12.32, lng = 76.65 WHERE lower(area) = 'bannimantap' AND lat IS NULL;
UPDATE locations_test SET lat = 12.31, lng = 76.61 WHERE lower(area) = 'vijaynagar'  AND lat IS NULL;
UPDATE locations_test SET lat = 17.69, lng = 83.22 WHERE lower(area) = 'vizag'       AND lat IS NULL;
UPDATE locations_test SET lat = 12.97, lng = 77.59 WHERE lower(area) = 'bangalore'   AND lat IS NULL;

CREATE TABLE IF NOT EXISTS orders_test (
    id                  TEXT PRIMARY KEY,
    location_id         INTEGER NOT NULL REFERENCES locations_test(id),
    created_at          TIMESTAMPTZ NOT NULL,          -- client clock, kept as-is
    ist_date            DATE NOT NULL,                  -- YYYY-MM-DD in IST
    items               JSONB NOT NULL,                 -- array of {menu_item_id, name, price, qty}
    total               NUMERIC(10, 2) NOT NULL,        -- POST-discount amount actually collected
    payment_method      TEXT NOT NULL,                  -- 'cash' | 'upi'
    cash_given          NUMERIC(10, 2),
    change_returned     NUMERIC(10, 2),
    qr_id               TEXT,
    qr_nickname         TEXT,
    app_version         TEXT,
    discount_pct        NUMERIC(5, 2) NOT NULL DEFAULT 0,
    server_received_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent migration: add column to existing tables created before this clause.
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS discount_pct NUMERIC(5, 2) NOT NULL DEFAULT 0;

-- Split-payment support (v2.0.2): every order now carries a cash portion and a
-- UPI portion. Pure cash → cash_amount=total, upi_amount=0. Pure UPI → mirror.
-- Mix orders → both > 0, payment_method='mix'. Dashboard aggregations sum
-- these columns directly instead of branching on payment_method, so a mix
-- order lands correctly in both the cash and UPI buckets.
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS cash_amount NUMERIC(10, 2) NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS upi_amount  NUMERIC(10, 2) NOT NULL DEFAULT 0;

-- Backfill existing rows: pre-2.0.2 orders always had payment_method IN
-- ('cash','upi'), so we can derive both amounts from total unambiguously.
-- Idempotent: only touches rows still at the default (both 0).
UPDATE orders_test SET
    cash_amount = CASE WHEN payment_method = 'cash' THEN total ELSE 0 END,
    upi_amount  = CASE WHEN payment_method = 'upi'  THEN total ELSE 0 END
WHERE cash_amount = 0 AND upi_amount = 0 AND payment_method IN ('cash', 'upi');

-- Pre-discount price (v2.0.7). Persisted so the dashboard can render a stable
-- Price/Discount/Total split without recomputing from items on every read
-- (item prices can drift over time; the order's own subtotal is the truth).
-- Backfilled from total + discount_amount when we can derive it, else falls
-- back to total (0% discount).
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS subtotal NUMERIC(10, 2) NOT NULL DEFAULT 0;
UPDATE orders_test
   SET subtotal = CASE
       WHEN discount_pct > 0 AND discount_pct < 100
            THEN ROUND(total / (1 - discount_pct / 100.0), 2)
       ELSE total
   END
 WHERE subtotal = 0;

CREATE INDEX IF NOT EXISTS idx_orders_test_loc_date
    ON orders_test (location_id, ist_date);
CREATE INDEX IF NOT EXISTS idx_orders_test_created
    ON orders_test (created_at DESC);

-- ─── Sales aggregation (nightly rollups) ───────────────────────────────
-- The dashboard reads these for any PAST-date range; orders_test is only hit
-- for "today" (merged in live) or single-order lookups. Rollups are rebuilt
-- per (location, day) idempotently by api/sales_agg.py — nightly for yesterday,
-- plus a one-time backfill of history. Hour-level detail (peak hour, hourly
-- trend) is intentionally NOT rolled up — it's served live for today/yesterday.
CREATE TABLE IF NOT EXISTS sales_daily_test (
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date     DATE NOT NULL,
    order_count  INTEGER NOT NULL DEFAULT 0,
    revenue      NUMERIC(14, 2) NOT NULL DEFAULT 0,
    cash_amount  NUMERIC(14, 2) NOT NULL DEFAULT 0,
    upi_amount   NUMERIC(14, 2) NOT NULL DEFAULT 0,
    cash_count   INTEGER NOT NULL DEFAULT 0,
    upi_count    INTEGER NOT NULL DEFAULT 0,
    mix_count    INTEGER NOT NULL DEFAULT 0,
    cash_orders  INTEGER NOT NULL DEFAULT 0,   -- orders with cash_amount>0 (incl mix) — for the cash filter option
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, ist_date)
);
CREATE INDEX IF NOT EXISTS idx_sales_daily_date ON sales_daily_test (ist_date);

-- Per-item per-day (drives "top selling item" for any range).
CREATE TABLE IF NOT EXISTS sales_item_daily_test (
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date     DATE NOT NULL,
    item_name    TEXT NOT NULL,
    qty          NUMERIC(14, 3) NOT NULL DEFAULT 0,
    revenue      NUMERIC(14, 2) NOT NULL DEFAULT 0,
    PRIMARY KEY (location_id, ist_date, item_name)
);
CREATE INDEX IF NOT EXISTS idx_sales_item_daily_date ON sales_item_daily_test (ist_date);

-- Per-UPI-QR per-day (drives the UPI QR breakdown filter).
CREATE TABLE IF NOT EXISTS sales_qr_daily_test (
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date     DATE NOT NULL,
    qr_key       TEXT NOT NULL,
    upi_count    INTEGER NOT NULL DEFAULT 0,
    upi_revenue  NUMERIC(14, 2) NOT NULL DEFAULT 0,
    PRIMARY KEY (location_id, ist_date, qr_key)
);
CREATE INDEX IF NOT EXISTS idx_sales_qr_daily_date ON sales_qr_daily_test (ist_date);

CREATE TABLE IF NOT EXISTS inventory_days_test (
    location_id         INTEGER NOT NULL REFERENCES locations_test(id),
    date                DATE NOT NULL,
    items               JSONB NOT NULL,                 -- { item_id: { opening, closing } }
    updated_at          TIMESTAMPTZ NOT NULL,           -- client clock; last-write-wins
    app_version         TEXT,
    server_received_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, date)
);

-- Seed: one shop with three Indian city locations.
DELETE FROM locations_test WHERE name = 'Test Location';
DELETE FROM shops_test WHERE name = 'Fillcoff Pilot Shop';

INSERT INTO shops_test (name) VALUES ('Fillcoff Pilot')
ON CONFLICT (name) DO NOTHING;

-- NOTE: flat-name location seed removed. All new locations must be inserted
-- with fully-qualified names ('City > Area') to avoid duplicating existing
-- renamed rows. See INSERT below for the pattern.

-- ─── Hierarchy backfill: label existing flat rows as state > city > area ─
-- Existing Mysore row is now the Vijaynagar cart. Backfill state/city/area
-- on all existing rows so the dashboard can render the full path.
UPDATE locations_test SET state = 'Andhra Pradesh', city = 'Vizag',     area = 'Vizag'      WHERE name = 'Vizag'     AND state IS NULL;
UPDATE locations_test SET state = 'Karnataka',      city = 'Bangalore', area = 'Bangalore'  WHERE name = 'Bangalore' AND state IS NULL;
UPDATE locations_test SET state = 'Karnataka',      city = 'Mysore',    area = 'Vijaynagar' WHERE name = 'Mysore'    AND state IS NULL;

-- ─── New location: Karnataka > Mysore > Bannimantap ─────────────────────
INSERT INTO locations_test (shop_id, name, state, city, area)
SELECT s.id, 'Mysore > Bannimantap', 'Karnataka', 'Mysore', 'Bannimantap'
FROM shops_test s
WHERE s.name = 'Fillcoff Pilot'
ON CONFLICT (shop_id, name) DO NOTHING;

-- ─── Cart auth: per-location username/password + session tokens ────────
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS cart_users_test (
    id             SERIAL PRIMARY KEY,
    username       TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    location_id    INTEGER REFERENCES locations_test(id),
    role           TEXT NOT NULL DEFAULT 'cart',
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    expiry_date    DATE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent migrations for existing cart_users_test rows.
ALTER TABLE cart_users_test ALTER COLUMN location_id DROP NOT NULL;
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'cart';
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS expiry_date DATE;
-- Dev realm on accounts: dev dashboard/cart users only see is_dev data.
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
-- Demo realm on accounts (see locations_test.is_demo above for the split).
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;
-- Per-FO default expense share (0–100, fractions allowed). New OPEX rows inherit
-- this unless the FO overrides a single expense. Default 100 = fully on the FO.
-- Editable anytime from the Expenses tab.
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS default_expense_share NUMERIC(5, 2) NOT NULL DEFAULT 100;
DO $$
BEGIN
    ALTER TABLE cart_users_test DROP CONSTRAINT IF EXISTS cart_users_test_default_share_chk;
    ALTER TABLE cart_users_test
        ADD CONSTRAINT cart_users_test_default_share_chk
        CHECK (default_expense_share >= 0 AND default_expense_share <= 100);
END $$;

-- ─── Cart ledger: registration + payments + renewals + manual adjustments ──
-- Append-only history of everything that ever changed a cart's validity.
-- entry_type: 'registration' (seeded once, at account creation) |
--             'payment' (a renewal via the Renew/New-payment flow) |
--             'manual_adjust' (the plain Set/∞Forever expiry editor).
-- valid_to is the RAW expiry_date this entry set (no grace baked in — grace is
-- applied dynamically at login time from the global cart_grace_period_days flag,
-- so changing that flag instantly affects every cart's effective cutoff).
CREATE TABLE IF NOT EXISTS cart_ledger_test (
    id            SERIAL PRIMARY KEY,
    cart_id       INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    entry_type    TEXT NOT NULL,
    amount        NUMERIC(10, 2),
    payment_date  DATE NOT NULL DEFAULT CURRENT_DATE,
    valid_from    DATE,
    valid_to      DATE,
    note          TEXT,
    created_by    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cart_ledger_cart_ts ON cart_ledger_test (cart_id, created_at DESC);

-- Global grace period (days past expiry_date a cart may still log in). One
-- setting for every cart; admin-editable from Administration → Carts.
INSERT INTO system_flags_test (key, value) VALUES ('cart_grace_period_days', '10'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- Backfill one 'registration' entry per existing cart account so the ledger
-- has a complete history from day one.
INSERT INTO cart_ledger_test (cart_id, entry_type, payment_date, valid_from, valid_to, note)
SELECT u.id, 'registration', u.created_at::date, u.created_at::date, u.expiry_date, 'Backfilled at ledger launch'
FROM cart_users_test u
WHERE u.role = 'cart' AND NOT EXISTS (SELECT 1 FROM cart_ledger_test l WHERE l.cart_id = u.id);

CREATE TABLE IF NOT EXISTS cart_sessions_test (
    token          TEXT PRIMARY KEY,
    user_id        INTEGER NOT NULL REFERENCES cart_users_test(id),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked        BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_cart_sessions_user
    ON cart_sessions_test (user_id);

-- Seed 4 cart users mapped to existing locations.
-- crypt(password, gen_salt('bf')) produces a bcrypt hash.
INSERT INTO cart_users_test (username, password_hash, location_id)
SELECT 'vijaynagar', crypt('vijay1223', gen_salt('bf')), l.id
FROM locations_test l WHERE l.state='Karnataka' AND l.city='Mysore' AND l.area='Vijaynagar'
ON CONFLICT (username) DO NOTHING;

INSERT INTO cart_users_test (username, password_hash, location_id)
SELECT 'bannimantap', crypt('banni1223', gen_salt('bf')), l.id
FROM locations_test l WHERE l.state='Karnataka' AND l.city='Mysore' AND l.area='Bannimantap'
ON CONFLICT (username) DO NOTHING;

INSERT INTO cart_users_test (username, password_hash, location_id)
SELECT 'vizag', crypt('vizag1223', gen_salt('bf')), l.id
FROM locations_test l WHERE l.state='Andhra Pradesh' AND l.city='Vizag' AND l.area='Vizag'
ON CONFLICT (username) DO NOTHING;

INSERT INTO cart_users_test (username, password_hash, location_id)
SELECT 'bangalore', crypt('banga1223', gen_salt('bf')), l.id
FROM locations_test l WHERE l.state='Karnataka' AND l.city='Bangalore' AND l.area='Bangalore'
ON CONFLICT (username) DO NOTHING;

-- Seed admin78 user (no location binding, elevated role).
INSERT INTO cart_users_test (username, password_hash, location_id, role)
VALUES ('ss78', crypt('ss78@71', gen_salt('bf')), NULL, 'admin78')
ON CONFLICT (username) DO NOTHING;

-- ─── API request logs (structured) ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS api_logs_test (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    method         TEXT NOT NULL,
    path           TEXT NOT NULL,
    status         INTEGER NOT NULL,
    elapsed_ms     INTEGER NOT NULL,
    user_id        INTEGER REFERENCES cart_users_test(id),
    username       TEXT,
    location_id    INTEGER,
    session_prefix TEXT,
    client_ip      TEXT,
    error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_logs_ts    ON api_logs_test (ts DESC);
CREATE INDEX IF NOT EXISTS idx_api_logs_user  ON api_logs_test (username, ts DESC);
CREATE INDEX IF NOT EXISTS idx_api_logs_loc   ON api_logs_test (location_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_api_logs_stat  ON api_logs_test (status, ts DESC);

-- Deleting an account must not be blocked by its audit logs. Keep the logs
-- (username column still identifies them) but drop the FK link on delete.
ALTER TABLE api_logs_test DROP CONSTRAINT IF EXISTS api_logs_test_user_id_fkey;
ALTER TABLE api_logs_test ADD CONSTRAINT api_logs_test_user_id_fkey
    FOREIGN KEY (user_id) REFERENCES cart_users_test(id) ON DELETE SET NULL;

-- ─── System flags: server-controlled toggles the cart app caches ────────
CREATE TABLE IF NOT EXISTS system_flags_test (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO system_flags_test (key, value)
VALUES ('guest_mode_enabled', 'true'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- IST hour (0-23) the auto daily-digest should send at. Admin-configurable
-- from the dashboard; the daily-digest workflow cron ticks hourly and this
-- flag decides which tick actually sends. Default 23 = 11pm.
INSERT INTO system_flags_test (key, value)
VALUES ('digest_hour_ist', '23'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ─── Orders: mark rows taken in guest mode for audit ────────────────────
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS taken_as_guest BOOLEAN NOT NULL DEFAULT FALSE;

-- ─── FCM device tokens for admin-triggered sync-pull ────────────────────
CREATE TABLE IF NOT EXISTS cart_fcm_tokens_test (
    token         TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL DEFAULT 'android',
    app_version   TEXT,
    device_id     TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cart_fcm_tokens_user
    ON cart_fcm_tokens_test (user_id);

-- ─── Sync-pull audit: every admin fan-out attempt is recorded ───────────
CREATE TABLE IF NOT EXISTS sync_pull_events_test (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    triggered_by   TEXT NOT NULL,
    target_scope   TEXT NOT NULL,           -- 'all' | 'user:<id>'
    tokens_total   INTEGER NOT NULL,
    tokens_sent    INTEGER NOT NULL,
    tokens_failed  INTEGER NOT NULL,
    error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_pull_events_ts
    ON sync_pull_events_test (ts DESC);

-- ─── POC: cloud-driven menu (add/hide items + reprice without an APK
-- rebuild). Admin hand-authors the full menu JSON (placement, gradients,
-- prices) and publishes it; carts pull it over HTTPS, with FCM only used
-- as a "go refetch now" nudge (never carries the payload itself — FCM data
-- messages are capped ~4KB and not guaranteed delivered). Gated OFF by
-- default: while disabled, the APK keeps using its bundled sampleMenu.js
-- untouched, so this ships inert until explicitly turned on and tested.
INSERT INTO system_flags_test (key, value)
VALUES ('menu_cloud_enabled', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS menu_config_test (
    id           SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),  -- single row
    version      INTEGER NOT NULL DEFAULT 0,
    payload      JSONB,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT
);
INSERT INTO menu_config_test (id, version, payload)
VALUES (1, 0, NULL)
ON CONFLICT (id) DO NOTHING;

-- ─── Discounts & offers engine ──────────────────────────────────────────
-- Owner/franchise/cart_owner/admin author offers in the dashboard, scoped to
-- their own locations (admin78 + owner = any). Carts pull the offers valid for
-- their location over HTTPS; FCM only nudges "go refetch" (never carries the
-- payload). Applied offers become synthetic negative-price (or Rs.0 for BOGO
-- rewards) line items on the order — so orders_test needs ZERO schema change
-- and every offer shows as its own row in Dashboard/Profits/CSV, exactly like
-- the hand-coded Free Bomboloni was. This table replaces that hand-coding: the
-- Independence Day offer is now just one BOGO row.
INSERT INTO system_flags_test (key, value)
VALUES ('discounts_enabled', 'true'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS discounts_test (
    id                  SERIAL PRIMARY KEY,
    title               TEXT NOT NULL,
    code                TEXT,                       -- optional admin-curated coupon label
    discount_type       TEXT NOT NULL,              -- 'PERCENTAGE' | 'FLAT' | 'BOGO'
    discount_value      NUMERIC(10, 2) NOT NULL DEFAULT 0,  -- % for PERCENTAGE, rupees for FLAT, unused for BOGO
    max_discount_amount NUMERIC(10, 2),             -- cap for percentage discounts (NULL = uncapped)
    min_order_amount    NUMERIC(10, 2) NOT NULL DEFAULT 0,  -- min subtotal to qualify

    -- Applicability scope of the discount value (PERCENTAGE/FLAT):
    applies_to          TEXT NOT NULL DEFAULT 'ORDER',  -- 'ORDER' | 'CATEGORY' | 'ITEM'
    target_ids          JSONB NOT NULL DEFAULT '[]',    -- category names or menu_item_ids the discount hits

    -- BOGO fields (discount_type='BOGO'): buy N units matching applies_to/
    -- target_ids → grant reward_qty of reward_item_id free, per N bought.
    bogo_buy_qty        INTEGER,                    -- N units that trigger one reward
    bogo_reward_item_id TEXT,                       -- menu_item_id given free
    bogo_reward_name    TEXT,                       -- display name for the free line
    bogo_reward_qty     INTEGER DEFAULT 1,          -- units granted per trigger

    -- Location scope. NULL / empty array = every location (GLOBAL). Else the
    -- explicit location_ids this offer applies to (validated against creator's
    -- scope on write).
    location_ids        JSONB,

    -- Time constraints (all NULL = always). Dates inclusive, IST.
    start_date          DATE,
    end_date            DATE,
    active_days         JSONB,                      -- ['mon','tue',...] lowercase; NULL = all days
    start_time          TIME,                       -- e.g. 15:00 for happy hours
    end_time            TIME,                       -- e.g. 18:00

    is_stackable        BOOLEAN NOT NULL DEFAULT FALSE,  -- may combine with other offers on one bill
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_user_id  INTEGER,
    created_by          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_discounts_active ON discounts_test (is_active);

-- ─── Attendance: staff roster, day maps, absences, clock in/out ─────────
-- Owner/admin (+FO/cart_owner in scope) keep a roster with roles, map staff to
-- carts per day (manual + auto-assign), and staff clock IN/OUT from the POS
-- with a live selfie + GPS. Server geofences (100m Haversine on
-- locations_test.lat/lng), rejects stale photos (>5min), uploads the image to
-- Google Drive, and records the event. See handovers/attendance/.
CREATE TABLE IF NOT EXISTS staff_test (
    id                 SERIAL PRIMARY KEY,
    location_id        INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    name               TEXT NOT NULL,
    phone              TEXT,
    role               TEXT NOT NULL DEFAULT 'others',  -- 'manager' | 'barista' | 'others'
    active             BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_user_id INTEGER,
    created_by         TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_staff_loc ON staff_test (location_id, active);

-- Absence covers a date range (inclusive). Staff is absent on date D if any of
-- its rows has start_date <= D <= end_date → excluded from that day's free pool.
CREATE TABLE IF NOT EXISTS staff_absence_test (
    id          SERIAL PRIMARY KEY,
    staff_id    INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    start_date  DATE NOT NULL,
    end_date    DATE NOT NULL,
    reason      TEXT,
    created_by  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_staff_absence ON staff_absence_test (staff_id, start_date, end_date);

-- Who works which cart on which day. UNIQUE(ist_date, staff_id) enforces
-- no double-booking — a person can be mapped to at most one cart per day.
CREATE TABLE IF NOT EXISTS staff_day_map_test (
    id          SERIAL PRIMARY KEY,
    location_id INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date    DATE NOT NULL,
    staff_id    INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    created_by  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (ist_date, staff_id)
);
CREATE INDEX IF NOT EXISTS idx_staff_day_map ON staff_day_map_test (location_id, ist_date);

-- One row per (staff, date, event). event = 'in' | 'out'. Retake = upsert
-- (delete + reinsert, no version trace). Photo lives in Google Drive; only the
-- file id + robust name are stored here.
CREATE TABLE IF NOT EXISTS attendance_test (
    id                 SERIAL PRIMARY KEY,
    staff_id           INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    location_id        INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date           DATE NOT NULL,
    event              TEXT NOT NULL,                  -- 'in' | 'out'
    captured_at        TIMESTAMPTZ NOT NULL,           -- client shutter time
    server_received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lat                NUMERIC(9, 6),
    lng                NUMERIC(9, 6),
    accuracy           NUMERIC(8, 2),
    distance_m         NUMERIC(10, 2),
    within_geofence    BOOLEAN NOT NULL DEFAULT FALSE,
    photo_drive_id     TEXT,
    photo_name         TEXT,
    app_version        TEXT,
    UNIQUE (staff_id, ist_date, event)
);
CREATE INDEX IF NOT EXISTS idx_attendance_loc_date ON attendance_test (location_id, ist_date);

-- ─── Payroll: wage rates, adjustments, locked payouts ───────────────────
-- Built on attendance: present days + shift hours over a pay period → gross;
-- ± adjustments → net. "Mark as paid" writes a locked payout row AND posts one
-- aggregated SALARY expense into cart_operational_expenses_test (the same
-- ledger Cashflow reads) so it counts once. Draft figures stay in the module
-- until paid. See handovers/attendance_rev_2.txt.
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS daily_rate NUMERIC(10, 2);
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS rate_type TEXT NOT NULL DEFAULT 'PER_DAY';
DO $$
BEGIN
    ALTER TABLE staff_test DROP CONSTRAINT IF EXISTS staff_rate_type_chk;
    ALTER TABLE staff_test ADD CONSTRAINT staff_rate_type_chk
        CHECK (rate_type IN ('PER_DAY', 'PER_HOUR'));
END $$;

-- Staff are a FRANCHISE-OWNED POOL, not bound to a cart — they roll among the
-- owner's carts day to day (the setter assigns them per day via
-- staff_day_map_test; that + geofenced attendance is unchanged). So:
--   • franchise_id = owning FO/owner user (scope anchor, replaces home cart).
--     Owner/admin can reassign it to move staff across franchises.
--   • location_id is no longer required (kept nullable, unused as an anchor).
--   • Pay is staff-level: daily_rate if set, else monthly_salary÷30. OT paid at
--     an FO-set ot_rate_per_hour. paid_leaves_per_month auto-covers rostered
--     absences up to the allowance (per-staff, editable).
ALTER TABLE staff_test ALTER COLUMN location_id DROP NOT NULL;
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS franchise_id INTEGER REFERENCES cart_users_test(id);
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS monthly_salary NUMERIC(12, 2);
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS ot_rate_per_hour NUMERIC(10, 2);
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS paid_leaves_per_month NUMERIC(5, 1) NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_staff_franchise ON staff_test (franchise_id, active);

CREATE TABLE IF NOT EXISTS payroll_adjustments_test (
    id           SERIAL PRIMARY KEY,
    staff_id     INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    period_start DATE NOT NULL,
    period_end   DATE NOT NULL,
    type         TEXT NOT NULL CHECK (type IN ('ADVANCE', 'BONUS', 'DEDUCTION', 'PENALTY')),
    amount       NUMERIC(12, 2) NOT NULL,
    note         TEXT,
    created_by   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_payroll_adj ON payroll_adjustments_test (staff_id, period_start, period_end);

-- One locked payout per (staff, exact period). Prevents paying the same
-- staff+period twice; stores the computed snapshot + the expense row it posted.
CREATE TABLE IF NOT EXISTS payroll_payouts_test (
    id                SERIAL PRIMARY KEY,
    staff_id          INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    location_id       INTEGER REFERENCES locations_test(id) ON DELETE SET NULL,
    period_start      DATE NOT NULL,
    period_end        DATE NOT NULL,
    present_days      NUMERIC(6, 1) NOT NULL DEFAULT 0,
    ot_hours          NUMERIC(8, 2) NOT NULL DEFAULT 0,
    gross_pay         NUMERIC(12, 2) NOT NULL DEFAULT 0,
    adjustments_total NUMERIC(12, 2) NOT NULL DEFAULT 0,
    net_pay           NUMERIC(12, 2) NOT NULL DEFAULT 0,
    expense_id        BIGINT,
    paid_by           TEXT,
    paid_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (staff_id, period_start, period_end)
);
CREATE INDEX IF NOT EXISTS idx_payroll_payouts ON payroll_payouts_test (location_id, period_start, period_end);

-- Effective-dated wage rates (rev 4). Mirrors the menu cost-history pattern:
-- NULL effective_from = "from the beginning"; payroll resolves each day's pay
-- at the rate version whose effective_from is the latest that is <= that day.
-- staff_test.daily_rate/monthly_salary stay as the current cached values (for
-- the roster + as the fallback when a staff has no history rows).
CREATE TABLE IF NOT EXISTS staff_rate_history_test (
    id             SERIAL PRIMARY KEY,
    staff_id       INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    effective_from DATE,                       -- NULL = from beginning
    daily_rate     NUMERIC(10, 2),
    monthly_salary NUMERIC(12, 2),
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_staff_rate_hist ON staff_rate_history_test (staff_id, effective_from);


-- ─── Dashboard RBAC: franchise-owner scope mapping ──────────────────────
-- Dashboard logins reuse cart_users_test (username / password_hash / role /
-- active / expiry_date) and cart_sessions_test (cs_ tokens). The dashboard
-- recognises these roles:
--   'admin78'         → full sales access + the Administration tab
--   'owner'           → full sales access across every cart (no admin tab)
--   'franchise_owner' → sales access limited to the locations mapped below
-- 'cart' users are POS-only and cannot log into the dashboard.
--
-- admin78/owner see everything (no rows needed here). A franchise_owner gets
-- one row per location (cart-area) they may see. Mapping by explicit
-- location_id means a NEW cart added later is NOT auto-granted.
CREATE TABLE IF NOT EXISTS dashboard_user_scope_test (
    user_id      INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, location_id)
);
CREATE INDEX IF NOT EXISTS idx_dashboard_user_scope_user
    ON dashboard_user_scope_test (user_id);

-- ─── Menu prices + costs (editable cost sheet for Profits) ──────────────
-- Keyed by menu_item_id (matches cart app ids; name is ambiguous — 'Filter
-- Coffee' is both h0 ₹45 and sa1 ₹699). cost NULL = unknown → excluded from
-- profit. Sachets (sa*) intentionally seeded NULL (not equal to price).
CREATE TABLE IF NOT EXISTS menu_prices_test (
    menu_item_id  TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    price         NUMERIC(10, 2) NOT NULL,
    cost          NUMERIC(10, 2),
    category      TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO menu_prices_test (menu_item_id, name, price, cost, category) VALUES
  ('s1', 'Orange Sunrise',        99,  45,   'Signature'),
  ('s2', 'Vietnamese Iced',       99,  45,   'Signature'),
  ('s3', 'Chocolate Iced',        99,  45,   'Signature'),
  ('s4', 'Coconut Cloud',         99,  45,   'Signature'),
  ('h1', 'Classic Hot',           49,  17,   'Hot'),
  ('h2', 'Vanilla Hot',           49,  17,   'Hot'),
  ('h3', 'Hazelnut Hot',          49,  17,   'Hot'),
  ('h4', 'Chocolate Hot',         49,  17,   'Hot'),
  ('i1', 'Classic Iced',          89,  32,   'Iced'),
  ('i2', 'Vanilla Iced',          89,  32,   'Iced'),
  ('i3', 'Hazelnut Iced',         89,  32,   'Iced'),
  ('i4', 'Cinnamon',              89,  32,   'Iced'),
  ('i5', 'Americano',             89,  32,   'Iced'),
  ('i6', 'Single Origin Cold',    89,  32,   'Iced'),
  ('d1', 'Bomboloni',             89,  47,   'Desserts'),
  ('d2', 'Korean Cheese Bun',     89,  45,   'Desserts'),
  ('d3', 'Italian Tiramisu',      220, 125,  'Desserts'),
  ('d4', 'Brownie',                99, NULL, 'Desserts'),
  ('d5', 'LE Bomboloni',          149, NULL, 'Desserts'),
  ('h0', 'Filter Coffee',         45,  10,   'Desserts'),
  ('sa1', 'Filter Coffee (sachet)', 699, NULL, 'Sachets'),
  ('sa2', 'Caramel',              499, NULL, 'Sachets'),
  ('sa3', 'Original',             499, NULL, 'Sachets'),
  ('sa4', 'Hazelnut',             499, NULL, 'Sachets'),
  ('sa5', 'Espresso',             499, NULL, 'Sachets'),
  ('sa6', 'Vanilla',              499, NULL, 'Sachets'),
  ('cr1', 'Classic Butter',       89,  NULL, 'Croissants'),
  ('cr2', 'Almond Ice Cream',     149, NULL, 'Croissants'),
  ('cr3', 'Nutella Ice Cream',    199, NULL, 'Croissants'),
  ('cr4', 'Pistachio Ice Cream',  199, NULL, 'Croissants'),
  ('cr5', 'Biscoff Ice Cream',    199, NULL, 'Croissants'),
  ('cr6', 'Chocolate Ice Cream',  199, NULL, 'Croissants'),
  ('cr7', 'Pistachio Spread',     149, NULL, 'Croissants'),
  ('cr8', 'Nutella Spread',       149, NULL, 'Croissants'),
  ('cr9', 'Biscoff Spread',       149, NULL, 'Croissants'),
  ('pic1', 'Pistachio',           149, NULL, 'Premium Iced Coffee'),
  ('pic2', 'Nutella',             149, NULL, 'Premium Iced Coffee'),
  ('pic3', 'Biscoff',             149, NULL, 'Premium Iced Coffee'),
  ('h5', 'Caramel Hot',           49,  NULL, 'Hot'),
  ('h6', 'Condensed Hot',         49,  NULL, 'Hot'),
  ('h7', 'Espresso Hot',          49,  NULL, 'Hot'),
  ('h8', 'Hot Americano',         49,  NULL, 'Hot'),
  ('s5', 'Cranberry Iced',        99,  NULL, 'Signature'),
  ('d6', 'Walnut Brownie',        99,  NULL, 'Desserts'),
  ('d7', 'Quiche',                99,  NULL, 'Desserts'),
  ('v1', 'Vietnamese OG',         149, NULL, 'Vietnamese'),
  ('v2', 'Vietnamese Salted',     149, NULL, 'Vietnamese'),
  ('v3', 'Vietnamese Vanilla',    149, NULL, 'Vietnamese'),
  ('v4', 'Vietnamese Hazelnut',   149, NULL, 'Vietnamese'),
  ('v5', 'Vietnamese Mocha',      149, NULL, 'Vietnamese'),
  ('v6', 'Vietnamese Caramel',    149, NULL, 'Vietnamese'),
  ('cr10', 'Chocolate Spread',    149, NULL, 'Croissants'),
  ('cr11', 'Caramel Spread',      149, NULL, 'Croissants')
ON CONFLICT (menu_item_id) DO NOTHING;

-- Soft-delete flag for menu items (inactive = hidden from cart menu, kept for history).
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE;

-- ─── Ingredients (bulk stock master) + recipes (menu item → ingredients) ─
CREATE TABLE IF NOT EXISTS ingredients_test (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    stock_unit   TEXT NOT NULL,                 -- how stock is counted: 'ml','g','count','bottle'…
    stock_key    TEXT,                          -- optional link to inventory_days_test item key
    active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS recipes_test (
    id               SERIAL PRIMARY KEY,
    menu_item_id     TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    ingredient_id    INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty              NUMERIC(12, 4) NOT NULL,           -- amount in recipe_unit per 1 sold
    recipe_unit      TEXT NOT NULL,                     -- 'g','ml','count'…
    to_stock_factor  NUMERIC(12, 6) NOT NULL DEFAULT 1, -- qty × factor = amount in ingredient.stock_unit
    UNIQUE (menu_item_id, ingredient_id)
);
CREATE INDEX IF NOT EXISTS idx_recipes_menu ON recipes_test (menu_item_id);

-- ─── Menu price history (WEF / effective-dated pricing) ─────────────────
-- Each row is a price/cost version effective from a point in time. NULL
-- effective_from = "from the beginning". Profit resolves, per order, the
-- version whose effective_from is the latest that is <= the order's time.
CREATE TABLE IF NOT EXISTS menu_price_history_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    price          NUMERIC(10, 2) NOT NULL,
    cost           NUMERIC(10, 2),
    effective_from TIMESTAMPTZ,            -- NULL = from beginning of time
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_menu_price_hist ON menu_price_history_test (menu_item_id, effective_from);

-- Backfill one "from beginning" baseline per existing menu item.
INSERT INTO menu_price_history_test (menu_item_id, price, cost, effective_from)
SELECT menu_item_id, price, cost, NULL FROM menu_prices_test m
WHERE NOT EXISTS (SELECT 1 FROM menu_price_history_test h WHERE h.menu_item_id = m.menu_item_id);

-- ─── Cost history (separate from price; cost edits are bidirectional) ────
-- Price history above is now used only for menu display + forward scheduling
-- (profit reads price off the order line). Cost is resolved per order from
-- THIS table by effective_from, so a past-dated cost change applies
-- retroactively with no order rewrite.
CREATE TABLE IF NOT EXISTS menu_cost_history_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    cost           NUMERIC(10, 2),          -- NULL = unknown (excluded from profit)
    effective_from TIMESTAMPTZ,             -- NULL = from beginning; past or future ok
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_menu_cost_hist ON menu_cost_history_test (menu_item_id, effective_from);

-- Migrate existing cost versions out of the combined price-history table.
INSERT INTO menu_cost_history_test (menu_item_id, cost, effective_from)
SELECT menu_item_id, cost, effective_from FROM menu_price_history_test p
WHERE NOT EXISTS (SELECT 1 FROM menu_cost_history_test c WHERE c.menu_item_id = p.menu_item_id);

-- Guarantee a "from beginning" cost baseline per item (from the current snapshot).
INSERT INTO menu_cost_history_test (menu_item_id, cost, effective_from)
SELECT menu_item_id, cost, NULL FROM menu_prices_test m
WHERE NOT EXISTS (SELECT 1 FROM menu_cost_history_test c WHERE c.menu_item_id = m.menu_item_id);

-- ─── Daily digest run log (dedup auto vs manual) ────────────────────────
CREATE TABLE IF NOT EXISTS digest_runs_test (
    id           BIGSERIAL PRIMARY KEY,
    run_date     DATE NOT NULL,           -- IST date the digest covers
    kind         TEXT NOT NULL,           -- 'auto' | 'manual'
    scope        TEXT,                    -- 'all' | 'city:<x>'
    triggered_by TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_digest_runs_date ON digest_runs_test (run_date, kind);

-- ═══════════════════════════════════════════════════════════════════════
-- DYNAMIC INVENTORY (Layer 2 + 3): allocate → auto-decrement → forecast
-- ═══════════════════════════════════════════════════════════════════════
-- Two-tier unit model per ingredient:
--   stock_unit    = base/consumption unit recipes decrement in (mL, g, pcs)
--   purchase_unit = the orderable pack the franchise buys/allocates (L, kg, pack)
--   pack_size     = base units per ONE purchase unit (1 L pack = 1000 mL)
-- Allocation is entered in purchase_units (floats ok) × pack_size → base units.
-- Reorder rounds needed base units UP to whole purchase_units.
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'consumable';  -- 'consumable' | 'packaging'
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS purchase_unit TEXT;                            -- e.g. 'L','kg','pack'; NULL → same as stock_unit
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS pack_size NUMERIC(14, 4) NOT NULL DEFAULT 1;   -- base units per 1 purchase unit
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS waste_pct NUMERIC(5, 2);                        -- per-ingredient waste override; NULL → global default

-- Append-only movement ledger. Current stock (per cart+ingredient) = SUM(delta).
-- delta is signed, in the ingredient's stock_unit (base units).
--   kind 'allocation'   (+) franchise sends packs to a cart
--   kind 'sale'         (−) auto, one row per order line×ingredient via recipe
--   kind 'count_adjust' (±) physical count re-base (reconciliation)
--   kind 'manual'       (±) manual correction
CREATE TABLE IF NOT EXISTS stock_ledger_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ts            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delta         NUMERIC(16, 4) NOT NULL,       -- signed, in stock_unit
    kind          TEXT NOT NULL,                 -- 'allocation'|'sale'|'count_adjust'|'manual'
    ref           TEXT,                          -- order id (sale) or allocation batch id
    note          TEXT,
    created_by    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stock_ledger_loc_ing_ts
    ON stock_ledger_test (location_id, ingredient_id, ts);
CREATE INDEX IF NOT EXISTS idx_stock_ledger_kind_ts
    ON stock_ledger_test (kind, ts);
-- Idempotent sales decrement: one row per (order, ingredient). Re-running the
-- backfill or re-ingesting an order never double-debits.
CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_ledger_sale
    ON stock_ledger_test (ref, ingredient_id) WHERE kind = 'sale';
-- V2 GRN receipts: one 'grn' row per (grn_ledger ref, ingredient) so a re-signed
-- delivery never double-adds stock (matches the 'sale' idempotency pattern).
CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_ledger_grn
    ON stock_ledger_test (ref, ingredient_id) WHERE kind = 'grn';

-- Physical count audit + variance. The count also injects a 'count_adjust'
-- ledger row so SUM(delta) equals the counted on-hand afterwards.
CREATE TABLE IF NOT EXISTS stock_counts_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ts            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    counted_qty   NUMERIC(16, 4) NOT NULL,       -- actual on-hand, in stock_unit
    computed_qty  NUMERIC(16, 4) NOT NULL,       -- what the ledger said before the count
    variance      NUMERIC(16, 4) NOT NULL,       -- counted − computed (waste/theft/error)
    created_by    TEXT,
    note          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stock_counts_loc_ing_ts
    ON stock_counts_test (location_id, ingredient_id, ts DESC);

-- Global forecast config (E2E customisable via Settings). Per-ingredient
-- waste_pct overrides waste_pct_default.
INSERT INTO system_flags_test (key, value)
VALUES ('inventory_config', '{"waste_pct_default": 10, "rate_window_days": 7, "cover_days": 7, "safety_pct": 20, "lead_days": 1}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ─── Cashflow: P&L distribution rules (admin78 "Cashflow" tab) ──────────────
-- One row per allocation edge in the profit waterfall. A cart's effective rule
-- set = global + its city + its cart rows, merged and sorted by seq.
--   scope_type   : 'global' (all carts) | 'city' (scope_value = city name)
--                  | 'cart' (scope_value = location_id)
--   drains_from  : source pool ('unallocated' or an intermediate like
--                  'adil_royalty'); NEVER 'net_sales' (that's a frozen ref)
--   pays_to      : destination pool / party
--   method       : 'percent' | 'remainder' | 'fixed'
--   amount_basis : pool the % applies to (blank => drains_from; use 'net_sales'
--                  for a royalty on the top line)
--   value        : fraction for percent (0.25 = 25%), amount for fixed, NULL for remainder
-- WEF versioning: to change a rule, INSERT a new row with the SAME rule_key and a
-- later effective_from. compute picks, per rule_key, the latest row <= the view date,
-- so historical periods keep their old split. Values are entered via the UI, not here.
CREATE TABLE IF NOT EXISTS payout_rule (
    id             SERIAL PRIMARY KEY,
    rule_key       TEXT NOT NULL,
    scope_type     TEXT NOT NULL CHECK (scope_type IN ('global', 'city', 'cart')),
    scope_value    TEXT NOT NULL DEFAULT '',
    seq            INT  NOT NULL,
    label          TEXT NOT NULL,
    drains_from    TEXT NOT NULL,
    pays_to        TEXT NOT NULL,
    method         TEXT NOT NULL CHECK (method IN ('percent', 'remainder', 'fixed')),
    amount_basis   TEXT,
    value          NUMERIC,
    effective_from DATE NOT NULL DEFAULT CURRENT_DATE,
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_payout_rule_lookup
    ON payout_rule (scope_type, scope_value, effective_from);

-- Idempotent migration: add columns to a payout_rule created before this clause
-- (CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so new columns
-- must be added explicitly).
ALTER TABLE payout_rule ADD COLUMN IF NOT EXISTS created_by TEXT;
ALTER TABLE payout_rule ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- "WEF: from beginning" — a wire that has always applied is stored with a NULL
-- effective_from (like the menu cost-history NULL baseline). compute resolves
-- NULL as -infinity so a dated version supersedes it. Normal adds still default
-- to CURRENT_DATE, so this only relaxes the constraint.
ALTER TABLE payout_rule ALTER COLUMN effective_from DROP NOT NULL;

-- Node-and-wire canvas (Cashflow "Graph" view). The wires/math live in
-- payout_rule (edges); this table stores ONLY per-cart node metadata — canvas
-- position, node type, display label — which is pure UI and never touches the
-- split math. One row per cart. layout_json is an array of
-- {key, name, type, x, y} where type ∈ inlet|expense|stakeholder|retained.
CREATE TABLE IF NOT EXISTS cart_flow_layout (
    location_id  INTEGER PRIMARY KEY,
    layout_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_by   TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ═══════════════════════════════════════════════════════════════════════
-- INVENTORY PLATFORM (dynamic Ingredients / Packaging / Menu / Allocate)
-- ═══════════════════════════════════════════════════════════════════════
-- See handovers/inventory_platform_spec.md. All additive + idempotent; the
-- existing `cost` / menu_cost_history_test stay the profit source until the
-- client flips over, so these columns are safe to ignore for rollback.

-- Human-editable unique slug id for ingredients + packaging (case-insensitive
-- unique). Menu already has menu_item_id as its slug (s1, h1…); this gives
-- ingredients/packaging the same. Backfilled from stock_key/name; the server
-- proposes the next free slug (pulled from THIS column) on new rows.
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS code TEXT;
-- ₹ per base unit (mL/g/count). Auto-derived from the default pack
-- (price / base_qty) but stored so it stays overridable.
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS unit_cost NUMERIC(14, 6);

-- Backfill a slug for every existing row: stock_key if present, else the name
-- lowercased with non-alphanumerics collapsed to '_' and trimmed.
UPDATE ingredients_test
   SET code = NULLIF(trim(both '_' from lower(regexp_replace(coalesce(stock_key, name), '[^a-z0-9]+', '_', 'g'))), '')
 WHERE code IS NULL OR code = '';
-- Disambiguate any collisions (two rows resolving to the same slug): the lowest
-- id keeps the clean slug, later ones get an _<id> suffix, so the unique index
-- below can never fail to build.
UPDATE ingredients_test i SET code = i.code || '_' || i.id
 WHERE EXISTS (SELECT 1 FROM ingredients_test j
                WHERE lower(j.code) = lower(i.code) AND j.id < i.id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ingredients_code_lower ON ingredients_test (lower(code));

-- Pack/purchase options — multiple per item, source for Allocate dropdowns +
-- costing. base_qty is in the ingredient's base (stock) unit; kg/L entered in
-- the UI are resolved to g/mL before they land here.
CREATE TABLE IF NOT EXISTS ingredient_packs_test (
    id            SERIAL PRIMARY KEY,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    label         TEXT NOT NULL,              -- "1 kg pack", "600 g", "380 ml tin"
    base_qty      NUMERIC(16, 4) NOT NULL,    -- in the ingredient's base unit
    price         NUMERIC(12, 2) NOT NULL,    -- ₹ for this pack
    is_default    BOOLEAN NOT NULL DEFAULT FALSE,  -- default pick in Allocate; also the costing basis
    active        BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX IF NOT EXISTS idx_ingredient_packs_ing ON ingredient_packs_test (ingredient_id);

-- Recipe-derived cost on the menu. Keep the existing `cost` untouched for
-- rollback: item_cost = Σ recipe lines (qty × to_stock_factor × unit_cost).
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS item_cost NUMERIC(12, 2);

-- ── Seed one default pack + unit_cost per KNOWN consumable (Appendix C) ──
-- Idempotent: only fills ingredients that don't have a pack yet, matched by the
-- canonical stock_key from SEED_INGREDIENTS. base unit is the ingredient's
-- stock_unit (g / mL). unit_cost = pack price / base_qty.
INSERT INTO ingredient_packs_test (ingredient_id, label, base_qty, price, is_default, active)
SELECT i.id, seed.label, seed.base_qty, seed.price, TRUE, TRUE
  FROM ingredients_test i
  JOIN (VALUES
      ('instant_coffee',   '1 kg pack',   1000.0, 2000.0),
      ('milk',             '1 L',         1000.0,   48.0),
      ('ice',              '1 kg',        1000.0,   22.0),
      ('filter_decoction', '1 L',         1000.0,  990.0),
      ('sugar_syrup',      '1 L',         1000.0,   55.0),
      ('vanilla_syrup',    '1 L',         1000.0,  250.0),
      ('hazelnut_syrup',   '1 L',         1000.0,  350.0),
      ('chocolate_syrup',  '1 L',         1000.0,  450.0),
      ('coconut_water',    '1 L',         1000.0,   72.0),
      ('orange_juice',     '1 L',         1000.0,   88.0),
      ('condensed_milk',   '380 ml tin',   380.0,  140.0),
      ('cinnamon_powder',  '50 g',          50.0,  250.0)
  ) AS seed(stock_key, label, base_qty, price) ON seed.stock_key = i.stock_key
 WHERE NOT EXISTS (SELECT 1 FROM ingredient_packs_test p WHERE p.ingredient_id = i.id);

-- Set unit_cost from the default pack for any consumable that doesn't have one.
UPDATE ingredients_test i
   SET unit_cost = p.price / NULLIF(p.base_qty, 0)
  FROM ingredient_packs_test p
 WHERE p.ingredient_id = i.id AND p.is_default AND i.unit_cost IS NULL;

-- ═══════════════════════════════════════════════════════════════════════
-- VERSION 2 — FRANCHISE ERP (procurement + consignment ledger)
-- ═══════════════════════════════════════════════════════════════════════
-- See handovers/version_2_erp_spec.md. Model is CONSIGNMENT: fillcoff owns all
-- stock end-to-end; the Franchise Owner (FO) owns the retail entity + variance.
-- Everything below is ADDITIVE + idempotent, all POST endpoints, and gated
-- behind an admin feature flag until a phase is coherent. Existing V1 (orders,
-- stock_ledger, profits) is untouched — this runs alongside as a parallel spine.
--
-- Tax convention (every money row): base/rate/tax/gross columns, tax_rate
-- DEFAULT 0 today so GST can be switched on later without a schema break.
-- Billing convention: billing_strategy ∈ FULLY_HQ | FULLY_FO | SPLIT_50_50;
-- the EOM script multiplies SPLIT_50_50 lines by 0.5 for the FO invoice.

-- Feature flag: keep the whole V2 surface admin-only until each phase ships.
INSERT INTO system_flags_test (key, value)
VALUES ('erp_v2_enabled', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ── New roles ───────────────────────────────────────────────────────────
-- Role model REUSES the existing structure — no new hierarchy table:
--   FO (franchise)  = an existing 'franchise_owner' user in cart_users_test.
--                     His carts = his dashboard_user_scope_test rows
--                     (user_id → location_id). e.g. Thousif = 1 user, 3 scope rows.
--   CM (cart mgr)   = the existing 'cart' role (cart_users_test.location_id = his cart).
--   IM (inventory)  = NEW role 'inventory_manager'. admin78 creates the account;
--                     added to DASHBOARD_ROLES in main.py. Central/all-cart scope
--                     for Phase 1 (city-tier scoping can come later if needed).
-- These are REAL data firewalls (money), enforced server-side via allowed_ids /
-- _dashboard_scope_ids on every ledger endpoint — never tab-visibility only.
-- No DDL needed here: cart_users_test.role is a free-text column; the app gates it.

-- "Franchise id" throughout V2 = the franchise_owner's cart_users_test.id.
-- Cart → FO is resolved at query time via dashboard_user_scope_test, so nothing
-- new is stored on locations_test.

-- ── Procurement header: PR → PO → GRN state machine (one per delivery) ────
-- Flow: SUGGESTED (system) → PR_RAISED (FO one-click) → PO_DISPATCHED (IM
-- confirms items + travel cost) → GRN_PARTIAL/GRN_CLOSED (CM signs arrival).
-- Travel cost is a NON-TAXABLE line the IM enters at dispatch; it carries its
-- own billing_strategy (default FULLY_FO — confirm with client).
CREATE TABLE IF NOT EXISTS procurements_test (
    id                     BIGSERIAL PRIMARY KEY,
    client_uuid            TEXT UNIQUE,                    -- idempotency key from initiating client
    franchise_id           INTEGER NOT NULL REFERENCES cart_users_test(id),  -- the FO user (owns these carts)
    cart_id                INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    status                 TEXT NOT NULL DEFAULT 'SUGGESTED'
        CHECK (status IN ('SUGGESTED','PR_RAISED','PO_DISPATCHED','GRN_PARTIAL','GRN_CLOSED','CANCELLED')),
    requested_by           INTEGER REFERENCES cart_users_test(id),   -- FO
    approved_by            INTEGER REFERENCES cart_users_test(id),   -- FO who clicked PR
    dispatched_by          INTEGER REFERENCES cart_users_test(id),   -- IM
    travel_cost_base       NUMERIC(14, 2) NOT NULL DEFAULT 0,        -- non-taxable transport
    travel_billing_strategy TEXT NOT NULL DEFAULT 'FULLY_FO'
        CHECK (travel_billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    ist_date               DATE NOT NULL,                            -- IST day this belongs to
    note                   TEXT,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_procurements_cart_date ON procurements_test (cart_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_procurements_status    ON procurements_test (status, ist_date DESC);

-- ── research_4: CM→FO approval state + IM dispatch controls ────────────────
-- Add PENDING_FO_APPROVAL (a CM raises → FO approves → PR_RAISED). CREATE TABLE
-- IF NOT EXISTS won't widen an existing CHECK, so drop+re-add it idempotently.
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS approved_by_fo_at TIMESTAMPTZ;
-- inventory_rev_2 #8: per-transition audit datetimes. created_at (raise) + updated_at
-- exist; approved_by_fo_at stamps approval (any approver now — FO/IM/owner). Add the
-- dispatch + receive stamps so every PR→PO→GRN transition records its own time.
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS dispatched_at TIMESTAMPTZ;
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS received_at   TIMESTAMPTZ;
-- inventory_rev_2 #4: photo attached at dispatch (uploaded to Google Drive via
-- attendance_drive.py; only the Drive id + name land here).
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS dispatch_photo_drive_id TEXT;
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS dispatch_photo_name     TEXT;
DO $$
BEGIN
    ALTER TABLE procurements_test DROP CONSTRAINT IF EXISTS procurements_test_status_check;
    ALTER TABLE procurements_test
        ADD CONSTRAINT procurements_test_status_check
        CHECK (status IN ('SUGGESTED','PENDING_FO_APPROVAL','PR_RAISED',
                          'PO_DISPATCHED','GRN_PARTIAL','GRN_CLOSED','CANCELLED'));
END $$;

-- City (central) warehouse the IM dispatches FROM. Single balance per ingredient
-- for Phase 1 (one central warehouse). IM can only ADD (enforced at the endpoint);
-- dispatch decrements it. Balance is a fast lookup; the ledger below is the audit.
CREATE TABLE IF NOT EXISTS city_inventory_test (
    ingredient_id       INTEGER PRIMARY KEY REFERENCES ingredients_test(id) ON DELETE CASCADE,
    quantity_available  NUMERIC(16, 4) NOT NULL DEFAULT 0,   -- base units (g/ml/count)
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Append-only audit for every city-stock movement. Signed delta (+add, −dispatch)
-- with a kind + ref, matching the stock_ledger_test pattern. The add endpoint
-- enforces delta>0; dispatch writes the negative. Never edited.
CREATE TABLE IF NOT EXISTS city_inventory_ledger_test (
    id             BIGSERIAL PRIMARY KEY,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    delta          NUMERIC(16, 4) NOT NULL,                  -- signed, base units
    kind           TEXT NOT NULL,                            -- 'add' | 'dispatch' | 'adjust'
    ref            TEXT,                                     -- procurement id for dispatch
    logged_by      INTEGER REFERENCES cart_users_test(id),
    note           TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_city_inv_ledger_ing ON city_inventory_ledger_test (ingredient_id, created_at DESC);

-- ── Realm separation for the ERP catalog + warehouse (dev vs prod) ─────────
-- Dev IM/FO/CM operate on a dev realm: dev catalog items + dev warehouse, never
-- touching prod. Existing rows default is_dev=false (prod), so V1 is untouched.
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
-- Slug uniqueness is now PER REALM (dev + prod may each have a 'milk').
DROP INDEX IF EXISTS uq_ingredients_code_lower;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ingredients_code_lower_realm ON ingredients_test (lower(code), is_dev);
-- Warehouse balance is per (ingredient, realm): dev stock ≠ prod stock.
ALTER TABLE city_inventory_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
DO $$
BEGIN
    ALTER TABLE city_inventory_test DROP CONSTRAINT IF EXISTS city_inventory_test_pkey;
    ALTER TABLE city_inventory_test ADD PRIMARY KEY (ingredient_id, is_dev);
END $$;
ALTER TABLE city_inventory_ledger_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;

-- ── Cashflow source view: GRN billing per cart per franchise owner ─────────
-- The cashflow engine bills the FO on GRN-RECEIVED cost (not COGS). This view
-- exposes each SIGNED GRN line (qty_received IS NOT NULL) with its franchise_id
-- (FO), cart_id, ist_date and line_cost (= qty_received × unit_cost_base).
-- Bill-on-received: a MISMATCH line's received portion is real stock the FO got
-- and MUST bill (the shortfall is fillcoff's loss, tracked in suspense), so we
-- include both VERIFIED and MISMATCH — only unsigned (PENDING, qty_received NULL)
-- lines are excluded. Cashflow SUMs line_cost over a period grouped by
-- franchise_id (+ cart_id). Read-only, always accurate. is_dev via the FO/cart.
CREATE OR REPLACE VIEW v_grn_billing_test AS
SELECT g.id AS grn_id,
       p.franchise_id,
       g.cart_id,
       g.ist_date,
       g.ingredient_id,
       g.qty_received,
       g.unit_cost_base,
       COALESCE(g.qty_received, 0) * COALESCE(g.unit_cost_base, 0) AS line_cost,
       g.status
FROM grn_ledger_test g
JOIN procurements_test p ON p.id = g.procurement_id
WHERE g.qty_received IS NOT NULL;   -- signed lines only (VERIFIED + MISMATCH); unsigned = not yet received


-- One row per item per procurement, filled across the state machine:
--   PR_RAISED     → qty_requested set (FO)
--   PO_DISPATCHED → qty_dispatched + unit_cost set (IM)
--   GRN closed    → qty_received + status set (CM)
-- Cumulative AS for a cart today =
--   SUM(qty_received) WHERE status='VERIFIED' AND ist_date = today.
-- Billing uses qty_received (NOT qty_dispatched) — transit shortfall is
-- fillcoff's loss (spec §2, Gap 2). Shortfalls route to the suspense ledger.
-- Idempotent by client_uuid so hourly re-syncs never double-count (Gap 6/8).
CREATE TABLE IF NOT EXISTS grn_ledger_test (
    id              BIGSERIAL PRIMARY KEY,
    client_uuid     TEXT,                                  -- per sign-off line, from the APK
    procurement_id  BIGINT NOT NULL REFERENCES procurements_test(id) ON DELETE CASCADE,
    cart_id         INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id   INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty_requested   NUMERIC(16, 4),                         -- what FO asked for (PR)
    qty_dispatched  NUMERIC(16, 4),                         -- what IM sent (PO); NULL until dispatch
    qty_received    NUMERIC(16, 4),                         -- what CM signed for; NULL until GRN
    unit_cost_base  NUMERIC(14, 6) NOT NULL DEFAULT 0,     -- ₹/base unit at dispatch
    tax_rate        NUMERIC(6, 4)  NOT NULL DEFAULT 0,     -- GRN inbound tax, default 0
    tax_amount      NUMERIC(14, 4) NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','VERIFIED','MISMATCH')),
    device_ts       TIMESTAMPTZ,                            -- when CM physically signed (offline)
    server_ts       TIMESTAMPTZ NOT NULL DEFAULT NOW(),     -- when it hit the cloud
    ist_date        DATE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_grn_cart_date ON grn_ledger_test (cart_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_grn_proc      ON grn_ledger_test (procurement_id);
-- Idempotent sign-off: one row per (procurement, ingredient); re-sync/reinstall
-- never double-adds a delivery (spec Gap 6/8). client_uuid dedupes retries too.
CREATE UNIQUE INDEX IF NOT EXISTS uq_grn_proc_ingredient
    ON grn_ledger_test (procurement_id, ingredient_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_grn_client_uuid
    ON grn_ledger_test (client_uuid) WHERE client_uuid IS NOT NULL;

-- Idempotent column repair (for DBs created with an EARLIER grn_ledger_test that
-- lacked the PR stage). CREATE TABLE IF NOT EXISTS won't add columns to an
-- existing table, so add them explicitly. qty_dispatched started NOT NULL in the
-- first draft; the PR→PO→GRN flow needs it nullable (set only at dispatch).
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS qty_requested NUMERIC(16, 4);
ALTER TABLE grn_ledger_test ALTER COLUMN qty_dispatched DROP NOT NULL;
-- research_4: mandatory when the IM dispatches less than requested (reason tag).
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS dispatch_reduction_reason TEXT;
-- pack chosen at raise: lets Sign GRN show "2 pkt × 185 mL" exactly (not just base).
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS pack_id INTEGER REFERENCES ingredient_packs_test(id);
-- inventory_rev_2: an item the IM/owner ADDED at dispatch (not in the original PR).
-- qty_requested stays NULL for these; the flag makes the addition auditable.
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS added_at_dispatch BOOLEAN NOT NULL DEFAULT FALSE;


-- ── Suspense ledger (append-only): disputed shortfalls held for the IM ─────
-- On a MISMATCH the missing qty lives HERE — not in cart inventory, not back in
-- city — until the IM SETTLES or WRITES_OFF. Keeps daily figures pristine.
CREATE TABLE IF NOT EXISTS inventory_suspense_ledger_test (
    id             BIGSERIAL PRIMARY KEY,
    grn_ledger_id  BIGINT NOT NULL REFERENCES grn_ledger_test(id) ON DELETE CASCADE,
    cart_id        INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty_missing    NUMERIC(16, 4) NOT NULL,
    status         TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN','SETTLED','WRITTEN_OFF')),
    opened_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_by    INTEGER REFERENCES cart_users_test(id),   -- IM
    resolved_at    TIMESTAMPTZ,
    resolution_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_suspense_status ON inventory_suspense_ledger_test (status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_suspense_cart   ON inventory_suspense_ledger_test (cart_id, opened_at DESC);

-- ── Franchise running ledger (append-only): the FMS money spine ───────────
-- All daily retail cash → fillcoff's bank. GRNs credit the FO daily; opex
-- debits daily; EOM bills GRN totals + 50-50 opex, net payout to FO.
-- Gap 11: the RELATIONAL ref_type+ref_id FK is the accounting/audit path;
-- items_json is a denormalized snapshot for fast UI ONLY, never queried for money.
CREATE TABLE IF NOT EXISTS franchise_ledger_test (
    id              BIGSERIAL PRIMARY KEY,
    franchise_id    INTEGER NOT NULL REFERENCES cart_users_test(id),  -- the FO user
    cart_id         INTEGER REFERENCES locations_test(id) ON DELETE SET NULL,
    entry_type      TEXT NOT NULL
        CHECK (entry_type IN ('GRN_CREDIT','RETAIL_CREDIT','OPEX_DEBIT','EOM_GRN_DEBIT','EOM_PAYOUT')),
    ref_type        TEXT,                                   -- 'procurement'|'grn'|'opex'|'order_batch'
    ref_id          BIGINT,                                 -- FK-by-convention to the ref_type table
    amount_base     NUMERIC(14, 2) NOT NULL DEFAULT 0,
    tax_rate        NUMERIC(6, 4)  NOT NULL DEFAULT 0,
    tax_amount      NUMERIC(14, 4) NOT NULL DEFAULT 0,
    billing_strategy TEXT NOT NULL DEFAULT 'FULLY_FO'
        CHECK (billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    items_json      JSONB,                                  -- UI snapshot only (Gap 11)
    ist_date        DATE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note            TEXT
);
CREATE INDEX IF NOT EXISTS idx_franchise_ledger_fr_date ON franchise_ledger_test (franchise_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_franchise_ledger_ref     ON franchise_ledger_test (ref_type, ref_id);

-- ── Cart operational expenses (append-only): FO-logged rolling costs ──────
-- The FO enters mid-month local costs by hand; billing_strategy decides the
-- split at EOM (default SPLIT_50_50). receipt_url optional for audit proof.
CREATE TABLE IF NOT EXISTS cart_operational_expenses_test (
    id              BIGSERIAL PRIMARY KEY,
    franchise_id    INTEGER NOT NULL REFERENCES cart_users_test(id),  -- the FO user
    cart_id         INTEGER REFERENCES locations_test(id) ON DELETE SET NULL,
    expense_type    TEXT NOT NULL
        CHECK (expense_type IN ('RENT','LOCAL_REPAIR','QUICK_ICE','ELECTRICITY','SALARY','MISC')),
    amount          NUMERIC(14, 2) NOT NULL,
    billing_strategy TEXT NOT NULL DEFAULT 'SPLIT_50_50'
        CHECK (billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    receipt_url     TEXT,
    incurred_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),     -- editable, defaults to now (IST)
    logged_by       INTEGER REFERENCES cart_users_test(id), -- FO
    ist_date        DATE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_opex_fr_date ON cart_operational_expenses_test (franchise_id, ist_date DESC);

-- FO Expenses (OPEX) tab: mandatory free-text comment + free-text expense_type
-- (the FO can add new categories from the UI, so the enum CHECK is dropped).
ALTER TABLE cart_operational_expenses_test ADD COLUMN IF NOT EXISTS comment TEXT;
DO $$
BEGIN
    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_expense_type_check;
END $$;

-- FO-share %: the portion of each expense billed to the FO (rest → HQ). 0–100
-- with fractions; default 100 = fully on the FO. Supersedes billing_strategy for
-- OPEX (a numeric share is more flexible than the 3 enums). Cashflow bills
-- amount × fo_share_pct/100 to the FO.
ALTER TABLE cart_operational_expenses_test ADD COLUMN IF NOT EXISTS fo_share_pct NUMERIC(5, 2) NOT NULL DEFAULT 100;
DO $$
BEGIN
    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_fo_share_chk;
    ALTER TABLE cart_operational_expenses_test
        ADD CONSTRAINT cart_operational_expenses_test_fo_share_chk
        CHECK (fo_share_pct >= 0 AND fo_share_pct <= 100);
END $$;

-- ── Idempotent FK repair (for DBs migrated with an EARLIER schema) ─────────
-- An earlier draft pointed franchise_id at a franchise_nodes_test table that no
-- longer exists. CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so
-- the stale constraint survives a re-migrate and rejects real FO user ids.
-- Drop any old FK and (re)create it against cart_users_test. Safe to run always.
DO $$
BEGIN
    -- procurements_test.franchise_id
    ALTER TABLE procurements_test DROP CONSTRAINT IF EXISTS procurements_test_franchise_id_fkey;
    ALTER TABLE procurements_test
        ADD CONSTRAINT procurements_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);
    -- franchise_ledger_test.franchise_id
    ALTER TABLE franchise_ledger_test DROP CONSTRAINT IF EXISTS franchise_ledger_test_franchise_id_fkey;
    ALTER TABLE franchise_ledger_test
        ADD CONSTRAINT franchise_ledger_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);
    -- cart_operational_expenses_test.franchise_id
    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_franchise_id_fkey;
    ALTER TABLE cart_operational_expenses_test
        ADD CONSTRAINT cart_operational_expenses_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);
END $$;

-- Drop the obsolete hierarchy table if a prior migration created it (now unused;
-- franchise = a franchise_owner user, carts = dashboard_user_scope_test rows).
DROP TABLE IF EXISTS franchise_nodes_test CASCADE;


-- ── Daily balance (OS/AS/CS): reuse inventory_days_test, don't add a table ─
-- inventory_days_test already keys (location_id, date) with items JSONB
-- { item_id: { opening, closing } }. V2 extends the semantics rather than the
-- schema: opening = OS (carried from prior CS by the rollover job, NEVER
-- app-writable), closing = CS (the CM's one daily count). AS is derived from
-- grn_ledger_test (cumulative VERIFIED qty for the day), NOT stored here.
-- Theoretical-available is computed at read from stock_ledger + recipes.
-- Add a rollover audit flag so a skipped-CS carry-forward is visible (Gap 3/9).
ALTER TABLE inventory_days_test ADD COLUMN IF NOT EXISTS os_source TEXT;  -- 'prior_cs' | 'carried_est' | 'seed'
ALTER TABLE inventory_days_test ADD COLUMN IF NOT EXISTS device_ts TIMESTAMPTZ;  -- when CM signed CS (IST-dated)

-- ── Retail tax scaffolding (default 0): don't break P&L when GST turns on ─
-- orders_test has no tax field today (spec §2.5). Add split columns defaulting
-- to 0 so retail GST can be switched on later without rewriting profits.
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS tax_rate   NUMERIC(6, 4)  NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(14, 4) NOT NULL DEFAULT 0;

-- Optional customer mobile captured at receipt time (staff-entered). Not
-- mandatory — blank when the order is finished without a contact.
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS contact TEXT;

-- ── PR-suggestion no-spam marker (V2 ERP POC #2) ──────────────────────────
-- One OPEN row per (cart, ingredient) currently below threshold — its presence
-- suppresses further pushes for the same breach. When live stock recovers,
-- the engine flips the row to CLEARED. A new breach after CLEARED (or after
-- the cooldown) triggers a fresh push.
CREATE TABLE IF NOT EXISTS pr_suggestions_test (
    id                BIGSERIAL PRIMARY KEY,
    cart_id           INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id     INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    fo_user_id        INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    current_stock     NUMERIC(16, 4) NOT NULL,
    suggested_qty     NUMERIC(16, 4) NOT NULL,
    threshold_used    NUMERIC(16, 4) NOT NULL,
    last_notified_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    state             TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (state IN ('OPEN','CLEARED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pr_suggestions_open
    ON pr_suggestions_test (cart_id, ingredient_id) WHERE state = 'OPEN';
CREATE INDEX IF NOT EXISTS idx_pr_suggestions_cart
    ON pr_suggestions_test (cart_id, last_notified_at DESC);


-- ═══════════════════════════════════════════════════════════════════════════
-- VERSION 3 — Cashflow v2: editable central-spine ("T-bone") waterfall.
-- Self-contained; the V1 payout_rule engine + React Flow canvas stay untouched.
-- A cart's cashflow = typed nodes + wires, versioned as WHOLE-SET SNAPSHOTS.
-- Node kinds:
--   net_sales   — exactly one, auto, SOURCE/outflow, seeded from orders_test.total
--   pool        — bi-directional intermediate (in + out)
--   stakeholder — inflow; a real owner/franchise_owner user account (ref_user_id)
--   expense     — inflow; amount is DATA-DRIVEN (GRN/OPEX/travel/tax), never hand-typed
--   residual    — exactly one, inflow-only SINK; floors at 0
-- WEF: each save writes the ENTIRE set as one snapshot stamped effective_from.
-- Compute picks the snapshot with the greatest effective_from <= as_of; a NULL
-- effective_from is the "from beginning" base. "From beginning" on save wipes the
-- cart's other snapshots so this becomes the single primary set.
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS cf_snapshot (
    id               BIGSERIAL PRIMARY KEY,
    cart_id          INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    effective_from   DATE,                                  -- WEF (primary); NULL = from beginning
    label            TEXT,
    tax_recovery_pct NUMERIC(6, 3) NOT NULL DEFAULT 5,      -- % of net sales; admin-editable on the board
    created_by       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cf_snapshot_cart
    ON cf_snapshot (cart_id, effective_from DESC NULLS LAST, id DESC);

CREATE TABLE IF NOT EXISTS cf_node (
    id             BIGSERIAL PRIMARY KEY,
    snapshot_id    BIGINT NOT NULL REFERENCES cf_snapshot(id) ON DELETE CASCADE,
    node_key       TEXT NOT NULL,                            -- stable within the snapshot
    kind           TEXT NOT NULL
        CHECK (kind IN ('net_sales','pool','stakeholder','expense','residual')),
    name           TEXT NOT NULL,
    ref_user_id    INTEGER REFERENCES cart_users_test(id),   -- stakeholder → user account
    expense_source TEXT,                                     -- expense → SUPPLIES|TRANSPORT|OPEX|TAX_RECOVERY
    x              NUMERIC(10, 2) NOT NULL DEFAULT 0,
    y              NUMERIC(10, 2) NOT NULL DEFAULT 0,
    UNIQUE (snapshot_id, node_key)
);

CREATE TABLE IF NOT EXISTS cf_wire (
    id             BIGSERIAL PRIMARY KEY,
    snapshot_id    BIGINT NOT NULL REFERENCES cf_snapshot(id) ON DELETE CASCADE,
    source_key     TEXT NOT NULL,                            -- cf_node.node_key within snapshot
    target_key     TEXT NOT NULL,
    method         TEXT NOT NULL CHECK (method IN ('percent','fixed','remainder')),
    value          NUMERIC(16, 4),                           -- percent 0-100 | fixed ₹ | NULL for remainder
    level          INTEGER NOT NULL DEFAULT 0,               -- priority; equal level = parallel split
    UNIQUE (snapshot_id, source_key, target_key)
);
CREATE INDEX IF NOT EXISTS idx_cf_wire_snap ON cf_wire (snapshot_id, level);

-- ═══════════════════════════════════════════════════════════════════════════
-- VARIANCE / RED-FLAG ENGINE (theft + wastage detection)
-- ═══════════════════════════════════════════════════════════════════════════
-- See handovers/version_2_research_5.txt + memory v2-variance-design. Compares,
-- per cart per ingredient per IST day, the THEORETICAL closing against the CM's
-- physical count (CS):
--     V = (OS + AS − usage_theo) − CS_actual        (positive V = shortfall)
--       OS        = yesterday's CS (inventory_days_test carries it on read — the
--                   theoretical RE-ANCHORS to the physical count nightly, so no
--                   ghost-stock compounding and no rolling-theft blindspot: this
--                   is the "record, don't drop" reconciliation, for free)
--       AS        = today's VERIFIED GRN receipts (grn_ledger_test)
--       usage_theo= Σ (orders today · item qty × recipe.qty × to_stock_factor)
--       CS_actual = the CM's counted closing (inventory_days_test today.closing)
-- Packet-aware bands (Csize = the ingredient's default pack base_qty, τ below):
--       |V| ≤ τ                → GREEN   (matches; open-pack remnant is expected)
--       V < −τ                 → SURPLUS (more than expected → recipe error, not theft; yellow)
--       τ < V ≤ Csize + τ      → WASTE   (one uncounted/discarded open pack + minor waste; forgiven, logged)
--       V > Csize + τ          → ALARM   (a whole extra pack short → theft/loss; red)
-- 7-day rolling: Σ forgiven WASTE over the trailing week; > 30% of Csize → a
-- SHRINKAGE pattern signal (catches the "steal a few grams every day" thief).
-- The report is COMPUTED ON READ from source tables (always accurate, no cron,
-- no double-booking). Only flag acknowledgements are persisted, below.

-- Per-ingredient variance tolerance τ, in the ingredient's base unit (g/mL/count).
-- NULL → the engine defaults to 10% of the default pack size. Set 0 on high-value
-- items (saffron) to demand exactness; set wider on cheap commodities.
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS variance_tolerance_base NUMERIC(14, 4);

-- Flag acknowledgement (audit only — never affects the computed numbers). An
-- admin/IM/owner marks a specific (cart, ingredient, day) flag reviewed so it
-- drops out of the "open" red-flag list. One row per flag.
CREATE TABLE IF NOT EXISTS variance_ack_test (
    cart_id       INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ist_date      DATE NOT NULL,
    band          TEXT NOT NULL,                          -- band at ack time (audit)
    variance_base NUMERIC(16, 4) NOT NULL,                -- V at ack time (audit)
    acked_by      INTEGER REFERENCES cart_users_test(id),
    acked_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note          TEXT,
    PRIMARY KEY (cart_id, ingredient_id, ist_date)
);
CREATE INDEX IF NOT EXISTS idx_variance_ack_date ON variance_ack_test (ist_date DESC);

-- ── Menu-driven cloud publish (task #118) ───────────────────────────────
-- The dashboard Menu tab becomes the single source of truth for the POS grid:
-- a flat catalog (categories + items) edited inline, then "Published" to a
-- chosen scope. The POS renders it as one scrolling page — category header +
-- its item tiles — no tabs. app-generator's Settings→Catalog model.

-- Layout fields on the existing catalog. `name` stays the display name (the
-- immutable menu_item_id is never edited); these just add tile styling + order.
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS bg          TEXT;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS text_color  TEXT;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS sort_order  INTEGER NOT NULL DEFAULT 0;

-- Direct-assign items: admin marks a menu item "assignable" so an FO/owner can
-- push a count of it straight to a cart (bypassing central/ingredient inventory
-- — these goods come from outside). Default false. Drives the FO assign list +
-- the cart's item-level OS/AS/CS.
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS assignable BOOLEAN NOT NULL DEFAULT FALSE;

-- Categories = the scroll sections. id is the string stored in
-- menu_prices_test.category, so existing items link with no migration.
CREATE TABLE IF NOT EXISTS menu_categories_test (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    color       TEXT,
    hidden      BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Per-cart published menu. One row per location that has ever been published
-- to; a publish to a scope upserts a row for each cart in it. GET /v1/menu
-- resolves the calling cart's location → its row → falls back to the global
-- row (menu_config_test id=1) → the bundled sampleMenu.js.
CREATE TABLE IF NOT EXISTS menu_publications_test (
    location_id  INTEGER PRIMARY KEY REFERENCES locations_test(id),
    version      INTEGER NOT NULL DEFAULT 1,
    payload      JSONB NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT
);

-- Shared monotonic version for ALL menu publishes (global + per-cart). Starts
-- high so every new publish out-numbers any small version a cart cached from
-- the earlier hand-JSON global menu, keeping the client's version-compare
-- (skip if cached >= fetched) correct across a global→per-cart transition.
CREATE SEQUENCE IF NOT EXISTS menu_pub_version_seq START 1000000;

-- ── Custom dashboard roles (RBAC) ───────────────────────────────────────
-- admin78 defines named roles, each granting a set of modules with per-module
-- read/write. Accounts store the role slug in cart_users_test.role; carts are
-- assigned PER ACCOUNT via dashboard_user_scope_test (so a custom role is
-- always location-scoped — it only ever sees its account's mapped carts). The
-- module map shape: {"sales": {"r": true, "w": false}, ...}. New modules added
-- to the app's registry appear in the builder unchecked (absent key = no access).
CREATE TABLE IF NOT EXISTS dashboard_roles_test (
    slug        TEXT PRIMARY KEY,           -- e.g. 'area-manager'
    name        TEXT NOT NULL,              -- display label
    modules     JSONB NOT NULL DEFAULT '{}',
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Direct-assign item stock (item-level, parallel to ingredient inventory) ──
-- Assignable menu items (menu_prices_test.assignable) can be pushed straight to
-- a cart by an FO/owner. Item stock is tracked per (cart, item, IST date):
--   OS = prior day's CS (carry-over)   AS = Σ assignments that day (top-ups add)
--   sold = Σ that item's qty in the day's orders                 CS = CM's count
--   missing (shrinkage) = OS + AS − sold − CS
-- Never touches central/ingredient inventory (goods come from outside).
CREATE TABLE IF NOT EXISTS cart_item_assignments_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id),
    menu_item_id  TEXT NOT NULL,
    ist_date      DATE NOT NULL,
    qty           NUMERIC(12, 2) NOT NULL,          -- +assign; may be negative to correct
    assigned_by   INTEGER REFERENCES cart_users_test(id),
    note          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_item_assign_cart_date ON cart_item_assignments_test (location_id, ist_date);

CREATE TABLE IF NOT EXISTS cart_item_closing_test (
    location_id   INTEGER NOT NULL REFERENCES locations_test(id),
    menu_item_id  TEXT NOT NULL,
    ist_date      DATE NOT NULL,
    closing       NUMERIC(12, 2) NOT NULL,
    updated_by    INTEGER REFERENCES cart_users_test(id),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, menu_item_id, ist_date)
);

-- ── Per-location cost overrides (sparse; base = menu_cost_history_test) ──────
-- Costs differ for only a few items in a few cities. Store just the exceptions,
-- keyed by (item, location), effective-dated. Resolution (client itemAgg):
-- override(item, order.location, ≤ ts) → else base menu_cost_history(item, ≤ ts)
-- → else menu snapshot. UI edits at CITY level (writes a row per cart in the
-- city). effective_from NULL = from the beginning (Bangalore's case).
CREATE TABLE IF NOT EXISTS menu_cost_overrides_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    location_id    INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    cost           NUMERIC(10, 2) NOT NULL,
    effective_from TIMESTAMPTZ,           -- NULL = from beginning
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cost_override_item ON menu_cost_overrides_test (menu_item_id, location_id);

-- ── PhonePe dynamic QR (server-confirmed UPI) ─────────────────────────────
-- One row per QR shown. `status` is PhonePe's truth (only the server writes
-- it: webhook re-confirmed against the status API, or our own status checks).
-- `pos_outcome` is what the cart did with the bill (auto-closed, switched to
-- cash, used the manual QR, marked paid, or backed out). A SUCCESS whose
-- outcome is cash/manual_qr/cancelled = money arrived for a bill closed some
-- other way → flagged for review (customer paid twice / staff kept cash).
CREATE TABLE IF NOT EXISTS payment_intents_test (
    id                BIGSERIAL PRIMARY KEY,
    merchant_txn_id   TEXT NOT NULL UNIQUE,          -- ours, outlet-prefixed (e.g. INF_260925101530_9f3a1c)
    order_id          TEXT NOT NULL,                 -- POS order uuid (order row may not exist yet)
    location_id       INTEGER NOT NULL REFERENCES locations_test(id),
    user_id           INTEGER REFERENCES cart_users_test(id) ON DELETE SET NULL,
    amount_paise      INTEGER NOT NULL CHECK (amount_paise > 0),
    provider          TEXT NOT NULL,                 -- 'v1' | 'v2'
    env               TEXT NOT NULL,                 -- 'sandbox' | 'live'
    status            TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'SUCCESS', 'FAILED', 'EXPIRED')),
    pos_outcome       TEXT
        CHECK (pos_outcome IN ('auto', 'cash', 'manual_qr', 'marked_paid', 'cancelled')),
    price_mismatch    BOOLEAN NOT NULL DEFAULT FALSE,
    price_note        TEXT,
    provider_txn_id   TEXT,
    instrument_type   TEXT,
    qr_data           TEXT,
    display_until     TIMESTAMPTZ NOT NULL,          -- POS stops waiting after this
    paid_at           TIMESTAMPTZ,
    last_checked_at   TIMESTAMPTZ,
    check_count       INTEGER NOT NULL DEFAULT 0,
    raw_create        JSONB,
    raw_last          JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pay_intent_order ON payment_intents_test (order_id);
CREATE INDEX IF NOT EXISTS idx_pay_intent_pending ON payment_intents_test (status, created_at) WHERE status = 'PENDING';
CREATE INDEX IF NOT EXISTS idx_pay_intent_loc_date ON payment_intents_test (location_id, created_at);

-- Append-only audit trail: every webhook (accepted or rejected), status check,
-- override and anomaly. merchant_txn_id is NULL for callbacks we couldn't tie
-- to an intent (bad signature, unknown txn).
CREATE TABLE IF NOT EXISTS payment_events_test (
    id                BIGSERIAL PRIMARY KEY,
    merchant_txn_id   TEXT,
    order_id          TEXT,
    location_id       INTEGER,
    kind              TEXT NOT NULL,     -- create | webhook | webhook_rejected | status | outcome | anomaly
    detail            TEXT,
    payload           JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pay_events_txn ON payment_events_test (merchant_txn_id);
CREATE INDEX IF NOT EXISTS idx_pay_events_kind_date ON payment_events_test (kind, created_at);

-- Order-side flags. upi_verification is SET BY THE SERVER at sync, never taken
-- on trust from the POS:
--   'phonepe'     — PhonePe confirmed this bill's UPI amount
--   'marked_paid' — QR shown, timed out, staff marked it paid (verified later
--                   if the intent turns SUCCESS; unverified otherwise)
--   'manual_qr'   — staff used the manual (VPA) QR; checked at EOD by hand
--   NULL          — no UPI part, or an older APK
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS payment_txn_id   TEXT;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS upi_verification TEXT;
CREATE INDEX IF NOT EXISTS idx_orders_payment_txn ON orders_test (payment_txn_id) WHERE payment_txn_id IS NOT NULL;

-- Which carts use the PhonePe QR (rollout one cart at a time; [] = off
-- everywhere) and which payment instruments are allowed. Only UPI is on —
-- cards / wallet / netbanking carry gateway fees.
INSERT INTO system_flags_test (key, value) VALUES ('phonepe_qr_location_ids', '[]'::jsonb)
ON CONFLICT (key) DO NOTHING;
INSERT INTO system_flags_test (key, value) VALUES (
    'phonepe_instruments',
    '{"upi": true, "credit_card": false, "debit_card": false, "wallet": false, "netbanking": false, "credit_line_upi": false}'::jsonb
) ON CONFLICT (key) DO NOTHING;
-- Base URL the POS uses for payment calls (the always-on payments service);
-- '' = the POS's normal API URL.
INSERT INTO system_flags_test (key, value) VALUES ('phonepe_api_base_url', '""'::jsonb)
ON CONFLICT (key) DO NOTHING;
-- Seconds the POS waits on the PhonePe QR before offering "Mark paid".
INSERT INTO system_flags_test (key, value) VALUES ('phonepe_qr_wait_seconds', '120'::jsonb)
ON CONFLICT (key) DO NOTHING;
