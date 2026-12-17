"""One handoff store for every repo, and the one-off import of the old per-repo stores."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from herdr_engineering.handoff_controller.handoff_cli import HandoffCli
from herdr_engineering.handoff_controller.store import import_legacy_args, shared_store_root
from tests.test_handoff_controller_briefing import _cli_prefix, create_record

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def handoff() -> HandoffCli:
    prefix, why = _cli_prefix()
    if prefix is None:
        pytest.skip(why)
    return HandoffCli(prefix)


def _importer():
    spec = importlib.util.spec_from_file_location("handoff_import_legacy", ROOT / "scripts" / "handoff_import_legacy.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_shared_store_root_follows_the_documented_rule(tmp_path: Path) -> None:
    home = {"HOME": str(tmp_path)}
    assert shared_store_root(home) == tmp_path / ".local" / "share" / "herdr-handoff" / "store"
    assert shared_store_root({**home, "HERDR_HANDOFF_STORE": "/abs/store"}) == Path("/abs/store")
    assert shared_store_root({**home, "HERDR_HANDOFF_STORE": "~/s"}) == tmp_path / "s"
    assert shared_store_root({**home, "HERDR_HANDOFF_STORE": "~"}) == tmp_path
    assert shared_store_root({**home, "HERDR_HANDOFF_STORE": "~other/s"}) == Path("~other/s")
    assert shared_store_root({**home, "HERDR_HANDOFF_STORE": ""}) == tmp_path / ".local" / "share" / "herdr-handoff" / "store"


def test_import_legacy_args_name_the_shared_root_and_the_repos_old_store() -> None:
    assert import_legacy_args(Path("/s"), Path("/r")) == ["--root", "/s", "store", "import-legacy", "/r/.herdr/handoffs"]


def test_records_from_two_repos_land_in_one_store(tmp_path: Path, handoff: HandoffCli) -> None:
    store = shared_store_root({"HOME": str(tmp_path)})
    ids = []
    for name in ("one", "two"):
        repo = tmp_path / name
        repo.mkdir()
        ids.append(create_record(handoff, store, f"p-{name}", goal=f"goal {name}"))  # the controller passes this root for any repo
    listed = handoff.run(["--root", str(store), "list"], timeout_s=60)
    assert listed.returncode == 0, listed.stderr
    found = {r["handoff_id"] for r in json.loads(listed.stdout)}
    assert set(ids) <= found
    assert not (tmp_path / "one" / ".herdr").exists() and not (tmp_path / "two" / ".herdr").exists()


def test_legacy_records_imported_once(tmp_path: Path, handoff: HandoffCli) -> None:
    repo = tmp_path / "repo"
    old = repo / ".herdr" / "handoffs"
    old_id = create_record(handoff, old, "p-old", goal="an old record")
    store = tmp_path / "shared"
    prefix, _ = _cli_prefix()
    assert prefix is not None
    script = _importer()
    env = {"HOME": str(tmp_path), "HERDR_HANDOFF_STORE": str(store)}
    assert script.main([str(repo)], env, tuple(prefix)) == 0
    assert (store / "outbox" / f"{old_id}.json").is_file()
    assert (old / "outbox" / f"{old_id}.json").is_file()  # the old store is never touched
    before = (store / "outbox" / f"{old_id}.json").read_text()
    assert script.main([str(repo)], env, tuple(prefix)) == 0  # again: nothing new, nothing changed
    assert sorted(p.name for p in (store / "outbox").glob("*.json")) == [f"{old_id}.json"]
    assert (store / "outbox" / f"{old_id}.json").read_text() == before


def test_the_import_script_reports_a_failure(tmp_path: Path) -> None:
    script = _importer()
    assert script.main([str(tmp_path)], {"HOME": str(tmp_path)}, (sys.executable, "-c", "import sys; sys.exit(3)")) == 1


def test_a_caller_env_overrides_instead_of_replacing_the_environment(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """A minimal `env` is an override, not the whole environment: the import must inherit PATH and keep the
    caller's own overrides. The probe runs under `sys.executable`, an absolute path, so it starts either way -
    the assertions are what catch the regression, reading the env the child itself reports rather than this
    process's. The parent PATH is this test's own, so nothing here depends on how the runner was started.
    """
    script = _importer()
    # The child writes what IT inherited to a file. Reading the env back from this process (or from a
    # process this test launches itself) would assert against the runner, not against what the importer
    # handed the child - and would pass while the importer forwarded everything or dropped PATH.
    inherited_path = str(tmp_path / "inherited-only")
    monkeypatch.setenv("PATH", inherited_path)
    # The probe reports both the argv and the env the child was actually started with. Env alone would not
    # show that the routing variables are harmless: they are harmless BECAUSE --root is passed, and a child
    # that only reads its environment cannot tell those two situations apart.
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os, pathlib; pathlib.Path(os.environ['PROBE_OUT']).write_text("
        "json.dumps({'PATH': os.environ.get('PATH'), 'argv': __import__('sys').argv[1:], "
        "'FILE': os.environ.get('HERDR_HANDOFF_FILE', ''), "
        "'DIR': os.environ.get('HERDR_HANDOFF_DIR', ''), "
        "'STORE': os.environ.get('HERDR_HANDOFF_STORE', '')}))\n"
    )
    argv = (sys.executable, str(probe))

    calls = iter(range(100))

    def child(caller: dict[str, str]) -> dict:
        observed = tmp_path / f"child-{next(calls)}.json"
        rc = script.main([str(tmp_path)], {**caller, "PROBE_OUT": str(observed)}, argv)
        assert rc == 0
        assert observed.is_file(), "the importer never ran the child"
        return json.loads(observed.read_text())

    # The bug is that the caller's dict REPLACES the environment, so a caller that names no PATH leaves the
    # child without one. Only a caller that omits PATH can show it; a caller that supplies PATH hides it.
    seen = child({"HOME": str(tmp_path), "PROBE_OUT": str(tmp_path / "o1"),
                  "HERDR_HANDOFF_STORE": "/shared/store"})
    assert seen["PATH"] == inherited_path, "PATH must be inherited when the caller does not name it"
    assert seen["argv"][:3] == ["--root", "/shared/store", "store"], (
        "the import must name the shared store it writes to, which is what makes the inherited routing "
        "variables below harmless rather than a redirect"
    )

    # A PATH the caller does name must reach the child unchanged, and so must its other overrides.
    named = str(tmp_path / "only-this-path")
    seen = child({"HOME": str(tmp_path), "PATH": named, "PROBE_OUT": str(tmp_path / "o2"),
                  "HERDR_HANDOFF_STORE": "/shared/store", "HERDR_HANDOFF_FILE": "/leak/file",
                  "HERDR_HANDOFF_DIR": "/leak/dir"})
    assert seen["PATH"] == named, "the caller's PATH must reach the child unchanged"
    assert seen["STORE"] == "/shared/store", "the caller's own override must reach the child"
    # --root outranks HERDR_HANDOFF_FILE/DIR (the CLI only falls back to them when --root is None), so they
    # are inherited rather than stripped. Pinned together with the --root above: if a change ever stops
    # passing --root, these two would start redirecting the import and this assertion is where that shows.
    assert seen["argv"][:2] == ["--root", "/shared/store"], (
        "losing --root would let the inherited HERDR_HANDOFF_FILE/DIR redirect the import"
    )
    assert seen["FILE"] == "/leak/file" and seen["DIR"] == "/leak/dir"
