"""Secrets and hygiene scan: runtime-built fake tokens, real git facts, and a proof that no secret reaches any output."""
import json
import re
import sqlite3
import time

import pytest

from herdr_engineering import fleet_scan as sc
from herdr_engineering import fleet_sweep_store as st
from herdr_engineering import fleet_triage as ft
from herdr_engineering.fleet_scan import FindingKind as K
from tests.fleet_world import pane_for, probe
from tests.test_fleet_sweep_triage_run import NOW, base_repos, report, repos  # noqa: F401
from tests.test_fleet_triage import pane

# fake tokens are assembled at runtime so no literal secret sits in the repository
GH = "ghp_" + "A1b2C3d4E5" * 4
AWS = "AKIA" + "QWERTYUIOPASDFGH"
SLACK = "xoxb-" + "1234567890-abcdefghijKL"
API = "sk-ant-" + "Zq9Xv3" * 6
JWT = "eyJ" + "hbGciOiJIUzI1" + "." + "eyJzdWIiOiIxMjM0NTY3" + "." + "SflKxwRJSMeKKF2QT4fwpM"
GENERIC = "q8Zx3Lm9Vb2Nc7Rt4Yh1"
KEY_BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"
PRIVATE = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{KEY_BODY}\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
SECRETS = [GH, AWS, SLACK, API, JWT, GENERIC, KEY_BODY]


def scan(text, pane_id="w1:p1", host="local"):
    return sc.scan_tail(host, pane_id, text)


@pytest.mark.parametrize("secret,kind", [(GH, K.SECRET_GITHUB_TOKEN), (AWS, K.SECRET_AWS_KEY), (SLACK, K.SECRET_SLACK_TOKEN),
                                         (API, K.SECRET_API_KEY), (JWT, K.SECRET_JWT)])
def test_each_provider_token_shape_is_found_with_a_redacted_preview_and_a_line_pointer(secret, kind):
    found = scan(f"line one\nexport X={secret}\nlast")
    assert [f.kind for f in found] == [kind]
    f = found[0]
    assert f.preview == secret[:4] + "…" + secret[-2:] and f.evidence == "pane w1:p1 line 2" and f.severity.value in ("critical", "high")
    assert secret not in json.dumps(f.to_dict()) and "never run" not in f.action          # advice only, never an executable
    assert f.fingerprint and secret not in f.fingerprint and re.fullmatch(r"[0-9a-f]{12}", f.fingerprint)


def test_a_generic_credential_assignment_needs_a_high_entropy_value():
    assert [f.kind for f in scan(f"API_KEY={GENERIC}")] == [K.SECRET_GENERIC]
    for harmless in ("API_KEY=your_api_key_here_please", "TOKEN=$GITHUB_TOKEN_VALUE", "PASSWORD=changeme-changeme", "SECRET_KEY=aaaaaaaaaaaaaaaa",
                     "export SOME_TOKEN=<redacted-token>", "KEY=./relative/path/to/file", "retries=5", "token: ${{ secrets.TOKEN }}"):
        assert scan(harmless) == [], harmless


def test_a_repeated_secret_is_one_finding_with_an_occurrence_count():
    found = scan(f"{GH}\nmiddle\n{GH}\nand {GH} again")
    assert len(found) == 1 and found[0].occurrences == 3 and found[0].evidence.endswith("line 1")


def test_a_private_key_block_is_one_finding_and_its_body_is_never_a_second_one():
    found = scan(f"ssh key follows\n{PRIVATE}\ndone")
    assert [f.kind for f in found] == [K.SECRET_PRIVATE_KEY] and found[0].preview == "private key block (not shown)"
    assert KEY_BODY not in json.dumps(found[0].to_dict())


def test_redaction_keeps_the_line_count_hides_every_secret_and_is_idempotent():
    text = "\n".join(["a", f"token {GH} here", PRIVATE, f"AWS_KEY={AWS} and {SLACK}", f"Bearer {JWT}", f"API_KEY={GENERIC}", "end"])
    out = sc.redact_text(text)
    assert len(out.split("\n")) == len(text.split("\n"))
    assert not any(s in out for s in SECRETS) and "[REDACTED:secret_github_token ghp_…" in out and "[REDACTED:secret_private_key]" in out
    assert sc.redact_text(out) == out
    assert [f for f in scan(out) if f.kind.is_secret] == []            # nothing left for a second scan to find
    assert sc.redact_value("short") == "…" and sc.redact_line(f"x {GH}").count("ghp_") == 1


def test_a_private_key_that_runs_past_the_end_of_the_tail_is_blanked_to_the_end():
    out = sc.redact_text(f"-----BEGIN RSA PRIVATE KEY-----\n{KEY_BODY}\nmore body")
    assert KEY_BODY not in out and "more body" not in out


@pytest.mark.parametrize("line,kind", [
    ("aws ec2 authorize-security-group-ingress --group-id sg-1 --port 22 --cidr 0.0.0.0/0", K.TEMP_FIREWALL_RULE),
    ("sudo ufw allow 22/tcp from anywhere", K.TEMP_FIREWALL_RULE),
    ("gh pr merge 12 --admin --squash", K.ADMIN_MERGE),
    ("chmod -R 777 /srv/data", K.CHMOD_777),
    ("git commit --no-verify -m wip", K.DISABLED_VERIFICATION),
    ("export NODE_TLS_REJECT_UNAUTHORIZED=0", K.DISABLED_VERIFICATION),
])
def test_hygiene_lines_are_found(line, kind):
    found = scan(f"ran:\n{line}\n")
    assert [f.kind for f in found] == [kind] and found[0].evidence == "pane w1:p1 line 2"


@pytest.mark.parametrize("add,undone", [
    ("aws ec2 authorize-security-group-ingress --group-id sg-1 --port 22", "aws ec2 revoke-security-group-ingress --group-id sg-1 --port 22"),
    ("sudo ufw allow 22/tcp", "sudo ufw delete allow 22/tcp"),
    ("chmod 777 /srv/data", "chmod 755 /srv/data"),
    ("git commit --no-verify", "re-enabled the hooks"),
])
def test_a_later_line_that_undoes_the_change_clears_the_finding(add, undone):
    assert scan(f"{add}\nother work\n{undone}\n") == []
    assert len(scan(f"{undone}\nother work\n{add}\n")) == 1          # undone BEFORE it was added: still open


def test_scan_never_matches_ordinary_prose_or_chrome():
    quiet = ("Implemented the feature.\nAll 120 tests pass.\n> \n? for shortcuts\nThe merge was approved by a reviewer.\n"
             "We discussed chmod 755 for the scripts and a firewall review next week.")
    assert scan(quiet) == []


# ---- probe facts (real git) ---------------------------------------------------------------------------------
def test_unpublished_branches_and_old_unpushed_commits_come_from_real_git_facts(world):
    w = world.clone("proj", "feat/unpublished")
    world.commit(w, "f.py")
    repo = dict(probe(w), gh_state="ok")
    doc = {"panes": [pane_for(w)], "repos": [repo]}
    kinds = {f.kind for f in sc.scan_probe(doc, unpushed_days=0.0)}
    assert K.BRANCH_UNPUBLISHED in kinds and K.UNPUSHED_OLD in kinds
    assert K.UNPUSHED_OLD not in {f.kind for f in sc.scan_probe(doc, unpushed_days=3.0)}       # a fresh commit is not old yet
    world.publish(w)
    published = {"panes": doc["panes"], "repos": [dict(probe(w), gh_state="ok")]}
    # pytest's own checkout lives under tmp, which is a finding of its own; the unpublished-branch ones are gone
    assert {f.kind for f in sc.scan_probe(published, unpushed_days=0.0)} == {K.TMP_WORK}


def test_work_under_tmp_and_disk_pressure_are_findings_and_normal_paths_are_not():
    here = pane(repo="/Users/u/proj", cwd="/Users/u/proj")
    scratch = pane(repo="/private/tmp/claude-1/x/work", cwd="/private/tmp/claude-1/x/work", pane_id="w1:p2")
    r = {"host": "local", "toplevel": "/private/tmp/claude-1/x/work", "dirty": 2, "branch": "b", "default_branch": "main"}
    big = {"host": "local", "toplevel": "/Users/u/proj", "branch": "main", "default_branch": "main", "disk": {"target": 9 * 1024 ** 3, "node_modules": 10}}
    found = sc.scan_probe({"panes": [here, scratch], "repos": [r, big]})
    assert {f.kind for f in found} == {K.TMP_WORK, K.DISK_PRESSURE}
    tmp = next(f for f in found if f.kind is K.TMP_WORK)
    assert tmp.severity is sc.Severity.HIGH and not sc.in_tmp("/Users/u/proj") and sc.in_tmp("/var/folders/ab/T/x")


def test_annotate_adds_secret_and_hygiene_reasons_without_changing_the_verdict():
    doc = {"panes": [pane(pane_id="w1:p1"), pane(pane_id="w1:p2", repo="/r2", cwd="/r2")], "repos": []}
    tails = {("local", "w1:p1"): f"AWS={AWS}", ("local", "w1:p2"): "chmod 777 /x"}
    verdicts = ft.triage(doc, {}, {}, ft.TriageConfig(), NOW)
    out = sc.annotate(verdicts, sc.scan_document(doc, tails))
    assert ft.Reason.SECRET_EXPOSED in out[0].reasons and ft.Reason.HYGIENE_HINT in out[1].reasons
    assert [v.verdict for v in out] == [v.verdict for v in verdicts] and sc.annotate(verdicts, []) == verdicts


def test_findings_are_stored_deduplicated_ignorable_and_resolve_when_gone(tmp_path):
    f = scan(f"{GH}\nchmod 777 /x")
    with st.Store(tmp_path / "s.sqlite") as store:
        store.record_findings(NOW, f, {"local"})
        store.record_findings(NOW + 60, f, {"local"})
        assert len(store.active_findings()) == 2
        secret = next(x for x in f if x.kind.is_secret)
        store.ignore(secret.fingerprint, NOW)
        assert [x.kind for x in store.active_findings()] == [K.CHMOD_777]
        assert len(store.active_findings(include_ignored=True)) == 2
        with pytest.raises(st.StoreError):
            store.ignore("not-a-fingerprint", NOW)
        store.record_findings(NOW + 120, [], {"bender"})                 # a host that did not answer resolves nothing
        assert len(store.active_findings(include_ignored=True)) == 2
        store.record_findings(NOW + 180, [], {"local"})
        assert store.active_findings(include_ignored=True) == []
        assert sc.Finding.from_dict(secret.to_dict()) == secret


def test_render_lists_findings_with_a_fingerprint_to_ignore():
    text = sc.render_findings(scan(f"{GH}"), ignored=2)
    assert "secret_github_token" in text and "--ignore" in text and "2 ignored" in text and GH not in text
    assert sc.render_findings([]) == "scan: no findings"


# ---- the leak proof: scan, store, JSON, log and tail files ---------------------------------------------------
def test_no_secret_reaches_the_store_the_json_the_tail_files_or_the_output(repos, tmp_path, capsys):          # noqa: F811
    store_path = tmp_path / "state" / "s.sqlite"
    tail = f"deploying\nexport GITHUB_TOKEN={GH}\nAKIA key {AWS}\nslack {SLACK}\nkey {API}\n{JWT}\nPASSWORD={GENERIC}\n{PRIVATE}\nall done\n"
    assert report(repos, tmp_path, store_path, tails={("local", "w14:p7"): tail}, as_json=True) == 0
    stdout = capsys.readouterr().out
    doc = json.loads(stdout)
    kinds = {f["kind"] for f in doc["findings"]}
    assert {"secret_github_token", "secret_aws_key", "secret_slack_token", "secret_api_key", "secret_jwt", "secret_generic",
            "secret_private_key"} <= kinds
    blobs = [stdout]
    for path in (tmp_path / "out").rglob("*"):
        if path.is_file():
            blobs.append(path.read_text(errors="replace"))
    for path in store_path.parent.glob("s.sqlite*"):
        blobs.append(path.read_bytes().decode("latin-1"))
    with st.Store(store_path) as store:
        blobs.append(json.dumps([f.to_dict() for f in store.active_findings()]))
        assert any(f.kind.is_secret for f in store.active_findings())
    joined = "\n".join(blobs)
    for secret in SECRETS:
        assert secret not in joined, f"a secret leaked: {secret[:6]}…"
    tail_file = next((tmp_path / "out" / "run").rglob("*w14*p7*"))
    assert "[REDACTED:secret_github_token ghp_…" in tail_file.read_text()
    assert sqlite3.connect(store_path).execute("SELECT count(*) FROM scan_findings").fetchone()[0] >= 7


def test_a_secret_in_a_pane_title_is_redacted_too(repos, tmp_path, capsys, monkeypatch):               # noqa: F811
    from herdr_engineering import fleet_sweep as fs
    results, tails = __import__("tests.test_fleet_sweep_triage_run", fromlist=["collect"]).collect(repos)
    results[0].panes[0].title = f"deploy with {GH}"
    fs.report(results, tails, tmp_path / "out" / "run", tmp_path, True, fs.Mode(use_store=False), NOW)
    assert GH not in capsys.readouterr().out and GH not in (tmp_path / "out" / "run" / "sweep.json").read_text()


# ---- CLI: sweep scan / sweep conflicts ------------------------------------------------------------------------
def _cli(args):
    from herdr_engineering import cli
    return cli.main(["sweep", *args])


def test_cli_scan_lists_findings_ignores_one_by_fingerprint_and_never_prints_the_value(tmp_path, capsys):
    path = tmp_path / "s.sqlite"
    found = scan(f"{GH}\nchmod 777 /x")
    with st.Store(path) as s:
        s.record_findings(time.time(), found, {"local"})
    assert _cli(["scan", "--store", str(path), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert {f["kind"] for f in doc["findings"]} == {"secret_github_token", "chmod_777"} and GH not in json.dumps(doc)
    fp = next(f["fingerprint"] for f in doc["findings"] if f["kind"] == "secret_github_token")
    assert _cli(["scan", "--store", str(path), "--ignore", fp]) == 0
    out = capsys.readouterr().out
    assert f"ignoring finding {fp}" in out and "1 ignored" in out and "secret_github_token" not in out.split("ignoring finding")[1]
    assert _cli(["scan", "--store", str(path), "--ignore", "nope"]) == 2


def test_cli_conflicts_prints_the_stored_conflicts(tmp_path, capsys):
    from herdr_engineering import fleet_conflicts as cf
    path = tmp_path / "s.sqlite"
    a = dict(host="local", branch="feat/a", toplevel="/w/a", default_branch="main", files_changed=["x.py"], added_files=[], origin_url="u/r")
    doc = {"panes": [{"host": "local", "pane_id": "w1:p1", "repo": "/w/a"}, {"host": "local", "pane_id": "w1:p2", "repo": "/w/b"}],
           "repos": [a, dict(a, branch="feat/b", toplevel="/w/b")]}
    with st.Store(path) as s:
        s.record_conflicts(time.time(), cf.find_conflicts(doc), {"local"})
    assert _cli(["conflicts", "--store", str(path)]) == 0
    assert "file_overlap" in capsys.readouterr().out
    assert _cli(["conflicts", "--store", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["conflicts"][0]["kind"] == "file_overlap"
