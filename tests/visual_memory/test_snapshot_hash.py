import hashlib
import json
import math
import unicodedata
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    CharacterTrait,
    VisualAsset,
    WeatherState,
    WorldClock,
    WorldEvent,
    WorldObject,
)
from app.inventory import transfer_object
from app.visual.observation_snapshot import (
    build_snapshot,
    canonical_json,
    lighting_bucket,
    normalize_area,
    normalize_camera,
    normalize_clarification,
    seed_from_dedupe,
)


def _snap(env, session, target_spec, area=None, camera=None, parent=None,
          observer_id=None):
    return build_snapshot(
        session,
        observer_id or env.observer_id,
        target_spec,
        area if area is not None else {"kind": "full"},
        camera if camera is not None else {
            "view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
        parent_observation=parent,
    )


# ---------------------------------------------------------------- canonical JSON

def test_canonical_json_key_order_nfc_and_compact():
    nfc = unicodedata.normalize("NFC", "й")
    nfd = unicodedata.normalize("NFD", "й")
    assert nfc != nfd
    a = {"b": 1, "a": nfc, "nested": {"z": [1, 2], "y": "ём"}}
    b = {"nested": {"y": unicodedata.normalize("NFD", "ём"), "z": [1, 2]},
         "a": nfd, "b": 1}
    assert canonical_json(a) == canonical_json(b)
    text = canonical_json({"b": 1, "a": "й"})
    assert text == '{"a":"й","b":1}'
    assert json.loads(text) == {"a": "й", "b": 1}
    assert ": " not in text and ", " not in text


def test_canonical_json_rejects_nan():
    with pytest.raises(ValueError):
        canonical_json({"x": math.nan})


def test_unordered_reference_lists_are_sorted_by_stable_identity(vm_env):
    refs_a = [
        {"asset_id": 2, "character_id": "npc_anna"},
        {"asset_id": 1, "character_id": "npc_anna"},
    ]
    refs_b = list(reversed(refs_a))
    with Session(vm_env.engine) as session:
        bundle_a = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id,
            "reference_versions": refs_a,
        })
        bundle_b = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id,
            "reference_versions": refs_b,
        })
    assert bundle_a["reference_versions"] == [
        {"asset_id": 1, "character_id": "npc_anna"},
        {"asset_id": 2, "character_id": "npc_anna"},
    ]
    assert bundle_a["reference_versions"] == bundle_b["reference_versions"]
    assert bundle_a["dedupe_key"] == bundle_b["dedupe_key"]
    assert bundle_a["visible_state_hash"] == bundle_b["visible_state_hash"]


# ---------------------------------------------------------------- geometry

def test_geometry_normalization_and_quantization():
    assert normalize_area({"kind": "full"}) == {
        "kind": "full", "x": 0, "y": 0, "w": 10000, "h": 10000}
    rect = normalize_area({"kind": "rect", "x": 14, "y": 26, "w": 14, "h": 1})
    assert rect == {"kind": "rect", "x": 10, "y": 30, "w": 10, "h": 10}
    point = normalize_area({"kind": "point", "x": 5004, "y": 9999})
    assert point["kind"] == "point"
    assert point["x"] == 5000 and point["y"] == 10000
    assert point["w"] == 2000 and point["h"] == 2000
    assert point["crop"] == {"x": 4000, "y": 8000, "w": 2000, "h": 2000}
    corner = normalize_area({"kind": "point", "x": 0, "y": 10000})
    assert corner["crop"] == {"x": 0, "y": 8000, "w": 2000, "h": 2000}
    assert normalize_area(None) == normalize_area({"kind": "full"})


@pytest.mark.parametrize("area", [
    {"kind": "rect", "x": 0, "y": 0, "w": 0, "h": 100},
    {"kind": "rect", "x": 0, "y": 0, "w": -10, "h": 100},
    {"kind": "rect", "x": -10, "y": 0, "w": 100, "h": 100},
    {"kind": "rect", "x": 9900, "y": 0, "w": 200, "h": 100},
    {"kind": "rect", "x": 0, "y": 0, "w": 100.0, "h": 10001},
    {"kind": "rect", "x": 0, "y": 0, "w": "10", "h": 100},
    {"kind": "rect", "x": True, "y": 0, "w": 10, "h": 10},
    {"kind": "point", "x": 10001, "y": 5},
    {"kind": "bogus"},
])
def test_geometry_invalid_inputs_raise(area):
    with pytest.raises(ValueError):
        normalize_area(area)


def test_camera_bucketing():
    assert normalize_camera(None) == {
        "view": "scene", "yaw": 0, "pitch": 0, "zoom": 1}
    cam = normalize_camera({
        "view": "detail", "yaw": -1, "pitch": 40, "zoom": 3.4})
    assert cam == {"view": "detail", "yaw": 0, "pitch": 45, "zoom": 3}
    cam2 = normalize_camera({
        "view": "macro", "yaw": 7.6, "pitch": -100, "zoom": 20})
    assert cam2 == {"view": "macro", "yaw": 15, "pitch": -90, "zoom": 8}
    cam3 = normalize_camera({
        "view": "inventory", "yaw": 359.9, "pitch": 90, "zoom": 0})
    assert cam3 == {"view": "inventory", "yaw": 0, "pitch": 90, "zoom": 1}
    with pytest.raises(ValueError):
        normalize_camera({"view": "wide"})
    with pytest.raises(ValueError):
        normalize_camera({"yaw": float("inf")})


def test_clarification_normalization():
    assert normalize_clarification(None) is None
    assert normalize_clarification("   ") is None
    assert normalize_clarification("  старый\t\n  шнур  ") == "старый шнур"
    nfd = unicodedata.normalize("NFD", "й")
    assert normalize_clarification(nfd) == unicodedata.normalize("NFC", "й")
    assert normalize_clarification("x" * 200) == "x" * 200
    with pytest.raises(ValueError):
        normalize_clarification("x" * 201)


def test_lighting_buckets_match_descriptor_boundaries():
    assert lighting_bucket(4 * 60) == "night"
    assert lighting_bucket(5 * 60) == "morning"
    assert lighting_bucket(11 * 60 + 59) == "morning"
    assert lighting_bucket(12 * 60) == "afternoon"
    assert lighting_bucket(18 * 60) == "evening"
    assert lighting_bucket(22 * 60) == "night"
    assert lighting_bucket(24 * 60 + 6 * 60) == "morning"


# ---------------------------------------------------------------- visibility

def test_visibility_location_and_inaccessible_raises(vm_env):
    with Session(vm_env.engine) as session:
        bundle = _snap(vm_env, session, {
            "kind": "location", "id": vm_env.loc_a_id})
        assert bundle["target"]["kind"] == "location"
        assert bundle["target"]["id"] == str(vm_env.loc_a_id)
        for loc_id in (vm_env.loc_b_id, 999999):
            with pytest.raises(LookupError):
                _snap(vm_env, session, {"kind": "location", "id": loc_id})
        with pytest.raises(ValueError):
            _snap(vm_env, session, {"kind": "location", "id": "abc"})
        with pytest.raises(ValueError):
            _snap(vm_env, session, {"kind": "unknown", "id": 1})


def test_visibility_world_object_rules(vm_env):
    with Session(vm_env.engine) as session:
        crate = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        assert crate["target"]["kind"] == "world_object"
        owned = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.owned_coat_id})
        assert owned["snapshot"]["target"]["ownership"] == "observer"
        assert owned["access_scope"] == "private"
        for obj_id in (
            vm_env.crate_far_id, vm_env.foreign_dagger_id, 999999,
        ):
            with pytest.raises(LookupError):
                _snap(vm_env, session, {"kind": "world_object", "id": obj_id})


def test_visibility_character_rules(vm_env):
    with Session(vm_env.engine) as session:
        npc = _snap(vm_env, session, {
            "kind": "character", "id": vm_env.npc_id})
        assert npc["target"]["kind"] == "character"
        assert len(npc["target"]["appearance_version"]) == 64
        own = _snap(vm_env, session, {
            "kind": "character", "id": vm_env.observer_id})
        assert own["access_scope"] == "private"
        for cid in (vm_env.npc_far_id, vm_env.npc_dead_id, "npc_missing"):
            with pytest.raises(LookupError):
                _snap(vm_env, session, {"kind": "character", "id": cid})


def test_region_requires_parent_lineage_and_inherits_privacy(vm_env):
    with Session(vm_env.engine) as session:
        with pytest.raises(LookupError):
            _snap(vm_env, session, {"kind": "region", "id": "coast"})
        parent = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        assert parent["access_scope"] == "public"
        child = _snap(
            vm_env, session, {"kind": "region", "id": "coast"},
            parent=parent,
        )
        assert child["snapshot"]["lineage"]["parent_access_scope"] == "public"
        assert child["snapshot"]["lineage"]["parent_visible_state_hash"] == (
            parent["visible_state_hash"])
        assert child["snapshot"]["scene"] == parent["snapshot"]["scene"]
        assert child["snapshot"]["environment"] == parent["snapshot"]["environment"]
        assert child["access_scope"] == "public"
        assert child["scope_key"] == f"world:{vm_env.world_id}"
        assert child["parent_observation_id"] is None

        private_parent = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id,
            "clarification": "ближе",
        })
        assert private_parent["access_scope"] == "private"
        private_child = _snap(
            vm_env, session, {"kind": "region", "id": "coast"},
            parent=private_parent,
        )
        assert private_child["access_scope"] == "private"
        assert private_child["scope_key"] == f"character:{vm_env.observer_id}"
        assert private_child["snapshot"]["lineage"]["parent_access_scope"] == (
            "private")


def test_observation_snapshot_excludes_private_and_raw_fields(vm_env):
    with Session(vm_env.engine) as session:
        session.add(CharacterTrait(
            character_id=vm_env.npc_id, trait_key="secret_trait_key",
            value=99))
        session.add(WorldEvent(
            world_id=vm_env.world_id, game_timestamp=0,
            event_type="SECRET_EVENT", actor_id=vm_env.observer_id,
            payload='{"private_message":"secret-message"}'))
        session.commit()
        bundle = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
    canonical = canonical_json(bundle["snapshot"])
    assert "object-metadata-secret" not in canonical
    assert "secret_token" not in canonical
    assert "secret_trait_key" not in canonical
    assert "secret-message" not in canonical
    assert "SECRET_EVENT" not in canonical
    assert "captured_game_ts" not in bundle["snapshot"]
    assert "seed" not in bundle["snapshot"]
    assert "model" not in canonical
    assert bundle["captured_game_ts"] == 0


# ---------------------------------------------------------------- hash behavior

def test_hash_unchanged_for_irrelevant_ticks_and_events(vm_env):
    with Session(vm_env.engine) as session:
        base = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        clock = session.get(WorldClock, vm_env.world_id)
        clock.game_timestamp = 60  # 01:00 — same "night" lighting bucket
        session.add(WorldEvent(
            world_id=vm_env.world_id, game_timestamp=60,
            event_type="ITEM_MOVED", actor_id=vm_env.npc_id,
            payload="{}"))
        session.commit()
        after = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
    assert after["captured_game_ts"] == 60
    assert base["captured_game_ts"] == 0
    assert base["visible_state_hash"] == after["visible_state_hash"]
    assert base["dedupe_key"] == after["dedupe_key"]
    assert base["seed"] == after["seed"]


@pytest.mark.parametrize("change", [
    "identity", "condition", "quantity", "outfit", "outfit_mode",
    "weather", "camera", "area", "reference", "lighting", "scene_object",
])
def test_hash_changes_on_visible_state_change(vm_env, change):
    with Session(vm_env.engine) as session:
        if change == "reference":
            target_spec = {"kind": "character", "id": vm_env.npc_id}
        else:
            target_spec = {"kind": "world_object", "id": vm_env.crate_id}
        camera = {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1}
        area = {"kind": "full"}
        base = _snap(vm_env, session, target_spec, area=area, camera=camera)

        if change == "identity":
            session.get(WorldObject, vm_env.crate_id).visual_instance_id = (
                str(uuid.uuid4()))
        elif change == "condition":
            session.get(WorldObject, vm_env.crate_id).condition = 42
        elif change == "quantity":
            session.get(WorldObject, vm_env.crate_id).quantity = 2
        elif change == "outfit":
            jacket = session.get(WorldObject, vm_env.jacket_id)
            jacket.object_metadata = json.dumps({
                "worn": False, "slot": "upper_body"})
        elif change == "outfit_mode":
            session.get(Character, vm_env.npc_id).outfit = "formal"
        elif change == "weather":
            session.add(WeatherState(
                world_id=vm_env.world_id, day=0, temperature=4.0,
                wind=3.0, precipitation=8.0, cloudiness=0.9,
                visibility=8.0, source="synthetic"))
        elif change == "camera":
            camera = {"view": "detail", "yaw": 30, "pitch": 15, "zoom": 2}
        elif change == "area":
            area = {"kind": "rect", "x": 1000, "y": 1000, "w": 5000, "h": 5000}
        elif change == "reference":
            session.add(VisualAsset(
                world_id=vm_env.world_id, asset_type="portrait",
                character_id=vm_env.npc_id,
                scene_descriptor={"camera": "portrait"},
                prompt="portrait", storage_path="canonical_test.png",
                seed=7, model="flux", canonical=True,
                created_at="2026-01-01T00:00:00Z",
            ))
        elif change == "lighting":
            clock = session.get(WorldClock, vm_env.world_id)
            clock.game_timestamp = 6 * 60  # morning
        elif change == "scene_object":
            session.add(WorldObject(
                world_id=vm_env.world_id, object_type="bucket",
                location_id=vm_env.loc_a_id, quantity=1, condition=100,
                object_metadata="{}",
            ))
        session.commit()
        after = _snap(vm_env, session, target_spec, area=area, camera=camera)

    assert after["visible_state_hash"] != base["visible_state_hash"]
    if change != "reference":
        assert after["dedupe_key"] != base["dedupe_key"]


def test_clarification_changes_dedupe_not_visible_hash_and_privacy(vm_env):
    with Session(vm_env.engine) as session:
        base = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        clarified = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id,
            "clarification": "  деревянный   ящик ",
        })
        same = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id,
            "clarification": "деревянный ящик",
        })
    assert base["visible_state_hash"] == clarified["visible_state_hash"]
    assert base["dedupe_key"] != clarified["dedupe_key"]
    assert clarified["dedupe_key"] == same["dedupe_key"]
    assert base["scope_key"] == f"world:{vm_env.world_id}"
    assert clarified["scope_key"] == f"character:{vm_env.observer_id}"
    assert clarified["access_scope"] == "private"


def test_dedupe_formula_and_seed_determinism(vm_env):
    with Session(vm_env.engine) as session:
        bundle = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        again = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
    snapshot_hash = hashlib.sha256(
        canonical_json(bundle["snapshot"]).encode("utf-8")).hexdigest()
    assert bundle["visible_state_hash"] == snapshot_hash
    material = {
        "contract": "visual-memory-v1",
        "world_id": bundle["world_id"],
        "target": {
            "kind": bundle["target"]["kind"],
            "instance": bundle["target"]["instance_id"],
            "appearance_version": bundle["target"]["appearance_version"],
        },
        "visible_state_hash": bundle["visible_state_hash"],
        "camera": bundle["camera"],
        "area": bundle["area"],
        "source_frame_sha256": bundle["source_frame_sha256"],
        "reference_versions": bundle["reference_versions"],
        "clarification": bundle["clarification"],
    }
    expected = hashlib.sha256(
        canonical_json(material).encode("utf-8")).hexdigest()
    assert bundle["dedupe_key"] == expected
    assert bundle["dedupe_key"] == again["dedupe_key"]
    assert bundle["seed"] == again["seed"]
    assert 0 <= bundle["seed"] < 2**63
    expected_seed = int.from_bytes(
        hashlib.sha256(
            ("visual-memory-seed-v1:" + bundle["dedupe_key"]).encode()
        ).digest()[:8],
        "big",
    ) & (2**63 - 1)
    assert bundle["seed"] == expected_seed
    assert seed_from_dedupe(bundle["dedupe_key"]) == expected_seed
    assert seed_from_dedupe("f" * 64) != bundle["seed"]


def test_scope_classification_and_foreign_player_reference_exclusion(vm_env):
    with Session(vm_env.engine) as session:
        public = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        assert public["access_scope"] == "public"
        assert public["scope_key"] == f"world:{vm_env.world_id}"

        foreign = Character(
            id="player_two", world_id=vm_env.world_id,
            user_id=vm_env.other_user_id, type="player",
            first_name="Второй", last_name="Игрок",
            birth_date="1993-01-01", age=33, sex="M", alive=True,
            location_id=vm_env.loc_a_id, created_at=0, updated_at=0,
        )
        session.add(foreign)
        session.flush()
        asset = VisualAsset(
            world_id=vm_env.world_id, asset_type="portrait",
            character_id="player_two",
            scene_descriptor={"camera": "portrait"},
            prompt="portrait", storage_path="foreign_canonical.png",
            seed=9, model="flux", canonical=True,
            created_at="2026-01-01T00:00:00Z",
        )
        session.add(asset)
        session.commit()
        with_foreign = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        foreign_target = _snap(vm_env, session, {
            "kind": "character", "id": "player_two"})
        assert with_foreign["access_scope"] == "private"
        assert with_foreign["scope_key"] == f"character:{vm_env.observer_id}"
        assert asset.id not in [
            ref["asset_id"] for ref in with_foreign["reference_versions"]]
        foreign_entry = next(
            e for e in with_foreign["snapshot"]["scene"]["characters"]
            if e["id"] == "player_two"
        )
        assert foreign_entry["canonical_asset_id"] is None
        assert foreign_target["snapshot"]["target"]["canonical_asset_id"] is None
        assert foreign_target["reference_versions"] == []
        assert foreign_target["access_scope"] == "private"


def test_foreign_parent_bundle_is_rejected(vm_env):
    with Session(vm_env.engine) as session:
        session.add(Character(
            id="npc_observer", world_id=vm_env.world_id, user_id=None,
            type="npc", first_name="Наблюдатель", last_name="Второй",
            birth_date="1985-01-01", age=41, sex="M", alive=True,
            location_id=vm_env.loc_b_id, created_at=0, updated_at=0,
        ))
        session.commit()
        parent = _snap(
            vm_env, session,
            {"kind": "world_object", "id": vm_env.crate_id})
        assert parent["observer_character_id"] == vm_env.observer_id
        with pytest.raises(LookupError):
            _snap(
                vm_env, session, {"kind": "region", "id": "coast"},
                observer_id="npc_observer", parent=parent)


def test_parent_private_lineage_never_weaker(vm_env):
    with Session(vm_env.engine) as session:
        public_parent = _snap(vm_env, session, {
            "kind": "character", "id": vm_env.npc_id})
        assert public_parent["access_scope"] == "public"
        child = _snap(vm_env, session, {
            "kind": "character", "id": vm_env.npc_id,
            "clarification": "поближе",
        }, parent=public_parent)
        assert child["access_scope"] == "private"
        assert child["scope_key"] == f"character:{vm_env.observer_id}"
        # Public parent + public child inputs stays public.
        child_public = _snap(vm_env, session, {
            "kind": "character", "id": vm_env.npc_id,
        }, parent=public_parent)
        assert child_public["access_scope"] == "public"


def test_split_identity_semantics_at_snapshot_level(vm_env):
    with Session(vm_env.engine) as session:
        crate = session.get(WorldObject, vm_env.crate_id)
        original_token = crate.visual_instance_id
        assert original_token is not None
        before = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        transfer_object(
            session, vm_env.world_id, 0, vm_env.crate_id, 2,
            new_owner_character_id=vm_env.observer_id,
            location_id=vm_env.loc_a_id,
        )
        session.commit()
        crate = session.get(WorldObject, vm_env.crate_id)
        assert crate.quantity == 3
        assert crate.visual_instance_id == original_token
        split_obj = (
            session.query(WorldObject)
            .filter(WorldObject.id != vm_env.crate_id)
            .filter(WorldObject.owner_character_id == vm_env.observer_id)
            .order_by(WorldObject.id.desc())
            .first()
        )
        assert split_obj is not None
        assert split_obj.quantity == 2
        assert split_obj.visual_instance_id is not None
        assert split_obj.visual_instance_id != original_token
        after = _snap(vm_env, session, {
            "kind": "world_object", "id": vm_env.crate_id})
        split_bundle = _snap(vm_env, session, {
            "kind": "world_object", "id": split_obj.id})
        assert after["target"]["instance_id"] == original_token
        assert split_bundle["target"]["instance_id"] == split_obj.visual_instance_id
        assert after["dedupe_key"] != before["dedupe_key"]
        assert split_bundle["dedupe_key"] != after["dedupe_key"]
        assert split_bundle["target"]["id"] != after["target"]["id"]
