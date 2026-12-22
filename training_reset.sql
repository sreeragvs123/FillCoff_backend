-- ============================================================================
-- TRAINING DATA RESET — prod (2026-08-25)
-- Wipes transactional / training data across ALL locations. KEEPS all master
-- data: items, packaging, costs, recipes, ingredients, locations, users,
-- system flags, cloud menu, cashflow board config, logs — AND all staff /
-- attendance / payroll data.
--
-- Also wiped (per owner): offers (discounts_test) + cart renewal ledger
-- (cart_ledger_test). Warehouse balances (city_inventory_test) reset to 0.
--
-- RUN ORDER:
--   1. Run STEP 1 (read-only) and eyeball the counts.
--   2. Run STEP 2 (BEGIN ... deletes ... post-counts). Review the "remaining"
--      counts (all should be 0 / warehouse summed to 0).
--   3. If happy:  COMMIT;      If anything looks wrong:  ROLLBACK;
--
-- ⚠ DEVICE CACHES: clearing server rows does NOT clear the Dexie data on the
--   training cart tablets. Clear app data / re-login on every device used in
--   training, or their unsynced rows will re-sync and repopulate the DB.
-- ============================================================================


-- ─── STEP 1 · PREVIEW (read-only) ───────────────────────────────────────────
SELECT 'orders_test'                     AS table, COUNT(*) FROM orders_test
UNION ALL SELECT 'inventory_days_test',            COUNT(*) FROM inventory_days_test
UNION ALL SELECT 'stock_counts_test',              COUNT(*) FROM stock_counts_test
UNION ALL SELECT 'stock_ledger_test',              COUNT(*) FROM stock_ledger_test
UNION ALL SELECT 'procurements_test',              COUNT(*) FROM procurements_test
UNION ALL SELECT 'grn_ledger_test',                COUNT(*) FROM grn_ledger_test
UNION ALL SELECT 'inventory_suspense_ledger_test', COUNT(*) FROM inventory_suspense_ledger_test
UNION ALL SELECT 'cart_operational_expenses_test', COUNT(*) FROM cart_operational_expenses_test
UNION ALL SELECT 'franchise_ledger_test',          COUNT(*) FROM franchise_ledger_test
UNION ALL SELECT 'pr_suggestions_test',            COUNT(*) FROM pr_suggestions_test
UNION ALL SELECT 'variance_ack_test',              COUNT(*) FROM variance_ack_test
UNION ALL SELECT 'city_inventory_ledger_test',     COUNT(*) FROM city_inventory_ledger_test
UNION ALL SELECT 'city_inventory_test (nonzero)',  COUNT(*) FROM city_inventory_test WHERE quantity_available <> 0
UNION ALL SELECT 'discounts_test',                 COUNT(*) FROM discounts_test
UNION ALL SELECT 'cart_ledger_test',               COUNT(*) FROM cart_ledger_test
ORDER BY 1;


-- ─── STEP 2 · DELETE (atomic — review, then COMMIT/ROLLBACK) ─────────────────
BEGIN;

-- Procurement chain: children first (procurements CASCADEs, but explicit is safer).
DELETE FROM inventory_suspense_ledger_test;
DELETE FROM grn_ledger_test;
DELETE FROM procurements_test;

-- Stock movements + counts + variance acks.
DELETE FROM stock_ledger_test;
DELETE FROM stock_counts_test;
DELETE FROM variance_ack_test;
DELETE FROM pr_suggestions_test;

-- Warehouse (IM): clear ledger, reset current balances to zero.
DELETE FROM city_inventory_ledger_test;
UPDATE city_inventory_test SET quantity_available = 0, updated_at = NOW();

-- Expenses + franchise billing ledger.
DELETE FROM cart_operational_expenses_test;
DELETE FROM franchise_ledger_test;

-- Cart opening/closing stock days + sales.
DELETE FROM inventory_days_test;
DELETE FROM orders_test;

-- Also wiped per owner: offers + cart renewal ledger.
DELETE FROM discounts_test;
DELETE FROM cart_ledger_test;

-- Verify (every count should be 0).
SELECT 'orders_test'                     AS table, COUNT(*) FROM orders_test
UNION ALL SELECT 'inventory_days_test',            COUNT(*) FROM inventory_days_test
UNION ALL SELECT 'stock_counts_test',              COUNT(*) FROM stock_counts_test
UNION ALL SELECT 'stock_ledger_test',              COUNT(*) FROM stock_ledger_test
UNION ALL SELECT 'procurements_test',              COUNT(*) FROM procurements_test
UNION ALL SELECT 'grn_ledger_test',                COUNT(*) FROM grn_ledger_test
UNION ALL SELECT 'inventory_suspense_ledger_test', COUNT(*) FROM inventory_suspense_ledger_test
UNION ALL SELECT 'cart_operational_expenses_test', COUNT(*) FROM cart_operational_expenses_test
UNION ALL SELECT 'franchise_ledger_test',          COUNT(*) FROM franchise_ledger_test
UNION ALL SELECT 'pr_suggestions_test',            COUNT(*) FROM pr_suggestions_test
UNION ALL SELECT 'variance_ack_test',              COUNT(*) FROM variance_ack_test
UNION ALL SELECT 'city_inventory_ledger_test',     COUNT(*) FROM city_inventory_ledger_test
UNION ALL SELECT 'city_inventory_test (nonzero)',  COUNT(*) FROM city_inventory_test WHERE quantity_available <> 0
UNION ALL SELECT 'discounts_test',                 COUNT(*) FROM discounts_test
UNION ALL SELECT 'cart_ledger_test',               COUNT(*) FROM cart_ledger_test
ORDER BY 1;

-- If the counts above are all 0 and nothing else looks wrong:
--   COMMIT;
-- Otherwise:
--   ROLLBACK;
