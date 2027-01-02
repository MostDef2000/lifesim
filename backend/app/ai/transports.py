"""M4 AI transports (SPEC §52): LlmTransport protocol, deterministic stub,
and an Ollama chat-endpoint transport. No new dependencies.
"""
import hashlib
import json
import os
import urllib.request
from typing import List, Optional, Protocol

from sqlalchemy.orm import Session

from app.db.models import Account, Character, OrganizationMember


class LlmTransport(Protocol):
    """A transport turns a prompt + schema hint into raw response text.

    020 wave 4 (issue #316): ``max_chars`` is an OPTIONAL response-size
    bound (keyword-only, default None). Existing callers keep the
    two-argument call — byte-identical behavior; only the creator draft
    endpoint passes the bound."""

    def complete(
        self, prompt: str, schema_hint: str, *, max_chars: int | None = None,
    ) -> str:  # pragma: no cover
        ...


class StubTransport:
    """Deterministic transport: no network, no clock, no RNG.

    Answers derive only from the prompt content, so llm-on(stub) runs are
    byte-reproducible (spec AE4'').
    """

    def complete(
        self, prompt: str, schema_hint: str, *, max_chars: int | None = None,
    ) -> str:
        if schema_hint == "decision":
            return self._decision(prompt)
        if schema_hint == "classify":
            return self._classify(prompt)
        if schema_hint == "dialogue":
            return self._dialogue(prompt)
        if schema_hint == "summarize":
            return self._summarize(prompt)
        if schema_hint == "desire":
            return self._desire(prompt)
        if schema_hint == "resident_advice":
            return self._resident_advice(prompt)
        raise ValueError(f"unknown schema_hint: {schema_hint}")

    def _resident_advice(self, prompt: str) -> str:
        # #531: deterministic stub picks the first grounded candidate from
        # the bounded request line (tests override with custom transports
        # to pick a non-default admissible reply).
        for line in prompt.splitlines():
            if line.startswith("resident_advice_request:"):
                try:
                    req = json.loads(line.split(":", 1)[1].strip())
                except (ValueError, TypeError):
                    break
                candidates = req.get("candidates") or []
                if candidates:
                    c = candidates[0]
                    eligible = req.get("eligible_evidence_ids") or []
                    return json.dumps({
                        "candidate_id": c.get("candidate_id"),
                        "intent": c.get("intent"),
                        "addressee_id": c.get("addressee_id"),
                        "goal": c.get("goal"),
                        "object_ids": c.get("object_ids") or [],
                        "ground_event_ids": eligible[:1],
                        "confidence": 0.9,
                    })
                break
        return json.dumps({
            "candidate_id": "none", "intent": "IDLE",
            "addressee_id": None, "goal": "sustain", "object_ids": [],
            "ground_event_ids": [], "confidence": 0.9,
        })

    def _decision(self, prompt: str) -> str:
        # The context lists available actions; the stub picks the first one
        # and targets the first nearby character (socialize_with needs one).
        actions = self._json_list_after(prompt, "available_actions:")
        decision = actions[0] if actions else "work_overtime"
        nearby = self._json_list_after(prompt, "nearby_characters:")
        return json.dumps({
            "decision": decision,
            "target_character_id": nearby[0] if nearby else None,
            "confidence": 0.5,
            "reason": "stub: first available action",
        })

    def _classify(self, prompt: str) -> str:
        # Deterministic importance from the event type line, if present.
        importance = 10
        for line in prompt.splitlines():
            if line.startswith("current_event:"):
                event_type = line.split(":", 1)[1].strip()
                base = {
                    "CONFLICT": 70, "RECONCILIATION": 60, "ELECTION": 50,
                    "LAW_VIOLATION": 40, "ORG_FEAST": 30,
                }
                importance = base.get(event_type, 10)
                break
        return json.dumps({"importance": importance})

    def _dialogue(self, prompt: str) -> str:
        name = "NPC"
        for line in prompt.splitlines():
            if line.startswith("identity:"):
                name = line.split(":", 1)[1].strip() or "NPC"
                break
        return json.dumps({
            "reply": f"[stub] {name} nods and listens.",
            "intent": None,
            "confidence": 0.9,
        })

    def _summarize(self, prompt: str) -> str:
        lines = [ln for ln in prompt.splitlines() if ln.startswith("- ")]
        kinds: List[str] = []
        for ln in lines:
            kind = ln[2:].split(" ", 1)[0]
            if kind and kind not in kinds:
                kinds.append(kind)
        summary = "consolidated: " + ", ".join(kinds) if kinds else \
            "consolidated: misc"
        return json.dumps({"summary": summary})

    def _desire(self, prompt: str) -> str:
        # #60: the stub cannot interpret desires — it answers with the pure
        # keyword classifier over the desire_text line. This keeps llm-on(stub)
        # runs fully functional and deterministic (П2): the LLM seam runs, the
        # catalog decides. (Returning catalog_key=null here would surface
        # "unsupported" for EVERY desire, since the resolver does not
        # re-classify LLM-answered nulls.)
        from app.desire.desire import interpret_desire

        text = ""
        for line in prompt.splitlines():
            if line.startswith("desire_text:"):
                text = line.split(":", 1)[1].strip()
                break
        parsed = interpret_desire(text)
        if parsed.get("catalog_key") is None:
            return json.dumps({"catalog_key": None})
        return json.dumps({
            "catalog_key": parsed["catalog_key"],
            "confidence_note": "stub: каталог",
        })

    @staticmethod
    def _json_list_after(prompt: str, marker: str) -> List[str]:
        try:
            idx = prompt.index(marker)
        except ValueError:
            return []
        tail = prompt[idx + len(marker):].strip().splitlines()
        if not tail:
            return []
        try:
            data = json.loads(tail[0].strip())
        except (json.JSONDecodeError, IndexError):
            return []
        return data if isinstance(data, list) else []


class OllamaTransport:
    """OpenAI-compatible chat endpoint (Ollama /api/chat, format='json')."""

    def __init__(self, base_url: str, model: str, timeout_sec: int = 30):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_sec = timeout_sec

    def complete(
        self, prompt: str, schema_hint: str, *, max_chars: int | None = None,
    ) -> str:
        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system",
                 "content": f"Reply with strict JSON matching: {schema_hint}"},
                {"role": "user", "content": prompt},
            ],
            "format": "json",
            "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/chat", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body.get("message", {}).get("content")
        if not isinstance(content, str) or not content:
            raise ValueError("ollama: empty response content")
        # 020 wave 4 (issue #316): optional bounded read — a runaway model
        # response is rejected before parsing. Default None keeps every
        # existing caller byte-identical (no bound).
        if max_chars is not None and len(content) > max_chars:
            raise ValueError(
                f"ollama: response exceeds {max_chars} chars")
        return content


class OpenAITransport:
    """OpenAI-compatible /chat/completions endpoint (Bearer auth).

    The bearer token is read at call time from the env var named by
    ``bearer_env`` — the value never lives in config or code.
    """

    def __init__(self, base_url: str, model: str, timeout_sec: int = 30,
                 bearer_env: str = "LIFESIM_LLM_API_KEY"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_sec = timeout_sec
        self.bearer_env = bearer_env

    def complete(
        self, prompt: str, schema_hint: str, *, max_chars: int | None = None,
    ) -> str:
        bearer = os.environ.get(self.bearer_env, "")
        if not bearer:
            raise ValueError(
                f"openai: missing API key env var {self.bearer_env}")
        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system",
                 "content": f"Reply with strict JSON matching: {schema_hint}"},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {bearer}"},
            method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        choices = body.get("choices")
        content = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
        if not isinstance(content, str) or not content:
            raise ValueError("openai: empty response content")
        if max_chars is not None and len(content) > max_chars:
            raise ValueError(
                f"openai: response exceeds {max_chars} chars")
        return content


def llm_config_fingerprint(llm_config) -> str:
    """#531 D4: opaque server-side profile fingerprint for diagnostics and
    advice invalidation. Covers transport/base_url/model/timeout and the
    bearer env-var NAME only — never any credential value."""
    raw = json.dumps({
        "transport": getattr(llm_config, "transport", ""),
        "base_url": getattr(llm_config, "base_url", ""),
        "model_tier2": getattr(llm_config, "model_tier2", ""),
        "timeout_sec": getattr(llm_config, "timeout_sec", ""),
        "bearer_env": getattr(llm_config, "bearer_env", ""),
    }, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_transport(llm_config) -> LlmTransport:
    """Accepts the LlmConfig sub-object (settings.llm).

    Explicit dispatch: enabled+ollama -> Ollama chat endpoint (tier2),
    enabled+stub -> deterministic StubTransport, anything else enabled ->
    ValueError (LlmConfig validates transport, but model_construct bypasses
    it), disabled -> StubTransport (no network).
    """
    if llm_config.enabled and llm_config.transport == "ollama":
        return OllamaTransport(
            llm_config.base_url, llm_config.model_tier2,
            llm_config.timeout_sec)
    if llm_config.enabled and llm_config.transport == "stub":
        # Explicit stub selection (spec 004-llm R12/R71-73): llm-on(stub)
        # runs are deterministic and network-free — never falls through
        # to the ollama branch above.
        return StubTransport()
    if llm_config.enabled and llm_config.transport == "openai":
        return OpenAITransport(
            llm_config.base_url, llm_config.model_tier2,
            llm_config.timeout_sec, llm_config.bearer_env)
    if llm_config.enabled:
        raise ValueError(
            f"unknown llm transport: {llm_config.transport}; "
            "valid values: stub, ollama, openai")
    return StubTransport()


# --- prompt context helpers (SPEC §54) -----------------------------------

def character_identity(session: Session, character_id: str) -> str:
    c = session.query(Character).filter_by(id=character_id).first()
    if c is None:
        return character_id
    return c.name if getattr(c, "name", None) else character_id


def org_balance(session: Session, world_id: str, organization_id: int) -> int:
    acc = session.query(Account).filter_by(
        world_id=world_id, owner_type="organization",
        owner_id=str(organization_id)).first()
    if acc is None:
        return 0
    return int(acc.balance)


def org_member_ids(session: Session, world_id: str,
                   organization_id: int) -> List[str]:
    return [
        m.character_id
        for m in session.query(OrganizationMember)
        .filter_by(organization_id=organization_id).all()
    ]


def alive_character_ids(session: Session, world_id: str) -> List[str]:
    return [
        c.id
        for c in session.query(Character).filter_by(world_id=world_id).all()
        if getattr(c, "alive", False)
    ]


def find_character(session: Session, world_id: str,
                   character_id: Optional[str]):
    if not character_id:
        return None
    return session.query(Character).filter_by(
        world_id=world_id, id=character_id).first()
