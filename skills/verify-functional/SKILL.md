---
name: verify-functional
description: Prove that software does its actual job with integration and functional tests against real dependencies - known-answer (golden) fixtures for scientific and numeric code, black-box tests against the running service's REST/MCP/CLI surface, negative and error-path tests, parity tests against a reference implementation, and a stub/mock/placeholder scan of shipped code. Use before claiming a feature, fix, algorithm port, API or MCP server works, whenever unit tests are the only evidence, when porting or wrapping an upstream library, and when the owner asks "did you test it", "integration tests", "functional tests". Triggers on "integration test", "functional test", "end to end", "does it actually work", "known answer", "parity", "regression".
---

# Functional and integration verification

Unit tests passing is not evidence that the product works. Owner corrections that start
with "still" ("still the same issue", "still not persisting", "still 404") make up the largest
failure class in the fleet. Each one followed a green unit run.

## 1. Known-answer tests: the output must be *right*, not just *present*

For every computational component, build fixtures whose correct output you know
**independently** of the code under test:
- from the reference implementation's own test data or published examples
- from a run of the reference implementation (pinned commit) on the same input
- from first principles (e.g. a peak at m/z 100.1234 cannot be explained by CHNOPS at 3 mDa,
  so a denoiser **must** remove it; glucose [M+H]+ fragments at 85.0284/127.0390/163.0601 must be kept)

Always include at least one fixture where the correct output **differs from the input**. An
identity function (a stub that "keeps all peaks") must fail your suite. If it would pass,
the suite proves nothing.

Respect the lab's domain rules in fixtures and assertions: tolerances in mDa (never ppm),
entropy similarity (never cosine), retention index after correction (never raw RT).

## 2. Black-box tests against the running system

Start the real service with its real dependencies: real DB or a testcontainer, the real
upstream library, the real model endpoint. No mocks, fakes, stubs, or demo fallbacks. Then hit
it from outside, the way a client does:

```bash
# REST: every route in the OpenAPI spec, plus each golden fixture, asserting on content
curl -sf -X POST "$BASE/v1/<op>" -H 'content-type: application/json' -d @fixtures/golden-1.json \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["removed_peak_count"]==1, r'
# MCP: initialize, tools/list, and one real tools/call per tool (streamable HTTP or stdio)
# CLI: run the installed binary, not the module, on a fixture file and diff against expected output
```

Commit these as integration tests (`tests/integration/`) so CI runs them. Where the owner said
"against prod", use the production database read-only rather than a dump or a fixture DB.

## 3. Negative and error paths

Bad input, oversized input, missing auth, upstream down, timeout. Each one gives a clear error
with the right status code, never a 500 or a silent zero. Do not catch-all and return a
"not found" or default value. Reviewers flagged `MASKING_FALLBACK` and `SILENT_ZERO`
repeatedly.

## 4. Parity with the reference

If the spec says "based on X" or "side-by-side with Y", run the same fixture set through both
and diff the outputs. Unexplained differences are defects. Record the pinned upstream commit.

## 5. Scan for stubs before you ship

```bash
bash "$(ls -d ~/.claude/skills/verify-functional ~/.codex/skills/verify-functional ~/.pi/agent/skills/verify-functional ~/.config/opencode/skills/verify-functional 2>/dev/null | head -1)/scripts/stub_scan.sh" .
```

If a dependency cannot install (wrong Python, missing system lib), fix the environment:
use `uv python install 3.12`, a container on a container host, or the reference
service's runtime. **Never** write a stand-in module so the service starts. A service that
runs a stub must not start, must not be deployed, and must not report `"status":"success"`.

## 6. Test integrity

- Never edit or weaken a test expectation to make it pass unless the owner says so.
  Investigate and report why it fails.
- Never skip, `xfail` or delete a failing test to get green.
- Coverage counts only real-dependency tests.

Record each command and its pass/fail output for `evidence-report`.
