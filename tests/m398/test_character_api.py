"""P01/P02 — character creation, owner-only read model and revision PATCH.

Real HTTP calls against a real seeded world. The revision race is exercised
with two sequential PATCHes carrying the SAME revision: exactly one 200 and
one 409, with zero partial writes.
"""
from types import SimpleNamespace

from sqlalchemy import text

from app.characters.personality import describe_personality
from app.db.models import CharacterPersonality, CharacterTrait, WorldEvent
from tests.helpers import auth_client, make_user
from tests.m398.conftest import add_user, build_env, create_character, personality_of

AXES = ("sociability", "openness", "organization", "ambition")


def _axes(values):
    return dict(zip(AXES, values))


def _traits(api, cid):
    with api.factory() as session:
        rows = (session.query(CharacterTrait)
                .filter_by(character_id=cid)
                .order_by(CharacterTrait.id)
                .all())
        return {row.trait_key: row.value for row in rows}


def _event_count(api):
    with api.factory() as session:
        return session.query(WorldEvent).count()


def _api_with_traits(tmp_path, trait_keys):
    settings, app, factory = build_env(tmp_path, trait_keys=trait_keys)
    with factory() as session:
        user = make_user(session, "m398traits", "m398traits@x.com")
    return SimpleNamespace(
        settings=settings, app=app, factory=factory, user=user,
        client=auth_client(app, settings, user),
    )


def test_create_with_system_preset(api):
    cid = create_character(api, personality={"preset": "socialite"})
    view = personality_of(api, cid)
    assert set(view) == {
        "axes", "interests", "description", "source", "source_preset_id",
        "schema_version", "model_version", "rules_version", "revision",
    }
    assert view["axes"] == _axes((90, 85, 20, 40))
    assert view["interests"] == ["communication", "entertainment", "music"]
    assert view["source"] == "preset"
    assert view["source_preset_id"] == "socialite"
    assert view["revision"] == 1
    assert view["description"] == describe_personality(
        view["axes"], view["interests"])
    assert _traits(api, cid) == {
        "sociability": 80, "discipline": -60, "risk_tolerance": 0}


def test_create_with_custom_axes(api):
    cid = create_character(api, personality={
        "axes": _axes((15, 70, 60, 30)), "interests": ["learning", "craft"]})
    view = personality_of(api, cid)
    assert view["axes"] == _axes((15, 70, 60, 30))
    assert view["interests"] == ["learning", "craft"]
    assert view["source"] == "custom"
    assert view["source_preset_id"] is None
    assert view["revision"] == 1
    assert _traits(api, cid) == {
        "sociability": -70, "discipline": 20, "risk_tolerance": 0}


def test_create_neutral_default(api):
    cid = create_character(api)
    view = personality_of(api, cid)
    assert view["axes"] == _axes((50, 50, 50, 50))
    assert view["interests"] == []
    assert view["source"] == "custom"
    assert view["revision"] == 1
    assert _traits(api, cid) == {
        "sociability": 0, "discipline": 0, "risk_tolerance": 0}


def test_create_with_own_custom_preset(api):
    created = api.client.post("/personality/presets", json={
        "name": "Тихий книжник", "axes": _axes((15, 70, 60, 30)),
        "interests": ["learning", "craft"]})
    assert created.status_code == 201, created.text
    pid = str(created.json()["id"])
    cid = create_character(api, personality={"preset": pid})
    view = personality_of(api, cid)
    assert view["axes"] == _axes((15, 70, 60, 30))
    assert view["source"] == "preset"
    assert view["source_preset_id"] == pid


def test_create_with_foreign_preset_422(api):
    _, other = add_user(api, "m398foreignpreset")
    created = other.post("/personality/presets", json={
        "name": "Чужой", "axes": _axes((10, 10, 10, 10))})
    assert created.status_code == 201, created.text
    response = api.client.post("/characters", json={
        "name": "Другой", "sex": "M", "age": 30,
        "personality": {"preset": str(created.json()["id"])}})
    assert response.status_code == 422, response.text


def test_owner_only_read_model_and_patch(api):
    cid = create_character(api)
    owner_view = api.client.get(f"/characters/{cid}").json()
    assert owner_view["is_owner"] is True
    assert "personality" in owner_view
    assert "traits" in owner_view  # legacy compatibility key survives

    _, other = add_user(api, "m398reader")
    response = other.get(f"/characters/{cid}")
    assert response.status_code == 200, response.text
    reader_view = response.json()
    assert reader_view["is_owner"] is False
    assert "personality" not in reader_view
    assert "traits" not in reader_view
    assert "biography" not in reader_view

    denied = other.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((0, 0, 0, 0)), "revision": 1})
    assert denied.status_code == 403, denied.text
    assert personality_of(api, cid)["axes"] == _axes((50, 50, 50, 50))


def test_patch_revision_conflict_one_200_one_409_no_partial_write(api):
    cid = create_character(api)
    events_before = _event_count(api)
    first_axes = _axes((15, 70, 60, 30))
    second_axes = _axes((90, 90, 90, 90))

    first = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": first_axes, "interests": ["learning"], "revision": 1})
    assert first.status_code == 200, first.text
    assert first.json()["revision"] == 2

    stale = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": second_axes, "interests": ["sport"], "revision": 1})
    assert stale.status_code == 409, stale.text

    view = personality_of(api, cid)
    assert view["axes"] == first_axes
    assert view["interests"] == ["learning"]
    assert view["revision"] == 2
    assert view["description"] == describe_personality(first_axes, ["learning"])
    assert _traits(api, cid) == {
        "sociability": -70, "discipline": 20, "risk_tolerance": 0}
    with api.factory() as session:
        assert session.query(CharacterPersonality).filter_by(
            character_id=cid).count() == 1
    assert _event_count(api) == events_before


def test_patch_with_preset(api):
    cid = create_character(api)
    response = api.client.patch(f"/characters/{cid}/personality", json={
        "preset": "homebody", "revision": 1})
    assert response.status_code == 200, response.text
    view = personality_of(api, cid)
    assert view["axes"] == _axes((30, 20, 65, 25))
    assert view["interests"] == ["home", "nature", "relationships"]
    assert view["source"] == "preset"
    assert view["source_preset_id"] == "homebody"
    assert view["revision"] == 2


def test_patch_invalid_axes_422_no_write(api):
    cid = create_character(api)
    response = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((101, 50, 50, 50)), "revision": 1})
    assert response.status_code == 422, response.text
    view = personality_of(api, cid)
    assert view["axes"] == _axes((50, 50, 50, 50))
    assert view["revision"] == 1


def test_lazy_revision_zero_snapshot(api):
    cid = create_character(api)
    with api.factory() as session:
        session.query(CharacterPersonality).filter_by(character_id=cid).delete()
        session.commit()

    view = personality_of(api, cid)
    assert view["axes"] == _axes((50, 50, 50, 50))
    assert view["interests"] == []
    assert view["source"] is None
    assert view["revision"] == 0
    with api.factory() as session:
        assert session.get(CharacterPersonality, cid) is None  # read has no side effect

    wrong = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((10, 10, 10, 10)), "revision": 1})
    assert wrong.status_code == 409, wrong.text
    with api.factory() as session:
        assert session.get(CharacterPersonality, cid) is None

    lazy = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((10, 20, 30, 40)), "revision": 0})
    assert lazy.status_code == 200, lazy.text
    assert lazy.json()["revision"] == 1
    view = personality_of(api, cid)
    assert view["axes"] == _axes((10, 20, 30, 40))
    assert view["revision"] == 1
    with api.factory() as session:
        assert session.get(CharacterPersonality, cid) is not None


def test_configured_trait_projection_only(tmp_path):
    api = _api_with_traits(tmp_path, ["sociability", "risk_tolerance"])
    cid = create_character(api, personality={
        "axes": _axes((15, 70, 60, 30))})
    assert _traits(api, cid) == {"sociability": -70, "risk_tolerance": 0}
    assert "discipline" not in _traits(api, cid)

    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((90, 90, 90, 90)), "revision": 1})
    assert patched.status_code == 200, patched.text
    assert _traits(api, cid) == {"sociability": 80, "risk_tolerance": 0}


def test_risk_tolerance_never_projected(api):
    cid = create_character(api, personality={
        "axes": _axes((15, 70, 60, 30))})
    assert _traits(api, cid)["risk_tolerance"] == 0
    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": _axes((100, 0, 100, 0)), "revision": 1})
    assert patched.status_code == 200, patched.text
    assert _traits(api, cid) == {
        "sociability": 100, "discipline": 100, "risk_tolerance": 0}


def test_npc_snapshots_exist_without_extra_rng(api):
    with api.factory() as session:
        npc_ids = [row[0] for row in session.execute(
            text("SELECT id FROM characters WHERE user_id IS NULL ORDER BY id"))]
        assert npc_ids
        rows = (session.query(CharacterPersonality)
                .filter(CharacterPersonality.character_id.in_(npc_ids))
                .all())
        assert len(rows) == len(npc_ids)
        for row in rows:
            assert row.interests == []
            assert row.source == "custom"
            assert row.revision == 1
