"""#491 D2/D3/D5: visibility resolver tiers, creature targets, held items,
frozen descendants, prompt tiers and staleness — service level.

Feature: Lens selection against the real 3D scene
  Rule: near details, distant exteriors and background rays are admitted
        by envelope + frustum + co-location, never by camera zoom alone
  Rule: frozen descendants inherit their parent context and never resolve
        a missing historical target from today's world
"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.db.models import Character, WorldCreature, WorldObject
from app.visual.observation_prompt import build_template_prompt
from app.visual.observation_snapshot import (
    VisibilityRefusal,
    build_snapshot,
    canonical_json,
    location_anchor,
)
from app.visual.observations import compute_staleness, reserve_observation

AREA = {"kind": "point", "x": 5000, "y": 5000, "w": 2000, "h": 2000}
CAMERA = {"view": "detail", "yaw": 0, "pitch": 0, "zoom": 1}


def _geom(env, session, loc_id, offset=(1.0, 0.5, 1.0), surface_kind=None,
          surface_part=None, frustum_ok=True):
    from app.db.models import Location
    loc = session.get(Location, loc_id)
    ax, az = location_anchor(loc)
    point = (ax + offset[0], offset[1], az + offset[2])
    if frustum_ok:
        cam_target = {"x": point[0], "y": point[1], "z": point[2]}
    else:
        cam_target = {"x": point[0] + 50, "y": point[1], "z": point[2] + 50}
    geom = {
        "anchor_offset": {"dx": offset[0], "dy": offset[1], "dz": offset[2]},
        "camera3d": {
            "position": {"x": point[0] + 10, "y": point[1] + 10, "z": point[2] + 10},
            "target": cam_target, "fov": 42,
        },
        "viewport": {"w": 800, "h": 600},
        "parent_location_id": loc_id,
    }
    if surface_kind:
        geom["surface_kind"] = surface_kind
    if surface_part:
        geom["surface_part"] = surface_part
    return geom


def _build(env, session, target, geom=None, observer=None, parent=None):
    spec = {"kind": target["kind"], "id": target.get("id")}
    if geom:
        spec.update(geom)
    return build_snapshot(
        session, observer or env.observer_id, spec, AREA, CAMERA,
        parent_observation=parent)


def test_near_creature_paw_key(env491):
    with Session(env491.engine) as s:
        geom = _geom(env491, s, env491.loc_a_id, surface_kind="creature_part",
                     surface_part="paw_key")
        bundle = _build(env491, s, {"kind": "creature", "id": env491.exila_id}, geom)
    assert bundle["visibility"]["tier"] == "near"
    assert bundle["target"]["kind"] == "creature"
    assert bundle["snapshot"]["target"]["surface_part"] == "paw_key"
    prompt = build_template_prompt(bundle)
    assert "key by its front paws" in prompt


def test_creature_away_and_distant_refused(env491):
    with Session(env491.engine) as s:
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "creature", "id": env491.away_id})
        geom = _geom(env491, s, env491.loc_a_id, surface_kind="creature_part")
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                   geom, observer=env491.npc_far_id)
    assert exc.value.reason == "NOT_VISIBLE"


def test_near_worn_and_carried_items(env491):
    with Session(env491.engine) as s:
        worn = _build(
            env491, s, {"kind": "world_object", "id": env491.worn_coat_id},
            _geom(env491, s, env491.loc_a_id, surface_kind="object_part"))
        assert worn["visibility"]["tier"] == "near"
        # Carried crate: home anchor is the pier, observer is at loc_a and
        # the offset is large — held ownership is the envelope (D5).
        carried = _build(
            env491, s, {"kind": "world_object", "id": env491.carried_crate_id},
            _geom(env491, s, env491.pier_id, offset=(30.0, 0.0, 0.0),
                  surface_kind="object_part"))
        assert carried["visibility"]["tier"] == "near"


def test_stale_crate_and_foreign_object_refused(env491):
    with Session(env491.engine) as s:
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "world_object", "id": env491.stale_crate_id},
                   _geom(env491, s, env491.loc_b_id, surface_kind="object_part"))
        assert exc.value.reason == "NOT_VISIBLE"
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "world_object", "id": env491.foreign_dagger_id})


def test_distant_exterior_location_only(env491):
    with Session(env491.engine) as s:
        bundle = _build(
            env491, s, {"kind": "location", "id": env491.loc_b_id},
            _geom(env491, s, env491.loc_b_id))
    assert bundle["visibility"]["tier"] == "exterior"
    assert bundle["snapshot"]["scene"] == {"characters": [], "objects": []}
    assert bundle["snapshot"]["environment"]["location"]["id"] == env491.loc_b_id
    assert bundle["snapshot"]["references"] == []
    canonical = canonical_json(bundle["snapshot"])
    assert "Дальний" not in canonical
    prompt = build_template_prompt(bundle)
    assert "Дальний" not in prompt
    assert "Изолированный дом" in prompt


def test_distant_location_legacy_and_closed_refused(env491):
    with Session(env491.engine) as s:
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "location", "id": env491.loc_b_id})
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "location", "id": env491.closed_id},
                   _geom(env491, s, env491.closed_id))
    assert exc.value.reason == "CLOSED"


def test_background_terrain_and_sky(env491):
    with Session(env491.engine) as s:
        terrain = _build(
            env491, s, {"kind": "region", "id": None},
            _geom(env491, s, env491.loc_a_id, offset=(5.0, 0.0, 5.0),
                  surface_kind="terrain"))
        assert terrain["visibility"]["tier"] == "background"
        assert terrain["snapshot"]["scene"] == {"characters": [], "objects": []}
        assert "terrain" in build_template_prompt(terrain)
        sky = _build(
            env491, s, {"kind": "region", "id": None},
            _geom(env491, s, env491.loc_b_id, offset=(0.0, 0.0, 0.0),
                  surface_kind="sky"))
        assert sky["visibility"]["tier"] == "background"
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "region", "id": "coast"})


def test_piling_envelope(env491):
    with Session(env491.engine) as s:
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "location", "id": env491.loc_a_id},
                   _geom(env491, s, env491.loc_a_id, surface_kind="piling"))
        assert exc.value.reason == "NOT_VISIBLE"
        s.get(Character, env491.observer_id).location_id = env491.pier_id
        s.commit()
        bundle = _build(
            env491, s, {"kind": "location", "id": env491.pier_id},
            _geom(env491, s, env491.pier_id, offset=(3.0, 0.0, 0.5),
                  surface_kind="piling"))
        assert bundle["visibility"]["tier"] == "near"


def test_out_of_reach_and_frustum_refusals(env491):
    with Session(env491.engine) as s:
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                   _geom(env491, s, env491.loc_a_id, offset=(20.0, 0.0, 0.0),
                         surface_kind="creature_part"))
        assert exc.value.reason == "OUT_OF_REACH"
        with pytest.raises(VisibilityRefusal) as exc2:
            _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                   _geom(env491, s, env491.loc_a_id, surface_kind="creature_part",
                         frustum_ok=False))
        assert exc2.value.reason == "NOT_VISIBLE"


def test_frozen_descendants(env491):
    with Session(env491.engine) as s:
        parent = _build(env491, s, {"kind": "creature", "id": env491.exila_id})
        child = _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                       parent=parent)
        assert child["visibility"]["tier"] == parent["visibility"]["tier"]
        # Creature moves away today: the frozen child still resolves from
        # the parent snapshot, but a target absent from it is refused.
        s.get(WorldCreature, env491.exila_id).location_id = env491.loc_b_id
        s.commit()
        frozen = _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                        parent=parent)
        assert frozen["snapshot"]["target"]["id"] == env491.exila_id
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "creature", "id": env491.away_id},
                   parent=parent)


def test_parent_mismatch_refused(env491):
    with Session(env491.engine) as s:
        foreign_parent = _build(
            env491, s, {"kind": "creature", "id": env491.exila_id},
            observer=env491.npc_id)
        with pytest.raises(LookupError):
            _build(env491, s, {"kind": "creature", "id": env491.exila_id},
                   parent=foreign_parent)


def test_staleness_creature_and_exterior(env491):
    with Session(env491.engine) as s:
        bundle = _build(env491, s, {"kind": "creature", "id": env491.exila_id})
        obs, _render, _ = reserve_observation(s, bundle, env491.observer_id)
        obs_id = obs.id
        current, reason, _ = compute_staleness(s, obs)
        assert current and reason is None
        s.get(WorldCreature, env491.exila_id).location_id = env491.loc_b_id
        s.commit()
        s.expunge_all()
        from app.db.models import VisualObservation
        obs = s.get(VisualObservation, obs_id)
        current, reason, _ = compute_staleness(s, obs)
        assert not current and reason == "target_moved"
    with Session(env491.engine) as s:
        s.get(WorldCreature, env491.exila_id).location_id = env491.loc_a_id
        s.commit()
        bundle = _build(env491, s, {"kind": "location", "id": env491.loc_b_id},
                        _geom(env491, s, env491.loc_b_id))
        obs, _render, _ = reserve_observation(s, bundle, env491.observer_id)
        obs_id = obs.id
        # Observer moves to the claimed location: exterior stays current
        # (no observer_moved / scene compare for distant tiers).
        s.get(Character, env491.observer_id).location_id = env491.loc_b_id
        s.commit()
        s.expunge_all()
        from app.db.models import VisualObservation
        obs = s.get(VisualObservation, obs_id)
        current, reason, _ = compute_staleness(s, obs)
        assert current and reason is None


def test_generic_refusal_message(env491):
    # MINOR-4: one generic shape regardless of the internal detail.
    refusal = VisibilityRefusal("OUT_OF_REACH", "secret internal detail")
    assert str(refusal) == "OUT_OF_REACH: unavailable"
    assert "secret" not in str(refusal)


def test_surface_part_enumeration(env491):
    # MINOR-6: unknown surface parts are malformed (422-class ValueError).
    with Session(env491.engine) as s:
        geom = _geom(env491, s, env491.loc_a_id, surface_kind="creature_part",
                     surface_part="paw_key")
        geom["surface_part"] = "not_a_part"
        with pytest.raises(ValueError):
            _build(env491, s, {"kind": "creature", "id": env491.exila_id}, geom)


def test_worn_requires_true(env491):
    # MINOR-5: worn=1 (truthy int) is NOT worn for the held envelope.
    with Session(env491.engine) as s:
        coat = WorldObject(
            world_id=env491.world_id, object_type="coat", subtype="winter",
            owner_character_id=env491.observer_id,
            location_id=env491.loc_b_id, quantity=1, condition=90,
            object_metadata='{"worn":1,"slot":"upper_body"}')
        s.add(WorldObject(
            world_id=env491.world_id, object_type="coat", subtype="winter",
            owner_character_id=env491.observer_id,
            location_id=env491.loc_b_id, quantity=1, condition=90,
            object_metadata='{"worn":true,"slot":"upper_body"}'))
        s.add(coat)
        s.commit()
        with pytest.raises(VisibilityRefusal) as exc:
            _build(env491, s, {"kind": "world_object", "id": coat.id},
                   _geom(env491, s, env491.loc_b_id, surface_kind="object_part"))
        assert exc.value.reason == "NOT_VISIBLE"


def test_heal_widens_target_kind_check(tmp_path):
    # MAJOR-2: a DB created with the pre-#491 CHECK is rebuilt in place.
    from sqlalchemy import create_engine, text
    from sqlalchemy.schema import CreateTable

    from app.db.models import (
        Base,
        VisualObservation,
        ensure_observation_target_kind_check,
    )

    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(engine)  # FK parents exist (worlds/characters/renders)
    old_ddl = str(CreateTable(VisualObservation.__table__).compile(bind=engine))
    old_ddl = old_ddl.replace(", 'creature'", "")
    assert "'creature'" not in old_ddl
    def _raw_insert(sql):
        raw = engine.raw_connection()
        try:
            cur = raw.cursor()
            cur.execute("PRAGMA foreign_keys=OFF")
            cur.execute(sql)
            raw.commit()
            cur.close()
        finally:
            raw.close()

    with engine.begin() as conn:
        conn.execute(text("DROP TABLE visual_observations"))
        conn.execute(text(old_ddl))
    _raw_insert(
        "INSERT INTO visual_observations (world_id, observer_character_id,"
        " dedupe_key, target_kind, target_id, area, camera, snapshot,"
        " visible_state_hash, asset_id, access_scope, captured_game_ts, created_at)"
        " VALUES ('w', 'c1', 'k1', 'location', '1', '{}', '{}', '{}', 'h1',"
        " 1, 'public', 0, '2026-01-01')")
    ensure_observation_target_kind_check(engine)
    with engine.begin() as conn:
        sql = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='visual_observations'")).scalar()
        assert "'creature'" in sql
        assert conn.execute(text(
            "SELECT COUNT(*) FROM visual_observations")).scalar() == 1
    _raw_insert(
        "INSERT INTO visual_observations (world_id, observer_character_id,"
        " dedupe_key, target_kind, target_id, area, camera, snapshot,"
        " visible_state_hash, asset_id, access_scope, captured_game_ts, created_at)"
        " VALUES ('w', 'c1', 'k2', 'creature', 'exila_1', '{}', '{}', '{}',"
        " 'h2', 1, 'public', 0, '2026-01-01')")
    # Idempotent: second run is a no-op.
    ensure_observation_target_kind_check(engine)
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT COUNT(*) FROM visual_observations")).scalar() == 2
    engine.dispose()


def test_retry_true_without_existing_is_409(env491, tmp_path):
    # MAJOR-3 (retry/quota): retry:true is only for failed/unavailable
    # renders; a fresh retry is a clean 409, never a new generation.
    from tests.visual_memory.test_api_integration import running_api

    with running_api(env491, tmp_path) as api:
        with api.env.factory() as s:
            geom = _geom(env491, s, env491.loc_b_id)
        body = {
            "observer_character_id": env491.observer_id,
            "target": {"kind": "location", "id": env491.loc_b_id},
            "area": {"kind": "full"},
            "camera": {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
            "retry": True,
            **geom,
        }
        response = api.client.post("/visual/observations", json=body)
        assert response.status_code == 409, response.text
        # Same request without retry is admitted (exterior tier).
        body.pop("retry")
        ok = api.client.post("/visual/observations", json=body)
        assert ok.status_code in (200, 202), ok.text


def test_cache_isolation_and_zero_gameplay_writes(env491):
    with Session(env491.engine) as s:
        before = (
            s.query(WorldObject).count(), s.query(Character).count(),
            s.query(WorldCreature).count(),
        )
        exterior = _build(env491, s, {"kind": "location", "id": env491.loc_b_id},
                          _geom(env491, s, env491.loc_b_id))
        near = _build(env491, s, {"kind": "location", "id": env491.loc_a_id},
                      _geom(env491, s, env491.loc_a_id))
        after = (
            s.query(WorldObject).count(), s.query(Character).count(),
            s.query(WorldCreature).count(),
        )
    assert exterior["dedupe_key"] != near["dedupe_key"]
    assert exterior["visible_state_hash"] != near["visible_state_hash"]
    assert before == after
