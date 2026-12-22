-- ════════════════════════════════════════════════════════════════════════════
-- Fillcoff POS: MASTER ADDITIONS
-- Run AFTER the client's main schema ("Fillcoff Pilot — Postgres schema", used unchanged).
--
-- Adds everything that was built on top of the main schema:
--   A. Dining tables + seatings (table section)
--   B. Server-driven UI (SDUI) tables
--   C. Starting SDUI screens (Settings, Report, 4-tab navigation)
--
-- Safe to run more than once (IF NOT EXISTS / ON CONFLICT / hash checks).
-- The backend also creates sections A and B by itself at startup, so this script
-- is for fresh databases and manual setup.
-- It contains NO test data and NO logins. Test data lives in 03_dummy_data.sql.
-- ════════════════════════════════════════════════════════════════════════════

-- ─── A. Dining tables + seatings (table section) ───────────────────────────
CREATE TABLE IF NOT EXISTS dining_tables_test (
    id          SERIAL PRIMARY KEY,
    location_id INTEGER NOT NULL,
    name        TEXT NOT NULL,
    capacity    INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 50),
    section     TEXT NOT NULL DEFAULT 'Main',
    sort        INTEGER NOT NULL DEFAULT 0,
    active      BOOLEAN NOT NULL DEFAULT TRUE,          -- waiter "delete table" = active FALSE
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dining_tables_name
    ON dining_tables_test (location_id, lower(name)) WHERE active;

CREATE TABLE IF NOT EXISTS table_seatings_test (
    id               SERIAL PRIMARY KEY,
    location_id      INTEGER NOT NULL,
    table_id         INTEGER NOT NULL REFERENCES dining_tables_test(id),
    guests           INTEGER NOT NULL CHECK (guests BETWEEN 1 AND 100),   -- app now always sends 1
    seated_by_id     INTEGER,
    seated_by_name   TEXT,
    client_id        TEXT,
    seated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_at      TIMESTAMPTZ,
    released_by_name TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_seating_per_table
    ON table_seatings_test (table_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_seatings_loc_open
    ON table_seatings_test (location_id) WHERE released_at IS NULL;

-- Bill held on the table until paid; "Clear table" (release) ends the seating
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS bill           JSONB;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS billed_at      TIMESTAMPTZ;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS billed_by_name TEXT;
ALTER TABLE table_seatings_test ADD COLUMN IF NOT EXISTS paid_at        TIMESTAMPTZ;

-- ─── B. Server-driven UI tables (client / role targeting included) ─────────
CREATE TABLE IF NOT EXISTS sdui_screens_test (
    id         TEXT PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9_]{1,40}$'),
    kind       TEXT NOT NULL DEFAULT 'screen' CHECK (kind IN ('screen', 'nav', 'theme')),
    title      TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Immutable: every save is a new version; publishing never edits a row here.
CREATE TABLE IF NOT EXISTS sdui_versions_test (
    screen_id         TEXT NOT NULL REFERENCES sdui_screens_test(id) ON DELETE CASCADE,
    version           INTEGER NOT NULL,
    tree              JSONB NOT NULL,
    tree_hash         TEXT NOT NULL,
    min_shell_version INTEGER NOT NULL DEFAULT 1,
    note              TEXT,
    created_by        TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (screen_id, version)
);

-- 'theme' kind (per-client colours/branding): re-assert the CHECK so databases created by
-- an older backend also accept it.
ALTER TABLE sdui_screens_test DROP CONSTRAINT IF EXISTS sdui_screens_test_kind_check;
ALTER TABLE sdui_screens_test ADD CONSTRAINT sdui_screens_test_kind_check
    CHECK (kind IN ('screen', 'nav', 'theme'));

-- Who is who for UI targeting. A location belongs to one client (tenant); a cart user has a ui_role.
-- Releases can target {clients:[..]} and/or {roles:[..]}; the most specific matching release wins.
CREATE TABLE IF NOT EXISTS sdui_client_locations_test (
    location_id INTEGER PRIMARY KEY,
    client_key  TEXT NOT NULL CHECK (client_key ~ '^[a-z][a-z0-9_]{1,30}$')
);
CREATE TABLE IF NOT EXISTS sdui_profiles_test (
    user_id    INTEGER PRIMARY KEY,
    client_key TEXT CHECK (client_key ~ '^[a-z][a-z0-9_]{1,30}$'),  -- overrides the location's client
    ui_role    TEXT CHECK (ui_role ~ '^[a-z][a-z0-9_]{1,30}$')
);

-- Append-only. For one cart, the newest ACTIVE release whose audience and rollout bucket
-- match wins. Rollback = deactivate; older releases resurface.
CREATE TABLE IF NOT EXISTS sdui_releases_test (
    id                 SERIAL PRIMARY KEY,
    screen_id          TEXT NOT NULL,
    version            INTEGER NOT NULL,
    audience           JSONB NOT NULL DEFAULT '{"all": true}',
    rollout_pct        INTEGER NOT NULL DEFAULT 100 CHECK (rollout_pct BETWEEN 1 AND 100),
    active             BOOLEAN NOT NULL DEFAULT TRUE,
    published_by       TEXT NOT NULL,
    published_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at     TIMESTAMPTZ,
    deactivated_reason TEXT,
    FOREIGN KEY (screen_id, version) REFERENCES sdui_versions_test(screen_id, version)
);
CREATE INDEX IF NOT EXISTS idx_sdui_releases_active
    ON sdui_releases_test (screen_id, id DESC) WHERE active;

-- What each cart reports it is running (dashboard "who has which version").
-- (No FK to any users table: the package runs on more than one backend.)
CREATE TABLE IF NOT EXISTS sdui_devices_test (
    user_id       INTEGER PRIMARY KEY,
    username      TEXT,
    scope_id      INTEGER,
    shell_version INTEGER,
    manifest_hash TEXT,
    screens       JSONB NOT NULL DEFAULT '{}',
    last_error    TEXT,
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Only matter if an older backend created sdui_devices_test first:
ALTER TABLE sdui_devices_test ADD COLUMN IF NOT EXISTS username TEXT;
ALTER TABLE sdui_devices_test ADD COLUMN IF NOT EXISTS scope_id INTEGER;
ALTER TABLE sdui_devices_test DROP CONSTRAINT IF EXISTS sdui_devices_test_user_id_fkey;

-- Render failures reported by shells; drives automatic rollback.
CREATE TABLE IF NOT EXISTS sdui_reports_test (
    id         BIGSERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    screen_id  TEXT NOT NULL,
    version    INTEGER NOT NULL,
    error      TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sdui_reports_screen
    ON sdui_reports_test (screen_id, version, created_at);

CREATE TABLE IF NOT EXISTS sdui_audit_test (
    id         BIGSERIAL PRIMARY KEY,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    screen_id  TEXT,
    version    INTEGER,
    detail     JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── C. Starting SDUI screens ──────────────────────────────────────────────
--   1. settings  : Settings screen (with Sign Out)
--   2. dashboard : the merged Today + Reports "Report" screen   (needs app shell v2)
--   3. app_nav   : 4 tabs, Today merged into Report              (needs app shell v2)
-- Version numbers are picked automatically (MAX+1); re-running does nothing once the same
-- tree is saved. Order matters: screens first, nav last (the nav points at them).
-- Any screen not published here falls back to the screens bundled inside the app.

-- ── settings
DO $do$
DECLARE v INTEGER;
BEGIN
  INSERT INTO sdui_screens_test (id, kind, title) VALUES ('settings', 'screen', 'Settings')
  ON CONFLICT (id) DO NOTHING;

  IF EXISTS (SELECT 1 FROM sdui_versions_test WHERE screen_id = 'settings' AND tree_hash = 'f55bafd6044acba46f5763b64eebeba2da03c53f3584c090c699f5b5d3c7b3d1') THEN
    RAISE NOTICE 'settings: this exact tree is already saved, skipping';
    RETURN;
  END IF;

  SELECT COALESCE(MAX(version), 0) + 1 INTO v FROM sdui_versions_test WHERE screen_id = 'settings';

  INSERT INTO sdui_versions_test (screen_id, version, tree, tree_hash, min_shell_version, note, created_by)
  VALUES ('settings', v, $json${"type":"scaffold","title":"Settings v2","body":{"type":"column","scroll":true,"padding":16,"children":[{"type":"text","value":"MENU","style":"section"},{"type":"card","children":[{"type":"list_tile","title":"Catalog","subtitle":"{{catalog.summary}}","on_tap":{"type":"navigate","to":"catalog"}},{"type":"list_tile","title":"Taxes & discounts","subtitle":"CGST, SGST, custom charges","on_tap":{"type":"navigate","to":"taxes","sheet":true}}]},{"type":"text","value":"SHOP","style":"section"},{"type":"card","children":[{"type":"list_tile","title":"Shop details","subtitle":"Name, address, phone, GSTIN on receipts","on_tap":{"type":"navigate","to":"shop","sheet":true}},{"type":"list_tile","title":"Payments","subtitle":"UPI ID for the QR shown at checkout","on_tap":{"type":"navigate","to":"payments","sheet":true}},{"type":"list_tile","title":"Printer","subtitle":"Pair a Bluetooth or USB thermal printer","on_tap":{"type":"navigate","to":"printer"}},{"type":"list_tile","title":"Appearance","subtitle":"Theme, text size","on_tap":{"type":"navigate","to":"appearance","sheet":true}}]},{"type":"text","value":"DATA","style":"section"},{"type":"card","children":[{"type":"list_tile","title":"Export catalog","subtitle":"Save a JSON file you can load onto another device","on_tap":{"type":"run","name":"export_catalog","confirm":false}},{"type":"list_tile","title":"Import catalog","subtitle":"Load a catalog from a JSON file","on_tap":{"type":"run","name":"import_catalog","confirm":false}},{"type":"list_tile","title":"Restore last backup","subtitle":"Auto-saved {{backup.label}}","on_tap":{"type":"run","name":"restore_backup","confirm":false}}]},{"type":"text","value":"ACCOUNT","style":"section"},{"type":"card","children":[{"type":"list_tile","title":"Sign Out","subtitle":"Sign out of this POS terminal","tone":"danger","on_tap":{"type":"run","name":"logout","confirm":true}}]},{"type":"text","value":"ABOUT","style":"section"},{"type":"card","children":[{"type":"list_tile","title":"Version","value":"{{app.version}}"},{"type":"list_tile","title":"App ID","value":"{{app.id}}"},{"type":"list_tile","title":"Mode","value":"{{app.mode}}"},{"type":"list_tile","title":"Orders stored","value":"{{orders.count}}"}]},{"type":"spacer","height":8},{"type":"card","children":[{"type":"list_tile","title":"Reset orders","subtitle":"Deletes all sales history on this device — catalog is untouched","on_tap":{"type":"run","name":"reset_orders","confirm":true}},{"type":"list_tile","title":"Reset catalog","subtitle":"Deletes every category and item — orders are untouched","on_tap":{"type":"run","name":"reset_catalog","confirm":true}},{"type":"list_tile","title":"Reset all data","subtitle":"Deletes the catalog and every order on this device","on_tap":{"type":"run","name":"reset_all_data","confirm":true},"tone":"danger"}]},{"type":"text","value":"Powered by stackfusionlabs","style":"caption","align":"center"}]}}$json$::jsonb, 'f55bafd6044acba46f5763b64eebeba2da03c53f3584c090c699f5b5d3c7b3d1', 1, 'Sign Out restored, title marker v2', 'manual-sql');

  INSERT INTO sdui_releases_test (screen_id, version, audience, rollout_pct, published_by)
  VALUES ('settings', v, '{"all": true}'::jsonb, 100, 'manual-sql');

  INSERT INTO sdui_audit_test (actor, action, screen_id, version, detail) VALUES
    ('manual-sql', 'save',    'settings', v, '{"min_shell_version": 1}'::jsonb),
    ('manual-sql', 'publish', 'settings', v, '{"audience": {"all": true}, "rollout_pct": 100}'::jsonb);
  RAISE NOTICE 'settings: published as version %', v;
END
$do$;

-- ── dashboard: merged Today + Reports into one Report screen
DO $do$
DECLARE v INTEGER;
BEGIN
  INSERT INTO sdui_screens_test (id, kind, title) VALUES ('dashboard', 'screen', 'Report')
  ON CONFLICT (id) DO NOTHING;

  IF EXISTS (SELECT 1 FROM sdui_versions_test WHERE screen_id = 'dashboard' AND tree_hash = 'a708cde6463972f410b4b6568b4ac040cbdc000ed6fa65655594efbbd89fd869') THEN
    RAISE NOTICE 'dashboard: this exact tree is already saved, skipping';
    RETURN;
  END IF;

  SELECT COALESCE(MAX(version), 0) + 1 INTO v FROM sdui_versions_test WHERE screen_id = 'dashboard';

  INSERT INTO sdui_versions_test (screen_id, version, tree, tree_hash, min_shell_version, note, created_by)
  VALUES ('dashboard', v, $json${"type":"report_page"}$json$::jsonb, 'a708cde6463972f410b4b6568b4ac040cbdc000ed6fa65655594efbbd89fd869', 2, 'Merged Today + Reports into one Report screen', 'manual-sql');

  INSERT INTO sdui_releases_test (screen_id, version, audience, rollout_pct, published_by)
  VALUES ('dashboard', v, '{"all": true}'::jsonb, 100, 'manual-sql');

  INSERT INTO sdui_audit_test (actor, action, screen_id, version, detail) VALUES
    ('manual-sql', 'save',    'dashboard', v, '{"min_shell_version": 2}'::jsonb),
    ('manual-sql', 'publish', 'dashboard', v, '{"audience": {"all": true}, "rollout_pct": 100}'::jsonb);
  RAISE NOTICE 'dashboard: published as version %', v;
END
$do$;

-- ── app_nav: 4 tabs, Today merged into Report
DO $do$
DECLARE v INTEGER;
BEGIN
  INSERT INTO sdui_screens_test (id, kind, title) VALUES ('app_nav', 'nav', 'App navigation')
  ON CONFLICT (id) DO NOTHING;

  IF EXISTS (SELECT 1 FROM sdui_versions_test WHERE screen_id = 'app_nav' AND tree_hash = '3639e64308cc113cd20871a9f50ff7315e49b13fdeb5ff6b9000905548aabc68') THEN
    RAISE NOTICE 'app_nav: this exact tree is already saved, skipping';
    RETURN;
  END IF;

  SELECT COALESCE(MAX(version), 0) + 1 INTO v FROM sdui_versions_test WHERE screen_id = 'app_nav';

  INSERT INTO sdui_versions_test (screen_id, version, tree, tree_hash, min_shell_version, note, created_by)
  VALUES ('app_nav', v, $json${"initial":"order","tabs":[{"route":"order","screen":"order","label":"POS","icon":"point_of_sale"},{"route":"inventory","screen":"inventory","label":"Inv","icon":"inventory_2"},{"route":"dashboard","screen":"dashboard","label":"Report","icon":"bar_chart"},{"route":"settings","screen":"settings","label":"Settings","icon":"settings"}]}$json$::jsonb, '3639e64308cc113cd20871a9f50ff7315e49b13fdeb5ff6b9000905548aabc68', 2, '4 tabs: Today merged into Report', 'manual-sql');

  INSERT INTO sdui_releases_test (screen_id, version, audience, rollout_pct, published_by)
  VALUES ('app_nav', v, '{"all": true}'::jsonb, 100, 'manual-sql');

  INSERT INTO sdui_audit_test (actor, action, screen_id, version, detail) VALUES
    ('manual-sql', 'save',    'app_nav', v, '{"min_shell_version": 2}'::jsonb),
    ('manual-sql', 'publish', 'app_nav', v, '{"audience": {"all": true}, "rollout_pct": 100}'::jsonb);
  RAISE NOTICE 'app_nav: published as version %', v;
END
$do$;

-- Check (read-only): three active releases expected.
SELECT r.screen_id, r.version, v.min_shell_version, r.active, r.published_at
  FROM sdui_releases_test r JOIN sdui_versions_test v USING (screen_id, version)
 WHERE r.screen_id IN ('settings','dashboard','app_nav') ORDER BY r.id DESC LIMIT 6;

-- ─── OPTIONAL (commented out): per-client / per-role UI ────────────────────
-- Map a location to a client and give a user a UI role, then publish releases with
-- audience {"clients":["acme"],"roles":["cashier"]} from the dashboard API.
-- INSERT INTO sdui_client_locations_test (location_id, client_key)
--   SELECT location_id, 'acme' FROM cart_users_test WHERE username = '<cart username>'
--   ON CONFLICT (location_id) DO UPDATE SET client_key = EXCLUDED.client_key;
-- INSERT INTO sdui_profiles_test (user_id, ui_role)
--   SELECT id, 'cashier' FROM cart_users_test WHERE username = '<cart username>'
--   ON CONFLICT (user_id) DO UPDATE SET ui_role = EXCLUDED.ui_role;

-- ─── REMINDER before going live ────────────────────────────────────────────
-- The client's main schema seeds default logins with known passwords (the cart login and
-- the admin 'ss78'). Before real use:
--   * set ADMIN78_PASSWORD in the backend .env (the admin password is rotated at next start), and
--   * change or deactivate the seeded cart login, e.g.
--     UPDATE cart_users_test SET password_hash = crypt('<new password>', gen_salt('bf'))
--      WHERE username = '<cart username>';