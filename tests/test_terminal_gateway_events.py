"""Sound on the device: the outbox, the ``herdr-eng device`` command and ``/v1/events``, with real processes."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path

import pytest

from herdr_engineering import device_outbox as outbox

has_http = find_spec("aiohttp") is not None
requires_http = pytest.mark.skipif(not has_http, reason="requires aiohttp")
if has_http:
    from aiohttp import WSMsgType

    from herdr_engineering.terminal_gateway import CLOSE_REVOKED, Gateway
    from tests.test_terminal_gateway import GUEST, IPAD, PHONE, audit, config, drive, ssh_stub

ROOT = Path(__file__).parents[1]
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(range(256))


def env_for(home: Path, **extra) -> dict[str, str]:
    return {**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT), "HERDR_PANE_ID": "w1:p1", **extra}


@pytest.fixture(params=["direct", "ssh"])
def there(request, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = env_for(home)
    if request.param == "direct":
        return {}, env, home
    return {"ssh_host": "far", "ssh_python": sys.executable}, {**env, "PATH": ssh_stub(tmp_path)["PATH"]}, home


async def device(home: Path, *args: str, stdin: bytes | None = None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "herdr_engineering.cli", "device", *args, env=env_for(home),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(stdin), 40)
    return proc.returncode, (out + err).decode()


def left(home: Path) -> list[str]:
    folder = home / ".local/share/herdr-engineering/device-outbox"
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


async def message(ws) -> dict:
    return await ws.receive_json(timeout=15)


@requires_http
def test_a_text_and_a_sound_reach_the_device_and_the_command_learns_it(tmp_path, there):
    values, env, home = there
    sound = tmp_path / "it's $(a) ding.bin"  # the content says what it is, not the name
    sound.write_bytes(WAV)

    async def scenario(client):
        ws = await client.ws_connect("/v1/events")
        await ws.send_json({"type": "here"})
        saying = asyncio.create_task(device(home, "say", "the tests are green"))
        item = await message(ws)
        assert item == {"type": "say", "id": item["id"], "text": "the tests are green", "pane": "w1:p1"}
        await ws.send_json({"type": "done", "id": item["id"]})
        assert await saying == (0, "played on alice-ipad\n")

        playing = asyncio.create_task(device(home, "play", str(sound)))
        item = await message(ws)
        assert item == {"type": "play", "id": item["id"], "name": "it-s-a-ding.bin", "format": "wav", "size": len(WAV), "pane": "w1:p1"}
        assert await ws.receive_bytes(timeout=10) == WAV
        await ws.send_json({"type": "done", "id": item["id"]})
        assert (await playing)[0] == 0

        piped = asyncio.create_task(device(home, "say", "-", stdin=b"from stdin\n"))
        item = await message(ws)
        assert item["text"] == "from stdin"
        await ws.send_json({"type": "failed", "id": item["id"], "error": "muted"})
        code, out = await piped
        assert code == 3 and "muted" in out
        watcher = gateway.events._watcher
        child = gateway.events._outbox_process
        assert watcher is not None and child is not None and child.returncode is None
        await ws.close()
        await asyncio.wait_for(asyncio.gather(watcher, return_exceptions=True), timeout=10)
        assert gateway.events._watcher is None
        assert gateway.events._outbox_process is None
        assert child.returncode is not None
    gateway = Gateway(config(tmp_path, **values), whois=lambda ip: IPAD, env=env)
    drive(gateway, scenario)
    assert left(home) == []
    records = [e for e in audit(tmp_path) if e["event"] == "device.sound"]
    assert [(e["kind"], e["bytes"], e["node"]) for e in records] == [
        ("say", 19, IPAD.node), ("play", len(WAV), IPAD.node), ("say", 10, IPAD.node)]
    assert "green" not in json.dumps(audit(tmp_path)) and "ding" not in json.dumps(audit(tmp_path))


@requires_http
def test_only_the_device_last_in_hand_gets_it(tmp_path, there):
    values, env, home = there
    current = [IPAD]

    async def scenario(client):
        ipad = await client.ws_connect("/v1/events")
        current[0] = PHONE  # watching is enough
        phone = await client.ws_connect("/v1/events")
        for first, second, name in ((phone, ipad, "alice-ipad"), (ipad, phone, "alice-phone")):
            await first.send_json({"type": "here"})
            await asyncio.sleep(0.2)
            await second.send_json({"type": "here"})
            await asyncio.sleep(0.2)
            saying = asyncio.create_task(device(home, "say", "hi"))
            item = await message(second)
            await second.send_json({"type": "done", "id": item["id"]})
            assert await saying == (0, f"played on {name}\n")
            with pytest.raises(TimeoutError):
                await first.receive(timeout=0.5)
    drive(Gateway(config(tmp_path, **values), whois=lambda ip: current[0], env=env), scenario)


@requires_http
def test_with_nobody_listening_the_command_says_so_and_nothing_plays_later(tmp_path):
    home = tmp_path

    async def scenario(client):
        started = time.monotonic()
        code, out = await device(home, "say", "hello?")
        assert code == 3 and "no device is listening" in out and time.monotonic() - started < 15
        assert left(home) == []
        ws = await client.ws_connect("/v1/events")
        await ws.send_json({"type": "here"})
        with pytest.raises(TimeoutError):
            await ws.receive(timeout=1)
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env_for(home)), scenario)


def test_an_item_that_waited_too_long_is_thrown_away_unread(tmp_path):
    old = outbox.put(tmp_path, {"kind": "say", "pane": None}, b"old")
    folder = tmp_path / ".local/share/herdr-engineering/device-outbox"
    os.utime(folder / f"{old}.item", (time.time() - 11,) * 2)
    new = outbox.put(tmp_path, {"kind": "say", "pane": None}, b"new")
    assert [(header["id"], data) for header, data in outbox.take(tmp_path)] == [(new, b"new")]
    assert left(tmp_path) == []


def test_the_outbox_is_private_and_not_taken_through_a_link(tmp_path):
    ident = outbox.put(tmp_path, {"kind": "say", "pane": None}, b"x")
    folder = tmp_path / ".local/share/herdr-engineering/device-outbox"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and stat.S_IMODE((folder / f"{ident}.item").stat().st_mode) == 0o600
    secret = tmp_path / "secret"
    secret.write_text('{"kind":"say"}\nsecret')
    (folder / f"{'0' * 32}.item").symlink_to(secret)
    assert [data for _, data in outbox.take(tmp_path)] == [b"x"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    other = tmp_path / "other"
    (other / ".local/share/herdr-engineering").mkdir(parents=True)
    (other / ".local/share/herdr-engineering/device-outbox").symlink_to(elsewhere)
    with pytest.raises(OSError):
        outbox.put(other, {"kind": "say", "pane": None}, b"x")
    assert not list(elsewhere.iterdir()) and secret.exists()


@pytest.mark.parametrize(("data", "kind"), [
    (WAV, "wav"), (b"ID3\x04\x00" + bytes(20), "mp3"), (b"\xff\xfb\x90\x00" + bytes(20), "mp3"), (b"\xff\xf1\x50\x80" + bytes(20), "aac"),
    (b"\x00\x00\x00\x20ftypM4A " + bytes(20), "m4a"), (b"\x00\x00\x00\x18ftypisom" + bytes(20), "m4a"),
    (b"FORM\x00\x00\x00\x00AIFF", "aiff"), (b"FORM\x00\x00\x00\x00AIFC", "aiff"), (b"caff\x00\x01" + bytes(20), "caf"),
    (b"fLaC\x00" + bytes(20), "flac")])
def test_a_sound_is_recognised_by_its_content(data, kind):
    assert outbox.sound_format(data) == kind


@pytest.mark.parametrize(("data", "hint"), [
    (b"OggS\x00" + bytes(20), "convert"), (b"", "not a sound"), (b"hello", "not a sound"), (b"\x00\x00\x00\x18ftypheic", "not a sound"),
    (b"\xff\xd8\xff\xe0" + bytes(20), "not a sound"), (b"RIFF\x00\x00\x00\x00WEBP", "not a sound")])
def test_other_content_is_refused(data, hint):
    with pytest.raises(outbox.BadItem, match=hint):
        outbox.sound_format(data)


def test_bad_files_and_texts_exit_2_and_leave_nothing(tmp_path):
    big = tmp_path / "big.wav"
    with open(big, "wb") as fh:
        fh.write(WAV)
        fh.truncate(outbox.MAX_SOUND_BYTES + 1)
    (tmp_path / "song.wav").write_bytes(b"OggS" + bytes(30))
    os.mkfifo(tmp_path / "pipe")

    async def main() -> None:
        for args, hint in ((("play", str(big)), "10 MB"), (("play", str(tmp_path / "song.wav")), "convert"),
                           (("play", str(tmp_path / "missing")), "cannot read"), (("play", str(tmp_path)), "cannot read"),
                           (("play", str(tmp_path / "pipe")), "cannot read"), (("say", "x" * 4001), "4000"),
                           (("say", "  "), "nothing to say")):
            code, out = await device(tmp_path, *args)
            assert code == 2 and hint in out, (args, code, out)
    asyncio.run(main())
    assert not (tmp_path / ".local/share/herdr-engineering/device-outbox").exists()


@requires_http
def test_events_need_an_allowed_device_and_end_with_its_right(tmp_path):
    current = [IPAD]

    async def refused(client):
        assert (await client.get("/v1/events")).status == 403

    async def scenario(client):
        assert (await client.get("/v1/events")).status == 426
        assert (await client.get("/v1/events", headers={"Origin": "https://evil.example"})).status == 403
        ws = await client.ws_connect("/v1/events")
        watcher = gateway.events._watcher
        assert watcher is not None
        current[0] = GUEST
        async with asyncio.timeout(10):
            while (await ws.receive()).type == WSMsgType.TEXT:
                pass
        assert ws.close_code == CLOSE_REVOKED
        await asyncio.wait_for(asyncio.gather(watcher, return_exceptions=True), timeout=10)
        assert gateway.events._watcher is None and gateway.events._outbox_process is None
    drive(Gateway(config(tmp_path), whois=lambda ip: GUEST, env=env_for(tmp_path)), refused)
    gateway = Gateway(config(tmp_path, recheck_seconds=0.3), whois=lambda ip: current[0], env=env_for(tmp_path))
    drive(gateway, scenario)


@requires_http
def test_an_unknown_message_ends_the_connection(tmp_path):
    async def scenario(client):
        for text in ('{"type":"run","command":"id"}', "[]", "nope"):
            ws = await client.ws_connect("/v1/events")
            await ws.send_str(text)
            async with asyncio.timeout(10):
                while (await ws.receive()).type == WSMsgType.TEXT:
                    pass
            assert ws.close_code == 1008, text
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env_for(tmp_path)), scenario)


@requires_http
def test_lost_listener_reports_unknown_without_overwriting_completed_replies():
    from aiohttp.web import WebSocketResponse

    from herdr_engineering.terminal_gateway_events import _Device

    async def disconnect():
        receiver = _Device(WebSocketResponse(), "tablet", "local", 1)
        lost = asyncio.get_running_loop().create_future()
        played = asyncio.get_running_loop().create_future()
        played.set_result({"ok": True})
        receiver.waiting.update({"a": lost, "b": played})
        receiver.disconnect()
        receiver.disconnect()
        assert await asyncio.wait_for(lost, 1) == {"ok": False, "error": "device disconnected before confirming playback"}
        assert await played == {"ok": True}

    asyncio.run(disconnect())
