"""P02 — biography interpretation is a proposal, never an authority (031 R7).

The ONLY stub in the whole suite is the LLM transport at
``app.state.llm_transport_factory``. Everything else is a real app, real
SQLite and real HTTP. A draft writes no rows; applying it is a separate
revision-checked PATCH, and a stale revision is rejected with zero writes.
The draft carries a server-signed token binding user/character/revision/
axes/interests/expiry; only that token lets a PATCH store source="biography".
"""
import json

import pytest

from app.characters.creator import MAX_RESPONSE_CHARS
from app.characters.personality import (
    sign_personality_draft,
    verify_personality_draft,
)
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


@pytest.fixture
def cid(api):
    """A fresh owned character; its personality snapshot is at revision 1."""
    return create_character(api)


def _body(character_id, **over):
    body = {
        "operation": "personality",
        "biography": BIOGRAPHY,
        "character_id": character_id,
        "revision": 1,  # a fresh character's snapshot is at revision 1
    }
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


def test_personality_draft_200_exact_schema_and_one_call(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    response = api.client.post("/characters/draft", json=_body(
        cid,
        axes={"sociability": 50, "openness": 50, "organization": 50, "ambition": 50},
        interests=["learning"]))
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data) == {"draft", "revision", "draft_token"}
    assert data["revision"] == 1
    assert isinstance(data["draft_token"], str) and data["draft_token"]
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


def test_draft_writes_no_rows(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    before = _counts(api)
    response = api.client.post("/characters/draft", json=_body(cid))
    assert response.status_code == 200, response.text
    assert "draft_token" in response.json()
    assert _counts(api) == before
    assert len(mock.calls) == 1


def test_draft_prompt_has_no_other_players_data(api, cid):
    secret = "СЕКРЕТ_ЧУЖОЙ_БИОГРАФИИ_398"
    _, other = add_user(api, "leakuser")
    created = other.post("/characters", json={
        "name": "Чужой", "sex": "F", "age": 40, "biography": secret})
    assert created.status_code == 201, created.text
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    response = api.client.post("/characters/draft", json=_body(cid))
    assert response.status_code == 200, response.text
    assert "draft_token" in response.json()
    assert secret not in mock.calls[0]["prompt"]


def test_llm_disabled_503_no_transport_call(api, cid):
    api.settings.llm.enabled = False
    calls = []
    api.app.state.llm_transport_factory = (
        lambda: calls.append(1) or MockLlm(json.dumps(VALID_DRAFT)))
    for _ in range(7):  # more than the rate limit: the gate must run first
        response = api.client.post("/characters/draft", json=_body(cid))
        assert response.status_code == 503, response.text
    assert calls == []


def test_transport_timeout_504(api, cid):
    api.app.state.llm_transport_factory = lambda: MockLlm(exc=TimeoutError())
    response = api.client.post("/characters/draft", json=_body(cid))
    assert response.status_code == 504, response.text
    assert response.json()["detail"] == "LLM request timed out"


def test_transport_exception_502_generic_no_leak(api, cid):
    api.app.state.llm_transport_factory = lambda: MockLlm(
        exc=RuntimeError("secret internal stack trace"))
    response = api.client.post("/characters/draft", json=_body(cid))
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
def test_invalid_model_output_502(api, cid, raw, reason):
    api.app.state.llm_transport_factory = lambda: MockLlm(raw)
    response = api.client.post("/characters/draft", json=_body(cid))
    assert response.status_code == 502, (reason, response.text)
    assert response.json()["detail"].startswith("invalid model output"), reason


@pytest.mark.parametrize("over", [
    {"biography": ""},
    {"biography": "x" * 2001},
    {"revision": -1},
    {"axes": {"sociability": 101, "openness": 50, "organization": 50, "ambition": 50}},
])
def test_invalid_request_shape_422_no_llm_call(api, cid, over):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    response = api.client.post("/characters/draft", json=_body(cid, **over))
    assert response.status_code == 422, response.text
    assert mock.calls == []


def test_draft_foreign_or_missing_character_404_no_writes(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    _, other = add_user(api, "foreignuser")
    foreign = other.post("/characters", json={
        "name": "Чужой Персонаж", "sex": "F", "age": 33})
    assert foreign.status_code == 201, foreign.text
    foreign_cid = foreign.json()["id"]

    before = _counts(api)
    for bad_cid in (foreign_cid, "missing-character-id"):
        response = api.client.post("/characters/draft", json=_body(bad_cid))
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "character not found"
    assert _counts(api) == before
    assert mock.calls == []


def test_draft_stale_revision_409_no_writes(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    before = _counts(api)
    response = api.client.post("/characters/draft", json=_body(cid, revision=2))
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "personality revision mismatch"
    assert _counts(api) == before
    assert mock.calls == []


def test_apply_valid_token_sets_source_biography(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    draft_response = api.client.post("/characters/draft", json=_body(cid))
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    token = draft["draft_token"]
    assert verify_personality_draft(
        api.app.state.personality_draft_secret, token, api.user.id, cid, 1,
        VALID_DRAFT["axes"], VALID_DRAFT["interests"])

    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": draft["draft"]["axes"],
        "interests": draft["draft"]["interests"],
        "revision": 1,
        "draft_token": token,
    })
    assert patched.status_code == 200, patched.text
    view = patched.json()
    assert view["revision"] == 2
    assert view["source"] == "biography"
    assert view["axes"] == VALID_DRAFT["axes"]
    assert view["interests"] == VALID_DRAFT["interests"]
    assert personality_of(api, cid)["source"] == "biography"


def test_apply_manual_without_token_stays_custom(api, cid):
    assert personality_of(api, cid)["source"] == "custom"
    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": VALID_DRAFT["axes"],
        "interests": VALID_DRAFT["interests"],
        "revision": 1,
    })
    assert patched.status_code == 200, patched.text
    view = patched.json()
    assert view["revision"] == 2
    assert view["source"] == "custom"
    assert personality_of(api, cid)["source"] == "custom"


def test_apply_token_with_preset_422_no_writes(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    draft_response = api.client.post("/characters/draft", json=_body(cid))
    assert draft_response.status_code == 200, draft_response.text
    token = draft_response.json()["draft_token"]

    before = _counts(api)
    source_before = personality_of(api, cid)["source"]
    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "preset": "socialite",
        "revision": 1,
        "draft_token": token,
    })
    assert patched.status_code == 422, patched.text
    assert patched.json()["detail"] == "draft_token requires manual axes and interests"
    assert _counts(api) == before
    assert personality_of(api, cid)["source"] == source_before
    assert personality_of(api, cid)["revision"] == 1


@pytest.mark.parametrize("case", [
    "forged_signature",
    "wrong_secret",
    "expired",
    "wrong_user",
    "wrong_character",
    "wrong_revision",
    "wrong_axes",
    "wrong_interests",
    "malformed",
])
def test_apply_adversarial_token_422_no_writes(api, cid, case):
    secret = api.app.state.personality_draft_secret
    user_id = api.user.id
    axes = VALID_DRAFT["axes"]
    interests = VALID_DRAFT["interests"]

    def sign(**over):
        kwargs = dict(
            secret=secret, user_id=user_id, character_id=cid, revision=1,
            axes=axes, interests=interests)
        kwargs.update(over)
        return sign_personality_draft(**kwargs)

    if case == "forged_signature":
        token = sign()
        head, sig = token.rsplit(".", 1)
        flipped = "A" if sig[0] != "A" else "B"
        token = f"{head}.{flipped}{sig[1:]}"
    elif case == "wrong_secret":
        token = sign(secret="attacker-controlled-secret")
    elif case == "expired":
        token = sign(now=0, ttl_seconds=1)
    elif case == "wrong_user":
        token = sign(user_id=user_id + 1)
    elif case == "wrong_character":
        token = sign(character_id="some-other-character")
    elif case == "wrong_revision":
        token = sign(revision=2)
    elif case == "wrong_axes":
        token = sign(axes={**axes, "sociability": axes["sociability"] + 1})
    elif case == "wrong_interests":
        token = sign(interests=["travel"])
    elif case == "malformed":
        token = "not-a-valid-token"
    else:  # pragma: no cover - guards the parametrize list
        raise AssertionError(case)

    # Canonical verifier rejects every adversarial token for the exact
    # binding the PATCH will present (independent of the HTTP layer).
    assert not verify_personality_draft(
        secret, token, user_id, cid, 1, axes, interests), case

    before = _counts(api)
    patched = api.client.patch(f"/characters/{cid}/personality", json={
        "axes": axes,
        "interests": interests,
        "revision": 1,
        "draft_token": token,
    })
    assert patched.status_code == 422, (case, patched.text)
    assert patched.json()["detail"] == "draft_token invalid or expired", case
    assert _counts(api) == before, case
    view = personality_of(api, cid)
    assert view["revision"] == 1, case
    assert view["source"] == "custom", case


def test_stale_revision_409_on_apply_no_partial_write(api, cid):
    mock = MockLlm(json.dumps(VALID_DRAFT))
    api.app.state.llm_transport_factory = lambda: mock
    draft_response = api.client.post("/characters/draft", json=_body(
        cid, biography=BIOGRAPHY, revision=1))
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    assert draft["revision"] == 1
    assert draft["draft"] == VALID_DRAFT
    assert "draft_token" in draft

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


def test_save_and_slider_never_call_transport(api, cid):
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
