# Phase 6 • Shorebird reporting and Studio settings

Apply from the FillCoff root on the Phase 5 baseline. Deploy the backend first.
The existing SDUI startup migration adds nullable status columns to
sdui_terminals_test and creates studio_settings_test. Verify schema startup in
the logs before deploying Studio. No API keys or Shorebird credentials go in Vite.

## Workflow

1. Install a Flutter build containing this change or patch the exact existing
   Shorebird release through your normal pipeline. This first update must be
   picked up through the app's existing update check. Reopen it after download.
2. Sign in to a development cart. Match the ID in Settings > Account with the
   Studio Shorebird page. A legacy installation without an ID is visible in
   Device Status only. A registered terminal without code telemetry has no
   version report. The list reflects reports from the app, not the full
   Shorebird release catalogue.
3. Open Studio Settings. Set a stale threshold (1–720 hours) or enable remote
   check requests for the selected environment. Supply an audit reason. Both
   settings are shared across administrators. Production changes require the
   existing STUDIO_ALLOW_PRODUCTION=1 server setting.
4. Select one installation with a report, enter the confirmation phrase and
   reason, and send a check. A request can cause the app to download a compatible
   patch. Firebase acceptance does not prove delivery. Open the app, then refresh
   Studio. Check the last report timestamp, running patch and restart status.
   Reopen the app after a restart is requested and verify the running patch.
5. Verify audit entries by terminal ID. Requests are limited to one per terminal
   per minute. After a timeout, refresh before retrying.

Only the check request is scoped. Publishing, promotion and rollback remain
Shorebird CLI or Console operations. A shared release can span multiple Studio
environments. Never treat a development-only check as a development-only patch.
No periodic polling was added. Disabling Studio requests does not stop the
app's own checks or the pre-existing global code-changed endpoint.

## Test

Use a disposable PostgreSQL database via STUDIO_TEST_DATABASE_URL. Run
python -m pytest studio/tests/test_updates.py from backend/api. Firebase is
mocked. Run npm test and npm run build in frontend/nexora-studio. Test the
Flutter change on a Shorebird-enabled phone before distribution.
