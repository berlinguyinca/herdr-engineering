# Herdr telemetry surfaces (H01 survey)

> Historical notes edited to remove retired interfaces. See the [original revision](https://github.com/berlinguyinca/herdr-engineering/blob/dda87b91cb4c81e9b415e57be9f680fe15edf79e/docs/specs/harness-reliability-bootstrap/HERDR_SURFACES.md) for the complete record.

The original survey examined revision `b5e6903c`. Its findings describe that revision.

## 1. Historical telemetry survey

The former timeline, activity snapshot and worker adapters are retired. This summary preserves the open telemetry questions from the survey. The original revision records the exact routes and source locations.

For current integration work, start with the [event contract](../../contracts/event-envelope-v2.md). Use the recorded session and host identifiers to correlate events. Keep retry decisions, sanitized errors and incident artifacts separate from lifecycle status.

## Missing for harness telemetry
- Per-attempt retry budget / circuit / replay-safety decisions: no ingest entity, no timeline `kind`, no route (`repo.py:2910-2948` enumerates stage/test/review/PR/merge only).
- Sanitized error fingerprints: the only stable codes are recovery-local (`pi_recovery.py:55`) and never reach `/api/v1`.
- Machine-readable ingest failure: 500 `{"error": "ingest failed"}` (`api.py:3155`) is the only signal a harness producer gets on rejection.
- pi-side module names for the above live in the pi harness repo, not this checkout: names per the H01 brief (retry budget, circuit, replay-safety, error fingerprint, evidence bundle, resolution verdict); **needs verification at integration time**.
