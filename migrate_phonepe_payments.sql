-- PhonePe dynamic QR — prod migration. Idempotent (safe to re-run).
-- RUN THIS ON NEON *BEFORE* DEPLOYING the payments backend: order sync writes
-- orders_test.payment_txn_id / upi_verification, so without these columns every
-- order sync would fail.
--   psql "<neon-conn>" -v ON_ERROR_STOP=1 -1 -f api/migrate_phonepe_payments.sql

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
