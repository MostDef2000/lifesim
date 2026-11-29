"""P01 — system presets, neutral custom, account-owned preset CRUD (031 R2/R5).

The oracle is the HTTP surface: ``GET/POST/PATCH/DELETE /personality/presets``
on a real TestClient with a real SQLite world. System presets are code
constants, so they are pinned byte-for-byte here and must stay unchangeable
through the API.
"""
import pytest

from app.characters.personality import NEUTRAL_AXES, resolve_personality
from tests.m398.conftest import add_user, create_character, personality_of

SYSTEM_EXPECTED = {
    "socialite": ([90, 85, 20, 40],
                  ["communication", "entertainment", "music"]),
    "creator": ([20, 80, 45, 65], ["creativity", "music", "learning"]),
    "entrepreneur": ([70, 65, 90, 95],
                     ["business", "learning", "communication"]),
    "homebody": ([30, 20, 65, 25], ["home", "nature", "relationships"]),
    "explorer": ([55, 95, 25, 60], ["travel", "nature", "learning"]),
    "romantic": ([80, 60, 35, 40], ["relationships", "communication", "creativity"]),
}
AXES = ("sociability", "openness", "organization", "ambition")
PRESET_KEYS = {"id", "name", "axes", "interests", "source_preset_id", "readonly"}


def _axes(values):
    return dict(zip(AXES, values))


def _create_preset(api, name, values=(50, 50, 50, 50), interests=None, **over):
    body = {"name": name, "axes": _axes(values), "interests": interests or []}
    body.update(over)
    response = api.client.post("/personality/presets", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_system_presets_exact_and_readonly(api):
    response = api.client.get("/personality/presets")
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data) == {"system", "custom", "interests"}
    system = data["system"]
    assert len(system) == 6
    assert {item["id"] for item in system} == set(SYSTEM_EXPECTED)
    for item in system:
        values, interests = SYSTEM_EXPECTED[item["id"]]
        assert item["axes"] == _axes(values), item["id"]
        assert item["interests"] == interests, item["id"]
        assert item["readonly"] is True
    # System presets are code constants: no account-owned rows are exposed as
    # system entries, and a custom copy cannot mutate the catalog.
    _create_preset(api, "Мой socialite", (90, 85, 20, 40),
                   ["communication", "entertainment", "music"],
                   source_preset_id="socialite")
    again = api.client.get("/personality/presets").json()["system"]
    assert again == system


def test_interest_catalog_exact(api):
    data = api.client.get("/personality/presets").json()
    assert data["interests"] == [
        {"id": "communication", "label": "Общение"},
        {"id": "entertainment", "label": "Развлечения"},
        {"id": "music", "label": "Музыка"},
        {"id": "creativity", "label": "Творчество"},
        {"id": "business", "label": "Бизнес"},
        {"id": "home", "label": "Дом и быт"},
        {"id": "relationships", "label": "Отношения"},
        {"id": "nature", "label": "Природа"},
        {"id": "travel", "label": "Путешествия"},
        {"id": "learning", "label": "Саморазвитие"},
        {"id": "craft", "label": "Ремесло"},
        {"id": "sport", "label": "Спорт"},
    ]


def test_neutral_custom_preset_and_neutral_resolution(api):
    preset = _create_preset(api, "Нейтральный")
    assert set(preset) == PRESET_KEYS
    assert preset["name"] == "Нейтральный"
    assert preset["axes"] == NEUTRAL_AXES
    assert preset["interests"] == []
    assert preset["readonly"] is False
    assert resolve_personality(None) == {
        "axes": NEUTRAL_AXES, "interests": [], "source": "custom",
        "source_preset_id": None,
    }


def test_custom_preset_crud(api):
    created = _create_preset(api, "Тихий книжник", (15, 70, 60, 30),
                             ["learning", "craft"])
    pid = created["id"]
    listed = api.client.get("/personality/presets").json()["custom"]
    assert [item["id"] for item in listed] == [pid]
    assert listed[0]["axes"] == _axes((15, 70, 60, 30))
    assert listed[0]["interests"] == ["learning", "craft"]

    patched = api.client.patch(
        f"/personality/presets/{pid}",
        json={"name": "Книжник 2", "axes": _axes((20, 80, 70, 40)),
              "interests": ["music"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Книжник 2"
    assert patched.json()["axes"] == _axes((20, 80, 70, 40))
    assert patched.json()["interests"] == ["music"]

    deleted = api.client.delete(f"/personality/presets/{pid}")
    assert deleted.status_code == 200, deleted.text
    assert api.client.get("/personality/presets").json()["custom"] == []


def test_duplicate_normalized_name_409(api):
    _create_preset(api, "Тихий книжник")
    for duplicate in ("тихий книжник", "  Тихий книжник  ", "ТИХИЙ КНИЖНИК"):
        response = api.client.post("/personality/presets", json={
            "name": duplicate, "axes": _axes((50, 50, 50, 50))})
        assert response.status_code == 409, (duplicate, response.text)


def test_system_name_reserved_422(api):
    response = api.client.post("/personality/presets", json={
        "name": "socialite", "axes": _axes((50, 50, 50, 50))})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("name", ["", "   ", "x" * 41])
def test_invalid_preset_name_422(api, name):
    response = api.client.post("/personality/presets", json={
        "name": name, "axes": _axes((50, 50, 50, 50))})
    assert response.status_code == 422, response.text


def test_foreign_and_system_ids_are_404(api):
    own = _create_preset(api, "Ночная сова")
    _, other = add_user(api, "m398other")
    # Reading is list-based (there is no GET-by-id route): a foreign name must
    # be indistinguishable from a preset that does not exist.
    assert other.get("/personality/presets").json()["custom"] == []
    for preset_id in (str(own["id"]), "socialite", "999999"):
        assert other.patch(
            f"/personality/presets/{preset_id}",
            json={"name": "взломано"}).status_code == 404
        assert other.delete(f"/personality/presets/{preset_id}").status_code == 404
    # The owner's data is byte-identical after all foreign attempts.
    custom = api.client.get("/personality/presets").json()["custom"]
    assert len(custom) == 1
    assert custom[0]["id"] == own["id"]
    assert custom[0]["name"] == "Ночная сова"


def test_list_isolation_and_same_name_in_other_account(api):
    _create_preset(api, "Ночная сова")
    _, other = add_user(api, "m398other2")
    other_list = other.get("/personality/presets").json()
    assert other_list["custom"] == []
    assert "Ночная сова" not in [p["name"] for p in other_list["custom"]]
    created = other.post("/personality/presets", json={
        "name": "Ночная сова", "axes": _axes((10, 10, 10, 10))})
    assert created.status_code == 201, created.text
    assert created.json()["name"] == "Ночная сова"
    assert [p["name"] for p in api.client.get(
        "/personality/presets").json()["custom"]] == ["Ночная сова"]


def test_snapshot_survives_preset_edit_and_delete(api):
    preset = _create_preset(api, "Тихий книжник", (15, 70, 60, 30),
                            ["learning", "craft"])
    cid = create_character(api, personality={"preset": str(preset["id"])})
    before = personality_of(api, cid)
    assert before["axes"] == _axes((15, 70, 60, 30))
    assert before["interests"] == ["learning", "craft"]
    assert before["source"] == "preset"
    assert before["source_preset_id"] == str(preset["id"])
    description_before = before["description"]

    patched = api.client.patch(
        f"/personality/presets/{preset['id']}",
        json={"axes": _axes((90, 90, 90, 90)), "interests": ["sport"]})
    assert patched.status_code == 200, patched.text
    assert api.client.delete(
        f"/personality/presets/{preset['id']}").status_code == 200

    after = personality_of(api, cid)
    assert after == before
    assert after["description"] == description_before
    assert api.client.get("/personality/presets").json()["custom"] == []
