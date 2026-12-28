# Nexora mobile API

Deploy the API before patching the Flutter app. The existing PostgreSQL user needs permission to create the mobile_test_carts mapping at startup. Login already requires pgcrypto. No new secrets are needed.

## Test location

Flutter sends X-Nexora-Client set to pos on the existing cart login. Only an authenticated admin78 account gets a development location. First sign-in creates one test cart and location per engineer. Subsequent sign-ins reuse it. Ordinary cart login, legacy login without the header and dashboard roles remain unchanged.

The app receives a cart session, and the POS title shows Nexora Test followed by the engineer ID. Test payments are actual database records under a development location. Use simulated payments only. Legacy queries that aggregate across development and production may include test transactions. Revoking the test cart sessions signs out its devices. Deactivating the sponsoring admin blocks further access.

## Reports

Use the mobile cart session as a Bearer token. The server derives the location. All three GET endpoints require from and to as inclusive YYYY-MM-DD business dates in IST.

- /v1/cart/reports/summary returns payment totals, items sold, the latest 20 receipts and an archive warning in a consistent snapshot.
- /v1/cart/reports/orders returns the next 20 receipts when given before_ts and before_id from the last result.
- /v1/cart/reports/export streams a fresh CSV for all retained receipts in the selected range. The legacy upload omits tax and packaging breakdowns, so the CSV only includes available fields.

Each request reads committed orders. An export or later page can reflect writes since the summary was opened. Refresh to reconcile. Archived raw receipts are not retrieved from Drive. No polling or push registration changes are required.

## Tests

Set TEST_DATABASE_URL to a disposable PostgreSQL database with pgcrypto and run python -m pytest mobile/tests -q from the API directory.
