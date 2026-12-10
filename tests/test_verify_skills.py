"""Verification skill set: installer semantics and the bundled checkers on real inputs."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install-verify-skills.py"
SKILLS = ("spec-contract", "verify-web", "verify-functional", "verify-deploy", "evidence-report")
STUB_SCAN = ROOT / "skills" / "verify-functional" / "scripts" / "stub_scan.sh"


def run(*args):
    return subprocess.run([sys.executable, str(INSTALL), *args], capture_output=True, text=True, check=False)


def test_every_skill_has_frontmatter_naming_itself():
    for s in SKILLS:
        text = (ROOT / "skills" / s / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {s}\ndescription: "), s


def test_installs_all_skills_into_all_harnesses_and_is_idempotent(tmp_path):
    first = run("--home", str(tmp_path))
    assert first.returncode == 0, first.stdout + first.stderr
    for d in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills"):
        for s in SKILLS:
            link = tmp_path / d / s
            assert link.is_symlink() and (link / "SKILL.md").is_file()
    again = json.loads(run("--home", str(tmp_path)).stdout)
    assert {row["status"] for row in again["links"].values()} == {"unchanged"}


def test_never_replaces_a_foreign_skill(tmp_path):
    own = tmp_path / ".codex/skills/verify-web"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine")
    r = run("--home", str(tmp_path))
    assert r.returncode == 1
    assert (own / "SKILL.md").read_text() == "mine"
    assert not (tmp_path / ".claude/skills/verify-web").exists()  # all-or-nothing


def test_activation_block_is_managed_and_preserves_user_text(tmp_path):
    agents = tmp_path / ".pi/agent/AGENTS.md"
    agents.parent.mkdir(parents=True)
    agents.write_text("# my rules\n- keep me\n")
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    text = agents.read_text()
    assert text.startswith("# my rules\n- keep me\n")
    assert text.count("<!-- HERDR:VERIFY:START -->") == 1
    assert "~/.pi/agent/skills/evidence-report/SKILL.md" in text


def test_stub_scan_flags_a_stand_in_module_and_passes_clean_code(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "engine.py").write_text("def denoise(mz):\n    return [m for m in mz if m < 100]\n")
    (clean / "tests").mkdir()
    (clean / "tests" / "test_engine.py").write_text("# a mock here is fine, tests are excluded\n")
    assert subprocess.run(["bash", str(STUB_SCAN), str(clean)], capture_output=True).returncode == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "denoise.py").write_text('"""Stub denoise module for Python 3.9"""\ndef denoise(mz):\n    return mz\n')
    r = subprocess.run(["bash", str(STUB_SCAN), str(dirty)], capture_output=True, text=True)
    assert r.returncode == 2
    assert "denoise.py:1" in r.stdout


def test_definition_of_done_is_in_the_contract_and_the_report():
    contract = (ROOT / "skills" / "spec-contract" / "SKILL.md").read_text()
    report = (ROOT / "skills" / "evidence-report" / "SKILL.md").read_text()
    for row in ("| D1 |", "| D2 |", "| D3 |"):
        assert row in contract and row in report
    assert "it compiles, all\n  local tests pass" in contract


def test_skills_guide_rather_than_block():
    for s in SKILLS:
        text = (ROOT / "skills" / s / "SKILL.md").read_text()
        assert "BLOCKED" not in text and "is blocked" not in text and "blocker" not in text, s
    assert "blocker" not in STUB_SCAN.read_text()


def _serve(directory, index_html):
    import http.server
    import threading
    from functools import partial

    (directory / "index.html").write_text(index_html)
    (directory / "healthz").write_text("ok")
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_probe_fails_on_a_default_server_page_and_passes_a_real_one(tmp_path):
    probe = ROOT / "skills" / "verify-deploy" / "scripts" / "probe.sh"
    default_dir, real_dir = tmp_path / "default", tmp_path / "real"
    default_dir.mkdir()
    real_dir.mkdir()
    default = _serve(default_dir, "<html><title>HTTP Server Test Page powered by: Rocky Linux</title></html>")
    real = _serve(real_dir, "<html><title>GC-BinBase MCP</title></html>")
    try:
        for server, want in ((default, "serves the web server's default page"), (real, "PASS  GET / 200")):
            url = f"http://127.0.0.1:{server.server_address[1]}"
            out = subprocess.run(["bash", str(probe), url], capture_output=True, text=True).stdout
            line = next(x for x in out.splitlines() if "GET / " in x)
            assert want in line, out
    finally:
        default.shutdown()
        real.shutdown()


def test_interfaces_come_from_code_not_guesses(tmp_path):
    contract = (ROOT / "skills" / "spec-contract" / "SKILL.md").read_text()
    assert "## 3. Resolve interfaces from code, not memory" in contract
    assert run("--home", str(tmp_path), "--harness", "claude", "--activate").returncode == 0
    block = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert "Never guess an interface" in block and "install" in block


def test_block_carries_the_unstuck_guidance_each_line_one_rule_and_action(tmp_path):
    assert run("--home", str(tmp_path), "--harness", "codex", "--activate").returncode == 0
    block = (tmp_path / ".codex" / "AGENTS.md").read_text()
    for needle in ("- Waiting: never sleep-and-poll", "run_in_background + one Monitor `until <check>; do sleep 5; done`",
                   "`gh pr checks <n> --watch --fail-fast`", "`gh run watch --exit-status`", "exit 8 means pending",
                   "- Denied: if a tool call is denied or blocked, do not retry a variant",
                   "- SSH: fleet ssh is `ssh -o BatchMode=yes <host> ...`", "`herdr-eng doctor ssh <host>`",
                   "never search ~/.ssh, vaults or key paths", "- Help first:", "`herdr-eng <sub> --help`",
                   "- Repetition:", "never a third identical call", "- Owner questions:", "take the\n  safe default",
                   "- Secrets:", "~/.config/herdr-engineering/secrets/<NAME>", "`herdr-eng secret run --env VAR=NAME -- cmd`",
                   "`herdr-eng secret path NAME`", "never print, cat or paste a value"):
        assert needle in block, needle
    assert len(block.splitlines()) < 60  # the block stays short
