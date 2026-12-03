"""Unit tests for the local LLM-as-judge used by the response-quality eval metric."""

from typing import Any

import pytest
from google import genai

from tests.eval import response_quality


class _FakeModels:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self._calls = calls

    def generate_content(self, **kwargs: Any) -> Any:
        self._calls.append(kwargs)
        return genai.types.GenerateContentResponse(
            candidates=[
                genai.types.Candidate(
                    content=genai.types.Content(
                        role="model",
                        parts=[genai.types.Part(text='{"score": 7, "explanation": "ok"}')],
                    )
                )
            ]
        )


@pytest.fixture
def judge_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replaces the genai client with a fake that records judge requests."""
    calls: list[dict[str, Any]] = []

    class _FakeClient:
        def __init__(self, **_: Any) -> None:
            self.models = _FakeModels(calls)

    monkeypatch.setattr(response_quality.genai, "Client", _FakeClient)
    return calls


def test_judge_model_defaults_to_flash(
    monkeypatch: pytest.MonkeyPatch, judge_calls: list[dict[str, Any]]
) -> None:
    monkeypatch.delenv("EVAL_JUDGE_MODEL", raising=False)

    verdict = response_quality.evaluate({"prompt": "p", "response": "r"})

    assert judge_calls[0]["model"] == "gemini-3.8-flash"
    assert verdict == {"score": 5, "explanation": "ok"}


def test_judge_model_is_overridable_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, judge_calls: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("EVAL_JUDGE_MODEL", "custom-judge-model")

    response_quality.evaluate({"prompt": "p", "response": "r", "reference": "x"})

    assert judge_calls[0]["model"] == "custom-judge-model"
    assert "Expected Answer (ground truth): x" in judge_calls[0]["contents"]
