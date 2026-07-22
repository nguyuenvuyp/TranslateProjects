from __future__ import annotations

from types import SimpleNamespace

import pytest

from book_translator.config import Settings
from book_translator.llm import VertexExpressClient
from book_translator.models import BookProfile


class _Models:
    def __init__(self, responses: list[object]):
        self.responses = responses
        self.models_used: list[str] = []

    def generate_content(self, *, model: str, **_kwargs):
        self.models_used.append(model)
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _settings() -> Settings:
    return Settings(
        api_key="test-only",
        model="primary-model",
        fallback_model="fallback-model",
        source_language="English",
        target_language="Vietnamese",
        max_segment_chars=1000,
    )


def _client(monkeypatch: pytest.MonkeyPatch, responses: list[object]):
    models = _Models(responses)
    monkeypatch.setattr(
        "book_translator.llm.genai.Client",
        lambda **_kwargs: SimpleNamespace(models=models),
    )
    return VertexExpressClient(_settings()), models


def test_transient_failure_switches_the_next_harness_attempt_to_fallback(monkeypatch):
    client, models = _client(
        monkeypatch,
        [
            TimeoutError("provider timeout"),
            SimpleNamespace(
                text=(
                    '{"title_guess":"Test","source_language":"English",'
                    '"domain":"test","audience":"reader","tone":"neutral",'
                    '"summary":"demo","style_rules":[],"preserve_terms":[]}'
                ),
                usage_metadata=None,
            ),
        ],
    )

    with pytest.raises(TimeoutError):
        client.generate_structured(
            system_instruction="test",
            prompt="test",
            schema=BookProfile,
        )

    result = client.generate_structured(
        system_instruction="test",
        prompt="test",
        schema=BookProfile,
    )

    assert result.domain == "test"
    assert models.models_used == ["primary-model", "fallback-model"]
    assert client.usage_summary()["failovers"] == 1


def test_empty_provider_response_is_eligible_for_failover(monkeypatch):
    client, _models = _client(monkeypatch, [SimpleNamespace(text="", usage_metadata=None)])

    with pytest.raises(RuntimeError, match="empty response"):
        client.generate_structured(
            system_instruction="test",
            prompt="test",
            schema=BookProfile,
        )

    summary = client.usage_summary()
    assert summary["active_model"] == "fallback-model"
    assert summary["failovers"] == 1


def test_permanent_validation_error_does_not_switch_provider_model(monkeypatch):
    client, _models = _client(monkeypatch, [ValueError("bad request")])

    with pytest.raises(ValueError):
        client.generate_structured(
            system_instruction="test",
            prompt="test",
            schema=BookProfile,
        )

    assert client.usage_summary()["active_model"] == "primary-model"
