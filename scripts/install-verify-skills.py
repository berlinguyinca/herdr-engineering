#!/usr/bin/env python3
"""Link the verification skill set into every harness and (optionally) activate it.

Skills: spec-contract, verify-web, verify-functional, verify-deploy, evidence-report, coordinate.
Each is symlinked from this checkout into the claude, codex, pi and opencode skill
directories. An existing path that is not our link is preserved and reported as a conflict;
nothing is replaced. With --activate a managed block in each harness's global instruction
file tells the agent when to load the skills, so a weak model that never browses its skill
list still gets them.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

SKILLS = ("spec-contract", "verify-web", "verify-functional", "verify-deploy", "evidence-report", "coordinate")
DIRS = {
    "claude": ".claude/skills",
    "codex": ".codex/skills",
    "pi": ".pi/agent/skills",
    "opencode": ".config/opencode/skills",
}
INSTRUCTIONS = {
    "claude": ".claude/CLAUDE.md",
    "codex": ".codex/AGENTS.md",
    "pi": ".pi/agent/AGENTS.md",
    "opencode": ".config/opencode/AGENTS.md",
}
START = "<!-- HERDR:VERIFY:START -->"
END = "<!-- HERDR:VERIFY:END -->"


def block(harness: str | tuple[str, ...]) -> str:
    """The managed block. For one instruction file shared by several harnesses, every harness's
    skill path is listed (the first, then "or" the others), so none of them is lost."""
    harnesses = (harness,) if isinstance(harness, str) else tuple(harness)

    def skill(n: str) -> str:
        paths = [json.dumps(str(Path("~") / DIRS[h] / n / "SKILL.md")) for h in harnesses]
        return paths[0] + "".join(f" (or {p})" for p in paths[1:])

    return f"""{START}
## Build, verify, report (herdr-engineering verification skills)

- Before building or deploying an application, website, API, MCP server or pipeline, or when
  given a spec longer than a few lines: read {skill("spec-contract")} and write ACCEPTANCE.md first.
- Any screen/UI review (screenshots, visual check after a web/UI change or deploy, before/after,
  viewports, iOS simulator, native macOS UI) goes through Screenwright: the `screenwright-review`
  skill and its `sw` CLI. Read {skill("verify-web")}: capture it with `sw test`, crawl it, open the
  screenshots and compare them with the reference. `curl | head` is not a check.
- Before claiming a feature, algorithm or API works: read {skill("verify-functional")}. Use
  known-answer tests against the running service with real dependencies, and scan for stubs.
  Never write a stub, mock or stand-in module to make something start.
- When asked to deploy, or before saying "deployed/live": read {skill("verify-deploy")}.
- Never guess an interface: REST paths, query syntax, JSON or class fields, CLI flags, config
  keys. Take them from the source code that calls or serves them (clone it if it is on GitHub),
  then from its OpenAPI/docs, then from the real web app's network requests. A guessed call
  that fails proves nothing. Before calling another system down, reproduce with the exact call
  your code makes and the path a user takes, and check your own side first.
- A missing build or test tool is something to install (brew, uv, rustup, the repo's wrapper),
  not a reason to skip compiling or to write documentation instead.
- Done means: it compiles, all local tests pass and, if pushed, CI is green, all after your
  last change, plus every acceptance row checked. Before every "done / complete / deployed /
  fixed" message: read {skill("evidence-report")}. An open row is your next task: fix it and
  check again yourself; ask the owner only for credentials, destructive actions or product choices.
- Coordinate: before starting work, before every push and when CI fails in code you did not
  change, read {skill("coordinate")}: check `herdr agent list`, open PRs and origin/main for the
  same work, merge main before pushing, push once per batch of fixes, route shared failures to
  their owner.
- Waiting: never sleep-and-poll. Start long builds/tests in the background and wait once on a
  condition (Claude: run_in_background + one Monitor `until <check>; do sleep 5; done`); CI:
  `gh pr checks <n> --watch --fail-fast` or `gh run watch --exit-status` once, with a long
  timeout. `gh pr checks` exit 8 means pending, not failed.
- Denied: if a tool call is denied or blocked, do not retry a variant of it. Note it as blocked,
  continue with the rest, and report it with the exact command.
- SSH: fleet ssh is `ssh -o BatchMode=yes <host> ...`. If it fails, run `herdr-eng doctor ssh <host>`
  and report its output; never search ~/.ssh, vaults or key paths; never add or replace a host key,
  report the fingerprint.
- Help first: before the first use of a CLI or subcommand, read its `--help`
  (`herdr-eng <sub> --help`); never guess flags.
- Repetition: if the same call failed or returned the same result twice, change approach: read
  the error, check the docs or code, or report; never a third identical call.
- Owner questions: do not stop to wait on the owner for anything the defaults settle; take the
  safe default, record the open question in your report and continue.
- Secrets: secrets live as files in ~/.config/herdr-engineering/secrets/<NAME> on every host. Use
  them by name (`herdr-eng secret run --env VAR=NAME -- cmd`, or `herdr-eng secret path NAME` for
  tools that take a file); never print, cat or paste a value.
{END}"""


def instruction_path(home: Path, harness: str) -> Path:
    path = home / INSTRUCTIONS[harness]
    if harness in {"pi", "codex"}:
        names = ["AGENTS.override.md", "AGENTS.md"] + (["AGENTS.MD", "CLAUDE.md", "CLAUDE.MD"] if harness == "pi" else [])
        path = next((path.parent / n for n in names if (path.parent / n).is_file()), path)
    return path


def activated(original: str, harness: str | tuple[str, ...]) -> str:
    new = block(harness)
    if START in original or END in original:
        if original.count(START) != 1 or original.count(END) != 1 or original.index(END) < original.index(START):
            raise ValueError("malformed HERDR:VERIFY block")
        a, b = original.index(START), original.index(END) + len(END)
        return original[:a] + new + original[b:]
    return original + ("\n\n" if original else "") + new + "\n"


def install(home: Path, source: Path, harnesses: list[str], *, dry_run=False, activate=False) -> dict:
    home, source = home.expanduser().absolute(), source.expanduser().resolve()
    res: dict = {"ok": False, "source": str(source), "links": {}, "activation": {}}
    missing = [s for s in SKILLS if not (source / s / "SKILL.md").is_file()]
    if missing:
        res["error"] = f"source lacks {missing}"
        return res
    plan = []
    first_for: dict[Path, str] = {}  # real link location -> first "harness/skill" that owns it
    for h in dict.fromkeys(harnesses):
        for s in SKILLS:
            target, src = home / DIRS[h] / s, source / s
            real_target = target.parent.resolve() / s  # harness skill dirs may be symlinks to one directory
            if real_target in first_for:
                res["links"][f"{h}/{s}"] = {"path": str(target), "status": f"shared with {first_for[real_target]}"}
                continue
            first_for[real_target] = f"{h}/{s}"
            if target.is_symlink() and target.resolve() == src:
                st = "unchanged"
            elif target.exists() or target.is_symlink():
                st = "conflict"
            else:
                st = "would-install"
            res["links"][f"{h}/{s}"] = {"path": str(target), "status": st}
            plan.append((target, src, st, f"{h}/{s}"))
    if any(p[2] == "conflict" for p in plan):
        res["error"] = "existing skill paths were preserved; nothing installed"
        return res
    # Harness instruction paths may resolve to one real file (symlinked AGENTS/CLAUDE.md). Group by real
    # path, build one block naming every harness's skill paths, and write once, so reruns converge.
    updates = []  # (real path, [harnesses], original, updated)
    if activate:
        groups: dict[Path, list[tuple[str, Path]]] = {}
        for h in dict.fromkeys(harnesses):
            p = instruction_path(home, h)
            groups.setdefault(p.resolve(), []).append((h, p))
        for real, members in groups.items():
            # Harnesses not selected now but sharing this file, with our skills already linked, keep their
            # paths in the block; otherwise activating a subset would drop them.
            chosen = {h for h, _ in members}
            others = [h for h in DIRS if h not in chosen and instruction_path(home, h).resolve() == real
                      and (home / DIRS[h] / SKILLS[0]).is_symlink() and (home / DIRS[h] / SKILLS[0]).resolve() == source / SKILLS[0]]
            named = tuple(h for h in DIRS if h in chosen or h in others)
            orig = real.read_text(encoding="utf-8") if real.exists() else ""
            upd = orig
            try:
                upd = activated(orig, named)
            except ValueError as exc:
                res["error"] = f"{members[0][1]}: {exc}"
                return res
            updates.append((real, [h for h, _ in members], orig, upd))
            for h, p in members:
                res["activation"][h] = {"path": str(p), "status": "unchanged" if orig == upd else "would-update"}
    if not dry_run:
        for target, src, st, key in plan:
            if st == "unchanged":
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(src, target_is_directory=True)
            res["links"][key]["status"] = "installed"
        for real, hs, orig, upd in updates:
            if orig != upd:
                real.parent.mkdir(parents=True, exist_ok=True)
                real.write_text(upd, encoding="utf-8")  # the real file, so shared files stay shared
                for h in hs:
                    res["activation"][h]["status"] = "updated"
    res["ok"] = True
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--home", type=Path, default=Path.home())
    ap.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1] / "skills")
    ap.add_argument("--harness", action="append", choices=tuple(DIRS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--activate", action="store_true", help="add the managed trigger block to global instructions")
    a = ap.parse_args(argv)
    r = install(a.home, a.source, a.harness or list(DIRS), dry_run=a.dry_run, activate=a.activate)
    print(json.dumps(r, indent=1))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
