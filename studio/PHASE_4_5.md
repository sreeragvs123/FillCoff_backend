# Studio monitoring and terminal releases

Apply the combined patch from the FillCoff root after Phase 3. Deploy the backend first.
SDUI startup applies sdui/schema.sql idempotently. Verify that the database role can
create sdui_terminals_test and add the terminal_id and environment columns to
sdui_reports_test. A failed schema initialization is logged without aborting API startup.
Check the logs and test Device Status before enabling the new clients.

Build Studio with the existing API URL. Test the Flutter Dart update on the same
Shorebird release as the installed app. A legacy client can still use account targeting.

## Development smoke test

1. Sign into two installations with one development cart. Open or sync each.
2. Match Settings > Account > Terminal ID with Device Status. Older clients share
   an account record. IDs are per installation, can change after a reset and are
   client-reported routing hints. Never use them for authorization or secrets.
3. Inspect each terminal's server selection. Target one terminal with a different
   saved version. Check that the preview contains exactly that terminal.
4. Publish with a reason and sync both. Only the selected installation should change.
   Firebase refresh requires a matching registered token. A queued refresh does
   not confirm delivery. Check the last acknowledgement and Render failures.
5. Remove that release under Rollbacks. Confirm the fallback, then sync and verify
   the earlier layout. Search Audit Logs by release number or operator.

Terminal overrides win over cart overrides and remain until removed. An account
release can affect multiple terminals. The preview counts registered installations
and account-only rows. It cannot predict unregistered phones. Monitoring uses manual
refresh and marks records stale after 24 hours. A matched acknowledgement describes
the last applied manifest, not a guarantee that every screen rendered successfully.
Historical failures without recorded environments are excluded. Shared audit events
are available through the separate unscoped filter. Production writes in Studio
remain disabled unless STUDIO_ALLOW_PRODUCTION=1.

Run backend tests only against a disposable PostgreSQL database. The existing SDUI
suite can drop test tables. The new tests use STUDIO_TEST_DATABASE_URL and create
a temporary schema for each test.
