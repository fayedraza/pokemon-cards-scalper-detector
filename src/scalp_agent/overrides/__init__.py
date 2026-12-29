"""Owner overrides: append-only JSONL log + replay onto a scored batch."""

from scalp_agent.overrides.log import (
    REASON_CODES,
    OverrideEvent,
    OverrideLogError,
    OverrideStore,
)
from scalp_agent.overrides.apply import (
    InvalidOverrideError,
    NoActiveOverrideError,
    OverrideError,
    OverrideResult,
    ReplayResult,
    UnknownCardError,
    active_overrides,
    load_effective_batch,
    record_override,
    replay,
    revert_override,
)

__all__ = [
    "REASON_CODES",
    "InvalidOverrideError",
    "NoActiveOverrideError",
    "OverrideError",
    "OverrideEvent",
    "OverrideLogError",
    "OverrideResult",
    "OverrideStore",
    "ReplayResult",
    "UnknownCardError",
    "active_overrides",
    "load_effective_batch",
    "record_override",
    "replay",
    "revert_override",
]
