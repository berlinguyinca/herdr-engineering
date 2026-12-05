"""FOLD_VERSION must move whenever the code that turns stored rows into an inspector store changes.

A stored snapshot is the fold of the code that wrote it. Its fingerprint carries ``FOLD_VERSION`` by hand, so this test pins a
digest of that code and fails, naming the constant, as soon as the code moves.
"""
import hashlib
import inspect
import tokenize

from herdr_engineering.control_plane import bridge, events, inspector, redact

PINNED_FOLD_VERSION = 1
PINNED_DIGEST = "376957304fee764e5b1dbf223f908503524accc1839d61cac08ae91ad51b1a37"


def _code(node):
    """The tokens of ``node``'s source without comments and blank lines (stable across Python versions, unlike ast.dump)."""
    lines = iter(inspect.getsource(node).splitlines(keepends=True))
    return " ".join(tok.string for tok in tokenize.generate_tokens(lambda: next(lines, ""))
                    if tok.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT))


def fold_digest() -> str:
    parts = [_code(inspector), _code(redact), repr(events.V2_COLUMNS)]
    parts += [_code(getattr(bridge, name)) for name in ("_rebuild_events", "_v2_value", "_iso", "_ev_payload")]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def test_fold_code_is_pinned_to_fold_version():
    assert inspector.FOLD_VERSION == PINNED_FOLD_VERSION and fold_digest() == PINNED_DIGEST, (
        "The inspector fold code changed. If hydrating stored rows now produces a different store, bump "
        "inspector.FOLD_VERSION (it invalidates stored snapshots); then set PINNED_FOLD_VERSION to it and "
        f"PINNED_DIGEST to {fold_digest()!r}.")
