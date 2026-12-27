from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    VisualObservation,
    VisualObservationRender,
    WeatherState,
    WorldObject,
)
from app.visual.observation_snapshot import build_snapshot
from app.visual.observations import (
    claim_render,
    compute_staleness,
    delete_observer_observations,
    fail_render,
    finalize_render,
    mark_unavailable,
    reserve_observation,
)

CAMERA = {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1}
AREA = {"kind": "full"}


def _build(env, session, target_spec=None, area=None, camera=None,
           observer_id=None, parent=None):
    return build_snapshot(
        session,
        observer_id or env.observer_id,
        target_spec if target_spec is not None else {
            "kind": "world_object", "id": env.crate_id},
        area if area is not None else AREA,
        camera if camera is not None else CAMERA,
        parent_observation=parent,
    )


def _observe(env, target_spec=None, area=None, camera=None, observer_id=None,
             parent=None):
    with Session(env.engine) as session:
        bundle = _build(env, session, target_spec, area, camera,
                        observer_id, parent)
        obs, render, reused = reserve_observation(
            session, bundle, observer_id or env.observer_id)
        return obs.id, render.id, bundle, reused


def test_reserve_is_idempotent_and_shared_public_render(vm_env):
    with Session(vm_env.engine) as session:
        bundle = _build(vm_env, session)
        obs1, render1, reused1 = reserve_observation(
            session, bundle, vm_env.observer_id)
        assert reused1 is False
        assert obs1.asset_id == render1.id
        assert obs1.access_scope == "public"
        assert render1.status == "pending"
        assert render1.attempt == 1
        assert render1.storage_path is None
        assert render1.provenance["contract"] == "visual-memory-v1"
        assert render1.snapshot == bundle["snapshot"]
        obs1_id, render1_id = obs1.id, render1.id

    with Session(vm_env.engine) as session:
        obs2, render2, reused2 = reserve_observation(
            session, bundle, vm_env.observer_id)
        assert reused2 is True
        assert obs2.id == obs1_id
        assert render2.id == render1_id
        assert session.query(VisualObservation).count() == 1
        assert session.query(VisualObservationRender).count() == 1

    # Second observer with the same public bundle shares the render row but
    # gets its own observation row (reused=False for the new observation).
    with Session(vm_env.engine) as session:
        observer2 = Character(
            id="npc_observer", world_id=vm_env.world_id, user_id=None,
            type="npc", first_name="Наблюдатель", last_name="Второй",
            birth_date="1985-01-01", age=41, sex="M", alive=True,
            location_id=vm_env.loc_b_id, created_at=0, updated_at=0,
        )
        session.add(observer2)
        session.commit()
        shared_bundle = dict(bundle)
        shared_bundle.pop("observer_character_id", None)
        obs3, render3, reused3 = reserve_observation(
            session, shared_bundle, "npc_observer")
        assert reused3 is False
        assert render3.id == render1_id
        assert obs3.id != obs1_id
        assert obs3.asset_id == render1_id
        assert obs3.observer_character_id == "npc_observer"
        assert session.query(VisualObservation).count() == 2
        assert session.query(VisualObservationRender).count() == 1

    with pytest.raises(ValueError):
        with Session(vm_env.engine) as session:
            bad = dict(bundle)
            bad["observer_character_id"] = "someone_else"
            reserve_observation(session, bad, vm_env.observer_id)
    with pytest.raises(ValueError):
        with Session(vm_env.engine) as session:
            broken = dict(bundle)
            broken.pop("dedupe_key")
            reserve_observation(session, broken, vm_env.observer_id)


def test_claim_expiry_and_finalize_cas(vm_env):
    obs_id, render_id, _bundle, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        token = claim_render(session, render_id, 600)
        assert token
        row = session.get(VisualObservationRender, render_id)
        assert row.claim_token == token
        assert row.claimed_at is not None
        assert row.attempt == 1
        assert claim_render(session, render_id, 600) is None

        row.claimed_at = (
            datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(seconds=700)
        )
        session.commit()
        token2 = claim_render(session, render_id, 600)
        assert token2 and token2 != token
        row = session.get(VisualObservationRender, render_id)
        assert row.claim_token == token2
        assert row.attempt == 2

        assert finalize_render(
            session, render_id, token, "old.png", "a" * 64, 10) is False
        assert finalize_render(
            session, render_id, token2, "render.png", "b" * 64, 1234,
            {"prompt": "p", "model": "flux"}) is True
        session.expire_all()
        row = session.get(VisualObservationRender, render_id)
        assert row.status == "ready"
        assert row.storage_path == "render.png"
        assert row.content_sha256 == "b" * 64
        assert row.size_bytes == 1234
        assert row.completed_at is not None
        assert row.claim_token is None
        assert row.error_code is None
        assert row.provenance["prompt"] == "p"
        assert row.provenance["model"] == "flux"
        assert row.provenance["contract"] == "visual-memory-v1"
        # Ready/finished rows are no longer claimable/finalizable.
        assert claim_render(session, render_id, 600) is None
        assert finalize_render(
            session, render_id, token2, "again.png", "c" * 64, 1) is False

    with pytest.raises(ValueError):
        with Session(vm_env.engine) as session:
            claim_render(session, render_id, 0)
    with pytest.raises(ValueError):
        with Session(vm_env.engine) as session:
            finalize_render(session, render_id, "", "x.png", None, None)


def test_finalize_validation_keeps_claim(vm_env):
    _obs, render_id, _bundle, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        token = claim_render(session, render_id, 600)
        with pytest.raises(ValueError):
            finalize_render(session, render_id, token, "", "a" * 64, 1)
        with pytest.raises(ValueError):
            finalize_render(session, render_id, token, "x.png", "not-sha", 1)
        with pytest.raises(ValueError):
            finalize_render(session, render_id, token, "x.png", "a" * 64, -1)
        with pytest.raises(ValueError):
            finalize_render(
                session, render_id, token, "x.png", None, None, ["bad"])
        session.rollback()
        row = session.get(VisualObservationRender, render_id)
        assert row.status == "pending"
        assert row.claim_token == token


def test_fail_and_unavailable_paths(vm_env):
    _obs, render_id, _bundle, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        token = claim_render(session, render_id, 600)
        with pytest.raises(ValueError):
            fail_render(session, render_id, token, "not_a_code")
        session.rollback()
        assert fail_render(session, render_id, "wrong-token", "timeout") is False
        assert fail_render(session, render_id, token, "timeout") is True
        row = session.get(VisualObservationRender, render_id)
        assert row.status == "failed"
        assert row.error_code == "timeout"
        assert row.completed_at is not None
        assert row.claim_token is None
        assert claim_render(session, render_id, 600) is None
        assert finalize_render(
            session, render_id, token, "late.png", "d" * 64, 1) is False

    # mark_unavailable without claim and with claim CAS.
    with Session(vm_env.engine) as session:
        bundle = _build(vm_env, session, area={
            "kind": "rect", "x": 0, "y": 0, "w": 3000, "h": 3000})
        obs, render, _ = reserve_observation(
            session, bundle, vm_env.observer_id)
        rid = render.id
    with Session(vm_env.engine) as session:
        with pytest.raises(ValueError):
            mark_unavailable(session, rid, error_code="bogus")
        session.rollback()
        assert mark_unavailable(session, rid, error_code="invalid_output") is True
        row = session.get(VisualObservationRender, rid)
        assert row.status == "unavailable"
        assert row.error_code == "invalid_output"
        assert row.completed_at is not None

    with Session(vm_env.engine) as session:
        bundle = _build(vm_env, session, area={
            "kind": "rect", "x": 0, "y": 0, "w": 4000, "h": 4000})
        obs, render, _ = reserve_observation(
            session, bundle, vm_env.observer_id)
        rid2 = render.id
        token2 = claim_render(session, rid2, 600)
        assert mark_unavailable(
            session, rid2, error_code="invalid_output",
            claim_token="wrong") is False
        assert mark_unavailable(
            session, rid2, error_code="invalid_output",
            claim_token=token2, provenance_patch={"reason": "empty_frame"}) is True
        row = session.get(VisualObservationRender, rid2)
        assert row.status == "unavailable"
        assert row.provenance["reason"] == "empty_frame"


def test_staleness_current_and_appearance_changed_is_sticky(vm_env):
    obs_id, _render_id, _bundle, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, obs_id)
        assert compute_staleness(session, obs) == (True, None, None)
        assert obs.stale_at is None
        assert obs.stale_reason is None

    with Session(vm_env.engine) as session:
        session.get(WorldObject, vm_env.crate_id).condition = 1
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, obs_id)
        is_current, reason, stale_at = compute_staleness(session, obs)
        assert is_current is False
        assert reason == "appearance_changed"
        assert stale_at is not None
        first_stale_at = stale_at
        # revert the world: the first transition stays persisted (sticky).
        session.get(WorldObject, vm_env.crate_id).condition = 80
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, obs_id)
        assert obs.stale_reason == "appearance_changed"
        assert obs.stale_at == first_stale_at
        assert compute_staleness(session, obs) == (
            False, "appearance_changed", first_stale_at)


def test_staleness_target_missing_then_owner_move(vm_env):
    obs_id, _, _, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        obj = session.get(WorldObject, vm_env.crate_id)
        session.delete(obj)
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, obs_id)
        is_current, reason, stale_at = compute_staleness(session, obs)
        assert (is_current, reason) == (False, "target_missing")
        assert stale_at is not None

    # use a fresh object so target exists but moved away
    with Session(vm_env.engine) as session:
        moved = WorldObject(
            world_id=vm_env.world_id, object_type="bucket",
            location_id=vm_env.loc_a_id, quantity=1, condition=100,
            object_metadata="{}",
        )
        session.add(moved)
        session.commit()
        moved_id = moved.id
    moved_obs_id, _, _, _ = _observe(
        vm_env,
        target_spec={"kind": "world_object", "id": moved_id},
        area={"kind": "rect", "x": 0, "y": 0, "w": 6000, "h": 6000},
    )
    with Session(vm_env.engine) as session:
        obj = session.get(WorldObject, moved_id)
        obj.location_id = vm_env.loc_b_id
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, moved_obs_id)
        assert compute_staleness(session, obs)[:2] == (False, "target_moved")


def test_staleness_observer_moved_and_scene_changed(vm_env):
    obs_id, _, _, _ = _observe(vm_env)
    with Session(vm_env.engine) as session:
        session.get(Character, vm_env.observer_id).location_id = vm_env.loc_b_id
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, obs_id)
        assert compute_staleness(session, obs)[:2] == (False, "observer_moved")

    with Session(vm_env.engine) as session:
        # observer is now at loc_b; observe the far object there, then weather
        perceive = _build(vm_env, session, target_spec={
            "kind": "world_object", "id": vm_env.crate_far_id},
            area={"kind": "rect", "x": 0, "y": 0, "w": 2500, "h": 2500})
        obs_far, _r, _ = reserve_observation(
            session, perceive, vm_env.observer_id)
        far_obs_id = obs_far.id
    with Session(vm_env.engine) as session:
        session.add(WeatherState(
            world_id=vm_env.world_id, day=0, temperature=4.0,
            wind=3.0, precipitation=8.0, cloudiness=0.9,
            visibility=8.0, source="synthetic"))
        session.commit()
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, far_obs_id)
        assert compute_staleness(session, obs)[:2] == (False, "scene_changed")


def test_staleness_historical_parent(vm_env):
    parent_obs_id, _, _, _ = _observe(
        vm_env, target_spec={"kind": "world_object", "id": vm_env.crate_id})
    with Session(vm_env.engine) as session:
        parent = session.get(VisualObservation, parent_obs_id)
        child_bundle = _build(
            vm_env, session, target_spec={"kind": "region", "id": "coast"},
            parent=parent)
        child, _render, _ = reserve_observation(
            session, child_bundle, vm_env.observer_id)
        child_id = child.id
        assert child.parent_observation_id == parent_obs_id
    with Session(vm_env.engine) as session:
        obs = session.get(VisualObservation, child_id)
        assert compute_staleness(session, obs) == (True, None, None)

    with Session(vm_env.engine) as session:
        session.get(WorldObject, vm_env.crate_id).condition = 3
        session.commit()
    with Session(vm_env.engine) as session:
        child = session.get(VisualObservation, child_id)
        assert compute_staleness(session, child)[:2] == (
            False, "historical_parent")
        parent = session.get(VisualObservation, parent_obs_id)
        assert compute_staleness(session, parent)[:2] == (
            False, "appearance_changed")


def test_delete_observer_observations_shared_render_and_unlink_paths(vm_env):
    with Session(vm_env.engine) as session:
        session.add(Character(
            id="npc_observer", world_id=vm_env.world_id, user_id=None,
            type="npc", first_name="Наблюдатель", last_name="Второй",
            birth_date="1985-01-01", age=41, sex="M", alive=True,
            location_id=vm_env.loc_b_id, created_at=0, updated_at=0,
        ))
        session.commit()
        bundle = _build(vm_env, session)
        obs1, render, _ = reserve_observation(
            session, bundle, vm_env.observer_id)
        shared_bundle = dict(bundle)
        shared_bundle.pop("observer_character_id", None)
        obs2, render2, _ = reserve_observation(
            session, shared_bundle, "npc_observer")
        assert render2.id == render.id
        obs1.fragment_path = "frag_obs1.png"
        obs2.fragment_path = "frag_obs2.png"
        obs1_id, obs2_id, render_id = obs1.id, obs2.id, render.id
        session.commit()

    with Session(vm_env.engine) as session:
        token = claim_render(session, render_id, 600)
        assert finalize_render(
            session, render_id, token, "shared_render.png", "e" * 64, 55)

    with Session(vm_env.engine) as session:
        paths = delete_observer_observations(session, vm_env.observer_id)
        assert paths == ["frag_obs1.png"]
        session.commit()
    with Session(vm_env.engine) as session:
        assert session.get(VisualObservation, obs1_id) is None
        assert session.get(VisualObservation, obs2_id) is not None
        assert session.get(VisualObservationRender, render_id) is not None

    with Session(vm_env.engine) as session:
        paths2 = delete_observer_observations(session, "npc_observer")
        assert paths2 == ["frag_obs2.png", "shared_render.png"]
        session.commit()
    with Session(vm_env.engine) as session:
        assert session.get(VisualObservation, obs2_id) is None
        assert session.get(VisualObservationRender, render_id) is None
        assert delete_observer_observations(session, "npc_observer") == []


def test_build_snapshot_rejects_foreign_parent_observation(vm_env):
    with Session(vm_env.engine) as session:
        session.add(Character(
            id="npc_observer", world_id=vm_env.world_id, user_id=None,
            type="npc", first_name="Наблюдатель", last_name="Второй",
            birth_date="1985-01-01", age=41, sex="M", alive=True,
            location_id=vm_env.loc_b_id, created_at=0, updated_at=0,
        ))
        session.commit()
        bundle = _build(vm_env, session)
        parent, _render, _ = reserve_observation(
            session, bundle, vm_env.observer_id)
        with pytest.raises(LookupError):
            _build(
                vm_env, session,
                target_spec={"kind": "region", "id": "coast"},
                observer_id="npc_observer", parent=parent)


def test_delete_observer_observations_is_child_first_and_cascades(vm_env):
    with Session(vm_env.engine) as session:
        session.add(Character(
            id="npc_observer", world_id=vm_env.world_id, user_id=None,
            type="npc", first_name="Наблюдатель", last_name="Второй",
            birth_date="1985-01-01", age=41, sex="M", alive=True,
            location_id=vm_env.loc_b_id, created_at=0, updated_at=0,
        ))
        session.commit()
        parent_bundle = _build(vm_env, session)
        parent, _render, _ = reserve_observation(
            session, parent_bundle, vm_env.observer_id)
        child_bundle = _build(
            vm_env, session, target_spec={"kind": "region", "id": "coast"},
            parent=parent)
        child, _render2, _ = reserve_observation(
            session, child_bundle, vm_env.observer_id)
        # PR-3 review fix: build_snapshot now rejects foreign parents, so
        # create the foreign child from its own authorized snapshot and link
        # it under the doomed parent directly (legacy-row simulation) to keep
        # exercising the descendant cascade.
        foreign_child_bundle = _build(
            vm_env, session,
            target_spec={
                "kind": "world_object", "id": vm_env.crate_far_id},
            observer_id="npc_observer")
        foreign_child, _render3, _ = reserve_observation(
            session, foreign_child_bundle, "npc_observer")
        foreign_child.parent_observation_id = parent.id
        parent.fragment_path = "frag_parent.png"
        child.fragment_path = "frag_child.png"
        foreign_child.fragment_path = "frag_foreign_child.png"
        parent_id, child_id, foreign_child_id = (
            parent.id, child.id, foreign_child.id)
        session.commit()

    # parent -> child + foreign child (FK enforced by create_engine_factory).
    with Session(vm_env.engine) as session:
        paths = delete_observer_observations(session, vm_env.observer_id)
        assert set(paths) == {
            "frag_parent.png", "frag_child.png", "frag_foreign_child.png"}
        session.commit()
    with Session(vm_env.engine) as session:
        assert session.get(VisualObservation, parent_id) is None
        assert session.get(VisualObservation, child_id) is None
        assert session.get(VisualObservation, foreign_child_id) is None
