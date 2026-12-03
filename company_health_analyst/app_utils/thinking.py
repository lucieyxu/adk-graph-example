"""Per-agent thinking configuration.

Each agent gets its own thinking level so cheap routing and editing turns stay fast while
multi-page extraction keeps the model's default reasoning budget. Levels are resolved from
the environment once at import time.
"""

from collections.abc import Mapping

from google.genai import types

THINKING_LEVEL_OVERRIDE_ENV = "THINKING_LEVEL_OVERRIDE"
"""When set, forces one level on every agent (uniform benchmarking across topologies)."""

_MODEL_DEFAULT_ALIASES = frozenset({"", "DEFAULT", "NONE", "MODEL_DEFAULT"})


def parse_thinking_level(raw: str | None) -> types.ThinkingLevel | None:
    """Parses a thinking level from an environment value.

    Args:
        raw: Case-insensitive level name (e.g. ``"low"``), or a blank/``"default"`` value.

    Returns:
        The ThinkingLevel, or None to keep the model's default thinking behaviour.

    Raises:
        ValueError: If the value is not a known ThinkingLevel.
    """
    if raw is None or raw.strip().upper() in _MODEL_DEFAULT_ALIASES:
        return None
    name = raw.strip().upper()
    # ThinkingLevel tolerates unknown values (forward compatibility), so check membership
    # explicitly: a typo must fail at import rather than silently reach the model.
    if name not in types.ThinkingLevel.__members__:
        allowed = ", ".join(types.ThinkingLevel.__members__)
        raise ValueError(
            f"Invalid THINKING_* level {raw!r}; expected one of {allowed} or 'default'."
        )
    return types.ThinkingLevel[name]


def resolve_thinking_level(
    name: str,
    default: types.ThinkingLevel | None,
    env: Mapping[str, str],
) -> types.ThinkingLevel | None:
    """Resolves one agent's thinking level.

    Precedence: ``THINKING_LEVEL_OVERRIDE`` > the agent's own variable > ``default``.

    Args:
        name: The agent's environment variable, e.g. ``"THINKING_EDITOR"``.
        default: Level used when neither variable is set (None = model default).
        env: Environment mapping to read from (usually ``os.environ``).

    Returns:
        The resolved ThinkingLevel, or None for the model default.
    """
    override = env.get(THINKING_LEVEL_OVERRIDE_ENV)
    if override is not None and override.strip():
        return parse_thinking_level(override)
    raw = env.get(name)
    if raw is None:
        return default
    return parse_thinking_level(raw)


def thinking_config(level: types.ThinkingLevel | None) -> types.GenerateContentConfig | None:
    """Builds an agent's ``generate_content_config`` for a thinking level.

    Args:
        level: The thinking level, or None to keep the model default.

    Returns:
        A GenerateContentConfig carrying only the thinking config, or None so no
        thinking config is sent and the model default applies.
    """
    if level is None:
        return None
    return types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level=level))
