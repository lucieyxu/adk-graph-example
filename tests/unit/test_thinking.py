"""Tests for per-agent thinking configuration."""

from google.genai import types

from company_health_analyst.app_utils.config import (
    THINKING_COORDINATOR,
    THINKING_EDITOR,
    THINKING_EXTRACTOR,
    THINKING_SYNTHESIZER,
)
from company_health_analyst.graph import root_agent
from company_health_analyst.subagents import (
    brief_editor,
    brief_extractor,
    report_synthesizer_agent,
)

LOW = types.ThinkingLevel.LOW


def test_per_agent_thinking_levels() -> None:
    """Coordinator, editor and synthesizer think LOW; the extractor keeps the model default."""
    assert THINKING_COORDINATOR.thinking_level == LOW
    assert THINKING_EXTRACTOR.thinking_level is None
    assert THINKING_EDITOR.thinking_level == LOW
    assert THINKING_SYNTHESIZER.thinking_level == LOW


def test_agents_use_their_thinking_config() -> None:
    """Each agent sends exactly the ThinkingConfig object defined for it in settings."""
    expected = [
        (root_agent, THINKING_COORDINATOR),
        (brief_extractor, THINKING_EXTRACTOR),
        (brief_editor, THINKING_EDITOR),
        (report_synthesizer_agent, THINKING_SYNTHESIZER),
    ]
    for agent, thinking in expected:
        assert agent.generate_content_config is not None, agent.name
        assert agent.generate_content_config.thinking_config is thinking, agent.name
