"""Tests for CI gate routing: when the unit gates run, when they may be skipped, and what proves `main`.

Both halves exist because of issue #719. `main` ran no tests at all - unit-gates triggered on pull_request only, and with a
`when: {path: ...}` filter the pipeline is never even created, so the context could never be required and a PR whose unit-gates
failed merged anyway. The path decision now lives in scripts/ci/unit-gates-applicable.sh (which always reports), and
the push-to-main shard runs prove main on every push.

These drive the real shell scripts against real throwaway git repositories, because the thing being guaranteed is a routing
decision made from git state - a Python-level mock would test the mock.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
APPLICABLE = ROOT / "scripts" / "ci" / "unit-gates-applicable.sh"
UI_GATES_YML = (ROOT / ".woodpecker" / "ui-gates.yml").read_text()
UNIT_GATES_YML = (ROOT / ".woodpecker" / "unit-gates-shard-1.yml").read_text()   # the aggregate unit-gates.yml has no steps of its own
UNIT_GATES_AGGREGATE_YML = (ROOT / ".woodpecker" / "unit-gates.yml").read_text()

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@e", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
}


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    out = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True)
    assert out.returncode == 0, f"git {' '.join(args)}: {out.stderr}"
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo with a `main` branch and one commit touching every interesting area."""
    r = tmp_path / "repo"
    (r / "herdr_engineering").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "docs").mkdir()
    (r / "scripts" / "ci").mkdir(parents=True)
    (r / "herdr_engineering" / "cli.py").write_text("x = 1\n")
    (r / "tests" / "test_cli.py").write_text("def test_x():\n    assert True\n")
    (r / "docs" / "readme.md").write_text("hello\n")
    (r / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def change(repo: Path, path: str, branch: str = "feature") -> str:
    """Commit a one-line change to `path` on `branch`, and return that branch's head sha."""
    if branch != git(repo, "rev-parse", "--abbrev-ref", "HEAD"):
        git(repo, "checkout", "-q", "-b", branch)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", f"touch {path}")
    return git(repo, "rev-parse", "HEAD")


def applicability(repo: Path, sha: str, event: str = "pull_request", base: str = "main",
                  gate: str | None = None, event_var: str = "CI_PIPELINE_EVENT") -> subprocess.CompletedProcess[str]:
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("CI_")}  # a runner's CI_* must not leak in
    env = {**base_env, event_var: event, "CI_COMMIT_SHA": sha, "CI_TARGET_BRANCH": "main",
           "HERDR_APPLICABILITY_BASE": base}
    args = ["bash", str(APPLICABLE), *([gate] if gate else [])]
    return subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True)


# ------------------------------------------------------------------ applicability: what must run ------------------------------------

@pytest.mark.parametrize("path", [
    "herdr_engineering/new_module.py",       # product code
    "herdr_engineering/deep/nested/thing.py",
    "tests/test_new.py",                     # a test nobody has run yet
    "packages/herdr-web-client/app.js",      # client
    "scripts/ci/unit-gates.sh",              # the gate itself
    "scripts/ci/anything-new.sh",            # a new helper must not slip through unproven
    "deploy/control-plane/deploy.sh",        # the deploy scripts the suite exercises
    "pyproject.toml",                        # dependency and pytest config
    ".woodpecker/unit-gates.yml",            # the routing config
    ".woodpecker/unit-gates-shard-2.yml",    # a shard workflow
    "scripts/ci/unit-shard.py",              # the shard split
    "scripts/ci/main-moved-check.sh",
    ".woodpecker/unit-gates-main.yml",
    ".woodpecker/structural-gates.yml",
    ".woodpecker/artifact-handoff.yml",
    "scripts/ci-pipeline-freshness.sh",      # not under scripts/ci/
    "scripts/ci/integrate-main.sh",
    # Bug-hunt: these used to skip the required check because the unit gate was an allow-list. Default is now RUN.
    "herdr_artifact_host/server.py",
    "ansible/site.yml",
    "skills/herdr/SKILL.md",                 # a skill's markdown is not a doc: tests read it
    "scripts/install.sh",
    "package.json",
    "package-lock.json",
    "schemas/new.json",
    "a_brand_new_top_level_dir/anything.py", # drift guard: an unknown path must run the suite
])
def test_a_change_that_can_affect_the_suite_runs_it(repo, path):
    result = applicability(repo, change(repo, path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "running the suite" in result.stdout


# ------------------------------------------------------------------ applicability: what may be skipped --------------------------------

@pytest.mark.parametrize("path", [
    "docs/operations/ci-gates.md",
    "CHANGELOG.md",
    "README.md",
    "docs/herdr_engineering_notes.md",   # contains a covered prefix; must not match on substring
])
def test_a_change_that_cannot_affect_the_suite_is_skipped(repo, path):
    result = applicability(repo, change(repo, path))
    assert result.returncode == 3, (result.stdout, result.stderr)
    assert "skipping the suite" in result.stdout


@pytest.mark.parametrize("path", [".gitignore", ".github/CODEOWNERS", "LICENSE", "docs/adr/x.png"])
def test_the_explicit_exempt_list_is_skipped(repo, path):
    assert applicability(repo, change(repo, path)).returncode == 3


def _unit_gate_verdicts(paths: list[str]) -> tuple[dict[str, bool], list[str], list[str]]:
    """Ask the real unit-gate matcher about every path in ONE shell; also return the script's own exempt prefixes and files.

    The paths go in on stdin, and `path` is assigned per line before `herdr_covered_path` runs (the matcher reads the global
    `path`). Output is `V<0|1> <path>` per verdict, then `P <prefix>` / `F <file>` lines for the exempt list the script defines.
    """
    script = (
        f'src="$(sed -n "/^gate=/,/^label=/p" {APPLICABLE})"; eval "$src"; '
        f'eval "$(sed -n "/^herdr_covered_path()/,/^}}/p" {APPLICABLE})"; '
        'while IFS= read -r path; do if herdr_covered_path; then echo "V1 $path"; else echo "V0 $path"; fi; done; '
        'while IFS= read -r e; do [ -n "$e" ] && echo "P $e"; done <<< "$EXEMPT_PREFIXES"; '
        'while IFS= read -r e; do [ -n "$e" ] && echo "F $e"; done <<< "$EXEMPT_FILES"'
    )
    out = subprocess.run(["bash", "-c", script], input="\n".join(paths) + "\n", capture_output=True, text=True, check=True)
    covered: dict[str, bool] = {}
    prefixes: list[str] = []
    files: list[str] = []
    for line in out.stdout.splitlines():
        tag, _, rest = line.partition(" ")
        if tag in ("V0", "V1"):
            covered[rest] = tag == "V1"
        elif tag == "P":
            prefixes.append(rest)
        elif tag == "F":
            files.append(rest)
    return covered, prefixes, files


def test_every_tracked_path_outside_the_exempt_list_runs_the_suite():
    """Drift guard: ask the real matcher about every tracked file; only the script's own exempt list may be skipped."""
    tracked = _tracked()
    covered, prefixes, files = _unit_gate_verdicts(tracked)
    assert set(covered) == set(tracked), "the matcher did not answer for every tracked path"
    assert any(p.startswith("herdr_artifact_host/") for p in tracked), "vacuous: no tracked files found"
    skipped = [p for p in tracked if not covered[p]]
    # Allowed set is read from the script's EXEMPT_* (single source) plus its root-level-markdown rule.
    unexpected = [p for p in skipped if not (p.startswith(tuple(prefixes)) or p in files or ("/" not in p and p.endswith(".md")))]
    assert not unexpected, f"paths that skip the required unit gate: {unexpected[:10]}"
    # Whatever the exempt list says, product code, tests, scripts and skills must never be skippable.
    must_run = tuple(f"{d}/" for d in ("herdr_engineering", "herdr_artifact_host", "tests", "scripts", "skills", "ansible", "deploy"))
    wrongly_skipped = [p for p in skipped if p.startswith(must_run)]
    assert not wrongly_skipped, f"source paths exempted from the required unit gate: {wrongly_skipped[:10]}"


def test_a_branch_identical_to_its_base_has_nothing_to_prove(repo):
    git(repo, "checkout", "-q", "-b", "no-op")
    result = applicability(repo, git(repo, "rev-parse", "HEAD"))
    assert result.returncode == 3
    assert "identical to the merge base" in result.stdout


# ------------------------------------------------------------------ applicability: never silently green -------------------------

@pytest.mark.parametrize("event", ["push", "cron", "tag", "deployment"])
def test_events_that_are_already_a_request_to_prove_something_always_run(repo, event):
    # A docs-only push to main still has to be proven: that is the whole point of #719.
    result = applicability(repo, change(repo, "docs/whatever.md"), event=event)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_base_that_cannot_be_resolved_runs_the_suite_instead_of_guessing(repo):
    result = applicability(repo, git(repo, "rev-parse", "HEAD"), base="origin/no-such-branch")
    assert result.returncode == 0, "a guard that cannot work out the diff must not hand back a green"
    assert "fail open" in result.stderr


def test_the_decision_uses_the_merge_base_not_the_branch_tip(repo):
    """main moved after the branch was cut; that must not make an unrelated branch look applicable."""
    change(repo, "docs/only-docs.md", branch="feature")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    change(repo, "herdr_engineering/from_main.py", branch="main")   # main moved, on a covered path
    git(repo, "checkout", "-q", "feature")
    result = applicability(repo, tip)
    assert result.returncode == 3, "the base's own changes are not this PR's responsibility"


# ------------------------------------------------------------------ the wiring that makes it count ------------------------------

def test_unit_gates_is_no_longer_path_filtered():
    """The trap this whole change exists to spring: a filtered pipeline never reports, so it can never be required."""
    for text in (UNIT_GATES_YML, UNIT_GATES_AGGREGATE_YML):
        triggers = yaml.safe_load(text)["when"]
        assert [t for t in triggers if t.get("event") == "pull_request"], "unit-gates must still trigger on PRs"
        offenders = [t for t in triggers if "path" in t or "include" in t]
        assert not offenders, f"a path filter here re-creates the never-reports problem: {offenders}"


def test_the_skip_is_reported_rather_than_silently_absent():
    assert "unit-gates-applicable.sh" in UNIT_GATES_YML
    assert ".ci-unit-gates-not-applicable" in UNIT_GATES_YML
    assert "nothing to run" in UNIT_GATES_YML, "a skipped run must say why, in the log"


def test_the_gate_script_is_still_reproducible_from_a_clean_checkout():
    assert "bash scripts/ci/unit-gates.sh" in UNIT_GATES_YML


def test_the_applicability_script_is_valid_bash():
    for script in (APPLICABLE,):
        out = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert out.returncode == 0, f"{script.name}: {out.stderr}"


# ------------------------------------------------------------------ ui-gates: the same decision, a different path list -----------

@pytest.mark.parametrize("path", [
    "packages/herdr-web-client/app.js",
    "tests/playwright/ui-gates-lib.mjs",
    "tests/visual/baseline.png",
    "docs/assets/screenshots/home.png",
    "scripts/ci/ui-gates.sh",
    "scripts/ci-pipeline-freshness.sh",
    "package.json",
    "package-lock.json",
    "herdr_engineering/control_plane/server.py",
    ".woodpecker/ui-gates.yml",              # the routing config
    "scripts/ci/unit-gates-applicable.sh",   # the decision itself
])
def test_a_change_that_can_affect_the_ui_gates_runs_them(repo, path):
    result = applicability(repo, change(repo, path), gate="ui")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ui-gates applicability" in result.stdout and "running the" in result.stdout


@pytest.mark.parametrize("path", [
    "docs/operations/ci-gates.md",
    "CHANGELOG.md",
    "herdr_engineering/cli.py",                  # python outside control_plane: unit-gates' business, not the browser's
    "tests/test_cli.py",
    "scripts/ci/unit-gates.sh",
    "docs/packages/notes.md",                    # contains a covered prefix; must not match on substring
])
def test_a_change_that_cannot_affect_the_ui_gates_is_skipped(repo, path):
    result = applicability(repo, change(repo, path), gate="ui")
    assert result.returncode == 3, (result.stdout, result.stderr)
    assert "ui-gates applicability" in result.stdout and "skipping" in result.stdout


def test_the_two_gates_decide_independently(repo):
    sha = change(repo, "herdr_engineering/cli.py")
    assert applicability(repo, sha).returncode == 0
    assert applicability(repo, sha, gate="ui").returncode == 3


def test_ui_gates_manual_and_push_events_always_run(repo):
    sha = change(repo, "docs/whatever.md")
    for event in ("manual", "push"):
        assert applicability(repo, sha, event=event, gate="ui").returncode == 0


@pytest.mark.parametrize("gate", ["unit", "ui"])
@pytest.mark.parametrize("event", ["manual", "push"])
def test_woodpecker_event_variable_manual_and_push_always_run(repo, gate, event):
    """Woodpecker exports CI_PIPELINE_EVENT and no CI_EVENT; reading only CI_EVENT turned a manual run green without running."""
    sha = change(repo, "docs/whatever.md")
    result = applicability(repo, sha, event=event, gate=gate)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "always runs the suite" in result.stdout


@pytest.mark.parametrize("gate", ["unit", "ui"])
def test_woodpecker_event_variable_pull_request_can_still_skip(repo, gate):
    result = applicability(repo, change(repo, "docs/whatever.md"), event="pull_request", gate=gate)
    assert result.returncode == 3, (result.stdout, result.stderr)


def test_legacy_ci_event_variable_is_still_honoured(repo):
    sha = change(repo, "docs/whatever.md")
    assert applicability(repo, sha, event="manual", gate="ui", event_var="CI_EVENT").returncode == 0


@pytest.mark.parametrize("path", ["pyproject.toml", "scripts/ci/journal.sh", "scripts/ci/cache-trust.sh"])
def test_ui_gates_dependencies_route_to_run(repo, path):
    result = applicability(repo, change(repo, path), gate="ui")
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_ui_gates_unresolvable_base_fails_open(repo):
    result = applicability(repo, git(repo, "rev-parse", "HEAD"), base="origin/no-such-branch", gate="ui")
    assert result.returncode == 0 and "fail open" in result.stderr


def test_an_unknown_gate_is_an_error_not_a_skip(repo):
    result = applicability(repo, git(repo, "rev-parse", "HEAD"), gate="nope")
    assert result.returncode not in (0, 3)


def test_ui_gates_is_no_longer_path_filtered():
    """A filtered pipeline never reports, so ci/woodpecker/pr/ui-gates could never be required."""
    triggers = yaml.safe_load(UI_GATES_YML)["when"]
    assert [t for t in triggers if t.get("event") == "pull_request"]
    assert [t for t in triggers if t.get("event") == "manual"], "a manual run must still run the gate"
    offenders = [t for t in triggers if "path" in t or "include" in t]
    assert not offenders, f"a path filter here re-creates the never-reports problem: {offenders}"


def test_ui_gates_skip_is_reported_rather_than_silently_absent():
    steps = {s["name"]: s for s in yaml.safe_load(UI_GATES_YML)["steps"]}
    assert list(steps) == ["checkout", "freshness", "integrate-main", "applicability", "ui-gates", "scope-cleanup"]
    applicability_cmds = steps["applicability"]["commands"]
    assert "rc=0; bash scripts/ci/unit-gates-applicable.sh ui || rc=$?" in applicability_cmds
    # the marker is touched only on rc 3; any other non-zero rc fails the step instead of skipping
    decision = next(c for c in applicability_cmds if c.startswith("if ["))
    assert 'if [ "$rc" = 3 ]; then touch .ci-ui-gates-not-applicable;' in decision
    assert 'elif [ "$rc" != 0 ]; then exit "$rc"; fi' in decision
    assert [c for c in applicability_cmds if "touch" in c] == [decision]
    gate_cmds = steps["ui-gates"]["commands"]
    guard = next(c for c in gate_cmds if c.startswith("if ["))
    assert gate_cmds.index(guard) < gate_cmds.index("bash scripts/ci/ui-gates.sh")
    assert "[ -f .ci-ui-gates-not-applicable ]" in guard
    assert "nothing to run" in guard and guard.rstrip().endswith("exit 0; fi")


# ------------------------------------------------------------------ ui-gates: the covered list cannot drift from what the gate uses ----

import re  # noqa: E402  (kept next to the tests that use it)


def _ui_covered(path: str) -> bool:
    """Ask the real script's own matcher, not a copy of its list."""
    script = (
        f'path="$1"; set -- ui; src="$(sed -n "/^gate=/,/^label=/p" {APPLICABLE})"; eval "$src"; path="$path"; '
        f'eval "$(sed -n "/^herdr_covered_path()/,/^}}/p" {APPLICABLE})"; herdr_covered_path'
    )
    return subprocess.run(["bash", "-c", script, "x", path], capture_output=True).returncode == 0


def _tracked(*patterns: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "--", *patterns], cwd=ROOT, capture_output=True, text=True, check=True)
    return [p for p in out.stdout.splitlines() if p]


def test_ui_gate_covered_helper_agrees_with_the_script():
    assert _ui_covered("packages/app.js") and not _ui_covered("CHANGELOG.md")


def test_every_ui_source_tree_and_root_ui_config_is_covered():
    """New UI sources (web client, static member/share pages, browser-test configs) must trigger the gate."""
    must_cover = _tracked(
        "packages", "tests/playwright", "tests/visual", "docs/assets/screenshots",
        "herdr_artifact_host/member_static", "herdr_artifact_host/share_static", "schemas",
        "playwright*.config.*", "eslint*.config.*", "tsconfig*.json", "package.json", "package-lock.json",
    )
    assert must_cover, "the tracked-file query found nothing; the test would pass vacuously"
    missed = [p for p in must_cover if not _ui_covered(p)]
    assert not missed, f"UI paths the gate ignores (add them to the `ui` list in unit-gates-applicable.sh): {missed[:10]}"


def test_every_file_ui_gates_sh_runs_or_sources_is_covered():
    script = (ROOT / "scripts" / "ci" / "ui-gates.sh").read_text()
    sourced = [f"scripts/ci/{m}" for m in re.findall(r'\. "\$\(dirname "\$0"\)/([\w.-]+\.sh)"', script)]
    assert sourced, "expected ui-gates.sh to source helper scripts"
    pkg = (ROOT / "package.json").read_text()
    referenced = re.findall(r"(?:tests|packages)/[\w./*!()-]+", pkg.split('"test:ui-gates"')[1].split("\n")[0])
    referenced += re.findall(r"node (tests/[\w./-]+)", pkg)
    missed = [p for p in sourced + referenced + ["scripts/ci/ui-gates.sh"] if not _ui_covered(p.split("*")[0].split("!")[0] or p)]
    assert not missed, f"the gate runs these but a change to them would skip it: {missed}"


def test_ui_gates_workflow_files_are_covered():
    for path in (".woodpecker/ui-gates.yml", "scripts/ci/unit-gates-applicable.sh", "scripts/ci/ui-gates.sh"):
        assert _ui_covered(path), path


WORKFLOWS = sorted((ROOT / ".woodpecker").glob("*.yml")) + sorted((ROOT / ".woodpecker").glob("*.yaml"))
assert WORKFLOWS, "no workflow files found under .woodpecker/"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_every_workflow_is_pinned_to_a_linux_cluster(workflow):
    # An unlabelled workflow is taken by any agent, including the darwin local agent, which has no
    # /etc/woodpecker-git-credentials and fails at checkout. Every workflow names the cluster that may run it.
    labels = yaml.safe_load(workflow.read_text()).get("labels") or {}
    assert labels.get("cluster") in {"hive", "hive-heavy"}, f"{workflow.name} has no cluster label"


def test_app_enrollment_runs_in_ui_gate():
    script = (ROOT / "scripts/ci/ui-gates.sh").read_text()
    assert "npx playwright test --config playwright.onboarding.config.ts" in script
    for path in ("playwright.onboarding.config.ts", "tests/playwright/app-enrollment.spec.ts",
                 "tests/playwright/enrollment-server.py", "packages/app-enrollment.js", "scripts/app_enrollment_discovery.py"):
        assert _ui_covered(path)
