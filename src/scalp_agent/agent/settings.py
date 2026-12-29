"""Agent settings: config/settings.toml with environment overrides."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scalp_agent.tcgdex.client import DEFAULT_BASE_URL

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_SETTINGS_PATH = Path("config/settings.toml")


class AgentConfigError(RuntimeError):
    """Missing or invalid agent configuration (settings file, env vars, API key)."""


@dataclass(frozen=True)
class AgentSettings:
    model: str = DEFAULT_MODEL
    max_tokens: int = 4096
    max_tool_rounds: int = 20
    confirm_overrides: bool = True
    api_timeout_s: float = 120.0
    api_max_retries: int = 2
    tool_result_max_chars: int = 60_000
    score_set_top_n: int = 10
    data_dir: Path = field(default_factory=lambda: Path("data"))
    rubric_path: Path = field(default_factory=lambda: Path("config/scalpability_rubric.toml"))
    tcgdex_base_url: str = DEFAULT_BASE_URL
    tcgdex_concurrency: int = 8
    tcgdex_timeout_s: float = 15.0

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise AgentConfigError("agent.model must not be empty")
        if self.max_tokens < 1:
            raise AgentConfigError("agent.max_tokens must be >= 1")
        if self.max_tool_rounds < 1:
            raise AgentConfigError("agent.max_tool_rounds must be >= 1")
        if self.tcgdex_concurrency < 1:
            raise AgentConfigError("tcgdex.concurrency must be >= 1")
        if self.score_set_top_n < 1:
            raise AgentConfigError("agent.score_set_top_n must be >= 1")
        if self.tool_result_max_chars < 1000:
            raise AgentConfigError("agent.tool_result_max_chars must be >= 1000")

    @classmethod
    def load(cls, path: str | Path | None = None, env: Mapping[str, str] | None = None) -> "AgentSettings":
        """Read settings.toml (if present) and apply environment overrides.

        A missing default file is fine (built-in defaults are used); a missing
        file that was asked for explicitly is an error.
        """
        env = os.environ if env is None else env
        explicit = path is not None or bool(env.get("SCALP_SETTINGS"))
        p = Path(path) if path is not None else Path(env.get("SCALP_SETTINGS") or DEFAULT_SETTINGS_PATH)

        data: dict[str, Any] = {}
        if p.is_file():
            try:
                with p.open("rb") as fh:
                    data = tomllib.load(fh)
            except tomllib.TOMLDecodeError as exc:
                raise AgentConfigError(f"{p}: invalid TOML: {exc}") from exc
        elif explicit:
            raise AgentConfigError(f"settings file not found: {p}")

        tcg = data.get("tcgdex", {}) or {}
        paths = data.get("paths", {}) or {}
        agent = data.get("agent", {}) or {}
        defaults = cls()

        def pick(section: Mapping[str, Any], key: str, default: Any, conv: Callable[[Any], Any],
                 env_key: str | None = None) -> Any:
            raw: Any = section.get(key, default)
            source = f"{p}:{key}"
            if env_key and env.get(env_key):
                raw, source = env[env_key], env_key
            try:
                return conv(raw)
            except (TypeError, ValueError) as exc:
                raise AgentConfigError(f"invalid value for {source}: {raw!r}") from exc

        def to_bool(v: Any) -> bool:
            if isinstance(v, bool):
                return v
            s = str(v).strip().lower()
            if s in {"1", "true", "yes", "on"}:
                return True
            if s in {"0", "false", "no", "off"}:
                return False
            raise ValueError(v)

        return cls(
            model=pick(agent, "model", defaults.model, lambda v: str(v).strip(), "SCALP_MODEL"),
            max_tokens=pick(agent, "max_tokens", defaults.max_tokens, int),
            max_tool_rounds=pick(agent, "max_tool_rounds", defaults.max_tool_rounds, int),
            confirm_overrides=pick(agent, "confirm_overrides", defaults.confirm_overrides, to_bool),
            api_timeout_s=pick(agent, "api_timeout_s", defaults.api_timeout_s, float),
            api_max_retries=pick(agent, "api_max_retries", defaults.api_max_retries, int),
            tool_result_max_chars=pick(agent, "tool_result_max_chars", defaults.tool_result_max_chars, int),
            score_set_top_n=pick(agent, "score_set_top_n", defaults.score_set_top_n, int),
            data_dir=pick(paths, "data_dir", defaults.data_dir, Path, "SCALP_DATA_DIR"),
            rubric_path=pick(paths, "rubric", defaults.rubric_path, Path, "SCALP_RUBRIC"),
            tcgdex_base_url=pick(tcg, "base_url", defaults.tcgdex_base_url, str, "TCGDEX_BASE_URL"),
            tcgdex_concurrency=pick(tcg, "concurrency", defaults.tcgdex_concurrency, int, "TCGDEX_CONCURRENCY"),
            tcgdex_timeout_s=pick(tcg, "timeout_s", defaults.tcgdex_timeout_s, float),
        )
