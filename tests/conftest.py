"""Shared fixtures: TCGdex and Claude network stand-ins plus test settings."""

from __future__ import annotations

import pytest

from netstubs import RUBRIC_PATH, TCGDEX_BASE, FakeClaude, FakeTCGdex


@pytest.fixture
def fake_tcgdex(monkeypatch):
    """Route every TCGdexClient built by ToolRuntime (agent and CLI) to the stub server.

    The real TCGdexClient and httpx.AsyncClient are used; only the transport is swapped.
    """
    from scalp_agent.agent import tools
    from scalp_agent.tcgdex import TCGdexClient

    fake = FakeTCGdex()

    def factory(*args, **kwargs):
        kwargs.setdefault("backoff_s", 0)
        kwargs.setdefault("max_backoff_s", 0)
        kwargs.setdefault("max_retries", 1)
        return TCGdexClient(*args, transport=fake.transport(), **kwargs)

    monkeypatch.setattr(tools, "TCGdexClient", factory)
    return fake


@pytest.fixture
def fake_claude():
    return FakeClaude()


@pytest.fixture
def net_settings(tmp_path):
    from scalp_agent.agent.settings import AgentSettings

    return AgentSettings(
        data_dir=tmp_path / "data",
        rubric_path=RUBRIC_PATH,
        tcgdex_base_url=TCGDEX_BASE,
        tcgdex_concurrency=4,
        max_tool_rounds=5,
    )
