-- DESTRUCTIVE, IRREVERSIBLE — permanently deletes Bangalore + Vizag and ALL their data.
-- Atomic: wrapped in a transaction, so any error rolls the whole thing back.
-- Run: psql "<conn>" -f api/cleanup_delete.sql
BEGIN;

-- 1. cart sessions for those carts (no cascade)            -- expect DELETE 14
DELETE FROM cart_sessions_test
WHERE user_id IN (
  SELECT id FROM cart_users_test
  WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'))
);

-- 2. orders                                                -- expect DELETE 308
DELETE FROM orders_test
WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'));

-- 3. inventory days                                        -- expect DELETE 3
DELETE FROM inventory_days_test
WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'));

-- 4. monthly rollup (no FK)                                -- expect DELETE 0
DELETE FROM orders_monthly_rollup_test
WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'));

-- 5. api logs for those carts (audit trail)                -- expect DELETE 100
--    delete this statement if you want to KEEP the audit logs
DELETE FROM api_logs_test
WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'));

-- 6. cart users (cascades cart_fcm_tokens)                 -- expect DELETE 2
DELETE FROM cart_users_test
WHERE location_id IN (SELECT id FROM locations_test WHERE city IN ('Vizag','Bangalore'));

-- 7. locations (cascades dashboard_user_scope)             -- expect DELETE 2
DELETE FROM locations_test
WHERE city IN ('Vizag','Bangalore');

COMMIT;
