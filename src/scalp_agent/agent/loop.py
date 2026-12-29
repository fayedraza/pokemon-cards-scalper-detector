"""Claude Messages API tool-calling loop and the interactive override conversation.

Request parameters are limited to model, max_tokens, system, tools and messages:
no temperature/top_p/top_k and no forced tool_choice.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from scalp_agent.agent.model_client import create_anthropic_client
from scalp_agent.agent.prompts import SYSTEM_PROMPT
from scalp_agent.agent.settings import AgentConfigError, AgentSettings
from scalp_agent.agent.tools import TOOL_DEFINITIONS, ToolError, ToolRuntime

logger = logging.getLogger(__name__)

ToolExecutor = Callable[[str, dict[str, Any]], Any]
ConfirmFn = Callable[[str], bool]
TextFn = Callable[[str], None]
ToolFn = Callable[[str, dict[str, Any]], None]

GUARDED_TOOLS = frozenset({"apply_override", "revert_override"})
ROUND_LIMIT_MESSAGE = (
    "Tool-round limit for this turn reached; this call was not run. Do not call more tools now. "
    "Summarise what you have and tell the owner what is left to do."
)
UNANSWERED_MESSAGE = "This call was not run (tool-round limit). Re-issue it if it is still needed."
_EDGE_CHARS = " \t\"'“”‘’.!?,;:"

# Any run of [A-Za-z0-9.-] that mixes letters and digits: set/card ids such as
# sv08.5, swsh7, mep-023, sv08.5-161. Their digits must not count as a stated score.
_ID_TOKEN = re.compile(
    r"[A-Za-z0-9.\-]*(?:[A-Za-z][A-Za-z0-9.\-]*\d|\d[A-Za-z0-9.\-]*[A-Za-z])[A-Za-z0-9.\-]*"
)


# --------------------------------------------------------------------------- owner-words guard

def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def reason_from_owner(reason: str, owner_texts: list[str]) -> bool:
    """True if the reason appears verbatim (case/whitespace-insensitive) in an owner message."""
    needle = _normalize(reason).strip(_EDGE_CHARS)
    if len(needle) < 3:
        return False
    return any(needle in _normalize(t) for t in owner_texts)


def score_from_owner(score: Any, owner_texts: list[str]) -> bool:
    """True if the owner typed this number as a standalone number (not inside an id)."""
    if isinstance(score, bool) or not isinstance(score, int):
        return False
    pattern = re.compile(rf"(?<!\d){score}(?!\d)")
    return any(pattern.search(_ID_TOKEN.sub(" ", t)) for t in owner_texts)


# --------------------------------------------------------------------------- session

@dataclass
class TurnResult:
    text: str
    tool_calls: list[str] = field(default_factory=list)
    stop_reason: str | None = None
    hit_round_limit: bool = False


def _block_to_param(block: Any) -> dict[str, Any]:
    """Convert an SDK content block (or a plain dict) into a request content block."""
    if isinstance(block, dict):
        return block
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    kind = getattr(block, "type", None)
    if kind == "text":
        return {"type": "text", "text": block.text}
    if kind == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    raise TypeError(f"unsupported content block {block!r}")


def _tool_result(tool_use_id: str, content: str, *, error: bool) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": error}


class AgentSession:
    """One conversation with Claude. Call send() once per owner message."""

    def __init__(
        self,
        client: Any,
        settings: AgentSettings,
        executor: ToolExecutor,
        *,
        tools: list[dict[str, Any]] | None = None,
        system: str = SYSTEM_PROMPT,
        confirm: ConfirmFn | None = None,
        on_text: TextFn | None = None,
        on_tool: ToolFn | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._executor = executor
        self._tools = tools if tools is not None else TOOL_DEFINITIONS
        self._system = system
        self._confirm = confirm
        self._on_text = on_text
        self._on_tool = on_tool
        self.messages: list[dict[str, Any]] = []
        self._owner_texts: list[str] = []
        self._dangling: list[str] = []  # tool_use ids from the last turn left unanswered

    @property
    def owner_texts(self) -> list[str]:
        return list(self._owner_texts)

    # ---- public ------------------------------------------------------------
    def send(self, text: str) -> TurnResult:
        text = text.strip()
        if not text:
            raise ValueError("empty message")

        saved = (copy.deepcopy(self.messages), list(self._dangling), list(self._owner_texts))
        content: list[dict[str, Any]] = [
            _tool_result(tid, UNANSWERED_MESSAGE, error=True) for tid in self._dangling
        ]
        content.append({"type": "text", "text": text})
        self._dangling = []
        self._owner_texts.append(text)
        self._append_user(content)

        texts: list[str] = []
        calls: list[str] = []
        rounds = 0
        limit_hit = False
        first_call = True
        stop_reason: str | None = None

        while True:
            try:
                response = self._client.messages.create(
                    model=self._settings.model,
                    max_tokens=self._settings.max_tokens,
                    system=self._system,
                    tools=self._tools,
                    messages=self.messages,
                )
            except Exception:
                if first_call:  # nothing happened yet: let the owner simply retry
                    self.messages, self._dangling, self._owner_texts = saved
                raise
            first_call = False
            stop_reason = getattr(response, "stop_reason", None)

            blocks = [_block_to_param(b) for b in (getattr(response, "content", None) or [])]
            if blocks:
                self.messages.append({"role": "assistant", "content": blocks})
            for b in blocks:
                if b.get("type") == "text" and b.get("text"):
                    texts.append(b["text"])
                    if self._on_text:
                        self._on_text(b["text"])

            tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
            if not tool_uses:
                if stop_reason == "pause_turn" and rounds < self._settings.max_tool_rounds:
                    rounds += 1
                    continue
                if stop_reason == "max_tokens":
                    texts.append("[reply cut off at max_tokens]")
                break

            if limit_hit:
                # Already told to stop; leave these for the next owner message.
                self._dangling = [b["id"] for b in tool_uses]
                break

            if rounds >= self._settings.max_tool_rounds:
                limit_hit = True
                results = [_tool_result(b["id"], ROUND_LIMIT_MESSAGE, error=True) for b in tool_uses]
            else:
                rounds += 1
                results = []
                for b in tool_uses:
                    calls.append(b.get("name", ""))
                    results.append(self._run_tool(b))
            self._append_user(results)

        return TurnResult(text="\n\n".join(texts), tool_calls=calls, stop_reason=stop_reason,
                          hit_round_limit=limit_hit)

    # ---- internals ---------------------------------------------------------
    def _append_user(self, content: list[dict[str, Any]]) -> None:
        if self.messages and self.messages[-1]["role"] == "user":
            self.messages[-1]["content"].extend(content)
        else:
            self.messages.append({"role": "user", "content": content})

    def _run_tool(self, block: dict[str, Any]) -> dict[str, Any]:
        tool_id = block["id"]
        name = block.get("name", "")
        args = block.get("input")
        if not isinstance(args, dict):
            return _tool_result(tool_id, "tool input must be a JSON object", error=True)
        if self._on_tool:
            self._on_tool(name, args)
        if name in GUARDED_TOOLS:
            problem = self._override_gate(name, args)
            if problem:
                return _tool_result(tool_id, problem, error=True)
        try:
            out = self._executor(name, args)
        except ToolError as exc:
            return _tool_result(tool_id, str(exc), error=True)
        except Exception as exc:  # never let one tool crash the conversation
            logger.exception("tool %s failed", name)
            return _tool_result(tool_id, f"internal error in {name}: {type(exc).__name__}: {exc}", error=True)
        return _tool_result(tool_id, self._encode(out), error=False)

    def _override_gate(self, name: str, args: dict[str, Any]) -> str | None:
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason_from_owner(reason, self._owner_texts):
            return (
                "Not logged: the reason must be the owner's own words from this conversation, quoted "
                "exactly. Ask the owner for their reason (or quote what they already wrote, word for "
                "word) and try again."
            )
        if name == "apply_override" and not score_from_owner(args.get("override_score"), self._owner_texts):
            return (
                "Not logged: the owner has not stated this score. Ask the owner which score (0-100) "
                "they want for this card."
            )
        if self._confirm is not None and self._settings.confirm_overrides:
            card = args.get("card_id", "?")
            if name == "apply_override":
                prompt = (f"Log override for {card}: score {args.get('override_score')} "
                          f"({args.get('reason_code')}), reason: {reason!r}?")
            else:
                prompt = f"Revert the override on {card}, reason: {reason!r}?"
            if not self._confirm(prompt):
                return ("Not logged: the owner declined at the confirmation prompt. Ask them what "
                        "they want to change.")
        return None

    def _encode(self, out: Any) -> str:
        text = json.dumps(out, ensure_ascii=False, default=str)
        limit = self._settings.tool_result_max_chars
        if len(text) > limit:
            return json.dumps({
                "truncated": True,
                "note": "Result too large; narrow the request (filters or a lower limit).",
                "partial": text[:limit],
            }, ensure_ascii=False)
        return text


# --------------------------------------------------------------------------- interactive REPL

def _ask_yes_no(prompt: str, input_fn: Callable[[str], str]) -> bool:
    try:
        answer = input_fn(f"{prompt} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def _short(args: dict[str, Any], limit: int = 120) -> str:
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def run_interactive(
    set_id: str | None = None,
    *,
    settings: AgentSettings | None = None,
    client: Any = None,
    runtime: ToolRuntime | None = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> int:
    """Interactive owner session. Returns a process exit code (0 ok, 2 config/auth problem)."""
    import anthropic

    try:
        settings = settings or AgentSettings.load()
        client = client or create_anthropic_client(settings)
    except AgentConfigError as exc:
        print_fn(f"error: {exc}")
        return 2
    runtime = runtime or ToolRuntime(settings, source="agent")

    session = AgentSession(
        client, settings, runtime.call,
        confirm=lambda prompt: _ask_yes_no(prompt, input_fn),
        on_text=lambda t: print_fn(f"\nagent> {t}\n"),
        on_tool=lambda n, a: print_fn(f"  [tool] {n} {_short(a)}"),
    )
    print_fn(f"Scalpability Risk agent (model {settings.model}). Type 'quit' to exit.")

    pending = f"Score set {set_id} and show me the chase-card hotspots." if set_id else None
    while True:
        if pending is None:
            try:
                pending = input_fn("you> ")
            except (EOFError, KeyboardInterrupt):
                print_fn("")
                return 0
        message, pending = pending.strip(), None
        if not message:
            continue
        if message.lower() in {"quit", "exit", ":q"}:
            return 0
        try:
            result = session.send(message)
        except KeyboardInterrupt:
            print_fn("\n(interrupted)")
            continue
        except anthropic.AuthenticationError:
            print_fn("error: Claude rejected the API key in ANTHROPIC_API_KEY.")
            return 2
        except anthropic.NotFoundError as exc:
            print_fn(f"error: model {settings.model!r} not found ({exc}). Set SCALP_MODEL or agent.model.")
            return 2
        except anthropic.RateLimitError as exc:
            print_fn(f"Claude rate limit hit ({exc}). Wait a moment and send your message again.")
            continue
        except anthropic.APIConnectionError as exc:
            print_fn(f"Could not reach the Claude API ({exc}). Check your connection and retry.")
            continue
        except anthropic.APIError as exc:
            print_fn(f"Claude API error: {exc}")
            continue
        if result.hit_round_limit:
            print_fn("  (tool-round limit reached for this message)")
