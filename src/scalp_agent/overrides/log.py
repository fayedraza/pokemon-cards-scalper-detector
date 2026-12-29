"""Append-only JSONL override log: data/overrides/{set_id}.jsonl.

One JSON object per line, UTF-8, never rewritten. Overrides are keyed by set
and card (not batch) so they survive re-fetching and re-scoring a set.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from scalp_agent.storage import validate_set_id

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SCORE_MIN = 0
SCORE_MAX = 100
MIN_REASON_LEN = 3
MAX_REASON_LEN = 1000

ReasonCode = Literal["overprinted", "restockable_promo", "low_demand", "high_demand", "other"]
REASON_CODES: tuple[str, ...] = get_args(ReasonCode)
Action = Literal["override", "revert"]
Source = Literal["cli", "agent"]


class OverrideLogError(RuntimeError):
    """The log file is damaged in a way that must not be silently ignored."""


class OverrideEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = SCHEMA_VERSION
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    action: Action
    set_id: str
    card_id: str
    card_name: str
    batch_id: str
    rubric_version: str
    rubric_hash: str
    rubric_score: int
    previous_effective_score: int
    override_score: int | None = Field(default=None, ge=SCORE_MIN, le=SCORE_MAX)
    reason_code: ReasonCode | None = None
    reason: str
    source: Source
    stats_before: dict[str, Any]
    stats_after: dict[str, Any]

    @field_validator("override_score", mode="before")
    @classmethod
    def _no_bool_score(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("override score must be an integer, not a boolean")
        return v

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, v: str) -> str:
        text = v.strip()
        if len(text) < MIN_REASON_LEN:
            raise ValueError(f"reason must be at least {MIN_REASON_LEN} characters")
        if len(text) > MAX_REASON_LEN:
            raise ValueError(f"reason must be at most {MAX_REASON_LEN} characters")
        return text

    @field_validator("timestamp")
    @classmethod
    def _aware_utc(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _check_action(self) -> "OverrideEvent":
        validate_set_id(self.set_id)
        if self.action == "override":
            if self.override_score is None:
                raise ValueError("an override needs an override score")
            if self.reason_code is None:
                raise ValueError(f"an override needs a reason code ({', '.join(REASON_CODES)})")
        elif self.override_score is not None:
            raise ValueError("a revert must not carry an override score")
        return self


class OverrideStore:
    """Reads and appends override events under {data_dir}/overrides/."""

    def __init__(self, data_dir: str | Path) -> None:
        self.root = Path(data_dir) / "overrides"

    def path_for(self, set_id: str) -> Path:
        return self.root / f"{validate_set_id(set_id)}.jsonl"

    # ---- write -------------------------------------------------------------
    def append(self, event: OverrideEvent) -> Path:
        path = self.path_for(event.set_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = self._repair_prefix(path)
        line = event.model_dump_json() + "\n"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + line)
            fh.flush()
            os.fsync(fh.fileno())
        return path

    @staticmethod
    def _repair_prefix(path: Path) -> str:
        """Handle a log whose last line has no trailing newline.

        A valid unterminated last event just gets its newline. An invalid one
        (a write cut off mid-line) is refused: appending after it would turn it
        into a corrupt middle line that blocks every later read.
        """
        if not path.exists() or path.stat().st_size == 0:
            return ""
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) == b"\n":
                return ""
        tail = path.read_bytes().rsplit(b"\n", 1)[-1]
        try:
            OverrideEvent.model_validate(json.loads(tail.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
            raise OverrideLogError(
                f"{path} ends with an incomplete line (probably an interrupted write). "
                "Remove that last line, then retry the override."
            ) from exc
        return "\n"

    # ---- read --------------------------------------------------------------
    def read(self, set_id: str, card_id: str | None = None) -> list[OverrideEvent]:
        """All events for a set in file order (optionally one card's)."""
        path = self.path_for(set_id)
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").split("\n")
        events: list[OverrideEvent] = []
        for lineno, raw in enumerate(lines, start=1):
            if not raw.strip():
                continue
            unterminated_tail = lineno == len(lines)
            try:
                event = OverrideEvent.model_validate(json.loads(raw))
            except (json.JSONDecodeError, ValidationError) as exc:
                if unterminated_tail:
                    logger.warning("%s:%d: skipping incomplete last line", path, lineno)
                    continue
                raise OverrideLogError(f"{path}:{lineno}: unreadable override event: {exc}") from exc
            if event.set_id != set_id:
                raise OverrideLogError(
                    f"{path}:{lineno}: event for set {event.set_id!r} found in log for {set_id!r}"
                )
            events.append(event)
        if card_id is not None:
            events = [e for e in events if e.card_id == card_id]
        return events
