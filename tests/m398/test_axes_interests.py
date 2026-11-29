"""P01 — axis and interest validation (031 R3/R4).

Pure-function contract tests: the four axes are integers 0..100 (no bool,
float or string), interests are 0..3 unique catalog ids. Also proves that a
resolved preset is a value copy, not a live reference to the preset row.
"""
import pytest

from app.characters.personality import (
    AXIS_KEYS,
    INTEREST_CATALOG,
    MAX_INTERESTS,
    NEUTRAL_AXES,
    resolve_personality,
    validate_axes,
    validate_interests,
)


def _axes(values=(50, 50, 50, 50)):
    return dict(zip(AXIS_KEYS, values))


@pytest.mark.parametrize("value", [0, 1, 50, 99, 100])
def test_axis_boundaries_accepted(value):
    assert validate_axes(_axes((value, value, value, value))) == _axes(
        (value, value, value, value))


@pytest.mark.parametrize("value", [-1, 101, 1000])
def test_axis_out_of_range_rejected(value):
    with pytest.raises(ValueError):
        validate_axes(_axes((value, 50, 50, 50)))


@pytest.mark.parametrize("value", [True, False, 50.0, "50", None, [50]])
def test_axis_wrong_type_rejected(value):
    with pytest.raises(ValueError):
        validate_axes(_axes((value, 50, 50, 50)))


def test_axis_key_set_is_exact():
    with pytest.raises(ValueError):
        validate_axes({"sociability": 50, "openness": 50, "organization": 50})
    with pytest.raises(ValueError):
        validate_axes({**_axes(), "aggression": 50})
    with pytest.raises(ValueError):
        validate_axes([50, 50, 50, 50])


def test_neutral_axes_are_fifty_and_no_interests():
    assert NEUTRAL_AXES == _axes()
    assert validate_interests([]) == []


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_zero_to_three_interests_accepted(count):
    ids = list(INTEREST_CATALOG)[:count]
    assert validate_interests(ids) == ids


def test_four_interests_rejected():
    with pytest.raises(ValueError):
        validate_interests(list(INTEREST_CATALOG)[: MAX_INTERESTS + 1])


def test_duplicate_interests_rejected():
    with pytest.raises(ValueError):
        validate_interests(["music", "music"])
    with pytest.raises(ValueError):
        validate_interests(["music", "craft", "music"])


@pytest.mark.parametrize("interest", ["unknown", "", "Music", 1, None, True])
def test_unknown_or_non_string_interest_rejected(interest):
    with pytest.raises(ValueError):
        validate_interests([interest])


def test_interests_must_be_a_list():
    with pytest.raises(ValueError):
        validate_interests("music")
    with pytest.raises(ValueError):
        validate_interests({"music": 1})


def test_resolve_rejects_mixed_and_unknown_shapes():
    with pytest.raises(ValueError):
        resolve_personality({"preset": "socialite", "axes": _axes()})
    with pytest.raises(ValueError):
        resolve_personality({"preset": "does_not_exist"})
    with pytest.raises(ValueError):
        resolve_personality({"axes": _axes(), "surprise": 1})
    with pytest.raises(ValueError):
        resolve_personality({"axes": _axes(), "source": "magic"})
    with pytest.raises(ValueError):
        resolve_personality({"axes": _axes(), "source_preset_id": 7})
    with pytest.raises(ValueError):
        resolve_personality([1, 2])


def test_resolve_system_preset_is_a_snapshot():
    resolved = resolve_personality({"preset": "socialite"})
    assert resolved == {
        "axes": _axes((90, 85, 20, 40)),
        "interests": ["communication", "entertainment", "music"],
        "source": "preset",
        "source_preset_id": "socialite",
    }
    # Mutating the returned snapshot must not touch the catalog constant.
    resolved["axes"]["sociability"] = 0
    resolved["interests"].append("sport")
    assert resolve_personality({"preset": "socialite"})["axes"]["sociability"] == 90


def test_resolved_custom_preset_is_a_copy_not_a_live_reference(api):
    from tests.m398.test_presets import _create_preset

    preset = _create_preset(api, "Копия", (15, 70, 60, 30), ["learning", "craft"])
    with api.factory() as session:
        first = resolve_personality(
            {"preset": str(preset["id"])}, session=session, user_id=api.user.id)
    assert first["axes"] == _axes((15, 70, 60, 30))
    assert first["interests"] == ["learning", "craft"]

    patched = api.client.patch(
        f"/personality/presets/{preset['id']}",
        json={"axes": _axes((90, 90, 90, 90)), "interests": ["sport"]})
    assert patched.status_code == 200, patched.text
    with api.factory() as session:
        second = resolve_personality(
            {"preset": str(preset["id"])}, session=session, user_id=api.user.id)
    assert second["axes"] == _axes((90, 90, 90, 90))
    assert second["interests"] == ["sport"]
    # The earlier resolution is an independent value snapshot.
    assert first["axes"] == _axes((15, 70, 60, 30))
    assert first["interests"] == ["learning", "craft"]
