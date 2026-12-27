"""PR-3B2 integration coverage against the real API and file-backed SQLite.

Only the external Qwen/FLUX transports are faked.  The application lifespan,
routes, reservation service, worker, database and asset store are real.
"""
from __future__ import annotations

import hashlib
import io
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from tests.helpers import session_cookie

from app.api.app import create_app
from app.db.models import (
    Character,
    User,
    VisualAsset,
    VisualObservation,
    VisualObservationRender,
)
from app.visual.observation_snapshot import build_snapshot
from app.visual.observations import reserve_observation
from app.visual.store import AssetStore


def _png_bytes(color=(40, 80, 120)):
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeFlux:
    """External FLUX seam with call recording and optional blocking/failure."""

    def __init__(self, *, block_first=False, fail_on_calls=(), error=None):
        self.calls = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_first = block_first
        self.fail_on_calls = set(fail_on_calls)
        self.error = error or TimeoutError("fake FLUX timeout")
        self._lock = threading.Lock()

    def generate_with_metadata(
        self, prompt, seed, size, negative="", *, reference_b64=None
    ):
        with self._lock:
            number = len(self.calls) + 1
            call = {
                "number": number,
                "prompt": prompt,
                "seed": seed,
                "size": size,
                "negative": negative,
                "reference_b64": reference_b64,
                "body": None,
            }
            self.calls.append(call)
        self.entered.set()
        if self.block_first and number == 1:
            if not self.release.wait(10):
                raise TimeoutError("test did not release fake FLUX")
        if number in self.fail_on_calls:
            raise self.error
        body = _png_bytes((40 + number, 80, 120))
        call["body"] = body
        return body, {
            "workflow_version": "fake-workflow-v1",
            "workflow_kind": "txt2img",
            "effective_model": "fake-flux",
            "lora": "none",
        }

    def generate(self, prompt, seed, size, negative="", *, reference_b64=None):
        return self.generate_with_metadata(
            prompt, seed, size, negative, reference_b64=reference_b64
        )[0]


class FakeQwen:
    def __init__(self, *, error=None):
        self.calls = []
        self.error = error

    def complete(self, prompt, schema_hint, max_chars=2400):
        self.calls.append({
            "prompt": prompt,
            "schema_hint": schema_hint,
            "max_chars": max_chars,
        })
        if self.error is not None:
            raise self.error
        return json.dumps({"prompt": "A concise fake Qwen visual prompt"})


def _settings(env, tmp_path, *, observations_enabled=True, llm_enabled=False,
              visual_prompt_enabled=False):
    visual = env.settings.visual.model_copy(update={
        "enabled": True,
        "observations_enabled": observations_enabled,
        "storage_dir": str(tmp_path / "visual"),
        "observation_image_size": "16x16",
        "observation_rpm": 1000,
        "observation_max_pending": 100,
        "observation_max_pending_per_user": 100,
    })
    llm = env.settings.llm.model_copy(update={
        "enabled": llm_enabled,
        "visual_prompt_enabled": visual_prompt_enabled,
        "visual_prompt_model": "fake-qwen-visual",
    })
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "live_tick_enabled": False,
            "presence_authority_enabled": False,
        }),
        "visual": visual,
        "llm": llm,
        "api": env.settings.api.model_copy(update={
            "cookie_secure": False,
            "require_secret": False,
        }),
        "admin": env.settings.admin.model_copy(update={"rate_limit_enabled": False}),
    })


@contextmanager
def running_api(env, tmp_path, *, flux=None, qwen=None, observations_enabled=True,
                llm_enabled=False, visual_prompt_enabled=False):
    """Start one real app lifespan; only its external transports are injected."""
    flux = flux or FakeFlux()
    qwen = qwen or FakeQwen()
    settings = _settings(
        env, tmp_path,
        observations_enabled=observations_enabled,
        llm_enabled=llm_enabled,
        visual_prompt_enabled=visual_prompt_enabled,
    )
    with env.factory() as session:
        if session.get(Character, "other_player") is None:
            session.add(Character(
                id="other_player", world_id=env.world_id,
                user_id=env.other_user_id, type="player", first_name="Other",
                last_name="Player", birth_date="1992-01-01", age=34, sex="F",
                alive=True, location_id=env.loc_b_id, created_at=0, updated_at=0,
            ))
            session.commit()
        owner = session.get(User, env.owner_user_id)
        other = session.get(User, env.other_user_id)
        owner_cookie = session_cookie(settings, owner)
        other_cookie = session_cookie(settings, other)

    app = create_app(settings, env.factory)
    app.state.flux_transport_factory = lambda: flux
    app.state.observation_llm_transport_factory = lambda _config: qwen
    owner_client = TestClient(app)
    other_client = TestClient(app)
    owner_client.cookies.set(settings.api.cookie_name, owner_cookie)
    other_client.cookies.set(settings.api.cookie_name, other_cookie)

    def new_owner_client():
        client = TestClient(app)
        client.cookies.set(settings.api.cookie_name, owner_cookie)
        return client

    try:
        with owner_client:
            yield SimpleNamespace(
                env=env, settings=settings, app=app, client=owner_client,
                other_client=other_client, flux=flux, qwen=qwen,
                new_owner_client=new_owner_client,
            )
    finally:
        flux.release.set()
        other_client.close()


def _payload(env, observer_id=None, target=None, **extra):
    body = {
        "observer_character_id": observer_id or env.observer_id,
        "target": target or {"kind": "world_object", "id": env.crate_id},
        "area": {"kind": "full"},
        "camera": {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
    }
    body.update(extra)
    return body


def _post(client, body):
    return client.post("/visual/observations", json=body)


def _wait_status(client, obs_id, statuses=("ready",), timeout=10):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = client.get(f"/visual/observations/{obs_id}")
        assert response.status_code == 200, response.text
        last = response.json()["observation"]
        if last["status"] in statuses:
            return last
        if last["status"] in ("failed", "unavailable") and "ready" in statuses:
            pytest.fail(f"observation did not become ready: {last}")
        time.sleep(0.02)
    pytest.fail(f"observation did not reach {statuses}: {last}")


def _obs_row(env, obs_id):
    with env.factory() as session:
        return session.get(VisualObservation, obs_id)


def _render_row(env, render_id):
    with env.factory() as session:
        return session.get(VisualObservationRender, render_id)


def _attach_fragment(api, obs_id, data=None):
    data = data or _png_bytes((200, 100, 50))
    store = AssetStore(api.settings.visual)
    path = store.save_observation_fragment(uuid.uuid4().hex, data)
    with api.env.factory.begin() as session:
        session.get(VisualObservation, obs_id).fragment_path = path
    return path, data


def test_create_ready_album_reopen_uses_one_flux_render(vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        response = _post(api.client, _payload(vm_env))
        assert response.status_code in (200, 202), response.text
        obs_id = response.json()["observation"]["id"]
        ready = _wait_status(api.client, obs_id)
        assert ready["asset"]["url"] == f"/visual/observations/{obs_id}/file"
        assert len(api.flux.calls) == 1
        body = api.flux.calls[0]["body"]
        assert body is not None

        file_response = api.client.get(ready["asset"]["url"])
        assert file_response.status_code == 200
        assert file_response.content == body
        assert file_response.headers["cache-control"] == "private, no-store"
        with api.env.factory() as session:
            obs = session.get(VisualObservation, obs_id)
            render = session.get(VisualObservationRender, obs.asset_id)
            assert render.content_sha256 == hashlib.sha256(body).hexdigest()
            assert AssetStore(api.settings.visual).read(render.storage_path) == body
            assert render.provenance["workflow_version"] == "fake-workflow-v1"
            assert render.provenance["workflow_reported"] is True

        album = api.client.get(f"/characters/{vm_env.observer_id}/observations")
        assert album.status_code == 200
        assert [item["id"] for item in album.json()["items"]] == [obs_id]
        reopened = _post(api.client, _payload(vm_env))
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["reused"] is True
        assert reopened.json()["observation"]["id"] == obs_id
        assert reopened.json()["observation"]["asset"]["url"] == ready["asset"]["url"]
        assert api.client.get(ready["asset"]["url"]).content == body
        assert len(api.flux.calls) == 1


def test_concurrent_identical_posts_reserve_one_render_and_one_prompt(vm_env, tmp_path):
    flux = FakeFlux(block_first=True)
    qwen = FakeQwen()
    with running_api(
        vm_env, tmp_path, flux=flux, qwen=qwen,
        llm_enabled=True, visual_prompt_enabled=True,
    ) as api:
        body = _payload(vm_env)
        barrier = threading.Barrier(3)
        extra_client = api.new_owner_client()

        def post(client):
            barrier.wait()
            return _post(client, body)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(post, client) for client in (
                    api.client, extra_client,
                )]
                barrier.wait()
                assert flux.entered.wait(5), "worker did not reach fake FLUX"
                responses = [future.result(timeout=5) for future in futures]
        finally:
            extra_client.close()
            flux.release.set()

        assert [response.status_code for response in responses] == [202, 202]
        observation_ids = {
            response.json()["observation"]["id"] for response in responses
        }
        assert len(observation_ids) == 1
        obs_id = observation_ids.pop()
        with api.env.factory() as session:
            assert session.query(VisualObservation).count() == 1
            assert session.query(VisualObservationRender).count() == 1
        _wait_status(api.client, obs_id)
        assert len(api.flux.calls) == 1
        assert len(api.qwen.calls) == 1


def test_public_bundle_shares_render_but_foreign_reads_are_404(vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        # Reuse one committed public bundle at the service seam, as in the
        # PR-3A race tests.  Each observer still gets its own observation row.
        with api.env.factory() as session:
            bundle = build_snapshot(
                session, vm_env.observer_id,
                {"kind": "world_object", "id": vm_env.crate_id},
                {"kind": "full"},
                {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
            )
            shared_bundle = dict(bundle)
            shared_bundle.pop("observer_character_id")
            first, render, _ = reserve_observation(
                session, bundle, vm_env.observer_id
            )
            second, second_render, _ = reserve_observation(
                session, shared_bundle, "npc_anna"
            )
            first_id, second_id, render_id = first.id, second.id, render.id
            assert second_render.id == render_id
            assert first.asset_id == second.asset_id == render_id
            assert first.access_scope == second.access_scope == "public"

        _wait_status(api.client, first_id)
        _attach_fragment(api, first_id)
        with api.env.factory() as session:
            assert session.query(VisualObservation).count() == 2
            assert session.query(VisualObservationRender).count() == 1
            assert session.get(VisualObservation, second_id).asset_id == render_id

        for path in (
            f"/visual/observations/{first_id}",
            f"/visual/observations/{first_id}/file",
            f"/visual/observations/{first_id}/fragment",
        ):
            response = api.other_client.get(path)
            assert response.status_code == 404, (path, response.text)
        # The NPC-owned row is not readable through either player's account.
        assert api.client.get(f"/visual/observations/{second_id}").status_code == 404
        assert len(api.flux.calls) == 1


def test_clarification_is_private_and_never_shared_across_observers(vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        with api.env.factory.begin() as session:
            session.get(Character, "other_player").location_id = vm_env.loc_a_id
        clarification = "only this observer's private context"
        first_response = _post(api.client, _payload(
            vm_env, clarification=clarification,
        ))
        second_response = _post(api.other_client, _payload(
            vm_env, observer_id="other_player", clarification=clarification,
        ))
        assert first_response.status_code in (200, 202), first_response.text
        assert second_response.status_code in (200, 202), second_response.text
        first_id = first_response.json()["observation"]["id"]
        second_id = second_response.json()["observation"]["id"]
        assert first_id != second_id
        _wait_status(api.client, first_id)
        _wait_status(api.other_client, second_id)
        with api.env.factory() as session:
            rows = session.query(VisualObservation).order_by(VisualObservation.id).all()
            assert len(rows) == 2
            assert {row.access_scope for row in rows} == {"private"}
            assert len({row.asset_id for row in rows}) == 2
            renders = session.query(VisualObservationRender).all()
            assert {row.scope_key for row in renders} == {
                "character:obs_player", "character:other_player",
            }
        assert len(api.flux.calls) == 2


def test_clarification_excluded_from_qwen_and_flux_prompts(vm_env, tmp_path):
    clarification = "private-clarification-marker-472"
    with running_api(
        vm_env, tmp_path, llm_enabled=True, visual_prompt_enabled=True,
    ) as api:
        response = _post(api.client, _payload(
            vm_env, clarification=clarification))
        assert response.status_code in (200, 202), response.text
        obs_id = response.json()["observation"]["id"]
        ready = _wait_status(api.client, obs_id)
        assert ready["status"] == "ready"
        assert ready["generation"]["prompt_source"] == "qwen"
        assert len(api.qwen.calls) == 1
        assert len(api.flux.calls) == 1
        assert clarification not in api.qwen.calls[0]["prompt"]
        assert clarification not in api.flux.calls[0]["prompt"]


class _BlockingQwen:
    """Qwen fake that pauses the worker between prompt and reference prep."""

    def __init__(self):
        self.calls = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, prompt, schema_hint, max_chars=2400):
        self.calls.append({
            "prompt": prompt,
            "schema_hint": schema_hint,
            "max_chars": max_chars,
        })
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError("test did not release fake Qwen")
        return json.dumps({"prompt": "A concise fake Qwen visual prompt"})


def test_reassigned_legacy_source_is_unavailable_before_flux(
    vm_env, tmp_path,
):
    qwen = _BlockingQwen()
    with running_api(
        vm_env, tmp_path, qwen=qwen,
        llm_enabled=True, visual_prompt_enabled=True,
    ) as api:
        store = AssetStore(api.settings.visual)
        with api.env.factory() as session:
            asset = VisualAsset(
                world_id=vm_env.world_id,
                asset_type="scene",
                character_id=None,
                location_id=str(vm_env.loc_a_id),
                object_id=None,
                scene_descriptor={},
                prompt="scene",
                storage_path=f"pending-{uuid.uuid4().hex}",
                seed=1,
                model="flux",
                lora=None,
                canonical=False,
                created_at="ts0",
            )
            session.add(asset)
            session.flush()
            asset.storage_path = store.save(
                asset.id, _png_bytes((10, 20, 30)))
            session.commit()
            asset_id = asset.id
        try:
            response = _post(api.client, _payload(
                vm_env, source_asset_id=asset_id))
            assert response.status_code in (200, 202), response.text
            obs_id = response.json()["observation"]["id"]
            assert qwen.entered.wait(5), "worker did not reach fake Qwen"
            # Reassign the legacy asset after route authorization but before
            # the worker prepares the reference (TOCTOU).
            with api.env.factory.begin() as session:
                session.get(VisualAsset, asset_id).character_id = "npc_anna"
        finally:
            qwen.release.set()
        observation = _wait_status(
            api.client, obs_id, statuses=("unavailable",))
        assert observation["error_code"] == "reference_missing"
        assert observation["retryable"] is True
        assert len(qwen.calls) == 1
        assert api.flux.calls == []


def test_owned_inventory_item_is_not_reused_by_foreign_observer(vm_env, tmp_path):
    with running_api(vm_env, tmp_path) as api:
        target = {"kind": "world_object", "id": vm_env.owned_coat_id}
        response = _post(api.client, _payload(vm_env, target=target))
        assert response.status_code in (200, 202), response.text
        obs_id = response.json()["observation"]["id"]
        _wait_status(api.client, obs_id)
        foreign = _post(api.other_client, _payload(
            vm_env, observer_id="other_player", target=target,
        ))
        assert foreign.status_code == 404, foreign.text
        with api.env.factory() as session:
            assert session.query(VisualObservation).count() == 1
            assert session.query(VisualObservationRender).count() == 1
            render = session.get(VisualObservationRender, 1)
            assert render.scope_key == "character:obs_player"
        assert len(api.flux.calls) == 1
