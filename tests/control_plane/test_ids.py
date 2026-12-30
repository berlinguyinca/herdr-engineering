import pytest

from herdr_engineering.control_plane import ids


def test_new_id_prefix_and_shape():
    v = ids.new_id("session")
    assert v.startswith("session_")
    assert len(v) == len("session_") + 26


def test_ids_are_time_ordered():
    a = ids.new_id("session")
    b = ids.new_id("session")
    assert a < b  # ULID suffix is time-sortable


def test_is_valid_id():
    assert ids.is_valid_id(ids.new_id("service"), "service")
    assert not ids.is_valid_id("session_XXXX", "session")
    assert not ids.is_valid_id(ids.new_id("session"), "service")


def test_invalid_kind_rejected():
    with pytest.raises(ValueError):
        ids.new_id("bogus")


def test_retired_kind_cannot_be_issued_or_validated():
    from importlib.util import find_spec

    with pytest.raises(ValueError):
        ids.new_id("mission")
    assert not ids.is_valid_id("mission_" + "0" * 26, "mission")
    assert not hasattr(ids, "validate_mission_id")
    assert find_spec("herdr_engineering.control_plane.pi_discipline") is None
