"""The pane finder: pure rendering/filtering/sorting/input logic, the state file, and the socket against a real isolated Herdr."""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from herdr_engineering import pane_finder as pf
from herdr_engineering.pane_finder import UI, Row

REPO = Path(__file__).resolve().parents[1]


def row(machine="local", pane="w1:p1", state="idle", agent="claude", ws="alpha", tab="1", task="fix the build",
        cwd="~/src/x", branch="main", order=(0, 1, "w1:p1"), **kw) -> Row:
    return Row(machine=machine, pane_id=pane, state=state, agent=agent, workspace=ws, tab=tab, task=task, cwd=cwd,
               branch=branch, order=order, **kw)


ROWS = [
    row(pane="w1:p1", state="idle", task="write docs", order=(0, 1, "w1:p1")),
    row(machine="bender", pane="w2:p1", state="working", agent="pi", ws="beta", task="run the bench", cwd="/home/u/bench", branch="dev",
        order=(1, 2, "w2:p1")),
    row(pane="w1:p2", state="unknown", agent="", task="", order=(0, 1, "w1:p2")),
    row(machine="beast", pane="", state="unknown", agent="", error="timeout", order=(2, 0, "")),
    row(pane="w3:p1", state="attention", agent="codex", ws="gamma", task="needs approval", order=(0, 3, "w3:p1")),
]


# ------------------------------------------------------------------------------------------ sorting / filtering
def test_sort_puts_attention_then_working_then_idle_then_shells_then_unreachable_hosts():
    got = [(r.machine, r.pane_id) for r in pf.sort_rows(ROWS)]
    assert got == [("local", "w3:p1"), ("bender", "w2:p1"), ("local", "w1:p1"), ("local", "w1:p2"), ("beast", "")]


def test_filter_is_case_insensitive_and_every_word_must_match_any_field():
    assert [r.pane_id for r in pf.filter_rows(ROWS, "BENDER bench")] == ["w2:p1"]
    assert [r.pane_id for r in pf.filter_rows(ROWS, "claude docs")] == ["w1:p1"]
    assert pf.filter_rows(ROWS, "claude bench") == []
    assert len(pf.filter_rows(ROWS, "  ")) == len(ROWS)
    assert [r.machine for r in pf.filter_rows(ROWS, "unreachable")] == ["beast"]      # host name and reason are searchable
    assert [r.pane_id for r in pf.filter_rows(ROWS, "main")] == ["w1:p1", "w1:p2", "w3:p1"]   # git branch


def test_a_pane_without_an_agent_is_listed_and_found_as_a_shell():
    # A plain shell beside an agent (no agent, no title) used to read "? local - ruler of ci/1 -".
    shell = [r for r in ROWS if r.pane_id == "w1:p2"]
    frame = pf.render_list(shell, UI(), 120, 6, color=False)
    line = next(ln for ln in frame if "w1" in ln or "shell" in ln)
    assert "shell" in line and "(no title)" in line
    assert [r.pane_id for r in pf.filter_rows(ROWS, "shell")] == ["w1:p2"]


def test_build_rows_joins_workspace_and_tab_names_and_skips_excluded_panes():
    panes = [{"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "agent": "claude", "agent_status": "working",
              "terminal_title_stripped": "Fix \x1b[31mthe\x07 thing", "label": "my label", "cwd": "/Users/u/src",
              "revision": 7},
             {"pane_id": "w1:p2", "workspace_id": "w1", "tab_id": "w1:t1", "agent_status": "unknown"}]
    rows = pf.build_rows("local", 0, panes, [{"workspace_id": "w1", "label": "alpha", "number": 1}],
                         [{"tab_id": "w1:t1", "label": "build"}], exclude=frozenset({"w1:p2"}),
                         branch_of=lambda c: "feat/x", home="/Users/u")
    assert len(rows) == 1
    r = rows[0]
    assert (r.workspace, r.tab, r.agent, r.state, r.cwd, r.branch, r.revision) == ("alpha", "build", "claude", "working", "~/src", "feat/x", 7)
    assert "\x1b" not in r.task and "\x07" not in r.task and r.task.startswith("my label")


def test_short_path():
    assert pf.short_path("/Users/u", "/Users/u") == "~"
    assert pf.short_path("/Users/u/a", "/Users/u") == "~/a"
    assert pf.short_path("/Users/uu/a", "/Users/u") == "/Users/uu/a"


# ------------------------------------------------------------------------------------------ rendering
def test_render_list_fits_the_width_and_height_and_marks_the_selection():
    rows = pf.sort_rows(ROWS)
    for width in (40, 80, 120):
        frame = pf.render_list(rows, UI(sel=("bender", "w2:p1")), width, 12, color=False)
        assert len(frame) == 12
        assert all(pf.cell_width(ln) <= width for ln in frame), width
    frame = pf.render_list(rows, UI(sel=("bender", "w2:p1")), 120, 12, color=False)
    marked = [ln for ln in frame if ln.startswith("▸")]
    assert len(marked) == 1 and "bender" in marked[0]
    assert any("host unreachable: timeout" in ln for ln in frame)


def test_render_list_shows_the_filter_count_and_empty_message():
    rows = pf.filter_rows(ROWS, "zzz")
    frame = pf.render_list(rows, UI(query="zzz", searching=True), 80, 8, total=len(ROWS), color=False)
    assert "0/5" in frame[0] and "/zzz█" in frame[0]
    assert "no panes match" in frame[2]


def test_row_at_maps_screen_rows_and_scroll():
    rows = pf.sort_rows(ROWS)
    assert pf.row_at(1, UI(), rows) is None and pf.row_at(2, UI(), rows) is None
    assert pf.row_at(3, UI(), rows) == 0 and pf.row_at(5, UI(top=1), rows) == 3
    assert pf.row_at(99, UI(), rows) is None


# ------------------------------------------------------------------------------------------ input parsing
def test_parse_input_keys_mouse_and_text():
    assert pf.parse_input(b"\x1b[A\x1b[B\x1b[5~\x1b[6~j/") == [("key", "up"), ("key", "down"), ("key", "pgup"),
                                                           ("key", "pgdn"), ("char", "j"), ("char", "/")]
    assert pf.parse_input(b"\x1b[<0;12;7M\x1b[<0;12;7m") == [("click", 12, 7)]          # release is ignored
    assert pf.parse_input(b"\x1b[<2;5;6M") == [("rclick", 5, 6)]
    assert pf.parse_input(b"\x1b[<64;1;1M\x1b[<65;1;1M") == [("wheel", -1), ("wheel", 1)]
    assert pf.parse_input(b"\x1b[<32;3;3M") == []                                       # motion
    assert pf.parse_input(b"\x1b") == [("key", "esc")]
    assert pf.parse_input(b"\r\x7f\x03") == [("key", "enter"), ("key", "backspace"), ("key", "ctrl-c")]
    assert pf.parse_input(b"\x1b[99;5Z") == []                                          # unknown sequence is not typed in
    assert pf.parse_input(b"\x1b[1;5A\x1b[1;2B\x1b[5;5~\x1b[1;3H") == [                 # ctrl/shift/alt keep their key
        ("key", "up"), ("key", "down"), ("key", "pgup"), ("key", "home")]


# ------------------------------------------------------------------------------------------ reducer
W, H = 120, 20


def step(ui, ev, rows, now=0.0):
    return pf.apply_event(ui, ev, rows, W, H, now)


def test_arrows_move_the_selection_and_skip_unreachable_rows():
    rows = pf.sort_rows(ROWS)
    ui, action = step(UI(), ("key", "down"), rows)
    assert ui.sel == rows[1].key and action is None
    ui, _ = step(ui, ("key", "end"), rows)
    assert rows[3].key == ui.sel                       # the unreachable row at the bottom is never selected
    ui, _ = step(ui, ("char", "k"), rows)
    assert ui.sel == rows[2].key


def test_enter_and_click_open_the_summary_and_g_jumps():
    rows = pf.sort_rows(ROWS)
    ui, action = step(UI(), ("key", "enter"), rows)
    assert (ui.mode, action) == ("summary", "summary_open")
    ui, action = step(UI(), ("click", 10, 4), rows, now=1.0)
    assert (ui.mode, action, ui.sel) == ("summary", "summary_open", rows[1].key)
    assert step(UI(), ("char", "g"), rows)[1] == "jump"
    assert step(UI(), ("char", "q"), rows)[1] == "quit"
    assert step(UI(), ("char", "r"), rows)[1] == "refresh"


def test_second_click_on_the_popup_within_the_double_click_time_jumps():
    rows = pf.sort_rows(ROWS)
    ui, _ = step(UI(), ("click", 10, 4), rows, now=1.0)
    top, left, *_ = pf.popup_geom(W, H)
    inner = (left + 3, top + 3)
    _, action = step(ui, ("click", *inner), rows, now=1.2)
    assert action == "jump"
    ui2, action = step(ui, ("click", *inner), rows, now=3.0)
    assert action is None and ui2.mode == "summary"


def test_double_click_whose_second_click_lands_beside_the_popup_jumps():
    rows = pf.sort_rows(ROWS)
    ui, action = step(UI(), ("click", 3, 4), rows, now=1.0)                 # first click: row 1, opens the popup
    assert (ui.mode, action) == ("summary", "summary_open")
    top, left, w, h = pf.popup_geom(W, H)
    assert not pf.inside((top, left, w, h), 3, 4)                           # the list is visible to the left of the box
    done, action = step(ui, ("click", 3, 4), rows, now=1.2)                 # same row, in time, outside the box
    assert action == "jump" and done.mode == "list"
    late, action = step(ui, ("click", 3, 4), rows, now=2.0)                 # too slow: an ordinary click outside closes
    assert action is None and late.mode == "list"
    other, action = step(ui, ("click", 3, 5), rows, now=1.1)                # a different row closes, no jump
    assert action is None and other.mode == "list"


def test_summary_popup_keys():
    rows = pf.sort_rows(ROWS)
    ui = UI(mode="summary", sel=rows[0].key)
    assert step(ui, ("key", "esc"), rows)[0].mode == "list"
    assert step(ui, ("char", "q"), rows)[0].mode == "list"
    assert step(ui, ("key", "enter"), rows)[1] == "jump" and step(ui, ("char", "g"), rows)[1] == "jump"
    assert step(ui, ("char", "r"), rows)[1] == "summary_refresh"
    assert step(ui, ("key", "down"), rows)[0].pscroll == 1
    assert step(replace_scroll(ui, 5), ("key", "up"), rows)[0].pscroll == 4
    assert step(ui, ("click", 1, 1), rows)[0].mode == "list"            # outside the box closes it


def replace_scroll(ui, n):
    from dataclasses import replace
    return replace(ui, pscroll=n)


def test_right_click_opens_the_menu_and_choosing_runs_the_action():
    rows = pf.sort_rows(ROWS)
    ui, action = step(UI(), ("rclick", 10, 4), rows)
    assert ui.mode == "menu" and action is None and ui.sel == rows[1].key
    top, left, w, h = pf.menu_geom(*ui.menu_at, W, H)
    names = {}
    for i, (name, act) in enumerate(pf.MENU):
        names[act] = step(ui, ("click", left + 2, top + 1 + i), rows)[1]
    assert names == {act: act for _, act in pf.MENU}
    assert step(ui, ("key", "esc"), rows)[0].mode == "list"
    down, _ = step(ui, ("key", "down"), rows)
    assert step(down, ("key", "enter"), rows)[1] == "jump"
    assert step(ui, ("click", 1, 1), rows)[0].mode == "list"


def test_search_mode_collects_text_and_escape_clears():
    rows = pf.sort_rows(ROWS)
    ui, _ = step(UI(), ("char", "/"), rows)
    for ch in "ab":
        ui, _ = step(ui, ("char", ch), rows)
    assert (ui.searching, ui.query) == (True, "ab")
    ui, _ = step(ui, ("key", "backspace"), rows)
    assert ui.query == "a"
    ui, _ = step(ui, ("key", "esc"), rows)
    assert (ui.searching, ui.query) == (False, "")
    # a filter that stays after Enter: Esc clears it first, a second Esc closes the preview
    ui = UI(query="x")
    ui, action = step(ui, ("key", "esc"), rows)
    assert ui.query == "" and action is None
    assert step(ui, ("key", "esc"), rows)[1] == "close_preview"
    assert step(UI(), ("char", "x"), rows)[1] == "close_preview"


def test_clicks_to_the_right_of_the_list_region_are_ignored():
    rows = pf.sort_rows(ROWS)
    assert pf.apply_event(UI(), ("click", 100, 4), rows, W, H, 0.0, list_cols=50) == (UI(), None)


def test_selection_follows_the_row_key_across_refreshes():
    rows = pf.sort_rows(ROWS)
    ui = UI(sel=("bender", "w2:p1"))
    assert pf.selected_index(ui, rows) == 1
    assert pf.selected_index(ui, rows[:1] + rows[2:]) == 0          # the row vanished: first selectable
    assert pf.selected_index(UI(), [pf.unreachable_row("x", 0, "no")]) == 0


# ------------------------------------------------------------------------------------------ screen composition
def test_render_screen_draws_summary_popup_over_the_list_and_clamps_scroll():
    rows = pf.sort_rows(ROWS)
    ui = UI(mode="summary", sel=rows[0].key, pscroll=999)
    body = [f"line {i}" for i in range(50)]
    frame, scroll = pf.render_screen(rows, ui, 100, 30, total=5, popup_title="T", popup_body=body)
    assert len(frame) == 30 and all(pf.cell_width(ln) <= 100 for ln in frame)
    assert any("┌" in ln and "T" in ln for ln in frame) and any("enter/g go" in ln for ln in frame)
    assert scroll == 50 - (min(30 - 2, 30) - 4) and any("line 49" in ln for ln in frame)
    assert not any("\x1b" in ln for ln in frame)


def test_render_screen_splits_for_an_inline_preview_only_when_wide_enough():
    rows = pf.sort_rows(ROWS)
    wide, _ = pf.render_screen(rows, UI(), 140, 12, total=5, preview=("hdr", "hello\nworld", ""), color=False)
    assert all(pf.cell_width(pf._ANSI.sub("", ln)) <= 140 for ln in wide) and any("│" in ln and "hello" in ln for ln in wide)
    narrow, _ = pf.render_screen(rows, UI(), 90, 12, total=5, preview=("hdr", "hello", ""), color=False)
    assert not any("hello" in ln for ln in narrow)


def test_menu_overlay_stays_on_screen():
    top, left, w, h = pf.menu_geom(118, 19, 120, 20)
    assert left + w - 1 <= 120 and top + h - 1 <= 20


# ------------------------------------------------------------------------------------------ mirror + state file
def test_mirror_frame_header_tail_and_error():
    text = "\n".join(f"\x1b[32mline{i}\x1b[0m" for i in range(30)) + "\n\n   \n"
    frame = pf.mirror_frame("my header", text, "", 40, 6)
    assert len(frame) == 6 and "my header" in frame[0]
    assert "line29" in frame[-1] and "line25" in frame[1]            # newest lines, trailing blanks dropped
    assert all(pf.cell_width(pf._ANSI.sub("", ln)) <= 40 for ln in frame)
    err = pf.mirror_frame("h", "", "cannot read", 40, 4)
    assert "cannot read" in err[1]
    assert len(pf.mirror_frame("", "", "", 40, 3)) == 3


def test_the_preview_passes_colour_and_drops_every_other_escape():
    screen = ("\x1b[31mred\x1b[0m \x1b]52;c;cHduZWQ=\x07clip \x1b]0;title\x1b\\t \x1b[2J\x1b[Hcls \x1bPdcs\x1b\\d"
              " \x1b7save\x08\x07\tok")
    safe = pf.screen_safe(screen)
    assert safe == "\x1b[31mred\x1b[0m clip t cls d save    ok"
    assert pf.screen_safe("a\x9d0;title\x9cb\x90q\x9b2Jc\x85é") == "a0;titlebq2Jcé"     # 8-bit C1 controls (OSC, DCS, CSI)
    frame = pf.mirror_frame("h", screen + "\nnext", "", 80, 4)
    assert "52;" not in "".join(frame) and "\x1b]" not in "".join(frame) and "\x1b[2J" not in "".join(frame)
    assert frame[1].startswith("\x1b[31mred") and frame[2].startswith("next")


def test_state_file_round_trip_is_atomic_and_validated(tmp_path):
    path = pf.state_path("w1:p3", tmp_path)
    assert path.name.endswith("-w1_p3.json") and len(path.name) == len("xxxxxxxx-w1_p3.json")
    pf.write_state(path, {"machine": "bender", "pane_id": "w2:p1", "header": "h\x1b[31m", "ref": "bender/w2:p1"})
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]
    st = pf.read_state(path)
    assert st == {"machine": "bender", "pane_id": "w2:p1", "header": "h[31m", "ref": "bender/w2:p1"}   # ESC dropped
    pf.write_state(path, {"machine": "-oProxyCommand=x", "pane_id": "w2:p1"})
    assert pf.read_state(path) is None                                 # an option-shaped machine name is refused
    pf.write_state(path, {"machine": "local", "pane_id": "$(rm)"})
    assert pf.read_state(path) is None
    path.write_text("{not json")
    assert pf.read_state(path) is None and pf.read_state(tmp_path / "missing.json") is None


def test_attach_command_quotes_target_and_session():
    assert pf.attach_command({"target": "bender", "session": "default"}) == "herdr --remote bender"
    assert pf.attach_command({"target": "u@h x", "session": "s 1"}) == "herdr --remote 'u@h x' --session 's 1'"


def test_remote_calls_are_read_only():
    with pytest.raises(ValueError):
        pf.call("bender", "pane.close", {"pane_id": "w1:p1"})
    with pytest.raises(ValueError):
        pf.call("bender", "pane.send_text", {"pane_id": "w1:p1", "text": "x"})
    with pytest.raises(ValueError):
        pf.cli("-x", ["pane", "list"], 1)


def test_git_branch_reads_head_and_caches(tmp_path):
    repo = tmp_path / "r" / "sub"
    repo.mkdir(parents=True)
    (tmp_path / "r" / ".git").mkdir()
    (tmp_path / "r" / ".git" / "HEAD").write_text("ref: refs/heads/feat/x\n")
    assert pf.git_branch(str(repo), now=1000.0) == "feat/x"
    (tmp_path / "r" / ".git" / "HEAD").write_text("ref: refs/heads/other\n")
    assert pf.git_branch(str(repo), now=1010.0) == "feat/x"            # cached
    assert pf.git_branch(str(repo), now=1100.0) == "other"
    assert pf.git_branch(str(tmp_path / "none"), now=0.0) == ""


# ------------------------------------------------------------------------------------------ real herdr server
herdr_server = pytest.mark.herdr_server


@herdr_server
def test_local_socket_listing_preview_split_mirror_and_close(monkeypatch, tmp_path):
    from tests.handoff_controller_herdr import isolated_herdr, wait_for

    with isolated_herdr("pane-finder") as h:
        monkeypatch.chdir(h.root)
        monkeypatch.setenv("HERDR_SOCKET_PATH", "s.sock")
        finder = h.start()
        monkeypatch.setenv("HERDR_PANE_ID", finder)
        rows = pf.fetch_host(pf.LOCAL, 0, timeout=5.0)
        assert [r.pane_id for r in rows] == [finder]
        assert pf.fetch_host(pf.LOCAL, 0, exclude=frozenset({finder}), timeout=5.0) == []

        launcher = f"env PYTHONPATH={REPO} {sys.executable} -m herdr_engineering.cli"      # no XDG_STATE_HOME: the mirror must use --state-file
        preview = pf.Preview(finder, pf.state_path(finder, tmp_path / "st"), launcher)
        sh = pf.Shared()
        sh.exclude = lambda: frozenset({finder, preview.pane_id} - {None})
        pf.refresh_hosts(sh, [], {pf.LOCAL})
        target = rows[0]
        preview.show(target, set(sh.live_local))
        assert preview.pane_id and preview.pane_id != finder
        lay = pf.call(pf.LOCAL, "pane.list")["panes"]
        assert {p["pane_id"] for p in lay} == {finder, preview.pane_id}
        # the finder keeps ~40% and the preview sits to its right
        layout = pf.HerdrPaneClient()._call("pane.layout", {"pane_id": finder})["layout"]["panes"]
        rect = {p["pane_id"]: p["rect"] for p in layout}
        assert rect[preview.pane_id]["x"] > rect[finder]["x"] and rect[preview.pane_id]["width"] > rect[finder]["width"]
        # review finding 1: through the real refresh path the preview pane is "live" yet never listed
        pf.refresh_hosts(sh, [], {pf.LOCAL})
        assert preview.pane_id in sh.live_local and finder in sh.live_local
        assert pf._all_rows(sh) == []                                    # finder and preview are both left out of the list
        first = preview.pane_id
        for _ in range(3):                                               # three more selections: retarget, never re-split
            preview.show(target, set(sh.live_local))
        preview.show(target, set())                                      # even with a stale live set (pane.get fallback)
        assert preview.pane_id == first and len(pf.call(pf.LOCAL, "pane.list")["panes"]) == 2

        # the real mirror process, running in that pane, names the target in its header
        def mirrored() -> bool:
            screen = pf.read_screen(pf.LOCAL, preview.pane_id)
            return target.pane_id in screen and "auto mode on" in screen      # header names the target; body is its screen
        assert wait_for(mirrored, 40.0, 0.5), pf.read_screen(pf.LOCAL, preview.pane_id)
        # reading the target never typed anything into it
        assert not h.submitted.exists() or h.submitted.read_text() == ""
        preview.cleanup()
        assert {p["pane_id"] for p in pf.call(pf.LOCAL, "pane.list")["panes"]} == {finder}
        assert not preview.path.exists()
        # history read (scrollback source) works through the same socket
        assert isinstance(pf.fetch_history(pf.LOCAL, finder), str)
        # jump on a local pane focuses its workspace and tab
        assert pf.jump(target, []) == (f"focused {target.pane_id}'s tab", "")


@herdr_server
def test_a_failed_launch_closes_the_new_preview_pane_instead_of_leaving_a_blank_one(monkeypatch, tmp_path):
    from tests.handoff_controller_herdr import isolated_herdr

    with isolated_herdr("pane-finder-launch") as h:
        monkeypatch.chdir(h.root)
        monkeypatch.setenv("HERDR_SOCKET_PATH", "s.sock")
        finder = h.start()
        row = pf.fetch_host(pf.LOCAL, 0, timeout=5.0)[0]
        preview = pf.Preview(finder, pf.state_path(finder, tmp_path), launcher="x" * 5000)   # send_text refuses > 4096 bytes
        with pytest.raises(ValueError):
            preview.show(row, set())
        assert preview.pane_id is None and not preview.alive(set())
        assert [p["pane_id"] for p in pf.call(pf.LOCAL, "pane.list")["panes"]] == [finder]   # the split pane was closed again


def test_state_file_names_carry_the_herdr_socket_so_sessions_do_not_collide(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "a.sock"))
    a = pf.state_path("w1:p1", tmp_path)
    assert pf.state_path("w1:p1", tmp_path) == a
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "b.sock"))
    b = pf.state_path("w1:p1", tmp_path)
    assert a != b and a.parent == b.parent
    monkeypatch.delenv("HERDR_SOCKET_PATH")
    assert pf.state_path("w1:p1", tmp_path) not in (a, b)


def fake_herdr(tmp_path, body: str) -> str:
    """A stand-in `herdr` executable (a test double for a misbehaving or slow machine CLI; the real one never does this)."""
    path = tmp_path / "herdr-stand-in"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def test_a_malformed_reply_makes_that_host_unreachable_and_never_kills_the_refresher(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "none.sock"))
    monkeypatch.setenv("HERDR_BIN_PATH", fake_herdr(tmp_path, 'case "$*" in\n'
        '  *"machine list"*) echo \'[{"id":"1","label":"odd","target":"odd","session":"default","enabled":true}]\';;\n'
        '  *) echo \'{"id":"x","result":{"panes":[1,"two",null],"tabs":"nope","workspaces":[{"workspace_id":5}]}}\';;\n'
        'esac\n'))
    rows = pf.fetch_host("odd", 1, timeout=5.0)
    assert len(rows) == 1 and rows[0].error and rows[0].machine == "odd"
    sh = pf.Shared()
    stop = threading.Event()
    r, w = os.pipe()
    t = threading.Thread(target=pf._refresher, args=(sh, w, stop), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not {"local", "odd"} <= set(sh.per_host):
            time.sleep(0.1)
        assert {"local", "odd"} <= set(sh.per_host) and t.is_alive()
        assert sh.per_host["odd"][0].error
    finally:
        stop.set()
        os.close(r)
        os.close(w)


def test_listing_machines_never_holds_the_lock_the_ui_needs(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "none.sock"))
    monkeypatch.setenv("HERDR_BIN_PATH", fake_herdr(tmp_path, 'case "$*" in *"machine list"*) sleep 3; echo "[]";; *) exit 1;; esac\n'))
    sh = pf.Shared()
    stop = threading.Event()
    r, w = os.pipe()
    threading.Thread(target=pf._refresher, args=(sh, w, stop), daemon=True).start()
    try:
        time.sleep(0.5)                                                 # the slow `machine list` is running now
        started = time.monotonic()
        assert sh.lock.acquire(timeout=1.0), "the refresher holds the UI lock while it runs a subprocess"
        sh.lock.release()
        assert time.monotonic() - started < 0.5
        assert pf._all_rows(sh) == []                                   # and the UI's own read of the rows is not blocked
    finally:
        stop.set()
        os.close(r)
        os.close(w)


def test_unreachable_host_is_one_dim_row_and_never_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "nope.sock"))
    rows = pf.fetch_host(pf.LOCAL, 0, timeout=1.0)
    assert len(rows) == 1 and rows[0].error and not rows[0].selectable
    monkeypatch.setenv("HERDR_BIN_PATH", str(tmp_path / "no-such-herdr"))
    rows = pf.fetch_host("bender", 1, timeout=1.0)
    assert len(rows) == 1 and rows[0].machine == "bender" and rows[0].error


@herdr_server
def test_popup_finder_in_a_real_terminal_lists_previews_and_opens_the_summary(monkeypatch):
    """The whole loop through a pty: list, inline preview on selection, Enter -> summary popup (raw fallback, no model), Esc, q."""
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

    from tests.handoff_controller_herdr import isolated_herdr

    with isolated_herdr("pane-finder-pty") as h:
        h.start()
        env = dict(h.env, PYTHONPATH=str(REPO), TERM="xterm-256color")
        for k in ("HERDR_PANES_LLM_URL", "HERDR_PANES_LLM_API_KEY", "HERDR_PANES_LLM_API_KEY_FILE"):
            env.pop(k, None)
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(h.root)
            os.execve(sys.executable, [sys.executable, "-m", "herdr_engineering.cli", "panes", "--popup"], env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 130, 0, 0))
        seen = b""

        def until(text: bytes, secs: float = 30.0) -> bool:
            nonlocal seen
            end = time.monotonic() + secs
            while time.monotonic() < end and text not in seen:
                if select.select([fd], [], [], 0.2)[0]:
                    try:
                        seen += os.read(fd, 65536)
                    except OSError:
                        break
            return text in seen

        try:
            assert until("▸".encode()), seen[-300:]                    # the first refresh brought the pane in
            os.write(fd, b"\r")
            assert until(b"No summary: no local model configured"), re.sub(rb"\x1b\[[0-9;?]*[A-Za-z]", b" ", seen)[-1500:]
            assert b"enter/g go" in seen                                # the popup's key hint
            os.write(fd, b"\x1b")                                      # popup closed: the preview behind it is visible
            assert until(b"auto mode on", 30), seen[-1500:]             # the selected pane's screen, mirrored read-only
            os.write(fd, b"q")
            for _ in range(100):                                        # keep draining: a full pty buffer would block the child
                if os.waitpid(pid, os.WNOHANG)[0]:
                    pid = 0
                    break
                until(b"\x00never", 0.2)
            assert pid == 0, "q did not end the finder"
        finally:
            if pid:
                try:
                    os.kill(pid, 9)
                    os.waitpid(pid, 0)
                except (ProcessLookupError, ChildProcessError):
                    pass
            os.close(fd)


def test_a_finished_agent_has_its_own_mark_and_sorts_with_the_idle_ones():
    # herdr reports "done" for an agent that finished its turn; it showed "?" and sorted with the shells.
    done = row(pane="w9:p1", state="done", agent="claude", task="finished the review", order=(0, 9, "w9:p1"))
    shell = row(pane="w9:p2", state="unknown", agent="", task="", order=(0, 9, "w9:p2"))
    ordered = [r.pane_id for r in pf.sort_rows([shell, done])]
    assert ordered == ["w9:p1", "w9:p2"]
    line = next(ln for ln in pf.render_list([done], UI(), 120, 6, color=False) if "finished" in ln)
    assert "✓" in line and "?" not in line
