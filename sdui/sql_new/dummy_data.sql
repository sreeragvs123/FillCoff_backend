-- ════════════════════════════════════════════════════════════════════════════
-- Fillcoff POS: DUMMY DATA for testing (Inventory / Today / Reports / Tables)
-- *** TEST ONLY. Never run this on the client's database. ***
-- Run AFTER 01 (main schema) and 02 (master additions). The backend need not have started.
-- Target cart: 'bannimantap' (seeded by the main schema, is_dev = FALSE realm).
-- Safe to re-run: every block is guarded (ON CONFLICT / NOT EXISTS).
-- Run it in one go:  psql "<conn>" -v ON_ERROR_STOP=1 -f 03_dummy_data.sql
-- Adds a test-only login 'fo_demo' (franchise owner) with a known password.
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─── 0. Switch the V2 ERP surface ON ───────────────────────────────────────
-- Without this EVERY /v1/cart/inventory* and /v1/cart/procurement* call returns
-- 403 "V2 ERP is not enabled", so the Inventory tab shows an error.
UPDATE system_flags_test SET value = 'true'::jsonb, updated_at = NOW()
 WHERE key = 'erp_v2_enabled';

-- ─── 1. Ingredients (same list as SEED_INGREDIENTS in main.py) ─────────────
INSERT INTO ingredients_test (name, stock_unit, stock_key, code, active, category, purchase_unit, pack_size, is_dev)
VALUES
  ('Instant Coffee',          'g',    'instant_coffee',   'instant_coffee',   TRUE, 'consumable', 'kg',   1000, FALSE),
  ('Milk',                    'mL',   'milk',             'milk',             TRUE, 'consumable', 'L',    1000, FALSE),
  ('Ice',                     'g',    'ice',              'ice',              TRUE, 'consumable', 'kg',   1000, FALSE),
  ('Sugar Syrup',             'mL',   'sugar_syrup',      'sugar_syrup',      TRUE, 'consumable', 'L',    1000, FALSE),
  ('Vanilla Syrup',           'mL',   'vanilla_syrup',    'vanilla_syrup',    TRUE, 'consumable', 'L',    1000, FALSE),
  ('Hazelnut Syrup',          'mL',   'hazelnut_syrup',   'hazelnut_syrup',   TRUE, 'consumable', 'L',    1000, FALSE),
  ('Chocolate Syrup',         'mL',   'chocolate_syrup',  'chocolate_syrup',  TRUE, 'consumable', 'L',    1000, FALSE),
  ('Condensed Milk',          'mL',   'condensed_milk',   'condensed_milk',   TRUE, 'consumable', 'L',    1000, FALSE),
  ('Cinnamon Powder',         'g',    'cinnamon_powder',  'cinnamon_powder',  TRUE, 'consumable', 'kg',   1000, FALSE),
  ('Orange Juice',            'mL',   'orange_juice',     'orange_juice',     TRUE, 'consumable', 'L',    1000, FALSE),
  ('Coconut Water',           'mL',   'coconut_water',    'coconut_water',    TRUE, 'consumable', 'L',    1000, FALSE),
  ('Filter Coffee Decoction', 'mL',   'filter_decoction', 'filter_decoction', TRUE, 'consumable', 'L',    1000, FALSE),
  ('Big Cup',                 'pcs',  'cup_big',          'cup_big',          TRUE, 'packaging',  'pack', 1,    FALSE),
  ('Small Cup',               'pcs',  'cup_small',        'cup_small',        TRUE, 'packaging',  'pack', 1,    FALSE),
  ('Straw',                   'pcs',  'straw',            'straw',            TRUE, 'packaging',  'pack', 1,    FALSE),
  ('Tissue',                  'pcs',  'tissue',           'tissue',           TRUE, 'packaging',  'pack', 1,    FALSE),
  ('Gloves',                  'pair', 'gloves',           'gloves',           TRUE, 'packaging',  'box',  1,    FALSE),
  ('Dessert Box',             'pcs',  'dessert_box',      'dessert_box',      TRUE, 'packaging',  'pack', 1,    FALSE)
ON CONFLICT (name) DO NOTHING;

-- ─── 2. Packs (the main schema only seeds packs for ingredients that already
--        existed, so on an empty database there were none) ───────────────────
INSERT INTO ingredient_packs_test (ingredient_id, label, base_qty, price, is_default, active)
SELECT i.id, s.label, s.base_qty, s.price, TRUE, TRUE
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
      ('cinnamon_powder',  '50 g',          50.0,  250.0),
      -- dummy packaging packs (prices are made up)
      ('cup_big',          '50 pcs sleeve', 50.0,  300.0),
      ('cup_small',        '50 pcs sleeve', 50.0,  220.0),
      ('straw',            '100 pcs pack', 100.0,   80.0),
      ('tissue',           '100 pcs pack', 100.0,   60.0),
      ('gloves',           '100 pair box', 100.0,  250.0),
      ('dessert_box',      '25 pcs pack',   25.0,  175.0)
  ) AS s(stock_key, label, base_qty, price) ON s.stock_key = i.stock_key
 WHERE i.is_dev = FALSE
   AND NOT EXISTS (SELECT 1 FROM ingredient_packs_test p WHERE p.ingredient_id = i.id);

UPDATE ingredients_test i
   SET unit_cost = p.price / NULLIF(p.base_qty, 0)
  FROM ingredient_packs_test p
 WHERE p.ingredient_id = i.id AND p.is_default AND i.unit_cost IS NULL;

-- ─── 3. Recipes (dummy quantities; recipe unit == stock unit, factor 1) ────
-- Needed so a synced order decrements stock via _decrement_stock_for_order.
INSERT INTO recipes_test (menu_item_id, ingredient_id, qty, recipe_unit, to_stock_factor)
SELECT r.menu_item_id, i.id, r.qty, i.stock_unit, 1
  FROM (VALUES
      ('h1',  'instant_coffee',   4),   ('h1',  'milk',            120), ('h1',  'sugar_syrup',  10), ('h1',  'cup_small', 1),
      ('i1',  'instant_coffee',   5),   ('i1',  'milk',            150), ('i1',  'ice',         120), ('i1',  'sugar_syrup', 15),
      ('i1',  'cup_big',          1),   ('i1',  'straw',             1),
      ('s1',  'orange_juice',   150),   ('s1',  'instant_coffee',    4), ('s1',  'ice',         100), ('s1',  'cup_big',      1), ('s1', 'straw', 1),
      ('s2',  'instant_coffee',   5),   ('s2',  'condensed_milk',   40), ('s2',  'ice',         120), ('s2',  'cup_big',      1), ('s2', 'straw', 1),
      ('h0',  'filter_decoction',60),   ('h0',  'milk',             90), ('h0',  'cup_small',     1),
      ('d1',  'dessert_box',      1)
  ) AS r(menu_item_id, stock_key, qty)
  JOIN ingredients_test i ON i.stock_key = r.stock_key AND i.is_dev = FALSE
  JOIN menu_prices_test m ON m.menu_item_id = r.menu_item_id
ON CONFLICT (menu_item_id, ingredient_id) DO NOTHING;

-- ─── 4. Franchise owner for bannimantap (TEST login: fo_demo) ───────────────
-- POST /v1/cart/procurement/raise fails with "This cart has no franchise owner
-- mapped" unless a franchise_owner/cart_owner row exists in dashboard_user_scope_test.
INSERT INTO cart_users_test (username, password_hash, location_id, role)
VALUES ('fo_demo', crypt('fo_demo@123', gen_salt('bf')), NULL, 'franchise_owner')
ON CONFLICT (username) DO NOTHING;

INSERT INTO dashboard_user_scope_test (user_id, location_id)
SELECT f.id, c.location_id
  FROM cart_users_test f, cart_users_test c
 WHERE f.username = 'fo_demo' AND c.username = 'bannimantap' AND c.location_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- ─── 5. Yesterday's closing stock → becomes today's "Opening" ──────────────
-- inventory_days_test.items is  { "<ingredient_id>": {"closing": <base units>} }
INSERT INTO inventory_days_test (location_id, date, items, updated_at, os_source)
SELECT u.location_id,
       ((NOW() AT TIME ZONE 'Asia/Kolkata')::date - 1),
       jsonb_object_agg(i.id::text, jsonb_build_object('closing', s.qty)),
       NOW(), 'prior_cs'
  FROM cart_users_test u
  JOIN (VALUES
      ('instant_coffee',  900),  ('milk',            8000), ('ice',             6000),
      ('sugar_syrup',    1500),  ('vanilla_syrup',   1200), ('hazelnut_syrup',  1000),
      ('chocolate_syrup', 900),  ('condensed_milk',   760), ('cinnamon_powder',  120),
      ('orange_juice',   3000),  ('coconut_water',   2000), ('filter_decoction',2500),
      ('cup_big',         120),  ('cup_small',        150), ('straw',            200),
      ('tissue',          300),  ('gloves',            40), ('dessert_box',       30)
  ) AS s(stock_key, qty) ON TRUE
  JOIN ingredients_test i ON i.stock_key = s.stock_key AND i.is_dev = FALSE
 WHERE u.username = 'bannimantap' AND u.location_id IS NOT NULL
 GROUP BY u.location_id
ON CONFLICT (location_id, date) DO NOTHING;

-- ─── 6. One dispatched delivery waiting for the cart to sign the GRN ───────
INSERT INTO procurements_test
    (client_uuid, franchise_id, cart_id, status, requested_by, ist_date, note, dispatched_at)
SELECT 'demo-po-001', fo.id, c.location_id, 'PO_DISPATCHED', c.id,
       (NOW() AT TIME ZONE 'Asia/Kolkata')::date, 'Dummy dispatched delivery', NOW()
  FROM cart_users_test fo, cart_users_test c
 WHERE fo.username = 'fo_demo' AND c.username = 'bannimantap' AND c.location_id IS NOT NULL
ON CONFLICT (client_uuid) DO NOTHING;

INSERT INTO grn_ledger_test
    (procurement_id, cart_id, ingredient_id, qty_requested, qty_dispatched, unit_cost_base, status, ist_date, pack_id)
SELECT p.id, p.cart_id, i.id, d.req, d.disp, COALESCE(i.unit_cost, 0), 'PENDING', p.ist_date,
       (SELECT pk.id FROM ingredient_packs_test pk WHERE pk.ingredient_id = i.id AND pk.is_default LIMIT 1)
  FROM procurements_test p
  JOIN (VALUES ('milk', 12000, 12000), ('instant_coffee', 2000, 2000), ('ice', 10000, 8000)) AS d(stock_key, req, disp) ON TRUE
  JOIN ingredients_test i ON i.stock_key = d.stock_key AND i.is_dev = FALSE
 WHERE p.client_uuid = 'demo-po-001'
ON CONFLICT (procurement_id, ingredient_id) DO NOTHING;

-- ─── 7. Orders for Today / Reports (server side) ───────────────────────────
-- NOTE: the Flutter Today & Reports tabs read the PHONE'S local SQLite, not this
-- table. These rows feed the web dashboard / /v1/orders / sales summary.
WITH loc AS (SELECT location_id AS id FROM cart_users_test WHERE username = 'bannimantap' AND location_id IS NOT NULL),
d(oid, day_off, hh, mm, items, subtotal, disc, total, pm, cash, upi) AS (VALUES
  ('demo-o-001', 0,  9, 10, '[{"menu_item_id":"h1","name":"Classic Hot","price":49,"qty":2}]'::jsonb,                                              98,   0,  98.00, 'cash',  98.00,  0.00),
  ('demo-o-002', 0,  9, 42, '[{"menu_item_id":"i1","name":"Classic Iced","price":89,"qty":1},{"menu_item_id":"d1","name":"Bomboloni","price":89,"qty":1}]'::jsonb, 178, 0, 178.00, 'upi',   0.00, 178.00),
  ('demo-o-003', 0, 10, 15, '[{"menu_item_id":"s1","name":"Orange Sunrise","price":99,"qty":2}]'::jsonb,                                           198,  10, 178.20, 'upi',   0.00, 178.20),
  ('demo-o-004', 0, 11,  5, '[{"menu_item_id":"s2","name":"Vietnamese Iced","price":99,"qty":1},{"menu_item_id":"h0","name":"Filter Coffee","price":45,"qty":2}]'::jsonb, 189, 0, 189.00, 'mix', 100.00, 89.00),
  ('demo-o-005', 0, 12, 30, '[{"menu_item_id":"h1","name":"Classic Hot","price":49,"qty":3}]'::jsonb,                                              147,   0, 147.00, 'cash', 147.00,  0.00),
  ('demo-o-006', 0, 13, 20, '[{"menu_item_id":"i1","name":"Classic Iced","price":89,"qty":2},{"menu_item_id":"s1","name":"Orange Sunrise","price":99,"qty":1}]'::jsonb, 277, 0, 277.00, 'upi', 0.00, 277.00),
  ('demo-o-007', 1, 10,  0, '[{"menu_item_id":"i1","name":"Classic Iced","price":89,"qty":3}]'::jsonb,                                              267,   0, 267.00, 'cash', 267.00,  0.00),
  ('demo-o-008', 1, 16, 45, '[{"menu_item_id":"s2","name":"Vietnamese Iced","price":99,"qty":2},{"menu_item_id":"d1","name":"Bomboloni","price":89,"qty":2}]'::jsonb, 376, 0, 376.00, 'upi', 0.00, 376.00),
  ('demo-o-009', 2, 11, 30, '[{"menu_item_id":"h0","name":"Filter Coffee","price":45,"qty":4}]'::jsonb,                                              180,   0, 180.00, 'cash', 180.00,  0.00),
  ('demo-o-010', 3, 15, 10, '[{"menu_item_id":"s1","name":"Orange Sunrise","price":99,"qty":1},{"menu_item_id":"h1","name":"Classic Hot","price":49,"qty":1}]'::jsonb, 148, 0, 148.00, 'mix', 48.00, 100.00)
)
INSERT INTO orders_test
    (id, location_id, created_at, ist_date, items, total, payment_method, discount_pct,
     cash_amount, upi_amount, subtotal, taken_as_guest, app_version)
SELECT d.oid, loc.id,
       -- build the IST wall-clock time, then store it as a real instant
       (((NOW() AT TIME ZONE 'Asia/Kolkata')::date - d.day_off) + make_time(d.hh, d.mm, 0)) AT TIME ZONE 'Asia/Kolkata',
       ((NOW() AT TIME ZONE 'Asia/Kolkata')::date - d.day_off),
       d.items, d.total, d.pm, d.disc, d.cash, d.upi, d.subtotal, FALSE, 'dummy-seed'
  FROM d CROSS JOIN loc
ON CONFLICT (id) DO NOTHING;

-- ─── 8. Dining tables T1-T3 for bannimantap (needs 02_master_additions.sql) ─
INSERT INTO dining_tables_test (location_id, name, capacity, section, sort)
SELECT u.location_id, t.name, t.capacity, 'Main', t.sort
  FROM cart_users_test u
 CROSS JOIN (VALUES ('T1', 4, 10), ('T2', 4, 20), ('T3', 2, 30)) AS t(name, capacity, sort)
 WHERE u.username = 'bannimantap' AND u.location_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM dining_tables_test d
                    WHERE d.location_id = u.location_id AND lower(d.name) = lower(t.name) AND d.active);

COMMIT;

-- ─── 9. VERIFY (read-only) ─────────────────────────────────────────────────
SELECT 'erp_v2_enabled' AS check, value::text AS result FROM system_flags_test WHERE key = 'erp_v2_enabled'
UNION ALL SELECT 'ingredients',        COUNT(*)::text FROM ingredients_test WHERE is_dev = FALSE
UNION ALL SELECT 'packs',              COUNT(*)::text FROM ingredient_packs_test
UNION ALL SELECT 'recipes',            COUNT(*)::text FROM recipes_test
UNION ALL SELECT 'FO mapped to cart',  COUNT(*)::text FROM dashboard_user_scope_test s JOIN cart_users_test u ON u.id = s.user_id WHERE u.role = 'franchise_owner'
UNION ALL SELECT 'yesterday CS rows',  COUNT(*)::text FROM inventory_days_test WHERE date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date - 1
UNION ALL SELECT 'dispatched POs',     COUNT(*)::text FROM procurements_test WHERE status = 'PO_DISPATCHED'
UNION ALL SELECT 'orders today',       COUNT(*)::text FROM orders_test WHERE ist_date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
UNION ALL SELECT 'dining tables',      COUNT(*)::text FROM dining_tables_test WHERE active;

-- After this, ask your backend to build the past-day rollups for Reports:
--   POST /v1/admin/sales/rollup?full=true      (admin78 token; "today" is always served live)