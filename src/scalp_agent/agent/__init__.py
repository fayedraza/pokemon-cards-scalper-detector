"""Claude tool-calling agent: fetch, score and override tools plus the conversation loop."""

from scalp_agent.agent.loop import AgentSession, TurnResult, run_interactive
from scalp_agent.agent.model_client import AgentConfigError, create_anthropic_client
from scalp_agent.agent.settings import AgentSettings
from scalp_agent.agent.tools import TOOL_DEFINITIONS, ToolError, ToolRuntime

__all__ = [
    "TOOL_DEFINITIONS",
    "AgentConfigError",
    "AgentSession",
    "AgentSettings",
    "ToolError",
    "ToolRuntime",
    "TurnResult",
    "create_anthropic_client",
    "run_interactive",
]
