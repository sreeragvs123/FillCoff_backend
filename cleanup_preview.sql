-- PREVIEW ONLY — no deletes. Bangalore + Vizag removal footprint.
-- Run:  psql "<conn>" -f api/cleanup_preview.sql

-- Query 1 — the rows that will be removed (locations + their cart logins)
SELECT l.id AS location_id, l.name, l.state, l.city, l.area,
       u.id AS cart_user_id, u.username AS cart_username, u.role, u.active
FROM locations_test l
LEFT JOIN cart_users_test u ON u.location_id = l.id
WHERE l.city IN ('Vizag', 'Bangalore')
ORDER BY l.city;

-- Query 2 — full deletion footprint (counts; orders counted, not listed)
WITH targets AS (
  SELECT id FROM locations_test WHERE city IN ('Vizag', 'Bangalore')
),
target_users AS (
  SELECT id FROM cart_users_test WHERE location_id IN (SELECT id FROM targets)
)
SELECT
  (SELECT count(*) FROM targets)                                                                  AS locations,
  (SELECT count(*) FROM target_users)                                                             AS cart_users,
  (SELECT count(*) FROM cart_sessions_test        WHERE user_id     IN (SELECT id FROM target_users)) AS cart_sessions,
  (SELECT count(*) FROM cart_fcm_tokens_test      WHERE user_id     IN (SELECT id FROM target_users)) AS fcm_tokens,
  (SELECT count(*) FROM dashboard_user_scope_test WHERE location_id IN (SELECT id FROM targets))      AS scope_rows,
  (SELECT count(*) FROM orders_test               WHERE location_id IN (SELECT id FROM targets))      AS orders,
  (SELECT count(*) FROM inventory_days_test       WHERE location_id IN (SELECT id FROM targets))      AS inventory_days,
  (SELECT count(*) FROM orders_monthly_rollup_test WHERE location_id IN (SELECT id FROM targets))     AS rollup_rows,
  (SELECT count(*) FROM api_logs_test             WHERE location_id IN (SELECT id FROM targets))      AS api_log_rows;
