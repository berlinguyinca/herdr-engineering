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
| A1 | Website: every nav link loads, no console errors | verify-web: crawl.py report.json + Screenwright `sw test` run passed | open |
| A2 | Look and feel matches <reference> | Screenwright `sw review --before <reference-run> --after <site-run>`, screenshots opened, listed differences = 0 | open |
| A3 | Denoising removes known-impossible peaks | golden fixture test against the deployed URL | open |
| A4 | MCP server answers initialize + tools/list | verify-deploy probe.sh (initialize) + an MCP client call to tools/list from verify-functional | open |
...
| D1 | It compiles / builds | `<the repo's build or typecheck command>` exit 0 after the last change | open |
| D2 | All local tests pass | `<the repo's test command>`: the LATEST run, after the last change, 0 failures | open |
| D3 | CI is green (when the work is pushed) | `gh pr checks <pr>` all pass, on the last pushed commit | open |

## Invariants (owner's standing rules that apply here)
- <copied from AGENTS.md, repo docs, memory, and earlier turns: "never/always" statements>

## Out of scope
- <what you will not touch>
```

Rules for the criteria:
- D1-D3 are always present. They are the owner's definition of done: **it compiles, all
  local tests pass and, if the work was pushed, CI is green, all after your last change.**
  A project with no build drops D1, one with no tests says so in D2, unpushed work drops D3.
  Find the commands in the repo (package.json scripts, Makefile, Cargo.toml, go.mod, pom.xml,
  pyproject.toml, `.woodpecker.yml`), not from memory. Code that was never compiled is not
  written yet: one session shipped adapters that read fields which do not exist on the class.
  If the build tool is missing (no `mvn`, `go`, `cargo`), install it (`brew install maven`,
  the repo's `./mvnw`, `uv`, `rustup`) and build. Writing a document instead is not D1.
- One row per deliverable in the spec. If the spec lists 7 deliverables there are at least 7 rows.
  Re-read the spec top to bottom and tick each noun phrase off against a row.
- Every row names an executable check. "Looks good" or "works" is not a check.
- At least one row per user-visible surface (page, endpoint, MCP tool, CLI command) that is
  exercised **against the running system**, not only in unit tests.
- A scientific or numeric component gets a **known-answer row**. Pick an input whose correct
  output is known and differs from the input (see `verify-functional`).
- If the spec names a reference to imitate, add explicit parity rows for visuals, routes,
  API contract and operational setup (CI, deploy, config style).
- Every row verified by screenshots names a Screenwright run as its evidence (`run.json` plus
  screenshots, sealed and checked with `sw verify`), not loose PNGs; see `verify-web`.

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
- never guess an interface (REST path, query syntax, field, flag): read it from the code

Re-read this section before the final report. A violated invariant means the work is not done.

## 3. Resolve interfaces from code, not memory

Every endpoint, query syntax, request/response field, class field, CLI flag and config key
you use comes from a source you can point to, in this order:
1. **The code.** The client or server that already talks to it (our MCP server, the sibling
   service, the SDK), or the class definition itself. Clone it if it is on GitHub and not local.
2. **The contract.** OpenAPI/Swagger (`/v3/api-docs`, `/openapi.json`, `/docs`), README, the docs site.
3. **The running app.** Open the real web app and read the requests it makes (browser network
   log, `crawl.py` output). That is how the owner uses it, so it is the ground truth.

Write the source next to the call in your notes. Two failures from one day: a session declared
MoNA "down" from REST paths it guessed, while the owner's search worked and our own MCP server's
code showed the real calls; another wrote adapters reading class fields that do not exist and
never compiled them.

Before reporting another system as broken, reproduce with the exact call your code makes and
with what a user does, and rule out your own side. Only then is it an outage, and the report
quotes both reproductions.

## 4. Resolve the environment, don't guess it

Before deploying, write down the host, how you reached it, and the evidence that it is the
host the reference service runs on (e.g. `aws route53 list-resource-record-sets` for the reference
domain, then `ssh <that host> systemctl status <reference service>`). Find the existing
mechanism (Route53, certbot role, ansible role, deploy script in the reference repo) and
use it. "Needs the infra team" is only acceptable after you have tried the existing channel
and can quote its error. Never deploy onto a CI runner or build host because ssh worked there.

## 5. Plan in criteria order, then execute without stopping

Work through the criteria. The owner wants autonomous work: do not stop to ask permission
for actions the rules already allow, do not hand back `!`-commands to run, and do not end
your turn while a criterion you can still work on is open.

When something is in the way, find the way through it yourself before anything else:
the existing channel (Route53, the ansible role, the sibling's deploy script, a vault, the
runtime manager), a different host of the right class, the right runtime instead of a
stripped dependency. Keep working on every other criterion meanwhile.

Only three things are the owner's to decide: a credential no existing channel provides,
an unapproved destructive or production action, and a real product choice. For those,
finish everything else first, then ask once, naming the criterion, what you tried (with
the error you got), and the exact action you need approved.

## 6. Update the Status column as evidence arrives

Each row moves `open -> verified (<evidence path or command>)` or `-> failed (<why>)`.
A failed row is the next thing to work on, not a reason to stop: fix it and run its check again.
Any change to the code puts D1-D3 back to `open`.

## Questions and research tasks

When the request is a question ("tell me all about X", "which studies..."), the answer is
the deliverable. Gather it, record each claim once (a ledger or notes is for keeping track,
not a goal; a recorded claim does not need recording again), then write the answer with its
sources. If the same call keeps returning the same result, you already have what it can
give you: use it, or answer with what you have and say what is missing.
The final report is produced with `evidence-report`, from this table.
