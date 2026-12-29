-- Server-driven UI tables. Idempotent; run at startup. _test suffix follows the
-- project convention (tables are promoted by renaming).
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

-- Append-only. For one cart, the newest ACTIVE release whose audience and
-- rollout bucket match wins. Rollback = deactivate; older releases resurface.
-- 'theme' kind (per-client colours/branding) was added later: widen the CHECK on existing DBs.
ALTER TABLE sdui_screens_test DROP CONSTRAINT IF EXISTS sdui_screens_test_kind_check;
ALTER TABLE sdui_screens_test ADD CONSTRAINT sdui_screens_test_kind_check CHECK (kind IN ('screen', 'nav', 'theme'));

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

-- (No FK to any users table: the package runs on more than one backend.)
-- What each cart reports it is running (dashboard "who has which version").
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

-- Empty terminal_id represents older clients that do not send an installation ID.
CREATE TABLE IF NOT EXISTS sdui_terminals_test (
    user_id INTEGER NOT NULL,
    terminal_id TEXT NOT NULL,
    scope_id INTEGER,
    shell_version INTEGER NOT NULL,
    manifest_hash TEXT,
    screens JSONB NOT NULL DEFAULT '{}',
    last_error TEXT,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    acknowledged_at TIMESTAMPTZ,
    PRIMARY KEY(user_id, terminal_id)
);
ALTER TABLE sdui_reports_test ADD COLUMN IF NOT EXISTS terminal_id TEXT;
ALTER TABLE sdui_reports_test ADD COLUMN IF NOT EXISTS environment TEXT;
CREATE INDEX IF NOT EXISTS idx_sdui_report_env ON sdui_reports_test(environment, id DESC);

-- Studio code update telemetry. A push request is distinct from an installation report.
ALTER TABLE sdui_terminals_test
    ADD COLUMN IF NOT EXISTS code_release TEXT,
    ADD COLUMN IF NOT EXISTS running_patch TEXT,
    ADD COLUMN IF NOT EXISTS pending_patch INTEGER,
    ADD COLUMN IF NOT EXISTS code_phase TEXT,
    ADD COLUMN IF NOT EXISTS code_platform TEXT,
    ADD COLUMN IF NOT EXISTS code_reported_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS code_requested_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS code_result TEXT;

CREATE TABLE IF NOT EXISTS studio_settings_test (
    environment TEXT PRIMARY KEY CHECK (environment IN ('development','demo','production')),
    stale_hours INTEGER NOT NULL DEFAULT 24 CHECK (stale_hours BETWEEN 1 AND 720),
    checks_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    revision INTEGER NOT NULL DEFAULT 0
);
