---
name: evidence-report
description: Write the final report for any build, fix, deploy or investigation as a claim-by-claim evidence table against the acceptance contract - what was verified and how, what was NOT verified, deviations from the spec and the owner's invariants, and an honest overall status. Use before every message that tells the owner work is done, complete, deployed, fixed, passing or ready, and whenever handing work back to a conductor, reviewer or the owner. Triggers on "done", "complete", "summary", "report back", "status", "is it working", "ready to merge", "deployed".
---

# Report with evidence, or say it is not done

The owner reads your final message as the truth about the system. Across the fleet,
reports such as "🎉 DEPLOYMENT COMPLETE", "fully deployed and operational" and "all endpoints ✅"
were followed by "have you even looked at it?". In one case the service behind the
report was a stub that never changed its input.

## Before writing

1. Open `ACCEPTANCE.md` (from `spec-contract`). If there is none, rebuild the criteria from the
   original request now.
2. Re-read the Invariants. For each one, check the diff and the deployed system, not your memory of them.
3. Run any check whose evidence is older than your last change again.

## Format

```markdown
## Status: DONE | NOT DONE | BLOCKED (<criterion>)

| # | Criterion | Result | Evidence |
|---|---|---|---|
| A1 | Every page loads, no console errors | pass | crawl.py exit 0, .verify/web/report.json (6 pages) |
| A2 | Look and feel matches denoise.metabolomics.us | FAIL | 7 differences listed below; screenshots .verify/web/site vs reference |
| A3 | Removes impossible peaks | pass | tests/integration/test_golden.py 4/4 against https://... |

### Not verified
- <each thing you did not or could not check, and why>

### Deviations from the spec or invariants
- <each one, including anything you substituted, skipped, stubbed or simplified>

### Rollback / next step
```

## Rules

- Status is DONE only when every criterion row passes with evidence you produced after the
  last change. Any FAIL or unverified row makes it NOT DONE. Say that first, in the first line.
- Evidence is a command plus its result, a test name plus its pass count, or a screenshot path you
  opened. "Should work", "tested locally", "verified" without a pointer, and "service is
  responding" are not evidence.
- Disclose every substitution: stub, mock, fallback, removed dependency, skipped test,
  changed expectation, different host or branch than asked, synthetic data. Hiding one is
  the worst outcome. It is how a stub reached production with a success message.
- No celebration banners, emoji checklists or invented statistics (line counts, "<1ms").
  Plain status, table, gaps.
- Do not create `DELIVERY_SUMMARY.md`, `COMPLETION_REPORT.md`, `FULLY_DEPLOYED.md` or similar files in the
  repo. The report goes in your message and, when a PR exists, in its description.
- When you hand back to a conductor or reviewer, the same table is the hand-back.
