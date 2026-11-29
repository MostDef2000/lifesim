"""Focused regressions for the #398 peer-review / full-gate fixes.

Each test targets one of the production corrections now in the working tree:

- untrusted ``resolve_personality`` rejects client-supplied provenance;
- ``create_snapshot(now=...)`` stamps world-clock timestamps (player creation,
  NPC generation, lazy revision-0 PATCH);
- account deletion removes the two new FK-child tables before user/characters;
- custom preset ``source_preset_id`` accepts only a system id or an id owned
  by the caller, and stores the canonical id.

Real HTTP + real SQLite; no production code is patched.
"""
import pytest

from app.db.models import (
    Character,
    CharacterPersonality,
    CharacterPersonalityPreset,
    User,
    WorldClock,
)
from tests.m398.conftest import add_user, create_character

AXES = ("sociability", "openness", "organization", "ambition")


def _axes(values):
    return dict(zip(AXES, values))


def _create_preset(api, name, **over):
    body = {"name": name, "axes": _axes((50, 50, 50, 50)), "interests": []}
    body.update(over)
    response = api.client.post("/personality/presets", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _owned_personality_counts(api):
    """(characters, personality rows) owned by the fixture user."""
    with api.factory() as session:
        cids = [row[0] for row in session.query(Character.id).filter(
            Character.user_id == api.user.id)]
        rows = 0
        if cids:
            rows = session.query(CharacterPersonality).filter(
                CharacterPersonality.character_id.in_(cids)).count()
        return len(cids), rows


def _set_world_clock(api, timestamp):
    with api.factory() as session:
        clock = session.query(WorldClock).filter_by(
            world_id=api.settings.world.world_id).one()
        clock.game_timestamp = timestamp
        session.commit()


# ---------- 1/2. provenance forgery is rejected before any write ----------

@pytest.mark.parametrize("provenance", [
    {"source": "import"},
    {"source_preset_id": "socialite"},
    {"source": "biography", "source_preset_id": "socialite"},
])
def test_manual_axes_with_client_provenance_422_no_rows(api, provenance):
    before = _owned_personality_counts(api)
    response = api.client.post("/characters", json={
        "name": "Форгер", "sex": "M", "age": 30,
        "personality": {
            "axes": _axes((15, 70, 60, 30)),
            "interests": ["learning"],
            **provenance,
        },
    })
    assert response.status_code == 422, response.text
    assert "source provenance" in response.json()["detail"]
    assert _owned_personality_counts(api) == before == (0, 0)


@pytest.mark.parametrize("provenance", [
    {"source": "import"},
    {"source_preset_id": "socialite"},
])
def test_preset_shape_with_client_provenance_422_no_rows(api, provenance):
    before = _owned_personality_counts(api)
    response = api.client.post("/characters", json={
        "name": "Форгер пресета", "sex": "F", "age": 30,
        "personality": {"preset": "socialite", **provenance},
    })
    assert response.status_code == 422, response.text
    assert "source provenance" in response.json()["detail"]
    assert _owned_personality_counts(api) == before == (0, 0)


# ---------- 3. preset provenance validation ----------

@pytest.mark.parametrize("bad_id", ["does_not_exist", "999999", "socialite_extra"])
def test_preset_unknown_source_id_422(api, bad_id):
    response = api.client.post("/personality/presets", json={
        "name": "Плохой источник", "axes": _axes((50, 50, 50, 50)),
        "source_preset_id": bad_id,
    })
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown source preset"
    assert api.client.get("/personality/presets").json()["custom"] == []


def test_preset_foreign_source_id_422(api):
    _, other = add_user(api, "m398foreignsrc")
    foreign = other.post("/personality/presets", json={
        "name": "Чужой источник", "axes": _axes((50, 50, 50, 50))})
    assert foreign.status_code == 201, foreign.text
    response = api.client.post("/personality/presets", json={
        "name": "Ссылка на чужое", "axes": _axes((50, 50, 50, 50)),
        "source_preset_id": str(foreign.json()["id"]),
    })
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown source preset"
    assert api.client.get("/personality/presets").json()["custom"] == []


def test_preset_system_and_owned_source_ids_accepted(api):
    system = _create_preset(api, "От системы", source_preset_id="socialite")
    assert system["source_preset_id"] == "socialite"
    owned = _create_preset(api, "Первый")
    assert owned["source_preset_id"] is None
    derived = _create_preset(api, "Второй", source_preset_id=str(owned["id"]))
    assert derived["source_preset_id"] == str(owned["id"])
    # A non-canonical numeric spelling resolves to the canonical stored id.
    padded = _create_preset(api, "Третий", source_preset_id=f"00{owned['id']}")
    assert padded["source_preset_id"] == str(owned["id"])

    with api.factory() as session:
        stored = {
            row.name: row.source_preset_id
            for row in session.query(CharacterPersonalityPreset).filter_by(
                user_id=api.user.id)
        }
    assert stored == {
        "От системы": "socialite",
        "Первый": None,
        "Второй": str(owned["id"]),
        "Третий": str(owned["id"]),
    }


# ---------- 4. snapshot timestamps come from the world clock ----------

def test_lazy_snapshot_stamps_world_clock(api):
    cid = create_character(api)
    with api.factory() as session:
        original = session.get(CharacterPersonality, cid)
        # Player creation passes game_timestamp (0 in the create route).
        assert original.created_at == 0
        assert original.updated_at == 0
        session.query(CharacterPersonality).filter_by(character_id=cid).delete()
        session.commit()
    _set_world_clock(api, 12345)

    response = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((10, 20, 30, 40)), "revision": 0})
    assert response.status_code == 200, response.text
    with api.factory() as session:
        row = session.get(CharacterPersonality, cid)
        assert row.revision == 1
        assert row.created_at == 12345
        assert row.updated_at == 12345


def test_existing_snapshot_patch_updates_only_updated_at(api):
    cid = create_character(api)
    _set_world_clock(api, 777)
    response = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((90, 80, 70, 60)), "revision": 1})
    assert response.status_code == 200, response.text
    with api.factory() as session:
        row = session.get(CharacterPersonality, cid)
        assert row.created_at == 0
        assert row.updated_at == 777
        assert row.revision == 2


def test_npc_snapshots_stamp_zero(api):
    with api.factory() as session:
        rows = (session.query(CharacterPersonality)
                .join(Character, Character.id == CharacterPersonality.character_id)
                .filter(Character.user_id.is_(None))
                .all())
        assert rows  # the fixture seeds 20 NPCs
        assert all(row.created_at == 0 and row.updated_at == 0 for row in rows)


# ---------- 5. account deletion cascades the new FK-child tables ----------

def test_account_delete_removes_presets_and_snapshots(api):
    preset = _create_preset(api, "Удаляемый")
    cid = create_character(api, personality={"preset": str(preset["id"])})
    uid = api.user.id
    with api.factory() as session:
        assert session.get(CharacterPersonality, cid) is not None
        assert session.query(CharacterPersonalityPreset).filter_by(
            user_id=uid).count() == 1

    response = api.client.post(
        "/auth/account/delete", json={"confirm": api.user.username})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    with api.factory() as session:
        assert session.get(User, uid) is None
        assert session.get(Character, cid) is None
        assert session.get(CharacterPersonality, cid) is None
        assert session.query(CharacterPersonalityPreset).filter_by(
            user_id=uid).count() == 0


def test_account_delete_with_preset_but_no_character(api):
    _create_preset(api, "Только пресет")
    uid = api.user.id
    response = api.client.post(
        "/auth/account/delete", json={"confirm": api.user.username})
    assert response.status_code == 200, response.text
    with api.factory() as session:
        assert session.get(User, uid) is None
        assert session.query(CharacterPersonalityPreset).filter_by(
            user_id=uid).count() == 0
