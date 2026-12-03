"""Tests for per-agent thinking configuration."""

import pytest
from google.adk.agents import LlmAgent
from google.genai import types

from company_health_analyst.app_utils.config import (
    AGENT_THINKING_DEFAULTS,
    THINKING_COORDINATOR,
    THINKING_EDITOR,
    THINKING_EXTRACTOR,
    THINKING_SYNTHESIZER,
)
from company_health_analyst.app_utils.thinking import (
    THINKING_LEVEL_OVERRIDE_ENV,
    parse_thinking_level,
    resolve_thinking_level,
    thinking_config,
)
from company_health_analyst.graph import root_agent
from company_health_analyst.subagents import (
    brief_editor,
    brief_extractor,
    report_synthesizer_agent,
)

LOW = types.ThinkingLevel.LOW


def test_thinking_config_none_preserves_model_default() -> None:
    """None means 'do not send a thinking config', so the model default applies."""
    assert thinking_config(None) is None


def test_thinking_config_wraps_the_level() -> None:
    """A level is sent as GenerateContentConfig.thinking_config.thinking_level."""
    config = thinking_config(LOW)
    assert config is not None
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_level == LOW


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("low", LOW),
        (" HIGH ", types.ThinkingLevel.HIGH),
        ("medium", types.ThinkingLevel.MEDIUM),
        ("default", None),
        ("none", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_thinking_level(raw: str | None, expected: types.ThinkingLevel | None) -> None:
    """Levels are case-insensitive; blank and 'default' mean model default."""
    assert parse_thinking_level(raw) == expected


def test_parse_thinking_level_rejects_unknown_values() -> None:
    """A typo fails loudly at import instead of silently changing behaviour."""
    with pytest.raises(ValueError, match="THINKING"):
        parse_thinking_level("turbo")


def test_resolve_uses_default_when_unset() -> None:
    assert resolve_thinking_level("THINKING_EDITOR", LOW, env={}) == LOW
    assert resolve_thinking_level("THINKING_EXTRACTOR", None, env={}) is None


def test_resolve_honours_per_agent_env() -> None:
    env = {"THINKING_EDITOR": "high", "THINKING_EXTRACTOR": "low"}
    assert resolve_thinking_level("THINKING_EDITOR", LOW, env=env) == types.ThinkingLevel.HIGH
    assert resolve_thinking_level("THINKING_EXTRACTOR", None, env=env) == LOW


def test_resolve_override_applies_uniformly() -> None:
    """THINKING_LEVEL_OVERRIDE beats both defaults and per-agent values (benchmarking)."""
    env = {THINKING_LEVEL_OVERRIDE_ENV: "medium", "THINKING_EDITOR": "high"}
    for name, default in AGENT_THINKING_DEFAULTS.items():
        assert resolve_thinking_level(name, default, env=env) == types.ThinkingLevel.MEDIUM


def test_per_agent_defaults() -> None:
    """Coordinator, editor and synthesizer think LOW; the extractor keeps the model default."""
    assert AGENT_THINKING_DEFAULTS == {
        "THINKING_COORDINATOR": LOW,
        "THINKING_EXTRACTOR": None,
        "THINKING_EDITOR": LOW,
        "THINKING_SYNTHESIZER": LOW,
    }


def _level(agent: LlmAgent) -> types.ThinkingLevel | None:
    """Returns the thinking level an agent sends, or None when it sends no thinking config."""
    config = agent.generate_content_config
    if config is None or config.thinking_config is None:
        return None
    return config.thinking_config.thinking_level


def test_agents_are_wired_to_their_own_level() -> None:
    """Each agent's generate_content_config comes from its own resolved level."""
    assert _level(root_agent) == THINKING_COORDINATOR
    assert _level(brief_extractor) == THINKING_EXTRACTOR
    assert _level(brief_editor) == THINKING_EDITOR
    assert _level(report_synthesizer_agent) == THINKING_SYNTHESIZER
