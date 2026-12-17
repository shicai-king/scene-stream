# Member C — implementation and validation record

Date: 2026-12-17. Base commit: `76ba0d41ad0e6e891a06239197c83b779d40ef68`.

## Implemented

- HTTP performance snapshot with bounded relay-rate measurement, client-reported viewer render estimates and per-room prompt outcomes including recent successful send-latency mean and p95.
- Independent two-to-four-room viewing workspace; opening or closing tiles does not create or stop generation sources. Each tile submits prompts only to its own room.
- Browser-local metrics history and CSV export; single-room canvas screenshot and supported silent video recording. New dependencies: none.

## Checks actually executed

| Check | Result |
| --- | --- |
| TypeScript type check and Vite production build | PASS (`npm run build`) |
| Full Python suite | 32 passed, 1 failed, 1 warning |
| Python suite excluding the environment-blocked real WebRTC case | 32 passed, 1 warning |
| Exported OpenAPI matches application (`test_exported_openapi_matches_service`) | PASS within Python suite |
| Added metrics tests | 6 passed within Python suite (counts, bounded samples, viewer estimates, dedupe, isolation, expiry, cleanup and API response) |
| Repository audit | PASS |

The remaining existing WebRTC test failed while `ifaddr` attempted `getifaddrs` in the restricted development environment (`PermissionError: [Errno 1] Operation not permitted`). This same test failed before the changes. It has not been silently excluded from the normal suite or counted as passing.

The local Chromium wrapper in this environment could not launch its binary, so the new browser workflow has **not** been independently observed end to end here. `scripts/browser_operations_smoke.py` is provided for the group's isolated two-room Mock deployment; the Mac user should run it and/or exercise all three pages before committing. No true Scope/LongLive or GPU experiment was run for this change. No model performance figures are claimed. The browser render rates are client telemetry; the actual model output rate and real GPU utilization are separate deployment measurements.

See `docs/member-c-operation-guide.md` for commands and measurement definitions.

## Round 2 — studio refinements and local library

- New browser-local media catalog (IndexedDB, atomic metadata/blob transactions), screenshot/video preview, filters, download and explicit deletion. No extra server dependencies or generation instances.
- Unified responsive studio theme, room search/state filtering, recently viewed room thumbnails, selectable wall layout, resource-state cards and prompt outcome distribution.
- Corrected room-directory field validation and persistence flags. Added six regression cases covering malformed collections, salvaging saved entries, disabled storage and failed writes followed by recovery.

Checks executed on 2026-12-17: TypeScript and Vite build PASS; full Python suite 38 passed, 1 failed (same pre-existing network-interface permission error above); Python suite excluding that case 38 passed. The expanded browser smoke script covers filter, capture library, preview, reload and deletion. Browser execution and real-model validation remain unverified in the restricted cloud environment; verify in the Mac Mock deployment before committing.
