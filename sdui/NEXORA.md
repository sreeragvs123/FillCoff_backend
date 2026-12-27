# Nexora mobile access rollout

## Before deployment

1. Back up the database. Apply to staging first. Existing FillCoff accounts, dashboard roles and user scopes, sessions, locations and pgcrypto are prerequisites. Run sdui/nexora.sql with schema privileges before starting the API or allow the startup hook to create its three tables and index. The SQL is idempotent. Check startup logs.
2. Sync pending sales from old devices before upgrading. The shared mobile order, table, inventory and menu routes enforce the new checks even for old builds. Old discounted sales may need reconciliation. Test older clients before rolling out. Existing dashboard and API-token access remain separately governed. This is not a replacement for their authorization.
3. Deploy the API before installing the Android release. Use distinct accounts. A shared cart login gives everyone using it the same privileges. Ensure the existing franchise and cart owner accounts are mapped to the right location in dashboard_user_scope_test. The grants table references cart_users_test accounts, not payroll entries.
4. Open Location & access, choose the location and use Team access. Configure each level in order. At every intermediate level include access.manage plus the actions it should be able to delegate. A missing upstream action removes it from every descendant on the next server check. Restoring it can reactivate previous grants. Save an empty selection for an explicit denial. Transfers between parents require a reviewed data migration.

| Account | Who it manages at a location |
| --- | --- |
| Engineer (admin78) | Brand owners (owner) and inventory managers. Mobile access administration only. |
| Brand owner | Franchise owners |
| Franchise owner | Cart owners |
| Cart owner | Existing cart accounts, assigned custom roles and named managers and staff. Grant team.create to create new mobile accounts. |
| Manager and staff | No delegation. Grant actions separately for each account. |
| Inventory manager | Inventory, procurement and device actions only. |
| Custom dashboard role | Limited by its existing module permissions. |
| Guest | Separate local mode. No remote grants or access to business data through this API. |

## First location

- Start with the cart owner. Grant catalog.view, catalog.edit and catalog.initialize for the first publication. Initialization can replace the entire legacy menu on mobile, so reserve it for a trusted owner. Publish from the catalog editor. Later changes require the relevant create, delete, price, reorder, visibility or availability rights. Imports, restores and resets require additional rights. Review the menu before publishing.
- Until first publication the app can use its previous menu source. The published location menu then takes precedence. No automatic merge or write back to the legacy global menu takes place. Configure the location payment destination, taxes and shop details before taking sales. Confirm the QR payee on a second device.
- Give cashiers catalog.view, orders.create and the payment methods they actually accept. Split needs both cash and UPI. Grant table viewing and the required table operations separately. Keep discounts, price changes, tax overrides, payment details, destructive resets and exports restricted. Review the complete list in policy.py.
- An existing cart with no grant record retains DEFAULT_CART for continuity. Named staff and managers start with no grants. Device permissions and local exports are Flutter controls. They cannot revoke data already downloaded. Offline cashier access is limited to a subset of the previous session's permissions. Revocation takes effect on contact and the server checks uploads again. Reconcile any rejected offline orders.
- Access and catalog changes trigger best-effort push notifications. Use Sync now or reopen the app if delivery fails. There is no periodic polling. An open cart delays applying new configuration until the cart is empty.

## Acceptance checks

Use two staging locations. Verify a manager cannot delegate, a cashier cannot change the UPI ID, and a grant for one location does not unlock another. Remove an upstream action and verify a downstream write is rejected. Try competing edits from two devices and reload the stale editor after a conflict. Check nexora_history for changes. Test offline checkout and reconnection. Cold-start Android in dark and light modes and resume a backgrounded checkout.

The authenticated /v1/nexora endpoints are GET /locations, /context and /grants, POST /team, PUT /grants/{target} and /config. Select the assigned location using X-Nexora-Location. Writes use revision checks for grants and configuration.

For rollback, pause writes and reconcile pending orders. Restore matching app and API versions together. Retain nexora_grants, nexora_config and nexora_history for recovery. A legacy build ignores the new grants and published configuration. Review access before reopening sales.

## Android printer setup

The same startup SQL adds nexora_printers. Deploy this API before the updated Android release. Grant device.printer to operators who should configure and print. The phone communicates directly with the printer. Render does not reach into the shop network or queue jobs.

GET and PUT /v1/nexora/printers/{terminal} take the normal mobile bearer token and assigned X-Nexora-Location. The terminal UUID is generated on installation. Empty profiles return revision 0 and a null profile. PUT an object such as

```json
{"revision":0,"profile":{"transport":"usb","paper":58,"columns":32,"feed":4,"baud":9600}}
```

Use the revision returned on each write for the next save. A 409 requires reloading. Profiles are scoped to location and terminal. The server stores and audits formatting and transport only. Device selection stays in secure local storage. Reinstallation or clearing application data may require setup again. Saved profiles work locally without fetching on each print. Changes for signed-in FillCoff terminals require connectivity to save.

### Acceptance checks

1. In Settings → Printer, select Bluetooth, grant the requested permission and enable Bluetooth. Scan, select a Classic SPP printer and accept Android pairing if prompted. For a printer requiring a PIN, pair in Android settings first. BLE-only printers are unsupported.
2. Alternatively attach a USB host adapter, select USB and scan for a raw Printer Class interface or a supported USB serial adapter. For serial, match the printer baud rate (8N1). Attach only one printer of the same model. Grant Android USB access on the first print.
3. Select 58 mm (32 columns) or 80 mm (48 columns), adjust columns and feed, then print a test. Check that the numeric ruler fits and the tear bar is reachable. Save printer and reopen to verify the selection.
4. Complete a split sale. Tap Print receipt on the success screen. Verify the amounts and confirm retrying a disconnected printer does not create a second sale. The printer must understand ESC/POS text. Receipts use ASCII with Rs for currency. Other characters use a question mark. A successful send confirms transport only, not paper output.
5. Switch locations and verify that no previous printer is selected. Remove device.printer and refresh access. Verify that setup and printing are unavailable.
