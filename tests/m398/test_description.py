"""P01 — deterministic description (031 R6).

The description is a pure function of validated axes/interests: fixed band
phrases at 0..30 / 31..69 / 70..100 and interest labels in catalog order.
Expected strings are pinned literally here (not read from the module's phrase
table) so an accidental wording or band change is caught.
"""
import pytest

from app.characters.personality import (
    AXIS_KEYS,
    NEUTRAL_AXES,
    axis_band,
    describe_personality,
)

PHRASES = {
    "sociability": {
        "low": "предпочитает уединение и редкие контакты",
        "mid": "поддерживает ровный круг общения",
        "high": "тянется к людям и активному общению",
    },
    "openness": {
        "low": "держится привычного и проверенного",
        "mid": "интересуется новым в разумных пределах",
        "high": "открыт новому опыту и переменам",
    },
    "organization": {
        "low": "действует спонтанно, без строгого плана",
        "mid": "сочетает план и импровизацию",
        "high": "предпочитает порядок и чёткий план",
    },
    "ambition": {
        "low": "довольствуется малым и не гонится за целями",
        "mid": "умеренно настойчив в своих целях",
        "high": "настойчиво стремится к большим целям",
    },
}
LABELS = {
    "communication": "Общение", "entertainment": "Развлечения",
    "music": "Музыка", "creativity": "Творчество", "business": "Бизнес",
    "home": "Дом и быт", "relationships": "Отношения", "nature": "Природа",
    "travel": "Путешествия", "learning": "Саморазвитие", "craft": "Ремесло",
    "sport": "Спорт",
}
CATALOG_ORDER = list(LABELS)


def _expected(values, interests=()):
    axes = dict(zip(AXIS_KEYS, values))
    text = "; ".join(PHRASES[key][axis_band(axes[key])] for key in AXIS_KEYS) + "."
    if interests:
        labels = [LABELS[i] for i in CATALOG_ORDER if i in interests]
        text += " Интересы: " + ", ".join(labels) + "."
    return text


@pytest.mark.parametrize("value,band", [
    (0, "low"), (30, "low"), (31, "mid"), (69, "mid"), (70, "high"), (100, "high"),
])
def test_axis_band_boundaries(value, band):
    assert axis_band(value) == band


@pytest.mark.parametrize("axis", AXIS_KEYS)
@pytest.mark.parametrize("value,band", [
    (0, "low"), (30, "low"), (31, "mid"), (69, "mid"), (70, "high"), (100, "high"),
])
def test_description_band_boundaries(axis, value, band):
    values = dict(NEUTRAL_AXES)
    values[axis] = value
    description = describe_personality(values, [])
    assert description == _expected(tuple(values[k] for k in AXIS_KEYS))
    assert PHRASES[axis][band] in description


def test_neutral_description_exact():
    assert describe_personality(NEUTRAL_AXES, []) == _expected((50, 50, 50, 50))


def test_description_is_deterministic_bytes():
    axes = {"sociability": 90, "openness": 85, "organization": 20, "ambition": 40}
    interests = ["music", "communication", "entertainment"]
    first = describe_personality(axes, interests)
    second = describe_personality(dict(axes), list(interests))
    assert isinstance(first, str)
    assert first == second
    assert first.encode("utf-8") == second.encode("utf-8")
    assert first == _expected((90, 85, 20, 40), interests)


def test_interest_labels_follow_catalog_order_not_input_order():
    axes = dict(NEUTRAL_AXES)
    reversed_ids = ["sport", "music", "communication"]
    description = describe_personality(axes, reversed_ids)
    assert "Интересы: Общение, Музыка, Спорт." in description
    assert describe_personality(axes, reversed_ids) == describe_personality(
        axes, ["communication", "sport", "music"])


def test_description_invents_no_biography_facts():
    axes = {"sociability": 15, "openness": 70, "organization": 60, "ambition": 30}
    description = describe_personality(axes, ["learning", "craft"])
    for invented in ("родился", "образование", "профессия", "пол ", "женщина",
                     "мужчина", "город", "прошлое", "возраст"):
        assert invented not in description, invented
    # No biography parameter exists: identical confirmed axes/interests always
    # produce identical bytes, whatever else the caller knows about the person.
    assert describe_personality(axes, ["learning", "craft"]) == description
    assert describe_personality(axes, []) != description
