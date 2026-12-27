"""OpenAI-compatible LLM transport (owner gateway qwen4-35b-a3b).

Contract under test:
- OpenAITransport POSTs {base_url}/chat/completions with the same
  system/user message construction as OllamaTransport plus
  response_format {"type": "json_object"} and an Authorization: Bearer
  header whose value is read at call time from the env var NAME
  (bearer_env) — the key never lives in config or code.
- Parses choices[0].message.content; empty content raises ValueError
  ("openai: empty response content"); max_chars bound mirrors ollama.
- Missing/empty env var raises ValueError (no silent fallback).
- build_transport dispatches enabled+openai -> OpenAITransport, keeps
  stub/ollama pins unchanged; LlmConfig accepts "openai" and rejects
  bogus transports.
"""
import json
import urllib.error
import urllib.request

import pytest
from pydantic import ValidationError

from app.ai.transports import (
    OllamaTransport,
    OpenAITransport,
    StubTransport,
    build_transport,
)
from app.config.config import LlmConfig, load_config

ENV_NAME = "LIFESIM_TEST_OPENAI_KEY"
ENV_VALUE = "unit-test-token"


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def _capture_complete(monkeypatch, content, captured=None):
    body = json.dumps(
        {"choices": [{"message": {"content": content}}]}).encode()
    captured = captured if captured is not None else {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["payload"] = json.loads(req.data.decode())
        captured["headers"] = {
            k.lower(): v for k, v in req.header_items()
        }
        captured["timeout"] = timeout
        return _FakeResp(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


class TestOpenAITransportContract:
    def test_success_parses_choices_content(self, monkeypatch):
        monkeypatch.setenv(ENV_NAME, ENV_VALUE)
        captured = _capture_complete(
            monkeypatch, json.dumps({"reply": "ok"}))

        transport = OpenAITransport(
            "https://llm.example/v1/", "qwen4-35b-a3b",
            timeout_sec=7, bearer_env=ENV_NAME)
        out = transport.complete("hello", "dialogue")

        assert json.loads(out) == {"reply": "ok"}
        assert captured["url"] == "https://llm.example/v1/chat/completions"
        assert captured["method"] == "POST"
        assert captured["timeout"] == 7
        payload = captured["payload"]
        assert payload["model"] == "qwen4-35b-a3b"
        assert payload["stream"] is False
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["messages"] == [
            {"role": "system",
             "content": "Reply with strict JSON matching: dialogue"},
            {"role": "user", "content": "hello"},
        ]
        assert captured["headers"]["authorization"] == f"Bearer {ENV_VALUE}"
        assert captured["headers"]["content-type"] == "application/json"

    def test_missing_env_key_raises_with_env_var_name(self, monkeypatch):
        monkeypatch.delenv(ENV_NAME, raising=False)
        calls = []

        def fail_urlopen(req, timeout=None):  # pragma: no cover
            calls.append(req)
            raise AssertionError("no network call without an API key")

        monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
        transport = OpenAITransport(
            "https://llm.example/v1", "m", bearer_env=ENV_NAME)
        with pytest.raises(ValueError) as exc:
            transport.complete("p", "dialogue")
        assert ENV_NAME in str(exc.value)
        assert calls == []

    def test_empty_env_key_raises_with_env_var_name(self, monkeypatch):
        monkeypatch.setenv(ENV_NAME, "")
        transport = OpenAITransport(
            "https://llm.example/v1", "m", bearer_env=ENV_NAME)
        with pytest.raises(ValueError) as exc:
            transport.complete("p", "dialogue")
        assert ENV_NAME in str(exc.value)

    def test_http_error_propagates(self, monkeypatch):
        monkeypatch.setenv(ENV_NAME, ENV_VALUE)

        def fail_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 500, "Internal Server Error", {}, None)

        monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
        transport = OpenAITransport(
            "https://llm.example/v1", "m", bearer_env=ENV_NAME)
        with pytest.raises(urllib.error.HTTPError) as exc:
            transport.complete("p", "dialogue")
        assert exc.value.code == 500

    @pytest.mark.parametrize("body", [
        {"choices": [{"message": {"content": ""}}]},
        {"choices": [{"message": {"content": None}}]},
        {"choices": [{"message": {}}]},
        {"choices": []},
        {},
    ])
    def test_empty_or_missing_content_raises(self, monkeypatch, body):
        monkeypatch.setenv(ENV_NAME, ENV_VALUE)
        raw = json.dumps(body).encode()

        def fake_urlopen(req, timeout=None):
            return _FakeResp(raw)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        transport = OpenAITransport(
            "https://llm.example/v1", "m", bearer_env=ENV_NAME)
        with pytest.raises(ValueError) as exc:
            transport.complete("p", "dialogue")
        assert "empty response content" in str(exc.value)

    def test_max_chars_bound_enforced(self, monkeypatch):
        monkeypatch.setenv(ENV_NAME, ENV_VALUE)
        _capture_complete(monkeypatch, "1234567890")
        transport = OpenAITransport(
            "https://llm.example/v1", "m", bearer_env=ENV_NAME)
        with pytest.raises(ValueError) as exc:
            transport.complete("p", "dialogue", max_chars=5)
        assert "exceeds 5 chars" in str(exc.value)
        assert transport.complete(
            "p", "dialogue", max_chars=10) == "1234567890"


class TestOpenAIWiring:
    def test_factory_dispatch_selects_openai_transport(self):
        settings = LlmConfig(
            enabled=True, transport="openai",
            base_url="https://llm.example/v1",
            model_tier2="qwen4-35b-a3b", timeout_sec=7,
            bearer_env="CUSTOM_KEY")
        transport = build_transport(settings)
        assert isinstance(transport, OpenAITransport)
        assert transport.base_url == "https://llm.example/v1"
        assert transport.model == "qwen4-35b-a3b"
        assert transport.timeout_sec == 7
        assert transport.bearer_env == "CUSTOM_KEY"

    def test_stub_and_ollama_dispatch_unchanged(self):
        assert isinstance(
            build_transport(LlmConfig()), StubTransport)
        assert isinstance(
            build_transport(LlmConfig(enabled=True, transport="stub")),
            StubTransport)
        assert isinstance(
            build_transport(LlmConfig(enabled=True, transport="ollama")),
            OllamaTransport)
        # disabled+openai still hits the disabled gate (no network).
        assert isinstance(
            build_transport(LlmConfig(enabled=False, transport="openai")),
            StubTransport)

    def test_config_validation_accepts_openai(self):
        cfg = LlmConfig(transport="openai")
        assert cfg.transport == "openai"
        assert cfg.bearer_env == "LIFESIM_LLM_API_KEY"

    @pytest.mark.parametrize("bad", ["bogus", "openai-compatible", ""])
    def test_config_validation_rejects_bogus_transport(self, bad):
        with pytest.raises(ValidationError) as exc:
            LlmConfig(transport=bad)
        msg = str(exc.value)
        assert "stub" in msg and "ollama" in msg and "openai" in msg

    def test_yaml_configs_wire_owner_gateway(self):
        default = load_config("config/default.yaml")
        assert default.llm.transport == "openai"
        assert default.llm.base_url == "https://llm.mostdef.ru/v1"
        assert default.llm.model_tier1 == "qwen4-35b-a3b"
        assert default.llm.model_tier2 == "qwen4-35b-a3b"
        assert default.llm.bearer_env == "LIFESIM_LLM_API_KEY"
        assert default.llm.enabled is False

        prod = load_config("config/production.yaml")
        assert prod.llm.transport == "openai"
        assert prod.llm.base_url == "https://llm.mostdef.ru/v1"
        assert prod.llm.model_tier1 == "qwen4-35b-a3b"
        assert prod.llm.model_tier2 == "qwen4-35b-a3b"
        assert prod.llm.bearer_env == "LIFESIM_LLM_API_KEY"
