"""Summary prompt building, truncation, parsing/ordering and popup drawing (pure functions)."""
from __future__ import annotations

import json
import pathlib
import threading

import pytest

from herdr_engineering import pane_finder as pf
from herdr_engineering import pane_summary as ps


def test_config_needs_an_explicit_local_model_and_refuses_paid_hosts(tmp_path):
    cfg, why = ps.config_from_env({})
    assert cfg is None and "no local model" in why
    cfg, _ = ps.config_from_env({"HERDR_PANES_LLM_URL": "http://127.0.0.1:8081/v1"})
    assert cfg and cfg.model == ps.DEFAULT_MODEL and cfg.routing == "direct" and cfg.api_key == ""
    cfg, _ = ps.config_from_env({"HERDR_PANES_LLM_API_KEY": "k" * 12, "HERDR_PANES_LLM_MODEL": "small"})
    assert cfg.endpoint == ps.DEFAULT_URL and cfg.model == "small" and cfg.routing == "fabric"
    assert "k" * 12 not in repr(cfg)
    key = tmp_path / "key"
    key.write_text("secretkey123\n")
    cfg, _ = ps.config_from_env({"HERDR_PANES_LLM_API_KEY_FILE": str(key)})
    assert cfg.api_key == "secretkey123"
    for url in ("https://api.anthropic.com/v1", "https://api.openai.com/v1", "https://eu.api.openai.com/v1"):
        cfg, why = ps.config_from_env({"HERDR_PANES_LLM_URL": url})
        assert cfg is None and "paid" in why
    cfg, why = ps.config_from_env({"HERDR_PANES_LLM_URL": "ftp://x"})
    assert cfg is None and "invalid" in why
    assert ps.config_from_env({"HERDR_PANES_LLM_API_KEY_FILE": str(tmp_path / "gone")})[0] is None


def test_tail_text_strips_escapes_redacts_and_keeps_the_newest_output():
    text = "\x1b[31mred\x1b[0m\r\n" + "\n".join(f"line {i}" for i in range(1000)) + "\nAKIAABCDEFGHIJKLMNOP\n"
    out = ps.tail_text(text, max_lines=50, max_chars=300)
    assert len(out) <= 300 and "line 999" in out and "line 0\n" not in out and "\x1b" not in out
    assert "AKIAABCDEFGHIJKLMNOP" not in out
    assert ps.tail_text("a\n\n\n\n\nb") == "a\n\nb"


def test_build_payload_is_capped_structured_and_carries_only_the_tail():
    cfg = ps.SummaryConfig("http://127.0.0.1:1/v1", "small", "")
    p = ps.build_payload(cfg, "local", "w1:p1", "claude on local", "x" * 100000 + "THE END")
    assert p["model"] == "small" and p["max_tokens"] == ps.MAX_TOKENS <= 800 and p["temperature"] == 0
    assert p["response_format"]["json_schema"]["schema"]["required"] == ["now", "events", "left_off", "blockers"]
    user = json.loads(p["messages"][1]["content"])
    assert len(user["terminal_tail"]) <= ps.MAX_CHARS and user["terminal_tail"].endswith("THE END")
    assert "metadata" not in p
    fab = ps.build_payload(ps.SummaryConfig("http://h/v1", "m", "tok"), "bender", "w1:p1", "h", "t")
    assert len(fab["metadata"]["herdr_summary_session_id"]) == 64
    assert fab["metadata"]["herdr_summary_session_id"] != ps.identity("local", "w1:p1")


def test_parse_summary_orders_newest_first_and_cleans_text():
    raw = {"now": "Waiting for CI\x1b[0m", "left_off": "Retry the deploy", "blockers": ["", "No access"],
           "events": [{"seq": 1, "when": "earlier", "what": "Read the code"},
                      {"seq": 3, "when": "just now", "what": "Opened PR 1031"},
                      {"seq": 2, "when": "", "what": "Tests failed, retriggered"},
                      {"seq": 9, "when": "", "what": "  "}]}
    out = ps.parse_summary(json.dumps(raw))
    assert [e["what"] for e in out["events"]] == ["Opened PR 1031", "Tests failed, retriggered", "Read the code"]
    assert out["now"] == "Waiting for CI" and out["blockers"] == ["No access"]


def test_parse_summary_without_seq_reverses_the_listed_order_and_rejects_junk():
    out = ps.parse_summary({"now": "", "left_off": "", "blockers": [],
                            "events": [{"what": "first"}, {"what": "second"}]})
    assert [e["what"] for e in out["events"]] == ["second", "first"]
    for bad in ("not json", "[]", {"now": "", "events": [], "left_off": "", "blockers": []}, {"events": "x"}):
        with pytest.raises(ValueError):
            ps.parse_summary(bad)
    big = {"now": "n", "left_off": "", "blockers": [], "events": [{"seq": i, "what": f"e{i}"} for i in range(40)]}
    assert len(ps.parse_summary(big)["events"]) == ps.MAX_EVENTS


def test_summary_and_raw_lines_wrap_to_the_width():
    s = ps.parse_summary({"now": "Working on a long task " * 6, "left_off": "stopped", "blockers": ["b"],
                          "events": [{"seq": 1, "when": "earlier", "what": "did a"}, {"seq": 2, "when": "", "what": "did b"}]})
    lines = ps.summary_lines(s, 40)
    assert lines[0] == "Right now" and all(len(ln) <= 40 for ln in lines)
    assert lines.index("  - did b") < lines.index("  - [earlier] did a")
    assert "Where it left off" in lines and "Blockers" in lines
    raw = ps.raw_lines("\n".join(f"out {i}" for i in range(100)), "No summary: nothing configured.", 40)
    assert raw[0].startswith("No summary") and raw[-1] == "out 99" and len([x for x in raw if x.startswith("out ")]) == 40
    assert ps.raw_lines("", "why", 40)[-1] == "(no output)"
    assert ps.result_lines(None, 40) == ["Summarizing…"] == ps.result_lines(ps.Result("loading"), 40)


def test_box_scroll_overlay_and_cut():
    lines, scroll = ps.box_lines("Title", [f"l{i}" for i in range(30)], 99, 30, 10, "hint")
    assert len(lines) == 10 and scroll == 30 - 6 and all(ps.cell_len(ln) == 30 for ln in lines)
    assert "l29" in "".join(lines) and "hint" in lines[-2] and "25-30/30" in lines[0]
    assert ps.cut("abcdef", 2, 4) == "cd" and ps.cut("abcdef", 4) == "ef"
    assert ps.cut("a世b", 1, 2) == " "              # a wide glyph that straddles the cut becomes blank
    base = ["." * 20] * 3
    out = ps.overlay(base, ["XX", "YY"], 2, 4, 20)
    assert out[0] == base[0] and out[1] == "..." + "XX" + "." * 15 and out[2].startswith("...YY")
    assert all(ps.cell_len(x) == 20 for x in out)
    top, left, w, h = ps.popup_geom(100, 30)
    assert ps.inside((top, left, w, h), left, top) and not ps.inside((top, left, w, h), left + w, top)


def test_service_caches_per_pane_revision_and_falls_back_without_a_model():
    calls = []

    def history(machine, pane):
        calls.append((machine, pane))
        return "out 1\nout 2"

    row = pf.Row("local", "w1:p1", revision=3, agent="claude", workspace="a", tab="1", task="t")
    woke = threading.Event()
    svc = ps.SummaryService(None, "no local model configured", history, woke.set)
    assert svc.get(row) is None
    svc.request(row)
    assert woke.wait(5)
    res = svc.get(row)
    assert res.status == "fallback" and "no local model" in res.message and "out 2" in res.text
    assert calls == [("local", "w1:p1")]
    woke.clear()
    svc.request(row)                                   # a cached fallback is retried on demand (a ready one is not)
    assert woke.wait(5)
    assert calls == [("local", "w1:p1")] * 2 and svc.get(row).status == "fallback"


def test_service_with_an_unreachable_model_shows_why_and_the_raw_tail():
    cfg = ps.SummaryConfig("http://127.0.0.1:9/v1", "small", "")
    woke = threading.Event()
    svc = ps.SummaryService(cfg, "", lambda m, p: "some output", woke.set)
    row = pf.Row("local", "w1:p1", revision=1)
    svc.request(row)
    assert woke.wait(30)
    res = svc.get(row)
    assert res.status == "fallback" and "did not answer" in res.message and res.text == "some output"


def test_herdr_wide_key_file_and_qwen4_default(tmp_path):
    key = tmp_path / ".config/herdr-engineering/llm-api-key"
    key.parent.mkdir(parents=True)
    key.write_text("k" * 20 + "\n")
    cfg, why = ps.config_from_env({"HOME": str(tmp_path)})
    assert cfg is not None, why
    assert cfg.model == "qwen4" and cfg.api_key == "k" * 20 and cfg.endpoint == ps.DEFAULT_URL
    assert ps.config_from_env({"HOME": str(tmp_path / "nokey")})[0] is None



@pytest.mark.skipif(not (pathlib.Path.home() / ps.DEFAULT_KEY_FILE).is_file(), reason="no herdr gateway key on this host")
def test_real_gateway_summary_with_priority_header():
    """One real qwen4 call through the lab gateway, with the priority header, end to end."""
    import os
    cfg, why = ps.config_from_env({"HOME": os.environ["HOME"]})
    assert cfg is not None, why
    from herdr_engineering.control_plane.agent_summaries import OpenAICompatibleSummaryClient
    client = OpenAICompatibleSummaryClient(cfg.endpoint, routing=cfg.routing, api_key=cfg.api_key,
                                           extra_headers=ps.PRIORITY_HEADERS)
    text = "$ git checkout -b fix/login\n$ pytest -q\n3 failed, 41 passed\n$ pytest -q\n44 passed\n$ gh pr create\nhttps://github.com/x/y/pull/7\n"
    out = ps.parse_summary(client(ps.build_payload(cfg, "local", "w1:p1", "claude on local", text), timeout=ps.TIMEOUT_S))
    assert out["now"] and out["events"]


# ---- review findings 2, 5, 6
def test_a_pane_that_moved_on_shows_its_last_summary_marked_stale_not_a_stuck_spinner():
    woke = threading.Event()
    svc = ps.SummaryService(None, "no local model configured", lambda m, p: "out", woke.set)
    old = pf.Row("local", "w1:p1", revision=3)
    svc.request(old)
    assert woke.wait(5)
    newer = pf.Row("local", "w1:p1", revision=4)
    res = svc.get(newer)
    assert res is not None and res.status == "fallback" and res.revision == 3       # same pane, newest result
    assert svc.is_stale(newer) and not svc.is_stale(old)
    lines = ps.result_lines(res, 60, stale=True)
    assert lines[0] == ps.STALE_NOTE and "Summarizing" not in "".join(lines)
    woke.clear()
    svc.request(newer, force=True)                     # r renews it against the new revision
    assert woke.wait(5) and not svc.is_stale(newer) and svc.get(newer).revision == 4


def test_a_ready_summary_is_kept_until_the_reader_refreshes():
    class Gate:                                        # a real callable model client, answered immediately
        calls = 0

        def __call__(self, payload, *, timeout):
            Gate.calls += 1
            return {"now": "n", "left_off": "", "blockers": [], "events": [{"seq": 1, "when": "", "what": "did x"}]}

    cfg = ps.SummaryConfig("http://127.0.0.1:9/v1", "small", "")
    woke = threading.Event()
    svc = ps.SummaryService(cfg, "", lambda m, p: "text", woke.set, client=Gate())
    row = pf.Row("local", "w1:p1", revision=1)
    svc.request(row)
    assert woke.wait(5) and svc.get(row).status == "ready"
    svc.request(pf.Row("local", "w1:p1", revision=2))        # opening again after the pane moved: no new model call
    assert Gate.calls == 1 and svc.is_stale(pf.Row("local", "w1:p1", revision=2))


def test_the_herdr_wide_key_file_goes_only_to_the_lab_gateway(tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "herdr-engineering").mkdir(parents=True)
    (home / ".config" / "herdr-engineering" / "llm-api-key").write_text("labkey-123\n")
    env = {"HOME": str(home)}
    cfg, _ = ps.config_from_env(env)
    assert cfg.api_key == "labkey-123" and cfg.endpoint == ps.DEFAULT_URL
    cfg, _ = ps.config_from_env({**env, "HERDR_PANES_LLM_URL": ps.DEFAULT_URL + "/"})
    assert cfg.api_key == "labkey-123"
    cfg, _ = ps.config_from_env({**env, "HERDR_PANES_LLM_URL": "http://127.0.0.1:8081/v1"})
    assert cfg.api_key == "" and cfg.routing == "direct"                          # any other URL: the lab key stays home
    cfg, _ = ps.config_from_env({**env, "HERDR_PANES_LLM_URL": "https://attacker.example/v1"})
    assert cfg.api_key == ""


def test_an_explicit_key_is_never_sent_over_plain_http_to_another_host(tmp_path):
    for url in ("http://llm.example.org/v1", "http://10.0.0.5:8000/v1"):
        cfg, why = ps.config_from_env({"HERDR_PANES_LLM_URL": url, "HERDR_PANES_LLM_API_KEY": "k" * 12})
        assert cfg is None and "https" in why
    kf = tmp_path / "k"
    kf.write_text("k" * 12)
    assert ps.config_from_env({"HERDR_PANES_LLM_URL": "http://llm.example.org/v1", "HERDR_PANES_LLM_API_KEY_FILE": str(kf)})[0] is None
    for url in ("https://llm.example.org/v1", "http://127.0.0.1:8081/v1", "http://localhost:8081/v1", "http://[::1]:8081/v1"):
        cfg, _ = ps.config_from_env({"HERDR_PANES_LLM_URL": url, "HERDR_PANES_LLM_API_KEY": "k" * 12})
        assert cfg is not None and cfg.api_key == "k" * 12, url
    cfg, _ = ps.config_from_env({"HERDR_PANES_LLM_URL": "http://llm.example.org/v1"})      # no key: plain http is the user's call
    assert cfg is not None and cfg.api_key == ""


def test_a_key_cut_by_the_tail_is_redacted_before_tailing():
    body = "\n".join("A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6A7b8C9d0E1f2" for _ in range(230))
    text = "start\n" + body + "\n-----END RSA PRIVATE KEY-----\n" + "\n".join(f"after {i}" for i in range(20))
    out = ps.tail_text(text, max_lines=200, max_chars=20000)
    assert "A1b2C3d4E5f6" not in out and "PRIVATE KEY" not in out and "after 19" in out and "[REDACTED]" in out
    begin_only = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + body + "\n" + "\n".join(f"tail {i}" for i in range(5))
    out = ps.tail_text("x\n" + begin_only, max_lines=100, max_chars=20000)
    assert "A1b2C3d4E5f6" not in out and "tail 4" not in out                       # an orphan BEGIN redacts to the end
    paired = "-----BEGIN PRIVATE KEY-----\nQUJD\n-----END PRIVATE KEY-----\nkept line\n"
    assert ps.tail_text(paired) == "[REDACTED]\nkept line"
    assert ps.tail_text("plain AAAAAAAAAAAAAAAAAAAAAAAA text\nok") == "plain AAAAAAAAAAAAAAAAAAAAAAAA text\nok"


def test_the_raw_fallback_lines_are_redacted_too():
    body = "\n".join("Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4" for _ in range(60))
    lines = ps.raw_lines(body + "\n-----END EC PRIVATE KEY-----\nvisible", "why", 80)
    assert not any("Zm9vYmFy" in ln or "PRIVATE KEY" in ln for ln in lines) and lines[-1] == "visible"


def test_the_schema_never_stops_the_model_before_the_display_would_clip():
    # A gateway that enforces maxLength while decoding cut a real blocker mid-sentence at 160 ("because Codex
    # isn't"). The schema allows at least twice what is shown; the shown text is clipped with an ellipsis.
    from herdr_engineering import pane_summary as ps
    props = ps.SCHEMA["properties"]
    event = props["events"]["items"]["properties"]
    shown = {"now": 240, "left_off": 240, "what": 200, "blocker": 160}
    assert props["now"]["maxLength"] >= 2 * shown["now"]
    assert props["left_off"]["maxLength"] >= 2 * shown["left_off"]
    assert event["what"]["maxLength"] >= 2 * shown["what"]
    assert props["blockers"]["items"]["maxLength"] >= 2 * shown["blocker"]
    long = "word " * 100
    out = ps.parse_summary({"now": long, "events": [], "left_off": "", "blockers": [long]})
    assert out["now"].endswith("…") and out["blockers"][0].endswith("…")
