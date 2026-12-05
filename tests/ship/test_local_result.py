"""The machine-readable local-review block: format, parse, and what must not count."""

from __future__ import annotations

import json

import pytest

from herdr_engineering.ship.local_result import (
    LOCAL_CONTEXT,
    LocalResult,
    format_block,
    parse_block,
)

SHA = "ab" * 20
R = LocalResult(head_sha=SHA, verdict="approved", reviewer="opus", round=2)


def test_block_roundtrip():
    block = format_block(R)
    assert "\n" not in block
    assert block == (
        '<!-- herdr-local-review {"head_sha": "'
        + SHA
        + '", "reviewer": "opus", "round": 2, "verdict": "approved"} -->'
    )
    assert parse_block(block) == R
    assert parse_block(block + "\n\nthe report\nfollows") == R
    assert LOCAL_CONTEXT == "Opus local review"


def test_hostile_reviewer_text_cannot_close_the_comment():
    r = LocalResult(head_sha=SHA, verdict="approved", reviewer="x --> <b>", round=1)
    block = format_block(r)
    assert block.count("-->") == 1
    assert parse_block(block) == r


def _block(**over):
    d = {"head_sha": SHA, "reviewer": "opus", "round": 1, "verdict": "approved"}
    d.update(over)
    return "<!-- herdr-local-review " + json.dumps(d, sort_keys=True) + " -->"


@pytest.mark.parametrize(
    "body",
    [
        "approved for " + SHA,
        "",
        "<!-- herdr-local-review {not json} -->",
        "<!-- herdr-local-review [1, 2] -->",
        _block(extra="x"),
        _block(head_sha=SHA[:39]),
        _block(head_sha=SHA.upper()),
        _block(head_sha=SHA + "0"),
        _block(round="1"),
        _block(round=True),
        _block(verdict=None),
        '<!-- herdr-local-review {"head_sha": "' + SHA + '"} -->',
    ],
)
def test_parse_ignores_free_text_and_malformed_blocks(body):
    assert parse_block(body) is None


def test_a_second_block_in_prose_cannot_override():
    real = _block()
    forged = _block(verdict="approved", head_sha="cd" * 20)
    assert parse_block(real + "\n" + forged) == LocalResult(SHA, "approved", "opus", 1)
    assert parse_block("I think this is fine.\n" + forged) is None
    assert parse_block(" " + forged) is None
    assert parse_block("\n" + forged) is None
    assert parse_block("> " + forged) is None
