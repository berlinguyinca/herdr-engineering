---
name: spec-contract
description: Turn a spec, feature request or multi-step task into a written, checkable contract BEFORE writing code - numbered acceptance criteria each with a verification method, the owner's standing invariants, the reference to match, the target environment, and the definition of done. Use at the start of any task that builds or deploys an application, website, API, MCP server or pipeline, whenever the request is longer than a few lines, names a reference implementation to imitate, or says "production-ready", "deploy", "website", "platform". Also use when resuming such work. Triggers on "implement this spec", "build", "deploy", "platform", "website", "like the existing", "based on".
---

# Spec contract: decide what "done" means before you start

Fleet history: in ~950 owner corrections, the top cause (~90) was an agent reporting
done while the live result was still broken or never observed. The worst case built a
"production-ready" denoising site, swapped the scientific engine for a stub that keeps
every peak, and reported "DEPLOYMENT COMPLETE". The spec had asked for a website matching a
reference, REST + MCP, tests and deployment. None of it was checked against the spec.

Write the contract first. Every later step is measured against it.

## 1. Write `ACCEPTANCE.md` at the root of your worktree (committed)

```markdown
# Acceptance contract - <task>
Source: <spec path / message timestamp>      Owner: <who asked>
Target: repo <org/repo>, branch <type/desc>, deploy host <host> (verified how), URL <https://...>
Reference to match: <repo/URL/screenshot>    (visual + API + behaviour parity required: yes/no)

## Criteria
| # | Criterion (from the spec, in its words) | How it is verified (command / test / screenshot) | Status |
|---|---|---|---|
| A1 | Website: every nav link loads, no console errors | verify-web crawl, report.json | open |
| A2 | Look and feel matches <reference> | side-by-side screenshots, listed differences = 0 | open |
| A3 | Denoising removes known-impossible peaks | golden fixture test against the deployed URL | open |
| A4 | MCP server answers initialize + tools/list | verify-deploy mcp probe | open |
...

## Invariants (owner's standing rules that apply here)
- <copied from AGENTS.md, repo docs, memory, and earlier turns: "never/always" statements>

## Out of scope
- <what you will not touch>
```

Rules for the criteria:
- One row per deliverable in the spec. If the spec lists 7 deliverables there are at least 7 rows.
  Re-read the spec top to bottom and tick each noun phrase off against a row.
- Every row names an executable check. "Looks good" or "works" is not a check.
- At least one row per user-visible surface (page, endpoint, MCP tool, CLI command) that is
  exercised **against the running system**, not only in unit tests.
- A scientific or numeric component gets a **known-answer row**. Pick an input whose correct
  output is known and differs from the input (see `verify-functional`).
- If the spec names a reference to imitate, add explicit parity rows for visuals, routes,
  API contract and operational setup (CI, deploy, config style).

## 2. Collect invariants before planning

Read, in this order: the repo's AGENTS.md/CLAUDE.md, the global rules, your memory files,
and the whole conversation so far. Copy every "never/always/only/do not" that touches this
task into the Invariants section. Examples the owner has had to repeat many times:
- entropy similarity, never cosine; mDa tolerances, never ppm; retention index after correction, never raw RT
- real services and real data only: no mocks, stubs, fakes, demo fallbacks, synthetic numbers, or DB dumps when prod (read-only) was asked
- never change test expectations to make a test pass; investigate the failure
- never remove passwords or secrets from config files
- no GitHub Actions; CI is Woodpecker where the repo has it
- all Go code lives in go-modules; one inferweave binary, no new binaries
- browser goes through the backend, never straight to a data store
- reuse existing infra (Cognito pools, Route53 zone, nginx/deploy roles, AGAR rooms) - never create a parallel one

Re-read this section before the final report. A violated invariant means the work is not done.

## 3. Resolve the environment, don't guess it

Before deploying, write down the host, how you reached it, and the evidence that it is the
host the reference service runs on (e.g. `aws route53 list-resource-record-sets` for the reference
domain, then `ssh <that host> systemctl status <reference service>`). Find the existing
mechanism (Route53, certbot role, ansible role, deploy script in the reference repo). Use
it before declaring a blocker. "Needs the infra team" is only acceptable after you have
tried the existing channel and quote its error.

## 4. Plan in criteria order, then execute without stopping

Work through the criteria. The owner wants autonomy: do not stop to ask permission for
actions the rules already allow, and do not hand back `!`-commands to run. Stop only for a
missing credential that no existing channel provides, an unapproved destructive or production
action, or a real product decision. When you stop, name the criterion it blocks.

## 5. Update the Status column as evidence arrives

Each row moves `open -> verified (<evidence path or command>)` or `-> failed (<why>)`.
The final report is produced with `evidence-report`, from this table.
