-- ═══════════════════════════════════════════════════════════════════════
-- V2 ERP — Phase 1 test cleanup / rollback
-- Run with:  psql "<neon>" -f api/v2_erp_cleanup.sql
-- Removes everything Phase 1 created + any test residue in existing tables.
-- Safe to run multiple times (IF EXISTS everywhere). V1 data untouched.
-- ═══════════════════════════════════════════════════════════════════════

BEGIN;

-- 1. Delete GRN stock movements written into the EXISTING stock_ledger_test.
--    (Dropping the new tables would NOT remove these — they live in V1's table.)
DELETE FROM stock_ledger_test WHERE kind = 'grn';

-- 2. Drop the 5 new V2 tables (order matters: children before parents via CASCADE).
DROP TABLE IF EXISTS inventory_suspense_ledger_test CASCADE;
DROP TABLE IF EXISTS grn_ledger_test               CASCADE;
DROP TABLE IF EXISTS cart_operational_expenses_test CASCADE;
DROP TABLE IF EXISTS franchise_ledger_test         CASCADE;
DROP TABLE IF EXISTS procurements_test             CASCADE;

-- 3. Remove the feature flag row.
DELETE FROM system_flags_test WHERE key = 'erp_v2_enabled';

-- 4. (OPTIONAL) Drop the additive columns on existing tables for a pristine
--    rollback. Harmless to KEEP (default 0 / nullable, nothing reads them yet).
--    Uncomment if you want them gone:
-- ALTER TABLE orders_test         DROP COLUMN IF EXISTS tax_rate;
-- ALTER TABLE orders_test         DROP COLUMN IF EXISTS tax_amount;
-- ALTER TABLE inventory_days_test DROP COLUMN IF EXISTS os_source;
-- ALTER TABLE inventory_days_test DROP COLUMN IF EXISTS device_ts;

-- 5. (OPTIONAL) Delete the test inventory_manager account you created.
--    Replace the username; leaving it is harmless.
-- DELETE FROM cart_users_test WHERE role = 'inventory_manager' AND username = '<im_username>';

COMMIT;
