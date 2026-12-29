"""Anthropic client construction and API key handling.

Only the Claude agent needs a key; TCGdex is keyless. The key is read from
ANTHROPIC_API_KEY (or passed in) and is never logged or written anywhere.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from scalp_agent.agent.settings import AgentConfigError, AgentSettings

API_KEY_ENV = "ANTHROPIC_API_KEY"


def resolve_api_key(api_key: str | None = None, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    key = (api_key if api_key is not None else env.get(API_KEY_ENV, "")).strip()
    if not key:
        raise AgentConfigError(
            f"{API_KEY_ENV} is not set. The Claude agent (`scalp agent`) needs an Anthropic API key; "
            "the TCGdex data and the plain `scalp score/override` commands do not. "
            f"Export it in your shell (export {API_KEY_ENV}=...) or keep it in a git-ignored .env "
            "file that you load yourself. Never put it in config/settings.toml."
        )
    return key


def create_anthropic_client(
    settings: AgentSettings,
    *,
    api_key: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Any:
    """Return an anthropic.Anthropic client configured from settings."""
    key = resolve_api_key(api_key, env)
    import anthropic  # imported here so the rest of the package works without the SDK

    return anthropic.Anthropic(
        api_key=key,
        timeout=settings.api_timeout_s,
        max_retries=settings.api_max_retries,
    )
