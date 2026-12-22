-- Fillcoff Pilot — Postgres schema
-- All tables suffixed _test until promoted to production
-- Run once against the fillcoff_pilot database (or the postgres DB on the shuttle RDS).

CREATE EXTENSION IF NOT EXISTS pgcrypto;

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

-- ─── Core shops & locations ─────────────────────────────────────────────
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
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;

-- Map tab: per-cart coordinates + map visibility (admin-editable via Map → Settings).
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS lat NUMERIC(8, 4);
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS lng NUMERIC(8, 4);
ALTER TABLE locations_test ADD COLUMN IF NOT EXISTS map_active BOOLEAN NOT NULL DEFAULT TRUE;

-- Seed coordinates previously hardcoded in web/src/map/outletCoords.js.
UPDATE locations_test SET lat = 12.32, lng = 76.65 WHERE lower(area) = 'bannimantap' AND lat IS NULL;
UPDATE locations_test SET lat = 12.31, lng = 76.61 WHERE lower(area) = 'vijaynagar'  AND lat IS NULL;
UPDATE locations_test SET lat = 17.69, lng = 83.22 WHERE lower(area) = 'vizag'       AND lat IS NULL;
UPDATE locations_test SET lat = 12.97, lng = 77.59 WHERE lower(area) = 'bangalore'   AND lat IS NULL;

-- ─── Orders ─────────────────────────────────────────────────────────────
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

-- Idempotent migrations for orders_test
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS discount_pct NUMERIC(5, 2) NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS cash_amount NUMERIC(10, 2) NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS upi_amount  NUMERIC(10, 2) NOT NULL DEFAULT 0;

UPDATE orders_test SET
    cash_amount = CASE WHEN payment_method = 'cash' THEN total ELSE 0 END,
    upi_amount  = CASE WHEN payment_method = 'upi'  THEN total ELSE 0 END
WHERE cash_amount = 0 AND upi_amount = 0 AND payment_method IN ('cash', 'upi');

ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS subtotal NUMERIC(10, 2) NOT NULL DEFAULT 0;
UPDATE orders_test
   SET subtotal = CASE
       WHEN discount_pct > 0 AND discount_pct < 100
            THEN ROUND(total / (1 - discount_pct / 100.0), 2)
       ELSE total
   END
 WHERE subtotal = 0;

ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS taken_as_guest BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS tax_rate   NUMERIC(6, 4)  NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(14, 4) NOT NULL DEFAULT 0;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS contact TEXT;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS payment_txn_id   TEXT;
ALTER TABLE orders_test ADD COLUMN IF NOT EXISTS upi_verification TEXT;

CREATE INDEX IF NOT EXISTS idx_orders_test_loc_date ON orders_test (location_id, ist_date);
CREATE INDEX IF NOT EXISTS idx_orders_test_created ON orders_test (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_payment_txn ON orders_test (payment_txn_id) WHERE payment_txn_id IS NOT NULL;

-- ─── Sales aggregation (nightly rollups) ───────────────────────────────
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
    cash_orders  INTEGER NOT NULL DEFAULT 0,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, ist_date)
);
CREATE INDEX IF NOT EXISTS idx_sales_daily_date ON sales_daily_test (ist_date);

CREATE TABLE IF NOT EXISTS sales_item_daily_test (
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date     DATE NOT NULL,
    item_name    TEXT NOT NULL,
    qty          NUMERIC(14, 3) NOT NULL DEFAULT 0,
    revenue      NUMERIC(14, 2) NOT NULL DEFAULT 0,
    PRIMARY KEY (location_id, ist_date, item_name)
);
CREATE INDEX IF NOT EXISTS idx_sales_item_daily_date ON sales_item_daily_test (ist_date);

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
    items               JSONB NOT NULL,
    updated_at          TIMESTAMPTZ NOT NULL,
    app_version         TEXT,
    server_received_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, date)
);
ALTER TABLE inventory_days_test ADD COLUMN IF NOT EXISTS os_source TEXT;
ALTER TABLE inventory_days_test ADD COLUMN IF NOT EXISTS device_ts TIMESTAMPTZ;

-- ─── Seed initial shop & locations ──────────────────────────────────────
DELETE FROM locations_test WHERE name = 'Test Location';
DELETE FROM shops_test WHERE name = 'Fillcoff Pilot Shop';

INSERT INTO shops_test (name) VALUES ('Fillcoff Pilot')
ON CONFLICT (name) DO NOTHING;

UPDATE locations_test SET state = 'Andhra Pradesh', city = 'Vizag',     area = 'Vizag'      WHERE name = 'Vizag'     AND state IS NULL;
UPDATE locations_test SET state = 'Karnataka',      city = 'Bangalore', area = 'Bangalore'  WHERE name = 'Bangalore' AND state IS NULL;
UPDATE locations_test SET state = 'Karnataka',      city = 'Mysore',    area = 'Vijaynagar' WHERE name = 'Mysore'    AND state IS NULL;

INSERT INTO locations_test (shop_id, name, state, city, area)
SELECT s.id, 'Mysore > Bannimantap', 'Karnataka', 'Mysore', 'Bannimantap'
FROM shops_test s
WHERE s.name = 'Fillcoff Pilot'
ON CONFLICT (shop_id, name) DO NOTHING;

-- ─── Cart auth: per-location users and sessions ─────────────────────────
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

ALTER TABLE cart_users_test ALTER COLUMN location_id DROP NOT NULL;
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'cart';
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS expiry_date DATE;
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE cart_users_test ADD COLUMN IF NOT EXISTS default_expense_share NUMERIC(5, 2) NOT NULL DEFAULT 100;

DO $$
BEGIN
    ALTER TABLE cart_users_test DROP CONSTRAINT IF EXISTS cart_users_test_default_share_chk;
    ALTER TABLE cart_users_test
        ADD CONSTRAINT cart_users_test_default_share_chk
        CHECK (default_expense_share >= 0 AND default_expense_share <= 100);
END $$;

-- ─── Cart ledger ────────────────────────────────────────────────────────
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

-- Grace period flag (table was created at top of script)
INSERT INTO system_flags_test (key, value) VALUES ('cart_grace_period_days', '10'::jsonb)
ON CONFLICT (key) DO NOTHING;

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
CREATE INDEX IF NOT EXISTS idx_cart_sessions_user ON cart_sessions_test (user_id);

-- Seed cart users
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

INSERT INTO cart_users_test (username, password_hash, location_id, role)
VALUES ('ss78', crypt('ss78@71', gen_salt('bf')), NULL, 'admin78')
ON CONFLICT (username) DO NOTHING;

-- ─── API request logs ──────────────────────────────────────────────────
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

ALTER TABLE api_logs_test DROP CONSTRAINT IF EXISTS api_logs_test_user_id_fkey;
ALTER TABLE api_logs_test ADD CONSTRAINT api_logs_test_user_id_fkey
    FOREIGN KEY (user_id) REFERENCES cart_users_test(id) ON DELETE SET NULL;

-- ─── FCM device tokens & sync pull events ──────────────────────────────
CREATE TABLE IF NOT EXISTS cart_fcm_tokens_test (
    token         TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL DEFAULT 'android',
    app_version   TEXT,
    device_id     TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cart_fcm_tokens_user ON cart_fcm_tokens_test (user_id);

CREATE TABLE IF NOT EXISTS sync_pull_events_test (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    triggered_by   TEXT NOT NULL,
    target_scope   TEXT NOT NULL,
    tokens_total   INTEGER NOT NULL,
    tokens_sent    INTEGER NOT NULL,
    tokens_failed  INTEGER NOT NULL,
    error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_pull_events_ts ON sync_pull_events_test (ts DESC);

-- ─── Cloud Menu Config ─────────────────────────────────────────────────
INSERT INTO system_flags_test (key, value)
VALUES ('menu_cloud_enabled', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS menu_config_test (
    id           SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    version      INTEGER NOT NULL DEFAULT 0,
    payload      JSONB,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT
);
INSERT INTO menu_config_test (id, version, payload)
VALUES (1, 0, NULL)
ON CONFLICT (id) DO NOTHING;

-- ─── Discounts Engine ──────────────────────────────────────────────────
INSERT INTO system_flags_test (key, value)
VALUES ('discounts_enabled', 'true'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS discounts_test (
    id                  SERIAL PRIMARY KEY,
    title               TEXT NOT NULL,
    code                TEXT,
    discount_type       TEXT NOT NULL,
    discount_value      NUMERIC(10, 2) NOT NULL DEFAULT 0,
    max_discount_amount NUMERIC(10, 2),
    min_order_amount    NUMERIC(10, 2) NOT NULL DEFAULT 0,
    applies_to          TEXT NOT NULL DEFAULT 'ORDER',
    target_ids          JSONB NOT NULL DEFAULT '[]',
    bogo_buy_qty        INTEGER,
    bogo_reward_item_id TEXT,
    bogo_reward_name    TEXT,
    bogo_reward_qty     INTEGER DEFAULT 1,
    location_ids        JSONB,
    start_date          DATE,
    end_date            DATE,
    active_days         JSONB,
    start_time          TIME,
    end_time            TIME,
    is_stackable        BOOLEAN NOT NULL DEFAULT FALSE,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_user_id  INTEGER,
    created_by          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_discounts_active ON discounts_test (is_active);

-- ─── Staff & Attendance ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS staff_test (
    id                 SERIAL PRIMARY KEY,
    location_id        INTEGER REFERENCES locations_test(id) ON DELETE CASCADE,
    name               TEXT NOT NULL,
    phone              TEXT,
    role               TEXT NOT NULL DEFAULT 'others',
    active             BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_user_id INTEGER,
    created_by         TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_staff_loc ON staff_test (location_id, active);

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

CREATE TABLE IF NOT EXISTS attendance_test (
    id                 SERIAL PRIMARY KEY,
    staff_id           INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    location_id        INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ist_date           DATE NOT NULL,
    event              TEXT NOT NULL,
    captured_at        TIMESTAMPTZ NOT NULL,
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

-- Staff payroll columns & migrations
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS daily_rate NUMERIC(10, 2);
ALTER TABLE staff_test ADD COLUMN IF NOT EXISTS rate_type TEXT NOT NULL DEFAULT 'PER_DAY';
DO $$
BEGIN
    ALTER TABLE staff_test DROP CONSTRAINT IF EXISTS staff_rate_type_chk;
    ALTER TABLE staff_test ADD CONSTRAINT staff_rate_type_chk
        CHECK (rate_type IN ('PER_DAY', 'PER_HOUR'));
END $$;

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

CREATE TABLE IF NOT EXISTS staff_rate_history_test (
    id             SERIAL PRIMARY KEY,
    staff_id       INTEGER NOT NULL REFERENCES staff_test(id) ON DELETE CASCADE,
    effective_from DATE,
    daily_rate     NUMERIC(10, 2),
    monthly_salary NUMERIC(12, 2),
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_staff_rate_hist ON staff_rate_history_test (staff_id, effective_from);

-- ─── Dashboard Scope ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS dashboard_user_scope_test (
    user_id      INTEGER NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
    location_id  INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, location_id)
);
CREATE INDEX IF NOT EXISTS idx_dashboard_user_scope_user ON dashboard_user_scope_test (user_id);

-- ─── Menu Prices & Master Catalog ──────────────────────────────────────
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

ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS item_cost NUMERIC(12, 2);
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS bg          TEXT;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS text_color  TEXT;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS sort_order  INTEGER NOT NULL DEFAULT 0;
ALTER TABLE menu_prices_test ADD COLUMN IF NOT EXISTS assignable BOOLEAN NOT NULL DEFAULT FALSE;

-- ─── Ingredients & Recipes ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ingredients_test (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    stock_unit   TEXT NOT NULL,
    stock_key    TEXT,
    active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'consumable';
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS purchase_unit TEXT;
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS pack_size NUMERIC(14, 4) NOT NULL DEFAULT 1;
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS waste_pct NUMERIC(5, 2);
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS code TEXT;
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS unit_cost NUMERIC(14, 6);
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE ingredients_test ADD COLUMN IF NOT EXISTS variance_tolerance_base NUMERIC(14, 4);

UPDATE ingredients_test
   SET code = NULLIF(trim(both '_' from lower(regexp_replace(coalesce(stock_key, name), '[^a-z0-9]+', '_', 'g'))), '')
 WHERE code IS NULL OR code = '';

UPDATE ingredients_test i SET code = i.code || '_' || i.id
 WHERE EXISTS (SELECT 1 FROM ingredients_test j
                WHERE lower(j.code) = lower(i.code) AND j.id < i.id);

DROP INDEX IF EXISTS uq_ingredients_code_lower;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ingredients_code_lower_realm ON ingredients_test (lower(code), is_dev);

CREATE TABLE IF NOT EXISTS recipes_test (
    id               SERIAL PRIMARY KEY,
    menu_item_id     TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    ingredient_id    INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty              NUMERIC(12, 4) NOT NULL,
    recipe_unit      TEXT NOT NULL,
    to_stock_factor  NUMERIC(12, 6) NOT NULL DEFAULT 1,
    UNIQUE (menu_item_id, ingredient_id)
);
CREATE INDEX IF NOT EXISTS idx_recipes_menu ON recipes_test (menu_item_id);

CREATE TABLE IF NOT EXISTS ingredient_packs_test (
    id            SERIAL PRIMARY KEY,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    label         TEXT NOT NULL,
    base_qty      NUMERIC(16, 4) NOT NULL,
    price         NUMERIC(12, 2) NOT NULL,
    is_default    BOOLEAN NOT NULL DEFAULT FALSE,
    active        BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX IF NOT EXISTS idx_ingredient_packs_ing ON ingredient_packs_test (ingredient_id);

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

UPDATE ingredients_test i
   SET unit_cost = p.price / NULLIF(p.base_qty, 0)
  FROM ingredient_packs_test p
 WHERE p.ingredient_id = i.id AND p.is_default AND i.unit_cost IS NULL;

-- ─── Price & Cost History ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS menu_price_history_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    price          NUMERIC(10, 2) NOT NULL,
    cost           NUMERIC(10, 2),
    effective_from TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_menu_price_hist ON menu_price_history_test (menu_item_id, effective_from);

INSERT INTO menu_price_history_test (menu_item_id, price, cost, effective_from)
SELECT menu_item_id, price, cost, NULL FROM menu_prices_test m
WHERE NOT EXISTS (SELECT 1 FROM menu_price_history_test h WHERE h.menu_item_id = m.menu_item_id);

CREATE TABLE IF NOT EXISTS menu_cost_history_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    cost           NUMERIC(10, 2),
    effective_from TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_menu_cost_hist ON menu_cost_history_test (menu_item_id, effective_from);

INSERT INTO menu_cost_history_test (menu_item_id, cost, effective_from)
SELECT menu_item_id, cost, effective_from FROM menu_price_history_test p
WHERE NOT EXISTS (SELECT 1 FROM menu_cost_history_test c WHERE c.menu_item_id = p.menu_item_id);

INSERT INTO menu_cost_history_test (menu_item_id, cost, effective_from)
SELECT menu_item_id, cost, NULL FROM menu_prices_test m
WHERE NOT EXISTS (SELECT 1 FROM menu_cost_history_test c WHERE c.menu_item_id = m.menu_item_id);

CREATE TABLE IF NOT EXISTS digest_runs_test (
    id           BIGSERIAL PRIMARY KEY,
    run_date     DATE NOT NULL,
    kind         TEXT NOT NULL,
    scope        TEXT,
    triggered_by TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_digest_runs_date ON digest_runs_test (run_date, kind);

-- ─── Stock Ledger & Dynamic Inventory ──────────────────────────────────
CREATE TABLE IF NOT EXISTS stock_ledger_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ts            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delta         NUMERIC(16, 4) NOT NULL,
    kind          TEXT NOT NULL,
    ref           TEXT,
    note          TEXT,
    created_by    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stock_ledger_loc_ing_ts ON stock_ledger_test (location_id, ingredient_id, ts);
CREATE INDEX IF NOT EXISTS idx_stock_ledger_kind_ts    ON stock_ledger_test (kind, ts);
CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_ledger_sale ON stock_ledger_test (ref, ingredient_id) WHERE kind = 'sale';
CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_ledger_grn  ON stock_ledger_test (ref, ingredient_id) WHERE kind = 'grn';

CREATE TABLE IF NOT EXISTS stock_counts_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ts            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    counted_qty   NUMERIC(16, 4) NOT NULL,
    computed_qty  NUMERIC(16, 4) NOT NULL,
    variance      NUMERIC(16, 4) NOT NULL,
    created_by    TEXT,
    note          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stock_counts_loc_ing_ts ON stock_counts_test (location_id, ingredient_id, ts DESC);

INSERT INTO system_flags_test (key, value)
VALUES ('inventory_config', '{"waste_pct_default": 10, "rate_window_days": 7, "cover_days": 7, "safety_pct": 20, "lead_days": 1}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ─── Payout Rules & Flow Layout ────────────────────────────────────────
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
    effective_from DATE DEFAULT CURRENT_DATE,
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_payout_rule_lookup ON payout_rule (scope_type, scope_value, effective_from);

ALTER TABLE payout_rule ADD COLUMN IF NOT EXISTS created_by TEXT;
ALTER TABLE payout_rule ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE payout_rule ALTER COLUMN effective_from DROP NOT NULL;

CREATE TABLE IF NOT EXISTS cart_flow_layout (
    location_id  INTEGER PRIMARY KEY,
    layout_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_by   TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── ERP V2 Procurement & Warehouse ────────────────────────────────────
INSERT INTO system_flags_test (key, value)
VALUES ('erp_v2_enabled', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS procurements_test (
    id                      BIGSERIAL PRIMARY KEY,
    client_uuid             TEXT UNIQUE,
    franchise_id            INTEGER NOT NULL REFERENCES cart_users_test(id),
    cart_id                 INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    status                  TEXT NOT NULL DEFAULT 'SUGGESTED'
        CHECK (status IN ('SUGGESTED','PR_RAISED','PO_DISPATCHED','GRN_PARTIAL','GRN_CLOSED','CANCELLED')),
    requested_by            INTEGER REFERENCES cart_users_test(id),
    approved_by             INTEGER REFERENCES cart_users_test(id),
    dispatched_by           INTEGER REFERENCES cart_users_test(id),
    travel_cost_base        NUMERIC(14, 2) NOT NULL DEFAULT 0,
    travel_billing_strategy TEXT NOT NULL DEFAULT 'FULLY_FO'
        CHECK (travel_billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    ist_date                DATE NOT NULL,
    note                    TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_procurements_cart_date ON procurements_test (cart_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_procurements_status    ON procurements_test (status, ist_date DESC);

ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS approved_by_fo_at TIMESTAMPTZ;
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS dispatched_at TIMESTAMPTZ;
ALTER TABLE procurements_test ADD COLUMN IF NOT EXISTS received_at   TIMESTAMPTZ;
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

CREATE TABLE IF NOT EXISTS city_inventory_test (
    ingredient_id       INTEGER PRIMARY KEY REFERENCES ingredients_test(id) ON DELETE CASCADE,
    quantity_available  NUMERIC(16, 4) NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS city_inventory_ledger_test (
    id             BIGSERIAL PRIMARY KEY,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    delta          NUMERIC(16, 4) NOT NULL,
    kind           TEXT NOT NULL,
    ref            TEXT,
    logged_by      INTEGER REFERENCES cart_users_test(id),
    note           TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_city_inv_ledger_ing ON city_inventory_ledger_test (ingredient_id, created_at DESC);

ALTER TABLE city_inventory_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;
DO $$
BEGIN
    ALTER TABLE city_inventory_test DROP CONSTRAINT IF EXISTS city_inventory_test_pkey;
    ALTER TABLE city_inventory_test ADD PRIMARY KEY (ingredient_id, is_dev);
END $$;
ALTER TABLE city_inventory_ledger_test ADD COLUMN IF NOT EXISTS is_dev BOOLEAN NOT NULL DEFAULT FALSE;

-- ─── GRN Ledger (Moved before v_grn_billing_test) ──────────────────────
CREATE TABLE IF NOT EXISTS grn_ledger_test (
    id              BIGSERIAL PRIMARY KEY,
    client_uuid     TEXT,
    procurement_id  BIGINT NOT NULL REFERENCES procurements_test(id) ON DELETE CASCADE,
    cart_id         INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id   INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty_requested   NUMERIC(16, 4),
    qty_dispatched  NUMERIC(16, 4),
    qty_received    NUMERIC(16, 4),
    unit_cost_base  NUMERIC(14, 6) NOT NULL DEFAULT 0,
    tax_rate        NUMERIC(6, 4)  NOT NULL DEFAULT 0,
    tax_amount      NUMERIC(14, 4) NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','VERIFIED','MISMATCH')),
    device_ts       TIMESTAMPTZ,
    server_ts       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ist_date        DATE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_grn_cart_date ON grn_ledger_test (cart_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_grn_proc      ON grn_ledger_test (procurement_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_grn_proc_ingredient ON grn_ledger_test (procurement_id, ingredient_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_grn_client_uuid ON grn_ledger_test (client_uuid) WHERE client_uuid IS NOT NULL;

ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS qty_requested NUMERIC(16, 4);
ALTER TABLE grn_ledger_test ALTER COLUMN qty_dispatched DROP NOT NULL;
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS dispatch_reduction_reason TEXT;
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS pack_id INTEGER REFERENCES ingredient_packs_test(id);
ALTER TABLE grn_ledger_test ADD COLUMN IF NOT EXISTS added_at_dispatch BOOLEAN NOT NULL DEFAULT FALSE;

-- ─── Cashflow View: GRN billing ─────────────────────────────────────────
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
WHERE g.qty_received IS NOT NULL;

-- ─── Suspense, Franchise Ledger & Operational Expenses ─────────────────
CREATE TABLE IF NOT EXISTS inventory_suspense_ledger_test (
    id              BIGSERIAL PRIMARY KEY,
    grn_ledger_id   BIGINT NOT NULL REFERENCES grn_ledger_test(id) ON DELETE CASCADE,
    cart_id         INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id   INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    qty_missing     NUMERIC(16, 4) NOT NULL,
    status          TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN','SETTLED','WRITTEN_OFF')),
    opened_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_by     INTEGER REFERENCES cart_users_test(id),
    resolved_at     TIMESTAMPTZ,
    resolution_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_suspense_status ON inventory_suspense_ledger_test (status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_suspense_cart   ON inventory_suspense_ledger_test (cart_id, opened_at DESC);

CREATE TABLE IF NOT EXISTS franchise_ledger_test (
    id               BIGSERIAL PRIMARY KEY,
    franchise_id     INTEGER NOT NULL REFERENCES cart_users_test(id),
    cart_id          INTEGER REFERENCES locations_test(id) ON DELETE SET NULL,
    entry_type       TEXT NOT NULL
        CHECK (entry_type IN ('GRN_CREDIT','RETAIL_CREDIT','OPEX_DEBIT','EOM_GRN_DEBIT','EOM_PAYOUT')),
    ref_type         TEXT,
    ref_id           BIGINT,
    amount_base      NUMERIC(14, 2) NOT NULL DEFAULT 0,
    tax_rate         NUMERIC(6, 4)  NOT NULL DEFAULT 0,
    tax_amount       NUMERIC(14, 4) NOT NULL DEFAULT 0,
    billing_strategy TEXT NOT NULL DEFAULT 'FULLY_FO'
        CHECK (billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    items_json       JSONB,
    ist_date         DATE NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note             TEXT
);
CREATE INDEX IF NOT EXISTS idx_franchise_ledger_fr_date ON franchise_ledger_test (franchise_id, ist_date DESC);
CREATE INDEX IF NOT EXISTS idx_franchise_ledger_ref     ON franchise_ledger_test (ref_type, ref_id);

CREATE TABLE IF NOT EXISTS cart_operational_expenses_test (
    id               BIGSERIAL PRIMARY KEY,
    franchise_id     INTEGER NOT NULL REFERENCES cart_users_test(id),
    cart_id          INTEGER REFERENCES locations_test(id) ON DELETE SET NULL,
    expense_type     TEXT NOT NULL,
    amount           NUMERIC(14, 2) NOT NULL,
    billing_strategy TEXT NOT NULL DEFAULT 'SPLIT_50_50'
        CHECK (billing_strategy IN ('FULLY_HQ','FULLY_FO','SPLIT_50_50')),
    receipt_url      TEXT,
    incurred_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    logged_by        INTEGER REFERENCES cart_users_test(id),
    ist_date         DATE NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_opex_fr_date ON cart_operational_expenses_test (franchise_id, ist_date DESC);

ALTER TABLE cart_operational_expenses_test ADD COLUMN IF NOT EXISTS comment TEXT;
DO $$
BEGIN
    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_expense_type_check;
END $$;

ALTER TABLE cart_operational_expenses_test ADD COLUMN IF NOT EXISTS fo_share_pct NUMERIC(5, 2) NOT NULL DEFAULT 100;
DO $$
BEGIN
    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_fo_share_chk;
    ALTER TABLE cart_operational_expenses_test
        ADD CONSTRAINT cart_operational_expenses_test_fo_share_chk
        CHECK (fo_share_pct >= 0 AND fo_share_pct <= 100);
END $$;

DO $$
BEGIN
    ALTER TABLE procurements_test DROP CONSTRAINT IF EXISTS procurements_test_franchise_id_fkey;
    ALTER TABLE procurements_test
        ADD CONSTRAINT procurements_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);

    ALTER TABLE franchise_ledger_test DROP CONSTRAINT IF EXISTS franchise_ledger_test_franchise_id_fkey;
    ALTER TABLE franchise_ledger_test
        ADD CONSTRAINT franchise_ledger_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);

    ALTER TABLE cart_operational_expenses_test DROP CONSTRAINT IF EXISTS cart_operational_expenses_test_franchise_id_fkey;
    ALTER TABLE cart_operational_expenses_test
        ADD CONSTRAINT cart_operational_expenses_test_franchise_id_fkey
        FOREIGN KEY (franchise_id) REFERENCES cart_users_test(id);
END $$;

DROP TABLE IF EXISTS franchise_nodes_test CASCADE;

-- ─── PR Suggestions ────────────────────────────────────────────────────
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
CREATE UNIQUE INDEX IF NOT EXISTS uq_pr_suggestions_open ON pr_suggestions_test (cart_id, ingredient_id) WHERE state = 'OPEN';
CREATE INDEX IF NOT EXISTS idx_pr_suggestions_cart ON pr_suggestions_test (cart_id, last_notified_at DESC);

-- ─── Cashflow v2 Waterfall ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cf_snapshot (
    id               BIGSERIAL PRIMARY KEY,
    cart_id          INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    effective_from   DATE,
    label            TEXT,
    tax_recovery_pct NUMERIC(6, 3) NOT NULL DEFAULT 5,
    created_by       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cf_snapshot_cart ON cf_snapshot (cart_id, effective_from DESC NULLS LAST, id DESC);

CREATE TABLE IF NOT EXISTS cf_node (
    id             BIGSERIAL PRIMARY KEY,
    snapshot_id    BIGINT NOT NULL REFERENCES cf_snapshot(id) ON DELETE CASCADE,
    node_key       TEXT NOT NULL,
    kind           TEXT NOT NULL
        CHECK (kind IN ('net_sales','pool','stakeholder','expense','residual')),
    name           TEXT NOT NULL,
    ref_user_id    INTEGER REFERENCES cart_users_test(id),
    expense_source TEXT,
    x              NUMERIC(10, 2) NOT NULL DEFAULT 0,
    y              NUMERIC(10, 2) NOT NULL DEFAULT 0,
    UNIQUE (snapshot_id, node_key)
);

CREATE TABLE IF NOT EXISTS cf_wire (
    id             BIGSERIAL PRIMARY KEY,
    snapshot_id    BIGINT NOT NULL REFERENCES cf_snapshot(id) ON DELETE CASCADE,
    source_key     TEXT NOT NULL,
    target_key     TEXT NOT NULL,
    method         TEXT NOT NULL CHECK (method IN ('percent','fixed','remainder')),
    value          NUMERIC(16, 4),
    level          INTEGER NOT NULL DEFAULT 0,
    UNIQUE (snapshot_id, source_key, target_key)
);
CREATE INDEX IF NOT EXISTS idx_cf_wire_snap ON cf_wire (snapshot_id, level);

-- ─── Variance & Red-Flag Audit ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS variance_ack_test (
    cart_id       INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    ingredient_id INTEGER NOT NULL REFERENCES ingredients_test(id) ON DELETE CASCADE,
    ist_date      DATE NOT NULL,
    band          TEXT NOT NULL,
    variance_base NUMERIC(16, 4) NOT NULL,
    acked_by      INTEGER REFERENCES cart_users_test(id),
    acked_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note          TEXT,
    PRIMARY KEY (cart_id, ingredient_id, ist_date)
);
CREATE INDEX IF NOT EXISTS idx_variance_ack_date ON variance_ack_test (ist_date DESC);

-- ─── Menu Categories & Publications ────────────────────────────────────
CREATE TABLE IF NOT EXISTS menu_categories_test (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    color       TEXT,
    hidden      BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS menu_publications_test (
    location_id  INTEGER PRIMARY KEY REFERENCES locations_test(id),
    version      INTEGER NOT NULL DEFAULT 1,
    payload      JSONB NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT
);

CREATE SEQUENCE IF NOT EXISTS menu_pub_version_seq START 1000000;

-- ─── Custom Dashboard Roles ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS dashboard_roles_test (
    slug        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    modules     JSONB NOT NULL DEFAULT '{}',
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── Item Assignments & Closings ───────────────────────────────────────
CREATE TABLE IF NOT EXISTS cart_item_assignments_test (
    id            BIGSERIAL PRIMARY KEY,
    location_id   INTEGER NOT NULL REFERENCES locations_test(id),
    menu_item_id  TEXT NOT NULL,
    ist_date      DATE NOT NULL,
    qty           NUMERIC(12, 2) NOT NULL,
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

CREATE TABLE IF NOT EXISTS menu_cost_overrides_test (
    id             SERIAL PRIMARY KEY,
    menu_item_id   TEXT NOT NULL REFERENCES menu_prices_test(menu_item_id) ON DELETE CASCADE,
    location_id    INTEGER NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
    cost           NUMERIC(10, 2) NOT NULL,
    effective_from TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cost_override_item ON menu_cost_overrides_test (menu_item_id, location_id);

-- ─── PhonePe Dynamic QR Integration ────────────────────────────────────
CREATE TABLE IF NOT EXISTS payment_intents_test (
    id                BIGSERIAL PRIMARY KEY,
    merchant_txn_id   TEXT NOT NULL UNIQUE,
    order_id          TEXT NOT NULL,
    location_id       INTEGER NOT NULL REFERENCES locations_test(id),
    user_id           INTEGER REFERENCES cart_users_test(id) ON DELETE SET NULL,
    amount_paise      INTEGER NOT NULL CHECK (amount_paise > 0),
    provider          TEXT NOT NULL,
    env               TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'SUCCESS', 'FAILED', 'EXPIRED')),
    pos_outcome       TEXT
        CHECK (pos_outcome IN ('auto', 'cash', 'manual_qr', 'marked_paid', 'cancelled')),
    price_mismatch    BOOLEAN NOT NULL DEFAULT FALSE,
    price_note        TEXT,
    provider_txn_id   TEXT,
    instrument_type   TEXT,
    qr_data           TEXT,
    display_until     TIMESTAMPTZ NOT NULL,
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

CREATE TABLE IF NOT EXISTS payment_events_test (
    id                BIGSERIAL PRIMARY KEY,
    merchant_txn_id   TEXT,
    order_id          TEXT,
    location_id       INTEGER,
    kind              TEXT NOT NULL,
    detail            TEXT,
    payload           JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pay_events_txn ON payment_events_test (merchant_txn_id);
CREATE INDEX IF NOT EXISTS idx_pay_events_kind_date ON payment_events_test (kind, created_at);

INSERT INTO system_flags_test (key, value) VALUES ('phonepe_qr_location_ids', '[]'::jsonb)
ON CONFLICT (key) DO NOTHING;
INSERT INTO system_flags_test (key, value) VALUES (
    'phonepe_instruments',
    '{"upi": true, "credit_card": false, "debit_card": false, "wallet": false, "netbanking": false, "credit_line_upi": false}'::jsonb
) ON CONFLICT (key) DO NOTHING;
INSERT INTO system_flags_test (key, value) VALUES ('phonepe_api_base_url', '""'::jsonb)
ON CONFLICT (key) DO NOTHING;
INSERT INTO system_flags_test (key, value) VALUES ('phonepe_qr_wait_seconds', '120'::jsonb)
ON CONFLICT (key) DO NOTHING;


