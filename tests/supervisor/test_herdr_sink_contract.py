"""HerdrLaunchSink against REAL `herdr` output: recorded fixtures (always run) and an isolated named herdr session
(`--session`, its own server and socket, never the user's default session). The live tests carry the `herdr_live`
marker, which the default gate deselects (the CI runners have no `herdr`); selected with `-m herdr_live`, none of them
skips: a missing `herdr` binary fails them loudly."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from herdr_engineering.supervisor.dispatch import HerdrLaunchSink, parse_created_pane

FIX = Path(__file__).parent / "fixtures" / "herdr"


def _fixture(name: str) -> str:
    return (FIX / f"{name}.json").read_text()


# --- the documented key, from real recorded output -------------------------------------------------------------------

def test_parses_root_pane_of_real_tab_create_output():
    created = parse_created_pane(_fixture("tab_create"))
    assert created.pane_id == "w1:p3"
    assert created.tab_id == "w1:t3"


def test_two_distinct_pane_ids_fail_closed():
    data = json.loads(_fixture("tab_create"))
    data["result"]["focused_pane"] = {"pane_id": "w1:p1"}  # a sibling the human is typing in
    with pytest.raises(OSError, match="exactly one"):
        parse_created_pane(json.dumps(data))


def test_missing_root_pane_fails_closed_even_if_a_pane_id_appears_elsewhere():
    data = json.loads(_fixture("tab_create"))
    data["result"]["other"] = {"pane_id": "w1:p9"}
    del data["result"]["root_pane"]
    with pytest.raises(OSError, match="root_pane"):
        parse_created_pane(json.dumps(data))


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"result": 3}', '{"result": {"root_pane": {"pane_id": "bad id"}}}'])
def test_unparseable_output_fails_closed(text):
    with pytest.raises(OSError):
        parse_created_pane(text)


# --- an isolated real herdr server (marker `herdr_live`: CI runners have no herdr binary, so the default gate deselects
# these; run them with `python -m pytest tests/supervisor/test_herdr_sink_contract.py -m herdr_live`) -------------------------------------------------------------------------------------

def _herdr(session: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["herdr", "--session", session, *args], capture_output=True, text=True, timeout=30, check=False)


@pytest.fixture(scope="module")
def session(tmp_path_factory) -> Iterator[tuple[str, Path]]:
    assert shutil.which("herdr"), "the herdr binary is required for the isolated-session contract tests"
    name = f"supvtest-{uuid.uuid4().hex[:8]}"
    work = tmp_path_factory.mktemp("herdr-work").resolve()
    server = subprocess.Popen(["herdr", "--session", name, "server"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env={**os.environ, "HERDR_ENV": ""})
    try:
        deadline = time.time() + 20
        while time.time() < deadline and _herdr(name, "workspace", "list").returncode != 0:
            time.sleep(0.3)
        made = _herdr(name, "workspace", "create", "--cwd", str(work), "--no-focus")
        assert made.returncode == 0, made.stderr
        yield name, work
    finally:
        _herdr(name, "server", "stop")
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        _herdr(name, "session", "delete", name)


def _panes(name: str) -> set[str]:
    return {p["pane_id"] for p in json.loads(_herdr(name, "pane", "list").stdout)["result"]["panes"]}


@pytest.mark.herdr_live
def test_real_tab_create_output_matches_the_recorded_fixture_shape(session):
    name, work = session
    out = _herdr(name, "tab", "create", "--workspace", "w1", "--cwd", str(work), "--label", "shape", "--no-focus").stdout
    live, recorded = json.loads(out), json.loads(_fixture("tab_create"))
    assert set(live["result"]) == set(recorded["result"])
    assert set(live["result"]["root_pane"]) == set(recorded["result"]["root_pane"])
    assert parse_created_pane(out).pane_id == live["result"]["root_pane"]["pane_id"]


@pytest.mark.herdr_live
def test_create_tab_returns_the_new_idle_pane_with_matching_cwd(session):
    name, work = session
    sink = HerdrLaunchSink(session=name)
    before = _panes(name)
    pane = sink.create_tab("local", str(work), "contract")
    assert pane not in before and pane in _panes(name)


@pytest.mark.herdr_live
def test_create_tab_refuses_and_cleans_up_when_the_cwd_does_not_match(session, tmp_path):
    name, work = session
    sink = HerdrLaunchSink(session=name)
    before = _panes(name)
    # herdr itself falls back when the cwd is missing, so the sink's own cwd check is what refuses
    ghost = work / "does-not-exist"
    with pytest.raises(OSError, match="cwd"):
        sink.create_tab("local", str(ghost), "ghost")
    assert _panes(name) == before  # the orphan tab was closed again


@pytest.mark.herdr_live
def test_start_agent_fails_closed_on_an_unknown_pane(session):
    name, _ = session
    with pytest.raises(OSError):
        HerdrLaunchSink(session=name, ready_timeout_ms=2000).start_agent("local", "w1:p999", "x", "pi", [])


@pytest.mark.herdr_live
def test_send_prompt_fails_closed_on_an_unknown_pane(session):
    name, _ = session
    with pytest.raises(OSError):
        HerdrLaunchSink(session=name).send_prompt("local", "w1:p999", "hello")


@pytest.mark.herdr_live
def test_discard_closes_a_created_pane(session):
    name, work = session
    sink = HerdrLaunchSink(session=name)
    pane = sink.create_tab("local", str(work), "discard")
    assert pane in _panes(name)
    sink.discard("local", pane)
    assert pane not in _panes(name)
