# PlainBoard merge train vs the judge gate (#1349)

## Verdict

- A train saves CI runs. It saves no judge calls. A check run is not a judge.
- Do not build a train yet. Measure CI load and pass rate first.
- If built: one train per repository, for non-protected changes only, assembled from heads that already passed review.
- A protected change needs two independent judge PASSes and lands alone. A train check never counts as a PASS.
- That rule is written down but I found nothing that enforces it. Fix this before any train work.

Read on 2026-12-31. PlainBoard at commit [`c32ddb84`](https://github.com/hthoene/plainboard/tree/c32ddb84703bf128a9da99926926ef333bb6b2b2); paths below without a repo name are PlainBoard's. Nothing was run.

## Where we are today

- herdr-engineering: `herdr-eng ship` does one local Opus review, then GitHub auto-merges when required checks pass (`docs/operations/unified-pipeline.md`).
- `.herdr/pipeline.yaml` lists `risky_globs`. The CI re-review that read them was removed (same document).
- autospec has a head-bound review quorum with a configurable count (`crates/autospec-core/src/autonomous/review_quorum.rs`, `docs/runbooks/REVIEW_QUORUM.md`, read at `origin/main` `3c2dc091`). Both the autospec repository file and the operator file on the machine I read say `review_quorum: {required: false}`.
- The judge gate, protected class and shadow mode are still open work: [autospec#5021](https://github.com/berlinguyinca/autospec/issues/5021). A search of autospec `origin/main` for "protected class" found nothing.
- The rule itself is in [pi-engineering#810](https://github.com/berlinguyinca/pi-engineering/issues/810). It names components (proof gate, judge, grill, pool manager, identity bridge), not paths.

## What the train really does

- `merge_when_green` runs the quick check on the pushed commit (`app/plainboard/tools/flow.py:148`).
- A watcher without a model merges ready branches and checks the merge once (`app/plainboard/orchestration/landing.py:720`).
- A failed train is not bisected. With several branches, one free author gets one repair assignment (`landing.py:591`, `:697`). A single branch goes back to its own author.
- The repaired group is checked again on its own before new branches join it (`landing.py:720`).
- After 3 failed rounds a branch goes to the manager (`app/plainboard/services/landings.py:44`).
- Train size is the `n` that maximises `n * (1 - p) ** n`, from the last 8 trains, between 2 and 12 (`landings.py:241`).
- Conflicts go to each author and use up no round. Other branches that touch the same files wait up to 20 minutes (`landings.py:59`).
- A held branch on a passing train blocks that train. The others are rebuilt without it (`landing.py:660`).

Corrections to #1349 and #1347:

- There is no "per-branch conflict cost cap". The measured change is the 20 minute file hold.
- Conflicts are not part of the group repair.
- Separate build servers are optional and off by default (`ARCHITECTURE.md`, row "Build server").

## The four questions

### 1. Where does batching pay?

Branches landed per check run, if each fails alone with probability `p` (PlainBoard's own model):

| `p` | best `n` (max 12) | landed per run |
|---|---|---|
| 5% | 12 | about 6.5 |
| 10% | 9 or 10 | about 3.5 |
| 20% | 4 or 5 | about 1.6 |
| 30% | 3 | about 1.03 |

- Above about 30% there is no gain. Repair cost is not in the model, so the real break-even is lower.
- It pays only when check runs are the bottleneck: slow suite, few runners, many ready branches.
- It pays only if the per-PR full run is replaced by a quick check. Otherwise the train adds runs.
- Bulk Pi work on non-protected paths is the only candidate. It still needs its review or judge verdict per change.

### 2. In front of the judge, or beside it?

Neither. Put it behind the judge, and keep protected changes off it.

- In front: a judge FAIL removes a branch, so the tree that passed CI no longer exists.
- Behind: quick check, then review on the branch head, then the train as the last integration check.
- Protected: two PASSes on the exact head, own CI run, merged alone.
- Classify from the file on the base branch, so a change cannot reclassify itself. Unknown means protected.
- A repair pushes a new head, so earlier verdicts are void. Review again. autospec already binds verdicts to the head (`REVIEW_QUORUM.md`).
- A verdict is bound to the head, not the base (same runbook). The train run covers the combined tree.
- The train's merge commit has no `Opus local review` status. Branch protection must be satisfied without bypass. This needs a design before any build.

### 3. The failure model

| Mechanism | Call | Why |
|---|---|---|
| Quick check at hand-over, on the exact commit | Adopt | Cheap, fails in the same turn |
| One check run per train, no model in the watcher | Adapt | Only for reviewed, non-protected heads |
| One group repair instead of bisection | Adapt | Each pushed head needs a new verdict; give the fixer the failure output |
| 3 failed rounds, then escalate | Adopt | Matches the capped repair we want |
| Adaptive train size | Adopt | Small formula; start at 2 until there are 8 results |
| Conflicts returned per author, no round used | Adopt | A conflict is not a defect |
| File hold while a conflict is resolved | Adopt | Stops lock file churn |
| Held branches | Adopt | A late correction must be able to stop a landing |
| Land first, check after | Reject | Unchecked code reaches the base branch |
| Train as the only review | Reject | Breaks the protected rule |
| PlainBoard code or database | Reject | #1347 |

### 4. Where do trains run?

- The check runs as a Slurm job on the executing runner ([pi-engineering#873](https://github.com/berlinguyinca/pi-engineering/issues/873), [#811](https://github.com/berlinguyinca/pi-engineering/issues/811)). CI of record stays Woodpecker.
- The train state belongs in the existing Postgres control plane.
- Adopt one build-server rule now: only a finished command is a result about the code. Lost node, full disk, out of memory or failed clone reruns the check and sends nothing back (`ARCHITECTURE.md`, row "Build server").

## Follow-up issues this implies

1. Enforce the protected class: path list, two independent PASSes, fail closed. Extends autospec#5021.
2. Record per repository: ready branches per hour, check duration, pass rate, and failures that were not the code's.
3. Mark infrastructure failures as "no result" in the pipeline and retry them.
4. Only if (2) justifies it: design the train, including how it satisfies branch protection. Compare a hosted merge queue first (availability for our repositories not checked).

## Open questions

- Which paths make up the protected class?
- Must non-protected bulk work get a judge verdict, or is a review plus green train enough? pi-engineering#810 says judge PASS.
- What counts as "independent" for two PASSes: two sessions, two models or two providers?
