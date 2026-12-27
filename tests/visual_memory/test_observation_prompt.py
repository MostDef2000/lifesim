"""PR-3B: observation prompt builder template + Qwen fallback contract."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.config.config import LlmConfig
from app.db.models import VisualObservationRender
from app.visual.observation_prompt import (
    build_template_prompt,
    compose_observation_negative,
    reserve_prompt_attempt,
    run_prompt,
)
from app.visual.observation_snapshot import build_snapshot
from app.visual.observations import claim_render, reserve_observation

QWEN_SCHEMA_HINT = '{"prompt":"English visual description"}'

SNAPSHOT = {
    "environment": {
        "location": {"type": "house", "name": "Home"},
        "lighting": "evening",
        "weather": "rain",
    },
    "target": {
        "kind": "world_object",
        "id": 1,
        "type": "crate",
        "subtype": "wooden",
        "condition": 80,
        "quantity": 1,
        "visual": {},
    },
    "area": {"kind": "full", "x": 0, "y": 0, "w": 10000, "h": 10000},
    "camera": {"view": "detail", "yaw": 90, "pitch": 0, "zoom": 2},
    "scene": {"characters": [], "objects": []},
}


class FakeQwen:
    def __init__(self, response='{"prompt": "A concise fake Qwen visual prompt"}',
                 error=None):
        self.response = response
        self.error = error
        self.calls = []

    def complete(self, prompt, schema_hint, max_chars=2400):
        self.calls.append({
            "prompt": prompt,
            "schema_hint": schema_hint,
            "max_chars": max_chars,
        })
        if self.error is not None:
            raise self.error
        return self.response


def _prompt_settings(*, llm_enabled=True, visual_prompt_enabled=True,
                     max_per_day=200, max_per_user=30):
    llm = LlmConfig(
        enabled=llm_enabled,
        visual_prompt_enabled=visual_prompt_enabled,
        visual_prompt_model="fake-qwen-visual",
        visual_prompt_max_per_day=max_per_day,
        visual_prompt_max_per_user_per_day=max_per_user,
    )
    return SimpleNamespace(llm=llm)


def _claimed_render(env, *, target_id=None):
    with Session(env.engine) as session:
        bundle = build_snapshot(
            session,
            env.observer_id,
            {"kind": "world_object", "id": target_id or env.crate_id},
            {"kind": "full"},
            {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
        )
        _obs, render, _reused = reserve_observation(
            session, bundle, env.observer_id)
        render_id = render.id
        token = claim_render(session, render_id, 600)
        assert token
        return render_id, token


def test_template_fallback_when_visual_prompt_disabled(vm_env):
    settings = _prompt_settings(
        llm_enabled=True, visual_prompt_enabled=False)
    render_id, token = _claimed_render(vm_env)
    with Session(vm_env.engine) as session:
        decision = reserve_prompt_attempt(
            session, render_id, token, settings)
    assert decision["eligible"] is False
    assert decision["allow_qwen"] is False
    assert decision["prompt_source"] == "template_disabled"

    prompt, negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=decision["allow_qwen"],
        deny_source=decision["prompt_source"],
    )
    assert source == "template_disabled"
    assert model is None
    assert prompt == build_template_prompt(SNAPSHOT)
    assert negative == compose_observation_negative()


def test_qwen_valid_json_returns_qwen_prompt():
    settings = _prompt_settings()
    fake = FakeQwen()
    prompt, _negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=True,
        deny_source=None,
        llm_transport_factory=lambda _config: fake,
    )
    assert source == "qwen"
    assert prompt == "A concise fake Qwen visual prompt"
    assert model == "fake-qwen-visual"
    assert len(fake.calls) == 1
    assert fake.calls[0]["schema_hint"] == QWEN_SCHEMA_HINT
    assert fake.calls[0]["max_chars"] == 2400


@pytest.mark.parametrize("raw", [
    "not json",
    '{"prompt": ""}',
    '{"prompt": "x", "extra": 1}',
    '{"prompt": "' + "a" * 1601 + '"}',
])
def test_qwen_invalid_json_falls_back_to_template(raw):
    settings = _prompt_settings()
    fake = FakeQwen(response=raw)
    prompt, _negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=True,
        deny_source=None,
        llm_transport_factory=lambda _config: fake,
    )
    assert source == "template_invalid"
    assert prompt == build_template_prompt(SNAPSHOT)
    assert model is None


def test_qwen_transport_error_falls_back_to_template():
    settings = _prompt_settings()
    fake = FakeQwen(error=RuntimeError("fake transport down"))
    prompt, _negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=True,
        deny_source=None,
        llm_transport_factory=lambda _config: fake,
    )
    assert source == "template_transport_error"
    assert prompt == build_template_prompt(SNAPSHOT)
    assert model is None


def test_budget_exhausted_returns_template_budget(vm_env):
    settings = _prompt_settings(max_per_day=1)
    first_render_id, first_token = _claimed_render(vm_env)
    with Session(vm_env.engine) as session:
        first = reserve_prompt_attempt(
            session, first_render_id, first_token, settings)
    assert first["allow_qwen"] is True

    second_render_id, second_token = _claimed_render(
        vm_env, target_id=vm_env.owned_coat_id)
    with Session(vm_env.engine) as session:
        second = reserve_prompt_attempt(
            session, second_render_id, second_token, settings)
    assert second["allow_qwen"] is False
    assert second["prompt_source"] == "template_budget"

    prompt, negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=second["allow_qwen"],
        deny_source=second["prompt_source"],
    )
    assert source == "template_budget"
    assert prompt == build_template_prompt(SNAPSHOT)
    assert negative == compose_observation_negative()
    assert model is None


def test_budget_limit_zero_falls_back_and_skips_qwen(vm_env):
    settings = _prompt_settings(max_per_day=0)
    render_id, token = _claimed_render(vm_env)
    with Session(vm_env.engine) as session:
        decision = reserve_prompt_attempt(
            session, render_id, token, settings)
    assert decision["allow_qwen"] is False
    assert decision["prompt_source"] == "template_budget"
    fake = FakeQwen()
    prompt, _negative, source, model = run_prompt(
        SNAPSHOT,
        settings,
        allow_qwen=decision["allow_qwen"],
        deny_source=decision["prompt_source"],
        llm_transport_factory=lambda _config: fake,
    )
    assert source == "template_budget"
    assert prompt == build_template_prompt(SNAPSHOT)
    assert model is None
    assert fake.calls == []


def test_budget_recheck_after_update_clears_attempt(vm_env, monkeypatch):
    settings = _prompt_settings(max_per_day=1)
    render_id, token = _claimed_render(vm_env)
    calls = {"n": 0}

    def fake_global(session, world_id, start, end):
        calls["n"] += 1
        return 0 if calls["n"] == 1 else 2

    monkeypatch.setattr(
        "app.visual.observation_prompt.count_prompt_attempts_global",
        fake_global,
    )
    with Session(vm_env.engine) as session:
        decision = reserve_prompt_attempt(
            session, render_id, token, settings)
    assert decision["allow_qwen"] is False
    assert decision["prompt_source"] == "template_budget"
    with Session(vm_env.engine) as session:
        row = session.get(VisualObservationRender, render_id)
        assert row.prompt_attempted_at is None
