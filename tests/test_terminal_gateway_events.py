"""Sound on the device: the outbox, the ``herdr-eng device`` command and ``/v1/events``, with real processes."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from herdr_engineering import device_outbox as outbox  # noqa: E402

ROOT = Path(__file__).parents[1]
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(range(256))

def left(home: Path) -> list[str]:
    folder = home / ".local/share/herdr-engineering/device-outbox"
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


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
