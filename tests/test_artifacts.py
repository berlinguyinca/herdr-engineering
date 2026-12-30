"""Shared artifact workspace tests (spec 0080)."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from herdr_engineering.artifacts import FilesystemArtifactWorkspace


def test_publish_read_roundtrip(tmp_path):
    ws = FilesystemArtifactWorkspace(root=tmp_path)
    res = ws.publish_bytes(title="log", kind="test-log",
                           data=b"hello", project="proj", producer_session_id="msn")
    assert res.ok and res.status == "published"
    assert res.artifact.sha256
    assert ws.read(res.artifact) == b"hello"


def test_content_hash_mismatch_rejected(tmp_path):
    ws = FilesystemArtifactWorkspace(root=tmp_path)
    res = ws.publish_bytes(title="t", kind="k", data=b"data",
                           project="p", producer_session_id="m")
    ref = res.artifact
    ref.sha256 = "0" * 64  # corrupt the claimed hash
    assert ws.read(ref) is None


def test_secret_exclusion(tmp_path):
    ws = FilesystemArtifactWorkspace(root=tmp_path)
    res = ws.publish_bytes(title=".ssh/id_rsa", kind="key", data=b"secret",
                           project="p", producer_session_id="m")
    assert res.ok is False and res.status == "failed"


def test_degrades_when_storage_down(tmp_path):
    ws = FilesystemArtifactWorkspace(root=tmp_path)
    ws.mark_unavailable()
    res = ws.publish_bytes(title="t", kind="k", data=b"x",
                           project="p", producer_session_id="m")
    assert res.ok is False and res.status == "queued"


def test_retention(tmp_path):
    import time
    ws = FilesystemArtifactWorkspace(root=tmp_path, retention_days=1)
    ws.publish_bytes(title="old", kind="k", data=b"old",
                     project="p", producer_session_id="m")
    removed = ws.enforce_retention(now_ts=time.time() + 3 * 86400)  # 3 days later
    assert removed >= 1


def test_cli_publish_records_the_producing_session(tmp_path, monkeypatch, capsys):
    import json

    from herdr_engineering.cli import main

    monkeypatch.setenv("HERDR_ENGINEERING_ARTIFACT_ROOT", str(tmp_path / "workspace"))
    path = tmp_path / "log.txt"
    path.write_text("test output")
    assert main(["artifacts", "publish", "--project", "demo", "--session", "s-1",
                 "--kind", "log", "--title", "results", str(path)]) == 0
    record = json.loads(capsys.readouterr().out)["artifact"]
    assert record["producer"]["session_id"] == "s-1"
    assert record["uri"].startswith("herdr-artifact://demo/s-1/")


def test_browser_capture_does_not_invent_a_session():
    from herdr_engineering.cli import _build_parser

    parser = _build_parser()
    assert parser.parse_args(["browser", "about:blank"]).session is None
    assert parser.parse_args(["browser", "about:blank", "--session", "s-2"]).session == "s-2"
