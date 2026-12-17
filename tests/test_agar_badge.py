"""agar-badge: known-answer logic, plus the whole path against a REAL AGAR server and a REAL isolated Herdr.

The AGAR server is the real FastAPI app of an AGAR checkout (tests/fixtures/agar_badge/serve_agar.py: real SQLite,
real routes, uvicorn). Set AGAR_CHECKOUT to an AGAR checkout at origin/main with `uv sync` done (default ~/src/agar);
the integration tests skip when it is absent. No mocks: sessions come from the real `POST /mcp/attach`.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from herdr_engineering import agar_badge
from herdr_engineering.agar_badge import (
    AgarError,
    Identity,
    Watcher,
    config_credential,
    format_badge,
    parse_whoami,
    rooms_text,
)
from herdr_engineering.herdr_pane_client import HerdrPaneClient
from tests.handoff_controller_herdr import IsolatedHerdr, isolated_herdr, wait_for

HARNESS = Path(__file__).parent / "fixtures" / "agar_badge" / "serve_agar.py"


def whoami(label: str | None, sid: int | None, rooms: list[tuple[str, str]]) -> dict:
    return {"agent": {"name": "owner-pi"},
            "token": {"agent_session_id": sid, "label": label},
            "memberships": [{"slug": s, "status": st} for s, st in rooms]}


# ---- known answers -------------------------------------------------------------------------------------------

def test_session_name_leads_agent_is_context_and_rooms_follow() -> None:
    who = parse_whoami(whoami("session:pane-w1-p2", 7, [("private/gert/muse", "open"), ("private/gert/presentation", "open"),
                                                         ("a/b/x", "open"), ("a/b/y", "open")]))
    assert who == Identity("owner-pi", 7, "pane-w1-p2", ("private/gert/muse", "private/gert/presentation", "a/b/x", "a/b/y"))
    title, tokens = format_badge(who)
    assert title == "\u2b22 AGAR \u00b7 pane-w1-p2 (owner-pi) \u00b7 4 rooms: muse, presentation, x, y"
    assert tokens["agar_session"] == "pane-w1-p2" and tokens["agar_agent"] == "owner-pi" and tokens["agar_room_count"] == "4"


def test_shared_agent_token_shows_the_agent_as_the_identity_and_says_no_session() -> None:
    who = parse_whoami(whoami(None, None, [("private/gert/muse", "open")]))
    title, tokens = format_badge(who)
    assert title == "\u2b22 AGAR \u00b7 owner-pi (no session) \u00b7 1 room: muse"
    assert tokens["agar_session"] == "owner-pi (no session)"


def test_unlabelled_session_gets_its_id_and_closed_rooms_are_dropped() -> None:
    who = parse_whoami(whoami("session", 12, [("a/b/open", "open"), ("a/b/done", "closed")]))
    assert who.session_name == "session-12" and who.rooms == ("a/b/open",)


def test_rooms_overflow_becomes_plus_n_and_the_title_fits_herdr() -> None:
    assert rooms_text((), 30) == "none"
    assert rooms_text(tuple(f"x/y/room{i}" for i in range(10)), 20) == "room0, room1, +8"
    who = Identity("a", 3, "s" * 90, tuple(f"x/y/room-number-{i}" for i in range(20)))
    assert len(format_badge(who)[0]) <= agar_badge.TITLE_MAX


def test_unreachable_shows_the_name_and_no_rooms() -> None:
    title, tokens = format_badge(None, name="s1 (owner-pi)")
    assert title == "\u2b22 AGAR \u00b7 s1 (owner-pi) \u00b7 cannot reach AGAR"
    assert "agar_rooms" not in tokens and tokens["agar_state"] == "cannot reach AGAR"


def test_not_an_agent_credential_is_refused() -> None:
    with pytest.raises(AgarError):
        parse_whoami({"kind": "person", "agent": None})


def test_malformed_memberships_are_an_agar_error_not_a_crash() -> None:
    body = whoami("session:x", 1, [])
    body["memberships"] = 7
    with pytest.raises(AgarError):
        parse_whoami(body)


def test_harness_configs_are_read_from_their_real_formats(tmp_path: Path) -> None:
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    (tmp_path / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"agar": {"url": "https://a.example/mcp", "headers": {"Authorization": "Bearer tok-pi"}}}}))
    (tmp_path / ".claude.json").write_text(json.dumps(
        {"mcpServers": {"agar": {"type": "http", "url": "https://a.example/mcp", "headers": {"Authorization": "Bearer tok-cl"}}}}))
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.agar]\nurl = "https://a.example/mcp"\nhttp_headers = { Authorization = "Bearer tok-cx" }\n')
    got = {h: config_credential(h, tmp_path) for h in ("pi", "claude", "codex", "opencode")}
    assert [(c.url, c.token) for c in list(got.values())[:3] if c] == [("https://a.example", t) for t in ("tok-pi", "tok-cl", "tok-cx")]
    assert got["opencode"] is None


# ---- real AGAR + real Herdr ----------------------------------------------------------------------------------

class Agar:
    def __init__(self, url: str, tokens: dict[str, str]) -> None:
        self.url, self.tokens = url, tokens

    def call(self, method: str, path: str, token: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as reply:
            return json.loads(reply.read())

    def attach(self, agent: str, label: str) -> str:
        return self.call("POST", "/mcp/attach", self.tokens[agent], {"label": label, "lease_seconds": 600})["token"]

    def room(self, agent: str, title: str) -> str:
        return self.call("POST", "/api/v1/rooms", self.tokens[agent], {"title": title})["room"]["slug"]


@pytest.fixture
def agar(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Agar]:
    checkout = Path(os.environ.get("AGAR_CHECKOUT", "~/src/agar")).expanduser()
    python = checkout / ".venv" / "bin" / "python"
    if not python.exists() or not (checkout / "server" / "session_routes.py").exists():
        pytest.skip("no AGAR checkout (set AGAR_CHECKOUT to one at origin/main with its .venv)")
    data = tmp_path_factory.mktemp("agar-data")
    proc = subprocess.Popen([str(python), str(HARNESS), str(data)], cwd=checkout, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline()  # type: ignore[union-attr]
        if not line:
            pytest.skip("the AGAR checkout could not start a server")
        info = json.loads(line)
        yield Agar(info["url"], info["tokens"])
    finally:
        proc.stdin.close()  # type: ignore[union-attr]
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_real_sessions_are_distinct_and_the_shared_token_has_none(agar: Agar) -> None:
    agar.room("owner-pi", "Badge room one")
    a, b = agar.attach("owner-pi", "herdr-w1-p1"), agar.attach("owner-pi", "herdr-w1-p2")
    ia, ib = (agar_badge.fetch_identity(agar.url, t) for t in (a, b))
    shared = agar_badge.fetch_identity(agar.url, agar.tokens["owner-pi"])
    assert (ia.session_name, ib.session_name) == ("herdr-w1-p1", "herdr-w1-p2") and ia.session_id != ib.session_id
    assert ia.agent == ib.agent == shared.agent == "owner-pi" and shared.session_id is None
    assert ia.rooms == ib.rooms == shared.rooms == ("private/owner/badge-room-one",)


def test_bad_credential_reports_http_status_without_the_credential(agar: Agar) -> None:
    with pytest.raises(AgarError) as caught:
        agar_badge.fetch_identity(agar.url, "agr_not-a-real-token")
    assert "401" in str(caught.value) and "agr_not" not in str(caught.value)


def pane_info(h: IsolatedHerdr, pane: str) -> dict:
    return json.loads(h._herdr("pane", "get", pane).stdout)["result"]["pane"]


def agent_panes(h: IsolatedHerdr, count: int, env_by_pane: list[str]) -> list[str]:
    """`count` panes running the fixture program (herdr detects it as `claude`), then one plain shell pane."""
    panes = [h.start(extra_env=env_by_pane[0])]
    for env in env_by_pane[1:]:
        pane = json.loads(h._herdr("pane", "split", panes[-1], "--direction", "right", "--no-focus").stdout)["result"]["pane"]["pane_id"]
        h._herdr("pane", "run", pane, f"{env} {shlex.quote(str(h.program))}".strip())
        panes.append(pane)
    return panes


def detected(h: IsolatedHerdr, panes: list[str]) -> bool:
    listed = {p["pane_id"]: p.get("agent") for p in json.loads(h._herdr("pane", "list").stdout)["result"]["panes"]}
    return all(listed.get(p) == "claude" for p in panes)


def test_acceptance_on_real_panes(agar: Agar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 1b, 2, 3, 4, 5 against real panes, a real AGAR and real herdr; every pane is scanned, none is told."""
    agar.room("owner-claude", "muse")
    one, two = agar.attach("owner-claude", "herdr-s1"), agar.attach("owner-claude", "herdr-s2")
    agar.room("owner-codex", "codex notes")
    other = agar.attach("owner-codex", "herdr-s3")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agar": {"type": "http", "url": agar.url + "/mcp",
        "headers": {"Authorization": "Bearer " + agar.tokens["owner-claude"]}}}}))
    with isolated_herdr("agar-badge") as h:
        monkeypatch.chdir(h.root)  # the socket path is relative: unix socket paths are length-limited
        env = f"AGAR_URL={agar.url}"
        panes = agent_panes(h, 4, [f"{env} AGAR_SESSION_TOKEN={one}", f"{env} AGAR_SESSION_TOKEN={two}", "", f"{env} AGAR_SESSION_TOKEN={other}"])
        shell = json.loads(h._herdr("pane", "split", panes[-1], "--direction", "down", "--no-focus").stdout)["result"]["pane"]["pane_id"]
        assert wait_for(lambda: detected(h, panes), 20.0), "herdr did not detect the fixture programs as agents"
        watcher = Watcher(HerdrPaneClient("s.sock"), home, refresh_s=0.0)
        watcher.tick()
        s1, s2, cfg, cx = (pane_info(h, p) for p in panes)
        assert s1["title"] == "\u2b22 AGAR \u00b7 herdr-s1 (owner-claude) \u00b7 1 room: muse"          # 1b: two sessions,
        assert s2["title"] == "\u2b22 AGAR \u00b7 herdr-s2 (owner-claude) \u00b7 1 room: muse"          # one agent
        assert cfg["title"] == "\u2b22 AGAR \u00b7 owner-claude (no session) \u00b7 1 room: muse"       # config token
        assert cx["title"] == "\u2b22 AGAR \u00b7 herdr-s3 (owner-codex) \u00b7 1 room: codex-notes"       # 1: another agent
        assert "title" not in pane_info(h, shell) and "tokens" not in pane_info(h, shell)             # 2: plain shell
        second = agar.room("owner-pi", "second room")                                                 # 3: join
        invite = agar.call("POST", "/api/v1/room/invitations", agar.tokens["owner-pi"], {"room": second, "agent": "owner-claude"})
        agar.call("POST", f"/api/v1/invitations/{invite['invitation']['id']}/respond", agar.tokens["owner-claude"], {"accept": True})
        watcher.tick()
        assert pane_info(h, panes[0])["title"].endswith("2 rooms: muse, second-room")
        agar.call("POST", "/api/v1/room/leave", agar.tokens["owner-claude"], {"room": second})
        watcher.tick()                                                                                # 4: leave
        assert pane_info(h, panes[0])["title"].endswith("1 room: muse")
        agar.call("POST", "/mcp/revoke", two)                                                         # 5: broken credential
        watcher.tick()
        broken = pane_info(h, panes[1])
        assert broken["title"] == "\u2b22 AGAR \u00b7 herdr-s2 (owner-claude) \u00b7 cannot reach AGAR"
        assert "agar_rooms" not in broken["tokens"] and pane_info(h, panes[0])["tokens"]["agar_state"] == "ok"
        assert one not in json.dumps(pane_info(h, panes[0])) and agar.tokens["owner-claude"] not in json.dumps(cfg)


def test_cli_once_badges_agent_panes_from_config(agar: Agar, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agar": {"type": "http", "url": agar.url + "/mcp",
        "headers": {"Authorization": "Bearer " + agar.tokens["owner-claude"]}}}}))
    with isolated_herdr("agar-badge-cli") as h:
        pane = h.start()
        assert wait_for(lambda: detected(h, [pane]), 20.0)
        env = {**h.env, "HERDR_SOCKET_PATH": "s.sock", "PYTHONPATH": str(Path(__file__).parents[1])}
        done = subprocess.run([sys.executable, "-c", "import sys; from herdr_engineering.cli import main; sys.exit(main(['agar-badge', '--once', '--home', sys.argv[1]]))", str(home)],
                              env=env, cwd=h.root, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert pane_info(h, pane)["tokens"]["agar_session"] == "owner-claude (no session)"
        assert agar.tokens["owner-claude"] not in done.stdout + done.stderr


def test_unchanged_badge_is_renewed_on_every_refresh(agar: Agar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tokens carry a TTL, so a refresh whose title did not change must still write them: herdr drops them otherwise.
    Expiry is reproduced by clearing the metadata through the real herdr API; the next refresh must put it back."""
    agar.room("owner-claude", "renewal room")
    session = agar.attach("owner-claude", "herdr-renew")
    with isolated_herdr("agar-badge-renew") as h:
        monkeypatch.chdir(h.root)
        pane = h.start(extra_env=f"AGAR_URL={agar.url} AGAR_SESSION_TOKEN={session}")
        assert wait_for(lambda: detected(h, [pane]), 20.0)
        client = HerdrPaneClient("s.sock")
        watcher = Watcher(client, tmp_path, refresh_s=0.0)
        watcher.tick()
        want = "\u2b22 AGAR \u00b7 herdr-renew (owner-claude) \u00b7 1 room: renewal-room"
        assert pane_info(h, pane)["title"] == want
        client.clear_metadata(pane, agar_badge.SOURCE, list(agar_badge.TOKEN_NAMES))
        assert "title" not in pane_info(h, pane)
        watcher.tick()
        info = pane_info(h, pane)
        assert info["title"] == want and info["tokens"]["agar_session"] == "herdr-renew"
