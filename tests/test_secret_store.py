"""Local secret store: real files under tmp_path with HOME pointed there; CLI exercised in-process and
(for `secret run`, which execs) in a real subprocess. A sentinel value must never appear in output."""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from herdr_engineering import secrets as store
from herdr_engineering.cli import main

SENTINEL = "S3NT1NEL-value-9f2c"
REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    reg = tmp_path / "reg.yaml"
    reg.write_text(yaml.safe_dump({"secrets": [
        {"name": "ALPHA_KEY", "hosts": ["all"]},
        {"name": "BETA_KEY", "hosts": ["otherhost"]},
        {"name": "GAMMA_KEY", "hosts": ["all"], "optional": True},
        {"name": "EXT_CREDS", "hosts": ["all"], "external": True},
    ]}))
    monkeypatch.setenv("HERDR_SECRETS_REGISTRY", str(reg))
    for v in ("ALPHA_KEY", "ALPHA_KEY_FILE", "HERDR_LLM_API_KEY", "HERDR_LLM_API_KEY_FILE"):
        monkeypatch.delenv(v, raising=False)
    return tmp_path


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def set_secret(monkeypatch, name, value=SENTINEL):
    import io
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(value.encode())))
    return main(["secret", "set", name])


def test_dir_creates_0700(home, capsys):
    assert main(["secret", "dir"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == str(home / ".config/herdr-engineering/secrets")
    assert mode(out) == 0o700


def test_set_path_roundtrip_and_perms(home, monkeypatch, capsys):
    assert set_secret(monkeypatch, "ALPHA_KEY", SENTINEL + "\n") == 0
    p = home / ".config/herdr-engineering/secrets/ALPHA_KEY"
    assert mode(p) == 0o600 and p.read_text() == SENTINEL      # one trailing newline stripped
    capsys.readouterr()
    assert main(["secret", "path", "ALPHA_KEY"]) == 0
    assert capsys.readouterr().out.strip() == str(p)
    assert store.read_secret("ALPHA_KEY", {}) == SENTINEL


def test_path_missing_exits_1_with_fix(home, capsys):
    assert main(["secret", "path", "ALPHA_KEY"]) == 1
    assert "not set: run `herdr-eng secret set ALPHA_KEY`" in capsys.readouterr().err


def test_set_refuses_empty_and_bad_name(home, monkeypatch, capsys):
    assert set_secret(monkeypatch, "ALPHA_KEY", "\n") == 1
    assert not (home / ".config/herdr-engineering/secrets/ALPHA_KEY").exists()
    assert set_secret(monkeypatch, "lower") == 1
    assert "invalid secret name" in capsys.readouterr().err


def test_atomic_write_leaves_no_temp_and_replaces(home):
    store.write_secret("ALPHA_KEY", "one")
    store.write_secret("ALPHA_KEY", "two")
    d = home / ".config/herdr-engineering/secrets"
    assert [p.name for p in d.iterdir()] == ["ALPHA_KEY"]
    assert (d / "ALPHA_KEY").read_text() == "two" and mode(d / "ALPHA_KEY") == 0o600


def test_failed_rename_cleans_up_the_temp_file(home):
    d = store.ensure_secrets_dir()
    (d / "ALPHA_KEY").mkdir()                            # real failure: rename onto a directory
    with pytest.raises(OSError):
        store.write_secret("ALPHA_KEY", SENTINEL)
    assert [p.name for p in d.iterdir()] == ["ALPHA_KEY"]


def test_list_flags_and_never_values(home, capsys):
    store.write_secret("ALPHA_KEY", SENTINEL)
    store.write_secret("STRAY_ONE", SENTINEL)
    os.chmod(home / ".config/herdr-engineering/secrets/STRAY_ONE", 0o644)
    capsys.readouterr()
    assert main(["secret", "list", "--json"]) == 0
    raw = capsys.readouterr().out
    assert SENTINEL not in raw
    status = {e["name"]: e["status"] for e in json.loads(raw)["secrets"]}
    assert status == {"ALPHA_KEY": "ok", "STRAY_ONE": "bad-mode", "GAMMA_KEY": "optional-missing"}
    assert main(["secret", "list"]) == 0
    text = capsys.readouterr().out
    assert SENTINEL not in text and "fix: herdr-eng secret fix-perms" in text


def test_list_missing_and_unregistered(home):
    store.write_secret("STRAY_ONE", "x")
    st = {e.name: e.status for e in store.list_entries("bigmac")}
    assert st["ALPHA_KEY"] == "missing" and st["STRAY_ONE"] == "unregistered"
    assert "BETA_KEY" not in st                       # other host's scope
    assert {e.name for e in store.list_entries("otherhost")} >= {"BETA_KEY"}
    assert "EXT_CREDS" not in st                      # external: documented only


def test_fix_perms(home, capsys):
    store.write_secret("ALPHA_KEY", "v")
    d = home / ".config/herdr-engineering/secrets"
    os.chmod(d, 0o755)
    os.chmod(d / "ALPHA_KEY", 0o640)
    assert main(["secret", "check", "ALPHA_KEY"]) == 1
    assert main(["secret", "fix-perms"]) == 0
    assert mode(d) == 0o700 and mode(d / "ALPHA_KEY") == 0o600
    assert main(["secret", "check", "ALPHA_KEY"]) == 0


def test_check_lists_missing(home, capsys):
    store.write_secret("ALPHA_KEY", "v")
    capsys.readouterr()
    assert main(["secret", "check", "ALPHA_KEY", "BETA_KEY"]) == 1
    out = capsys.readouterr().out
    assert "BETA_KEY: missing" in out and "ALPHA_KEY" not in out


def test_import_copies_without_printing(home, tmp_path, capsys):
    src = tmp_path / "old-pass"
    src.write_text(SENTINEL + "\n")
    assert main(["secret", "import", "ALPHA_KEY", str(src)]) == 0
    cap = capsys.readouterr()
    assert SENTINEL not in cap.out + cap.err
    assert store.read_secret("ALPHA_KEY", {}) == SENTINEL
    assert main(["secret", "import", "ALPHA_KEY", str(tmp_path / "nope")]) == 1


def _run_cli(home, *argv):
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *argv],
                          capture_output=True, text=True, env=env, cwd=REPO)


def test_run_injects_env_into_child_only(home):
    store.write_secret("ALPHA_KEY", SENTINEL)
    store.write_secret("GAMMA_KEY", "second")
    code = "import os,sys;sys.stdout.write(os.environ['A']+'|'+os.environ['GAMMA_KEY'])"
    r = _run_cli(home, "secret", "run", "--env", "A=ALPHA_KEY", "--env", "GAMMA_KEY", "--",
                 sys.executable, "-c", code)
    assert r.returncode == 0 and r.stdout == f"{SENTINEL}|second"
    assert SENTINEL not in r.stderr


def test_run_missing_secret_exits_1_naming_it(home):
    r = _run_cli(home, "secret", "run", "--env", "X=BETA_KEY", "--", sys.executable, "-c", "print(1)")
    assert r.returncode == 1 and "BETA_KEY" in r.stderr and r.stdout == ""


def test_run_ignores_parent_env_value(home, monkeypatch):
    monkeypatch.setenv("BETA_KEY", SENTINEL)
    r = _run_cli(home, "secret", "run", "--env", "X=BETA_KEY", "--", sys.executable, "-c", "print(1)")
    assert r.returncode == 1


def test_read_secret_precedence(home, tmp_path):
    store.write_secret("ALPHA_KEY", "from-store")
    f = tmp_path / "keyfile"
    f.write_text("from-file\n")
    os.chmod(f, 0o600)
    assert store.read_secret("ALPHA_KEY", {}) == "from-store"
    assert store.read_secret("ALPHA_KEY", {"ALPHA_KEY_FILE": str(f)}) == "from-file"
    assert store.read_secret("ALPHA_KEY", {"ALPHA_KEY_FILE": str(f), "ALPHA_KEY": "from-env"}) == "from-env"
    assert store.read_secret("ALPHA_KEY", {"ALPHA_KEY": " "}) == "from-store"
    assert store.read_secret("BETA_KEY", {}) is None


def test_llm_key_legacy_fallback(home):
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy-val\n")
    os.chmod(legacy, 0o600)
    assert store.read_secret("HERDR_LLM_API_KEY", {}) == "legacy-val"
    assert store.read_secret("ALPHA_KEY", {}) is None
    store.write_secret("HERDR_LLM_API_KEY", "new-val")
    assert store.read_secret("HERDR_LLM_API_KEY", {}) == "new-val"


def test_real_registry_has_the_seeded_names_and_is_value_free():
    reg = {r.name: r for r in store.load_registry(REPO / "herdr_engineering" / "secrets_registry.yaml")}
    for n in ("HERDR_LLM_API_KEY", "METABOLOMICS_LLM_API_KEY", "GH_TOKEN", "HERDR_ENGINEERING_FABRIC_TOKEN",
              "HERDR_ASSISTANT_TOKEN", "HERDR_COLLAB_TOKEN", "HERDR_JOIN_TOKEN", "HERDR_AGENT_OPS_TOKEN",
              "HERDR_CP_PG_PASSWORD", "HERDR_CP_MINIO_PASSWORD", "HERDR_MEMORY_DB_PASSWORD",
              "FIEHNLAB_ANSIBLE_VAULT_PASS"):
        assert n in reg
    assert reg["AWS_CREDENTIALS"].external


def test_registry_legacy_llm_key_counts_as_present(home, monkeypatch):
    monkeypatch.setenv("HERDR_SECRETS_REGISTRY", str(REPO / "herdr_engineering" / "secrets_registry.yaml"))
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("v")
    os.chmod(legacy, 0o600)
    st = {e.name: e.status for e in store.list_entries("zzz")}
    assert st["HERDR_LLM_API_KEY"] == "legacy" and st["METABOLOMICS_LLM_API_KEY"] == "missing"


def test_doctor_secrets_check(home):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    r = DoctorReport()
    _add_secrets(r)
    c = next(c for c in r.checks if c.name == "secrets")
    assert c.status == "warn" and "herdr-eng secret set ALPHA_KEY" in c.detail
    store.write_secret("ALPHA_KEY", SENTINEL)
    os.chmod(home / ".config/herdr-engineering/secrets/ALPHA_KEY", 0o644)
    r = DoctorReport()
    _add_secrets(r)
    c = next(c for c in r.checks if c.name == "secrets")
    assert "fix-perms" in c.detail and SENTINEL not in json.dumps(c.to_dict())
    main(["secret", "fix-perms"])
    r = DoctorReport()
    _add_secrets(r)
    assert next(c for c in r.checks if c.name == "secrets").status == "ok"


def test_fabric_and_assistant_tokens_fall_back_to_store(home, monkeypatch):
    from herdr_engineering import fabric
    from herdr_engineering.assistant_cli import AssistantConfig
    for v in ("HERDR_ENGINEERING_FABRIC_TOKEN", "HERDR_ENGINEERING_FABRIC_TOKEN_FILE",
              "HERDR_ASSISTANT_TOKEN", "HERDR_ASSISTANT_TOKEN_FILE"):
        monkeypatch.delenv(v, raising=False)
    store.write_secret("HERDR_ENGINEERING_FABRIC_TOKEN", "fab-tok")
    store.write_secret("HERDR_ASSISTANT_TOKEN", "asst-tok")
    assert fabric.read_fabric_token(strict=False) == "fab-tok"
    assert AssistantConfig.from_env().token == "asst-tok"
    monkeypatch.setenv("HERDR_ASSISTANT_TOKEN", "env-tok")
    assert AssistantConfig.from_env().token == "env-tok"


def test_fleet_setup_has_secret_dir_and_git_identity():
    play = (REPO / "ansible" / "playbooks" / "site.yml").read_text()
    tasks = {t["name"]: t for t in yaml.safe_load(play)[0]["tasks"]}
    d = tasks["Create the local secret store directory (0700)"]["ansible.builtin.file"]
    assert d["path"].endswith("/secrets") and d["mode"] == "0700" and d["state"] == "directory"
    git = tasks["Set the global git identity for the fleet user"]
    assert {(i["key"], i["value"]) for i in git["loop"]} == {
        ("user.name", "Gert Wohlgemuth"), ("user.email", "berlinguyinca@gmail.com")}
    assert git["become"] is False and "safe.directory" not in play


def test_the_registry_is_package_data_so_an_installed_copy_finds_it(monkeypatch):
    # The installed herdr-eng is a non-editable copy: a registry outside the package would be missing there.
    import tomllib
    from pathlib import Path

    from herdr_engineering import secrets as store
    monkeypatch.delenv(store.REGISTRY_ENV, raising=False)
    path = store.registry_path()
    assert path.parent == Path(store.__file__).resolve().parent and path.is_file()
    pyproject = tomllib.loads((Path(store.__file__).resolve().parent.parent / "pyproject.toml").read_text())
    assert path.name in pyproject["tool"]["setuptools"]["package-data"]["herdr_engineering"]
    assert {e.name for e in store.load_registry()} >= {"HERDR_LLM_API_KEY", "METABOLOMICS_LLM_API_KEY"}


def test_reader_refuses_group_or_world_readable_files(home):
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    assert store.read_secret("ALPHA_KEY", {}) == "tok"
    for bad in (0o640, 0o604, 0o644):
        os.chmod(p, bad)
        assert store.read_secret("ALPHA_KEY", {}) is None
        assert "want 0600" in store.file_problem(p)


def test_reader_does_not_block_on_a_fifo_and_refuses_it(home):
    d = store.ensure_secrets_dir()
    fifo = d / "ALPHA_KEY"
    os.mkfifo(fifo, 0o600)
    code = ("import sys; from herdr_engineering import secrets as s; "
            "sys.exit(0 if s.read_secret('ALPHA_KEY', {}) is None else 1)")
    r = subprocess.run([sys.executable, "-c", code], env={**os.environ, "HOME": str(home)},
                       timeout=20, capture_output=True)
    assert r.returncode == 0
    assert "not a regular file" in store.file_problem(fifo)


def test_oversize_file_is_refused_not_truncated(home):
    d = store.ensure_secrets_dir()
    p = d / "ALPHA_KEY"
    p.write_bytes(b"a" * (store.MAX_SECRET_BYTES + 1))
    os.chmod(p, 0o600)
    assert store.read_secret("ALPHA_KEY", {}) is None
    assert "larger than" in store.file_problem(p)
    p.write_bytes(b"a" * store.MAX_SECRET_BYTES)
    assert store.read_secret("ALPHA_KEY", {}) == "a" * store.MAX_SECRET_BYTES


def test_set_and_import_reject_oversize_input(home, tmp_path, monkeypatch, capsys):
    big = "b" * (store.MAX_SECRET_BYTES + 10)
    assert set_secret(monkeypatch, "ALPHA_KEY", big + "\r\n") == 1
    assert not store.secret_path("ALPHA_KEY").exists()
    src = tmp_path / "big.txt"
    src.write_text(big + "\r\n")
    assert main(["secret", "import", "ALPHA_KEY", str(src)]) == 1
    assert not store.secret_path("ALPHA_KEY").exists()
    ok = "c" * store.MAX_SECRET_BYTES
    assert set_secret(monkeypatch, "ALPHA_KEY", ok + "\r\n") == 0
    assert store.read_secret("ALPHA_KEY", {}) == ok


def test_check_and_path_cover_legacy_file_and_symlinks(home, tmp_path, capsys):
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy-val\n")
    os.chmod(legacy, 0o644)
    assert main(["secret", "check", "HERDR_LLM_API_KEY"]) == 1
    assert "want 0600" in capsys.readouterr().out
    assert main(["secret", "path", "HERDR_LLM_API_KEY"]) == 1
    os.chmod(legacy, 0o600)
    assert main(["secret", "check", "HERDR_LLM_API_KEY"]) == 0
    assert main(["secret", "path", "HERDR_LLM_API_KEY"]) == 0
    capsys.readouterr()
    target = tmp_path / "elsewhere"
    target.write_text("x\n")
    os.chmod(target, 0o600)
    d = store.ensure_secrets_dir()
    os.symlink(target, d / "ALPHA_KEY")
    assert store.read_secret("ALPHA_KEY", {}) is None
    assert main(["secret", "check", "ALPHA_KEY"]) == 1
    assert "symlink" in capsys.readouterr().out
    assert main(["secret", "path", "ALPHA_KEY"]) == 1


def test_built_wheel_contains_the_registry(tmp_path):
    # Not `slow`: that marker is reserved for the one serial tail (scripts/ci/unit-shard.py check).
    uv = [sys.executable, "-m", "uv"]  # CI installs uv into the venv (ci-tools extra) and never skips this
    if importlib.util.find_spec("uv") is None and not os.environ.get("CI"):
        if not shutil.which("uv"):
            pytest.skip("uv lives in the ci-tools extra (installed by scripts/ci/unit-gates.sh)")
        uv = [shutil.which("uv")]
    out = tmp_path / "dist"
    r = subprocess.run([*uv, "build", "--wheel", "-o", str(out), str(REPO)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    wheels = list(out.glob("*.whl"))
    assert len(wheels) == 1
    import zipfile
    with zipfile.ZipFile(wheels[0]) as z:
        assert "herdr_engineering/secrets_registry.yaml" in z.namelist()


def test_strict_read_raises_for_a_refused_file_and_lenient_does_not(home):
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o644)
    assert store.read_secret("ALPHA_KEY", {}) is None
    with pytest.raises(OSError) as exc:
        store.read_secret("ALPHA_KEY", {}, strict=True)
    assert "tok" not in str(exc.value)
    assert store.read_secret("BETA_KEY", {}, strict=True) is None      # absent is not an error


def test_symlinked_store_dir_is_refused_and_never_chmodded(home, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o755)
    (real / "ALPHA_KEY").write_text("tok\n")
    os.chmod(real / "ALPHA_KEY", 0o600)
    d = store.secrets_dir()
    d.parent.mkdir(parents=True)
    os.symlink(real, d)
    with pytest.raises(store.SecretError):
        store.ensure_secrets_dir()
    assert mode(real) == 0o755
    assert store.read_secret("ALPHA_KEY", {}) is None


def test_inventory_flags_files_the_reader_refuses(home):
    d = store.ensure_secrets_dir()
    p = d / "ALPHA_KEY"
    p.write_bytes(b"a" * (store.MAX_SECRET_BYTES + 1))
    os.chmod(p, 0o600)
    e = {x.name: x for x in store.list_entries()}["ALPHA_KEY"]
    assert e.status == "unsafe" and "larger than" in e.fix


def test_symlinked_store_dir_is_reported_by_cli_and_not_repaired(home, tmp_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o755)
    (real / "ALPHA_KEY").write_text("tok\n")
    os.chmod(real / "ALPHA_KEY", 0o600)
    d = store.secrets_dir()
    d.parent.mkdir(parents=True)
    os.symlink(real, d)
    assert main(["secret", "path", "ALPHA_KEY"]) == 1
    assert main(["secret", "check", "ALPHA_KEY"]) == 1
    assert main(["secret", "fix-perms"]) == 1
    assert main(["secret", "dir"]) == 1
    capsys.readouterr()
    assert mode(real) == 0o755


def test_content_the_reader_rejects_is_flagged_and_strict_raises(home):
    d = store.ensure_secrets_dir()
    p = d / "ALPHA_KEY"
    for content in (b"", b"  \n", b"\xff\xfe\x00bad"):
        p.write_bytes(content)
        os.chmod(p, 0o600)
        assert store.read_secret("ALPHA_KEY", {}) is None
        assert {x.name: x for x in store.list_entries()}["ALPHA_KEY"].status == "unsafe"
        with pytest.raises(OSError):
            store.read_secret("ALPHA_KEY", {}, strict=True)


def test_strict_read_raises_when_open_is_denied(home):
    d = store.ensure_secrets_dir()
    p = d / "ALPHA_KEY"
    p.write_text("tok\n")
    os.chmod(p, 0o600)
    os.chmod(d, 0)
    try:
        if os.access(p, os.R_OK):          # running as root: nothing to deny
            pytest.skip("directory permissions not enforced")
        with pytest.raises(OSError):
            store.read_secret("ALPHA_KEY", {}, strict=True)
        assert store.read_secret("ALPHA_KEY", {}) is None
    finally:
        os.chmod(d, 0o700)


def test_write_refuses_nul_bytes(home):
    with pytest.raises(store.SecretError):
        store.write_secret("ALPHA_KEY", "ab\x00cd")
    assert not store.secret_path("ALPHA_KEY").exists()


def test_nul_in_a_stored_file_is_refused_everywhere(home, capsys):
    d = store.ensure_secrets_dir()
    p = d / "ALPHA_KEY"
    p.write_bytes(b"ab\x00cd\n")
    os.chmod(p, 0o600)
    assert store.read_secret("ALPHA_KEY", {}) is None
    assert "NUL" in store.file_problem(p)
    assert main(["secret", "check", "ALPHA_KEY"]) == 1
    with pytest.raises(OSError):
        store.read_secret("ALPHA_KEY", {}, strict=True)


def test_inventory_does_not_label_a_symlinked_store_healthy(home, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "ALPHA_KEY").write_text("tok\n")
    os.chmod(real / "ALPHA_KEY", 0o600)
    d = store.secrets_dir()
    d.parent.mkdir(parents=True)
    os.symlink(real, d)
    entries = store.list_entries()
    assert [e.status for e in entries] == ["unsafe"] and "symlink" in entries[0].fix


def test_llm_key_registry_entry_lists_no_false_consumers_and_is_optional():
    e = {x.name: x for x in store.load_registry(REPO / "herdr_engineering" / "secrets_registry.yaml")}
    assert e["HERDR_LLM_API_KEY"].optional and e["HERDR_LLM_API_KEY"].consumers == ()


def test_write_refuses_values_the_reader_would_alter(home, monkeypatch):
    for bad in ("abc\n\n", "abc\r\n\r\n", "abc\n\r\n"):
        with pytest.raises(store.SecretError):
            store.write_secret("ALPHA_KEY", bad)
    assert set_secret(monkeypatch, "ALPHA_KEY", "abc\n\n") == 1
    store.write_secret("ALPHA_KEY", "abc\n")
    assert store.read_secret("ALPHA_KEY", {}) == "abc"


def test_inventory_and_doctor_report_unsafe_objects_at_registered_paths(home):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    d = store.ensure_secrets_dir()
    os.mkfifo(d / "ALPHA_KEY", 0o600)
    os.symlink(home / "nowhere", d / "GAMMA_KEY")          # dangling symlink, optional registry name
    st = {e.name: e.status for e in store.list_entries()}
    assert st["ALPHA_KEY"] == "unsafe" and st["GAMMA_KEY"] == "unsafe"
    report = DoctorReport()
    _add_secrets(report)
    chk = [c for c in report.checks if c.name == "secrets"][0]
    assert chk.status == "warn" and "refused by the reader" in chk.detail
    assert "mode != 0600" not in chk.detail


def test_doctor_does_not_call_a_content_failure_a_permission_failure(home):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    d = store.ensure_secrets_dir()
    (d / "ALPHA_KEY").write_bytes(b"ab\x00cd")
    os.chmod(d / "ALPHA_KEY", 0o600)
    report = DoctorReport()
    _add_secrets(report)
    chk = [c for c in report.checks if c.name == "secrets"][0]
    assert "NUL" in chk.detail and "mode != 0600" not in chk.detail
    assert store.FIX_PERMS not in chk.detail


def test_reader_and_check_demand_exactly_0600(home, capsys):
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o400)
    assert store.read_secret("ALPHA_KEY", {}) is None
    assert main(["secret", "check", "ALPHA_KEY"]) == 1
    assert {e.name: e.status for e in store.list_entries()}["ALPHA_KEY"] == "bad-mode"
    assert main(["secret", "fix-perms"]) == 0
    assert mode(p) == 0o600 and main(["secret", "check", "ALPHA_KEY"]) == 0


def test_fix_perms_leaves_symlink_targets_and_fifos_alone(home, tmp_path):
    d = store.ensure_secrets_dir()
    target = tmp_path / "outside"
    target.write_text("x")
    os.chmod(target, 0o644)
    os.symlink(target, d / "ALPHA_KEY")
    os.mkfifo(d / "GAMMA_KEY", 0o666)
    assert store.fix_perms() == []
    assert mode(target) == 0o644


def test_unreadable_registry_is_an_error_not_an_empty_registry(home, monkeypatch, capsys):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    monkeypatch.setenv("HERDR_SECRETS_REGISTRY", str(home / "no-such-registry.yaml"))
    with pytest.raises(store.SecretError):
        store.load_registry()
    assert main(["secret", "list"]) == 1
    report = DoctorReport()
    _add_secrets(report)
    chk = [c for c in report.checks if c.name == "secrets"][0]
    assert chk.status == "warn" and "registry" in chk.detail


def test_fix_perms_repairs_a_0000_file_and_children_via_dir_fd(home):
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o000)
    assert "ALPHA_KEY" in store.fix_perms()
    assert mode(p) == 0o600 and store.read_secret("ALPHA_KEY", {}) == "tok"


def test_scalar_hosts_is_one_host_not_characters(tmp_path):
    reg = tmp_path / "r.yaml"
    reg.write_text("secrets:\n  - name: ALPHA_KEY\n    hosts: bigmac\n")
    (e,) = store.load_registry(reg)
    assert e.hosts == ("bigmac",) and e.applies_to("bigmac") and not e.applies_to("gose")


def test_dir_problem_requires_a_directory(home):
    d = store.secrets_dir()
    d.parent.mkdir(parents=True)
    d.write_text("not a dir")
    os.chmod(d, 0o700)
    assert "not a directory" in store.dir_problem()


def test_inventory_flags_a_nonregular_legacy_path(home, monkeypatch):
    monkeypatch.setenv("HERDR_SECRETS_REGISTRY", str(REPO / "herdr_engineering" / "secrets_registry.yaml"))
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.mkdir(parents=True)
    st = {e.name: e for e in store.list_entries("zzz")}
    assert st["HERDR_LLM_API_KEY"].status == "unsafe"


def test_reader_refuses_a_store_dir_that_is_not_0700(home):
    store.write_secret("ALPHA_KEY", "tok")
    d = store.secrets_dir()
    os.chmod(d, 0o755)
    assert store.read_secret("ALPHA_KEY", {}) is None
    with pytest.raises(OSError):
        store.read_secret("ALPHA_KEY", {}, strict=True)
    os.chmod(d, 0o700)
    assert store.read_secret("ALPHA_KEY", {}) == "tok"


def test_fix_perms_restores_a_0000_store_dir_and_reports_failure_honestly(home, capsys):
    store.write_secret("ALPHA_KEY", "tok")
    d = store.secrets_dir()
    os.chmod(d, 0)
    assert main(["secret", "fix-perms"]) == 0
    assert mode(d) == 0o700 and store.read_secret("ALPHA_KEY", {}) == "tok"


def test_fix_perms_repairs_the_legacy_llm_key_file(home):
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("v\n")
    os.chmod(legacy, 0o644)
    assert store.read_secret("HERDR_LLM_API_KEY", {}) is None
    assert str(legacy) in store.fix_perms()
    assert mode(legacy) == 0o600 and store.read_secret("HERDR_LLM_API_KEY", {}) == "v"


# ---- follow-ups to the review of the secret store -------------------------------------------

@pytest.mark.parametrize("text", [
    "secret:\n  - name: ALPHA_KEY\n",            # misspelled key
    "other: 1\n",                                 # no `secrets` key
    "secrets:\n  ALPHA_KEY: {hosts: [all]}\n",    # mapping instead of list
    "secrets:\n  - ALPHA_KEY\n  - BETA_KEY\n",    # scalar items
    "secrets: ALPHA_KEY\n",                       # scalar value
    "secrets:\n  - purpose: no name\n",           # item without a name
])
def test_malformed_registry_is_a_secret_error_and_cli_has_no_traceback(home, monkeypatch, capsys, text):
    reg = home / "bad.yaml"
    reg.write_text(text)
    monkeypatch.setenv("HERDR_SECRETS_REGISTRY", str(reg))
    with pytest.raises(store.SecretError):
        store.load_registry()
    capsys.readouterr()
    assert main(["secret", "list"]) == 1
    out = capsys.readouterr()
    assert "secrets registry" in out.err and "Traceback" not in out.err + out.out


def test_empty_secrets_list_is_still_valid(home):
    reg = home / "empty.yaml"
    reg.write_text("secrets: []\n")
    assert store.load_registry(reg) == []


def test_path_applies_the_store_dir_check_to_the_legacy_file_too(home, capsys):
    legacy = home / ".config/herdr-engineering/llm-api-key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("v\n")
    os.chmod(legacy, 0o600)
    d = store.ensure_secrets_dir()
    os.chmod(d, 0o755)
    with pytest.raises(OSError):
        store.read_secret("HERDR_LLM_API_KEY", {}, strict=True)
    assert main(["secret", "path", "HERDR_LLM_API_KEY"]) == 1
    assert "want 0700" in capsys.readouterr().err
    os.chmod(d, 0o700)
    assert main(["secret", "path", "HERDR_LLM_API_KEY"]) == 0


@pytest.mark.skipif(not hasattr(os, "chflags") or os.getuid() == 0, reason="needs BSD file flags, not root")
def test_unrepairable_unreadable_file_is_reported_not_swallowed(home, capsys):
    """An immutable (uchg) 0000 file: open is denied and chmod is refused. Must exit non-zero naming it."""
    store.write_secret("ALPHA_KEY", SENTINEL)
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o000)
    os.chflags(p, stat.UF_IMMUTABLE)
    try:
        changed, failed = store.fix_perms_report()
        assert changed == [] and failed == ["ALPHA_KEY"]
        capsys.readouterr()
        assert main(["secret", "fix-perms"]) == 1
        err = capsys.readouterr().err
        assert "ALPHA_KEY" in err and SENTINEL not in err
    finally:
        os.chflags(p, 0)
        os.chmod(p, 0o600)


@pytest.mark.skipif(not hasattr(os, "chflags") or os.getuid() == 0, reason="needs BSD file flags, not root")
def test_unrepairable_readable_file_does_not_crash_fix_perms(home, capsys):
    store.write_secret("ALPHA_KEY", SENTINEL)
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o640)
    os.chflags(p, stat.UF_IMMUTABLE)
    try:
        assert main(["secret", "fix-perms"]) == 1
        assert "ALPHA_KEY" in capsys.readouterr().err
    finally:
        os.chflags(p, 0)
        os.chmod(p, 0o600)


@pytest.mark.skipif(os.getuid() == 0, reason="root can open a 0000 file")
def test_fix_perms_report_repairs_a_real_0000_file_with_no_failures(home):
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    os.chmod(p, 0o000)
    assert store.fix_perms_report() == (["ALPHA_KEY"], [])
    assert mode(p) == 0o600


def test_same_object_tells_inodes_apart_and_fix_child_repairs_once(home):
    """_same_object distinguishes two real files by (dev, inode); _fix_child repairs a 0640 file once and
    then skips it. A swap between lstat and open cannot be triggered without a hook, so it is not tested here."""
    store.write_secret("ALPHA_KEY", "tok")
    p = store.secret_path("ALPHA_KEY")
    other = home / "other"
    other.write_text("x")
    assert store._same_object(os.lstat(p), os.lstat(p))
    assert not store._same_object(os.lstat(p), os.lstat(other))
    os.chmod(p, 0o640)
    dfd = os.open(store.secrets_dir(), os.O_RDONLY)
    try:
        assert store._fix_child(dfd, "ALPHA_KEY") == "fixed"
        assert store._fix_child(dfd, "ALPHA_KEY") == "skipped"      # already 0600
    finally:
        os.close(dfd)


@pytest.mark.parametrize("field,value", [("optional", "false"), ("optional", "no"), ("optional", 0),
                                         ("external", "false"), ("env", ["A", 3]), ("consumers", {"a": 1}),
                                         ("hosts", 5)])
def test_registry_rejects_loosely_typed_fields(home, field, value):
    reg = home / "loose.yaml"
    reg.write_text(yaml.safe_dump({"secrets": [{"name": "ALPHA_KEY", field: value}]}))
    with pytest.raises(store.SecretError, match=field):
        store.load_registry(reg)


def test_registry_wraps_scalar_env_and_consumers_instead_of_splitting_them(home):
    reg = home / "scalar.yaml"
    reg.write_text("secrets:\n  - name: ALPHA_KEY\n    env: ALPHA_ENV\n    consumers: herdr-eng\n"
                   "    hosts: Beast\n    optional: true\n")
    (e,) = store.load_registry(reg)
    assert e.env == ("ALPHA_ENV",) and e.consumers == ("herdr-eng",) and e.hosts == ("beast",) and e.optional is True


def test_doctor_suggests_fix_perms_for_a_bad_dir_mode_even_with_a_missing_secret(home):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    d = store.ensure_secrets_dir()
    os.chmod(d, 0o755)
    r = DoctorReport()
    _add_secrets(r)
    detail = next(c for c in r.checks if c.name == "secrets").detail
    assert "missing on this host" in detail and "fix: " in detail
    assert store.FIX_PERMS in detail.split(" | fix: ", 1)[1]


def test_store_path_that_is_a_file_gets_move_aside_advice_and_fix_perms_fails(home, capsys):
    from herdr_engineering.doctor import DoctorReport, _add_secrets
    d = store.secrets_dir()
    d.parent.mkdir(parents=True, exist_ok=True)
    d.write_text("not a dir")
    r = DoctorReport()
    _add_secrets(r)
    detail = next(c for c in r.checks if c.name == "secrets").detail
    assert "not a directory" in detail and "move" in detail and "aside" in detail
    assert store.FIX_PERMS not in detail.split(" | fix: ", 1)[1]
    capsys.readouterr()
    assert main(["secret", "fix-perms"]) == 1
    err = capsys.readouterr()
    assert "not a directory" in err.err and "nothing to fix" not in err.out
    assert d.read_text() == "not a dir"      # nothing deleted or changed
