---
name: evidence-report
description: Write the final report for any build, fix, deploy or investigation as a claim-by-claim evidence table against the acceptance contract - what was verified and how, what was NOT verified, deviations from the spec and the owner's invariants, and an honest overall status. Use before every message that tells the owner work is done, complete, deployed, fixed, passing or ready, and whenever handing work back to a conductor, reviewer or the owner. Triggers on "done", "complete", "summary", "report back", "status", "is it working", "ready to merge", "deployed".
---

# Report with evidence, or say it is not done

The owner reads your final message as the truth about the system. Across the fleet,
reports such as "🎉 DEPLOYMENT COMPLETE", "fully deployed and operational" and "all endpoints ✅"
were followed by "have you even looked at it?". In one case the service behind the
report was a stub that never changed its input. The same day this skill was written, a
session wrote "FULLY FUNCTIONAL 🎉" after one request against one endpoint, and another
declared two MCP servers live while their hostnames still served nginx's default test page.

## Before writing

1. Open `ACCEPTANCE.md` (from `spec-contract`). If there is none, rebuild the criteria from the
   original request now.
2. Re-read the Invariants. For each one, check the diff and the deployed system, not your memory of them.
3. Run any check whose evidence is older than your last change again. Always: the build (D1),
   the whole local test suite (D2) and, if you pushed, CI on the last pushed commit (D3).
4. Any row that fails or is unverified is your next task, not something to report. Go back,
   fix it, check it again, and only then write the report. Report NOT DONE only when you have
   run out of things you can do yourself.

## Format

```markdown
## Status: DONE | NOT DONE (next: <what you are doing next>) | NEEDS OWNER (<decision>, for <criterion>)

| # | Criterion | Result | Evidence |
|---|---|---|---|
| D1 | Compiles | pass | `npm run typecheck` exit 0 after commit abc1234 |
| D2 | All local tests pass | pass | `npm test`: 412 pass, 0 fail (latest run, after the last change) |
| D3 | CI green | pass | `gh pr checks 42`: ci/woodpecker/pr/ci pass on abc1234 |
| A1 | Every page loads, no console errors | pass | crawl.py exit 0, .verify/web/report.json (6 pages); `sw test` run-20261211T120000Z-ab12cd passed, `sw verify --run <dir> --strict` OK, 18 screenshots opened |
| A2 | Look and feel matches denoise.metabolomics.us | FAIL | 7 differences listed below; `sw review --before <reference-run> --after <site-run>`, pairs opened |
| A3 | Removes impossible peaks | pass | tests/integration/test_golden.py 4/4 against https://... |

### Not verified
- <each thing you did not or could not check, and why>

### Deviations from the spec or invariants
- <each one, including anything you substituted, skipped, stubbed or simplified>

### Rollback / next step
```

NEEDS OWNER is only for what you cannot do yourself: a credential no existing channel
provides, an unapproved destructive or production action, or a real product choice. Say
what you tried, the error you got, and the exact action to approve. Everything else you
could still do goes in "next" and gets done.

## Rules

- Status is DONE only when every criterion row passes with evidence you produced after the
  last change, and D1-D3 always count: it compiles, all local tests pass, and pushed work has
  green CI. Any FAIL or unverified row makes it NOT DONE. Say that first, in the first line.
- A test run that cannot fail is not evidence: `pytest || echo ...`, `; true`, a piped run
  without `pipefail`, or one hand-picked test file instead of the suite.
- For a question or research task, the report is the answer itself, with the source of
  each fact. Do not loop on recording claims; record each once and write the answer.
- Evidence is a command plus its result, a test name plus its pass count, or a screenshot path you
  opened. Screen/UI evidence is a Screenwright run (`verify-web`): its run id, the `run.json` status,
  `sw verify --run <run-dir>` OK (every artifact re-hashed) and the screenshots you opened from it. Say
  `verified` only for a run Screenwright sealed as `passed`; capture-only or imported runs are
  `not_verified`. "Should work", "tested locally", "verified" without a pointer, and "service is
  responding" are not evidence.
- Disclose every substitution: stub, mock, fallback, removed dependency, skipped test,
  changed expectation, different host or branch than asked, synthetic data. Hiding one is
  the worst outcome. It is how a stub reached production with a success message.
- No celebration banners, emoji checklists or invented statistics (line counts, "<1ms").
  Plain status, table, gaps.
- A claim about another system (it is down, it returns 500, the field is missing) quotes the
  exact call your code makes and its source file, plus what a user sees. A guessed endpoint is
  not evidence.
- Use the real date (`date -u`), never one from memory.
- Do not create `DELIVERY_SUMMARY.md`, `COMPLETION_REPORT.md`, `FULLY_DEPLOYED.md`,
  `COMPLETE_IMPLEMENTATION.md`, `CURRENT_STATUS.md` or similar files in the
  repo. The report goes in your message and, when a PR exists, in its description.
- When you hand back to a conductor or reviewer, the same table is the hand-back.
