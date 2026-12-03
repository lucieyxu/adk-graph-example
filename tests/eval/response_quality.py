"""Local LLM-as-judge for `custom_response_quality` (see eval_config.yaml).

The judge model defaults to ``gemini-3.8-flash`` and can be overridden with the
``EVAL_JUDGE_MODEL`` environment variable without editing this file.
"""

import logging
import os
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_JUDGE_MODEL = "gemini-3.8-flash"
JUDGE_MODEL_ENV = "EVAL_JUDGE_MODEL"


class _Verdict(BaseModel):
    score: int  # 1-5
    explanation: str


def judge_model() -> str:
    """Returns the judge model: ``EVAL_JUDGE_MODEL`` if set, else the default flash model."""
    return os.getenv(JUDGE_MODEL_ENV, DEFAULT_JUDGE_MODEL)


def _parse_verdict(response: types.GenerateContentResponse) -> _Verdict | None:
    if isinstance(response.parsed, _Verdict):
        return response.parsed
    if not response.text:
        return None
    try:
        return _Verdict.model_validate_json(response.text)
    except ValidationError:
        logger.warning("Judge returned an unparseable verdict: %.200s", response.text)
        return None


def evaluate(instance: dict[str, Any]) -> dict[str, Any]:
    """Grades one eval instance's final response on a 1-5 scale.

    Args:
        instance: The eval instance with ``prompt``, ``response``, optional ``reference``
            (ground-truth answer) and ``agent_data`` (full agent trace).

    Returns:
        ``{"score": int, "explanation": str}``; score 0 when the judge gave no usable verdict.
    """
    reference = instance.get("reference")
    rubric = (
        "Grade the agent's final response on a 1-5 scale (1 poor, 5 excellent) for "
        "accuracy, relevance, and clarity."
    )
    if reference:
        rubric += (
            " The response should agree with the expected answer below; penalize "
            "factual disagreement with it."
        )
    prompt = (
        f"You are an expert QA evaluator for an enterprise AI assistant. {rubric}\n"
        f"User Prompt: {instance.get('prompt', '')}\n"
        f"Final Response: {instance.get('response', '')}\n"
    )
    if reference:
        prompt += f"Expected Answer (ground truth): {reference}\n"
    prompt += f"Full Agent Trace: {instance.get('agent_data', '')}\n"

    client = genai.Client()  # Agent Platform (ADC) or AI Studio (GEMINI_API_KEY)
    response = client.models.generate_content(
        model=judge_model(),
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0,  # deterministic grading
            response_mime_type="application/json",
            response_schema=_Verdict,  # guaranteed schema-valid JSON
        ),
    )
    verdict = _parse_verdict(response)
    if verdict is None:  # model returned nothing usable
        return {"score": 0, "explanation": response.text or ""}
    return {"score": max(1, min(5, verdict.score)), "explanation": verdict.explanation}
