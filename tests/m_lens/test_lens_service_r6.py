"""R6 (#504) D10(d)(e) — real observation service + DB, simulated
world/generator (FakeFlux/FakeQwen via the visual_memory harness).

@gherkin
Feature: Snapshot identity survives world transitions
  Scenario: Crate inspected, then moved with its observer
    Given a ready crate observation
    When the crate and observer transition to another location
    Then the original observation keeps its asset and frozen snapshot
    And a descendant built from the frozen parent still resolves
    And a fresh inspection reflects the current state as a new observation
    And an offer carrying the now-stale observation still accepts
  Scenario: Two observers, one public exterior
    Given two authenticated observers at the same public location
    When both inspect the same crate
    Then they get distinct observation ids sharing one render
    And private inventory and foreign reads stay isolated (404/403)
"""

import hashlib
import uuid

from tests.visual_memory.test_api_integration import _payload, _post, _wait_status, running_api

from app.db.models import (
    Character,
    NpcOffer,
    VisualObservation,
    VisualObservationRender,
    WorldObject,
)


def _render_snapshot(env, obs_id):
    with env.factory() as session:
        obs = session.get(VisualObservation, obs_id)
        render = session.get(VisualObservationRender, obs.asset_id)
        return obs.asset_id, render.snapshot, render.content_sha256


def test_crate_transition_immutable_original_frozen_descendant_fresh_and_stale_offer(
        vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        env = vm_env
        created = _post(api.client, _payload(env))
        assert created.status_code in (200, 202), created.text
        obs_id = created.json()["observation"]["id"]
        ready = _wait_status(api.client, obs_id)
        asset_url = ready["asset"]["url"]
        file_bytes = api.client.get(asset_url).content
        render_id, snapshot_before, sha_before = _render_snapshot(env, obs_id)
        assert hashlib.sha256(file_bytes).hexdigest() == sha_before

        # Transition: crate and observer move to the other location.
        with env.factory.begin() as session:
            session.get(WorldObject, env.crate_id).location_id = env.loc_b_id
            session.get(Character, env.observer_id).location_id = env.loc_b_id

        # Immutable original: same asset/file/snapshot, now stale.
        stale = api.client.get(f"/visual/observations/{obs_id}")
        assert stale.status_code == 200, stale.text
        stale_obs = stale.json()["observation"]
        assert stale_obs["asset"]["url"] == asset_url
        assert stale_obs["is_current"] is False, stale_obs
        assert api.client.get(asset_url).content == file_bytes
        assert _render_snapshot(env, obs_id) == (render_id, snapshot_before, sha_before)

        # Frozen descendant: a child of the stale parent still resolves
        # from the parent's frozen snapshot.
        child_resp = _post(api.client, {
            "observer_character_id": env.observer_id,
            "parent_observation_id": obs_id,
            "target": {"kind": "region", "id": "coast"},
            "area": {"kind": "rect", "x": 0, "y": 0, "w": 3000, "h": 3000},
            "camera": {"view": "macro", "yaw": 0, "pitch": 0, "zoom": 1},
        })
        assert child_resp.status_code in (200, 202), child_resp.text
        child_id = child_resp.json()["observation"]["id"]
        assert child_id != obs_id
        child = _wait_status(api.client, child_id)
        assert child["parent_observation_id"] == obs_id
        # Parent reread is still the same immutable snapshot.
        assert _render_snapshot(env, obs_id) == (render_id, snapshot_before, sha_before)

        # Fresh inspection vs current state: a new current observation.
        fresh_resp = _post(api.client, _payload(env))
        assert fresh_resp.status_code in (200, 202), fresh_resp.text
        fresh_id = fresh_resp.json()["observation"]["id"]
        assert fresh_id != obs_id
        fresh = _wait_status(api.client, fresh_id)
        assert fresh["is_current"] is True, fresh

        # Stale offer acceptance via the real route: an evening_fish offer
        # whose observation_id is the now-stale original still completes.
        # The accept route revalidates the derived Anna identity and
        # co-location, so place her at the observer's new location.
        from app.simulation.engine import offer_anna_character_id
        anna_id = offer_anna_character_id(env.world_id)
        with env.factory.begin() as session:
            if session.get(Character, anna_id) is None:
                session.add(Character(
                    id=anna_id, world_id=env.world_id, user_id=None,
                    type="npc", first_name="Анна", last_name="У причала",
                    birth_date="1995-01-01", age=31, sex="F", alive=True,
                    location_id=env.loc_b_id, created_at=0, updated_at=0))
            offer = NpcOffer(
                world_id=env.world_id, npc_character_id=anna_id,
                player_character_id=env.observer_id, kind="evening_fish",
                game_day=0, state="offered", observation_id=obs_id,
                expires_game_ts=999999999, created_at=0)
            session.add(offer)
            session.flush()
            offer_id = offer.id
        accepted = api.client.post(
            f"/characters/{env.observer_id}/offers/{offer_id}/accept",
            headers={"Idempotency-Key": str(uuid.uuid4())})
        assert accepted.status_code == 201, accepted.text
        assert accepted.json()["state"] == "completed"
        with env.factory() as session:
            assert session.get(NpcOffer, offer_id).state == "completed"


def test_two_observers_public_exterior_distinct_ids_one_render_and_isolation(
        vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        env = vm_env
        # Both observers eligible at the same public location, inspecting
        # the identical distant public exterior (loc_b structure): the
        # exterior tier empties the scene, so both snapshots are identical
        # and public — distinct observations, one shared render.
        with env.factory.begin() as session:
            session.get(Character, "other_player").location_id = env.loc_a_id

        def exterior(observer_id):
            return {
                "observer_character_id": observer_id,
                "target": {"kind": "location", "id": env.loc_b_id},
                "area": {"kind": "full"},
                "camera": {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
                "anchor_offset": {"dx": 0, "dy": 0, "dz": 0},
                "surface_kind": "structure",
                "parent_location_id": env.loc_b_id,
            }

        first = _post(api.client, exterior(env.observer_id))
        assert first.status_code in (200, 202), first.text
        first_id = first.json()["observation"]["id"]
        _wait_status(api.client, first_id)

        second = _post(api.other_client, exterior("other_player"))
        assert second.status_code in (200, 202), second.text
        second_id = second.json()["observation"]["id"]
        assert second_id != first_id
        _wait_status(api.other_client, second_id)

        with env.factory() as session:
            assert session.query(VisualObservation).count() == 2
            assert session.query(VisualObservationRender).count() == 1
            rows = session.query(VisualObservation).order_by(
                VisualObservation.id).all()
            assert rows[0].asset_id == rows[1].asset_id
        assert len(api.flux.calls) == 1

        # Private inventory isolation: the owner's coat is not reusable or
        # readable by the foreign observer.
        coat = _post(api.client, _payload(
            env, target={"kind": "world_object", "id": env.owned_coat_id}))
        assert coat.status_code in (200, 202), coat.text
        coat_id = coat.json()["observation"]["id"]
        _wait_status(api.client, coat_id)
        foreign = _post(api.other_client, _payload(
            env, observer_id="other_player",
            target={"kind": "world_object", "id": env.owned_coat_id}))
        assert foreign.status_code == 404, foreign.text

        for path in (
            f"/visual/observations/{coat_id}",
            f"/visual/observations/{coat_id}/file",
            f"/visual/observations/{coat_id}/fragment",
            f"/visual/observations/{first_id}",
        ):
            assert api.other_client.get(path).status_code == 404, path
        # Foreign child: building on the owner's parent observation is
        # refused, and the owner's child is not readable by the foreigner.
        parent = _post(api.client, _payload(env))
        assert parent.status_code in (200, 202), parent.text
        parent_id = parent.json()["observation"]["id"]
        _wait_status(api.client, parent_id)
        child = _post(api.client, {
            "observer_character_id": env.observer_id,
            "parent_observation_id": parent_id,
            "target": {"kind": "region", "id": "coast"},
            "area": {"kind": "rect", "x": 0, "y": 0, "w": 3000, "h": 3000},
            "camera": {"view": "macro", "yaw": 0, "pitch": 0, "zoom": 1},
        })
        assert child.status_code in (200, 202), child.text
        child_id = child.json()["observation"]["id"]
        _wait_status(api.client, child_id)
        foreign_child = _post(api.other_client, {
            "observer_character_id": "other_player",
            "parent_observation_id": parent_id,
            "target": {"kind": "region", "id": "coast"},
            "area": {"kind": "rect", "x": 0, "y": 0, "w": 3000, "h": 3000},
            "camera": {"view": "macro", "yaw": 0, "pitch": 0, "zoom": 1},
        })
        assert foreign_child.status_code == 404, foreign_child.text
        assert api.other_client.get(
            f"/visual/observations/{child_id}").status_code == 404

        # Foreign album listing is refused.
        listing = api.other_client.get(
            f"/characters/{env.observer_id}/observations")
        assert listing.status_code == 403, listing.text
