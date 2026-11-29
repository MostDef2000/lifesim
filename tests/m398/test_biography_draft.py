"""P02 — biography interpretation is a proposal, never an authority (031 R7).

The ONLY stub in the whole suite is the LLM transport at
``app.state.llm_transport_factory``. Everything else is a real app, real
SQLite and real HTTP. A draft writes no rows; applying it is a separate
revision-checked PATCH, and a stale revision is rejected with zero writes.
"""
import json

import pytest

from app.characters.creator import MAX_RESPONSE_CHARS
from app.db.models import (
    AiRequest,
    Character,
    CharacterPersonality,
    CharacterPersonalityPreset,
    CharacterTrait,
    WorldEvent,
)
from tests.m398.conftest import add_user, create_character, personality_of

VALID_DRAFT = {
    "axes": {"sociability": 70, "openness": 60, "organization": 40, "ambition": 55},
    "interests": ["communication", "music"],
    "explanation": "Любит общение и музыку.",
}
BIOGRAPHY = "Люблю книги, тишину и длинные прогулки."


class MockLlm:
    """Records complete() calls; returns raw JSON or raises the given error."""

    def __init__(self, raw=None, exc=None):
        self.raw = raw
        self.exc = exc
        self.calls = []

    def complete(self, prompt, schema_hint, max_chars=None):
        self.calls.append({
            "prompt": prompt, "schema_hint": schema_hint, "max_chars": max_chars})
        if self.exc is not None:
            raise self.exc
        return self.raw


def _body(**over):
    body = {"operation": "personality", "biography": BIOGRAPHY, "revision": 2}
    body.update(over)
    return body


def _counts(api):
    with api.factory() as session:
        return {
            "characters": session.query(Character).count(),
            "traits": session.query(CharacterTrait).count(),
            "personality": session.query(CharacterPersonality).count(),
            "presets": session.query(CharacterPersonalityPreset).count(),
            "events": session.query(WorldEvent).count(),
            "ai_requests": session.query(AiRequest).count(),
        }


def test_personality_draft_200_exact_schema_and_one_call(api):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    response = api.client.post("/characters/draft", json=_body(
        axes={"sociability": 50, "openness": 50, "organization": 50, "ambition": 50},
        interests=["learning"]))
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data) == {"draft", "revision"}
    assert data["revision"] == 2
    assert set(data["draft"]) == {"axes", "interests", "explanation"}
    assert data["draft"] == VALID_DRAFT
    assert len(mock.calls) == 1
    call = mock.calls[0]
    assert BIOGRAPHY in call["prompt"]
    assert "learning" in call["prompt"]
    assert "communication" in call["prompt"]  # catalog ids reach the prompt
    assert "axes" in call["schema_hint"]
    assert "explanation" in call["schema_hint"]
    assert call["max_chars"] == MAX_RESPONSE_CHARS


def test_draft_writes_no_rows(api):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    before = _counts(api)
    assert api.client.post("/characters/draft", json=_body()).status_code == 200
    assert _counts(api) == before
    assert len(mock.calls) == 1


def test_draft_prompt_has_no_other_players_data(api):
    secret = "СЕКРЕТ_ЧУЖОЙ_БИОГРАФИИ_398"
    _, other = add_user(api, "leakuser")
    created = other.post("/characters", json={
        "name": "Чужой", "sex": "F", "age": 40, "biography": secret})
    assert created.status_code == 201, created.text
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    assert api.client.post("/characters/draft", json=_body()).status_code == 200
    assert secret not in mock.calls[0]["prompt"]


def test_llm_disabled_503_no_transport_call(api):
    api.settings.llm.enabled = False
    calls = []
    api.app.state.llm_transport_factory = (
        lambda: calls.append(1) or MockLlm(json.dumps(VALID_DRAFT)))
    for _ in range(7):  # more than the rate limit: the gate must run first
        response = api.client.post("/characters/draft", json=_body())
        assert response.status_code == 503, response.text
    assert calls == []


def test_transport_timeout_504(api):
    api.app.state.llm_transport_factory = lambda: MockLlm(exc=TimeoutError())
    response = api.client.post("/characters/draft", json=_body())
    assert response.status_code == 504, response.text
    assert response.json()["detail"] == "LLM request timed out"


def test_transport_exception_502_generic_no_leak(api):
    api.app.state.llm_transport_factory = lambda: MockLlm(
        exc=RuntimeError("secret internal stack trace"))
    response = api.client.post("/characters/draft", json=_body())
    assert response.status_code == 502, response.text
    assert response.json()["detail"] == "LLM transport failed"
    assert "secret" not in response.text


@pytest.mark.parametrize("raw,reason", [
    ("not json at all", "unparseable JSON"),
    (json.dumps({**VALID_DRAFT, "extra": 1}), "unknown key"),
    (json.dumps({k: v for k, v in VALID_DRAFT.items() if k != "axes"}), "missing key"),
    (json.dumps({**VALID_DRAFT, "axes": {**VALID_DRAFT["axes"], "openness": 101}}),
     "out-of-range axis"),
    (json.dumps({**VALID_DRAFT, "interests": ["unknown"]}), "unknown interest"),
    (json.dumps({**VALID_DRAFT, "interests": ["music", "music"]}), "duplicate interest"),
    (json.dumps({**VALID_DRAFT, "explanation": "x" * 1001}), "long explanation"),
    ("[1, 2, 3]", "non-object JSON"),
])
def test_invalid_model_output_502(api, raw, reason):
    api.app.state.llm_transport_factory = lambda: MockLlm(raw)
    response = api.client.post("/characters/draft", json=_body())
    assert response.status_code == 502, (reason, response.text)
    assert response.json()["detail"].startswith("invalid model output"), reason


@pytest.mark.parametrize("body", [
    {"operation": "personality", "biography": "", "revision": 1},
    {"operation": "personality", "biography": "x" * 2001, "revision": 1},
    {"operation": "personality", "biography": BIOGRAPHY, "revision": -1},
    {"operation": "personality", "biography": BIOGRAPHY, "revision": 1,
     "axes": {"sociability": 101, "openness": 50, "organization": 50, "ambition": 50}},
])
def test_invalid_request_shape_422_no_llm_call(api, body):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    response = api.client.post("/characters/draft", json=body)
    assert response.status_code == 422, response.text
    assert mock.calls == []


def test_stale_revision_409_on_apply_no_partial_write(api):
    cid = create_character(api)
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    draft_response = api.client.post("/characters/draft", json=_body(
        biography=BIOGRAPHY, revision=1))
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    assert draft["revision"] == 1
    assert draft["draft"] == VALID_DRAFT

    events_before = _counts(api)["events"]
    balance_before = api.client.get(f"/characters/{cid}").json()["balance"]
    manual = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": {"sociability": 10, "openness": 20, "organization": 30, "ambition": 40},
        "revision": 1})
    assert manual.status_code == 200, manual.text
    assert manual.json()["revision"] == 2

    stale = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": draft["draft"]["axes"],
        "interests": draft["draft"]["interests"],
        "revision": draft["revision"]})
    assert stale.status_code == 409, stale.text

    view = personality_of(api, cid)
    assert view["axes"] == {
        "sociability": 10, "openness": 20, "organization": 30, "ambition": 40}
    assert view["interests"] == []
    assert view["revision"] == 2
    after = _counts(api)
    assert after["events"] == events_before
    with api.factory() as session:
        assert session.query(CharacterPersonality).filter_by(
            character_id=cid).count() == 1
    assert api.client.get(f"/characters/{cid}").json()["balance"] == balance_before


def test_save_and_slider_never_call_transport(api):
    cid = create_character(api)
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    for revision in (1, 2, 3):
        response = api.client.patch(f"/characters/{cid}/personality", json={
            "axes": {"sociability": revision, "openness": 50,
                     "organization": 50, "ambition": 50},
            "revision": revision})
        assert response.status_code == 200, response.text
    assert personality_of(api, cid)["revision"] == 4
    assert api.client.get(f"/characters/{cid}").status_code == 200
    assert mock.calls == []
