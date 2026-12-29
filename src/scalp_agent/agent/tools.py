"""Claude tool definitions and their dispatch onto the deterministic modules.

Every number returned here comes from scoring/, stats.py and overrides/;
the model only orchestrates. The plain CLI uses the same runtime with
source="cli".
"""

from __future__ import annotations

import asyncio
import logging
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from scalp_agent.agent.settings import AgentSettings
from scalp_agent.batches import BatchNotFoundError, load_latest_batch, save_batch
from scalp_agent.models import BatchStats, CardScore
from scalp_agent.overrides import (
    OverrideError,
    OverrideLogError,
    OverrideStore,
    active_overrides,
    load_effective_batch,
    record_override,
    replay,
    revert_override,
)
from scalp_agent.overrides.apply import OverrideResult, ReplayResult
from scalp_agent.overrides.log import REASON_CODES, OverrideEvent, ReasonCode
from scalp_agent.scoring import Rubric, rubric_file_hash, score_batch
from scalp_agent.stats import EmptyBatchError
from scalp_agent.storage import validate_set_id
from scalp_agent.tcgdex import (
    CardCache,
    TCGdexClient,
    TCGdexError,
    TCGdexNotFound,
    TCGdexUnavailable,
)

logger = logging.getLogger(__name__)

FLAGGED_LIMIT = 25
MAX_EXTREME_IDS = 10
LIST_SETS_LIMIT = 50

Source = Literal["cli", "agent"]


class ToolError(Exception):
    """A tool failed in a way the model should see (sent back as is_error)."""


class RubricLoadError(RuntimeError):
    """The rubric file is missing, unreadable, not valid TOML or fails validation."""


# --------------------------------------------------------------------------- schemas

_SET_ID = {"type": "string", "description": "TCGdex set id, e.g. 'sv08.5', 'me02', 'mep'."}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_sets",
        "description": (
            "Search TCGdex sets by id or name to find the set id for score_set. Returns up to 50 "
            "sets with id, name and official/total card counts. TCG Pocket (digital) sets are "
            "excluded unless include_pocket is true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "Case-insensitive text matched against set id and name."},
                "include_pocket": {"type": "boolean", "description": "Include TCG Pocket sets. Default false."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "score_set",
        "description": (
            "Fetch every card of a set from TCGdex, score each card's Scalpability Risk (0-100) with "
            "the owner's rubric, save the batch, and apply the owner's logged overrides. Returns the "
            "batch lowest/highest/average, tier counts, the highest-risk cards, flagged cards, "
            "unknown rarity labels, failed lookups and warnings. Use get_card_scores for more cards "
            "or score breakdowns. Can take a while for large sets."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "set_id": _SET_ID,
                "refresh": {"type": "boolean", "description": "Bypass the local card cache. Default false."},
            },
            "required": ["set_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_card_scores",
        "description": (
            "Read scored cards from the latest saved batch of a set (overrides applied), sorted by "
            "effective score, highest first. Filter by card ids, score range, tier or flag. Each card "
            "includes its rubric score, override, effective score, flags and (by default) the "
            "component breakdown explaining the score. Also returns the current batch stats."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "set_id": _SET_ID,
                "card_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 50,
                             "description": "Only these card ids, e.g. ['sv08.5-161']."},
                "min_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "max_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "tier": {"type": "string", "description": "Rubric tier id, e.g. 'T5', 'promo', 'unknown'."},
                "flag": {"type": "string", "description": "e.g. 'restockable?', 'unknown_rarity', 'no_dexid_name_match'."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Default 20."},
                "include_components": {"type": "boolean", "description": "Include score breakdowns. Default true."},
            },
            "required": ["set_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_batch_stats",
        "description": (
            "Current lowest, highest and average effective scores of the latest saved batch of a set, "
            "with overrides applied. Does not re-fetch from TCGdex."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"set_id": _SET_ID},
            "required": ["set_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "apply_override",
        "description": (
            "Log the owner's override of one card's score, with their reason, then recalculate the "
            "batch lowest/highest/average. Only call this after the owner has stated both the new "
            "score and the reason in this conversation. The reason must be the owner's words, "
            "copied exactly. A later override on the same card replaces the earlier one."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "set_id": _SET_ID,
                "card_id": {"type": "string", "description": "Full card id, e.g. 'mep-023'."},
                "override_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "reason_code": {"type": "string", "enum": list(REASON_CODES)},
                "reason": {"type": "string", "description": "The owner's reason, verbatim."},
            },
            "required": ["set_id", "card_id", "override_score", "reason_code", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "revert_override",
        "description": (
            "Remove the active override on one card so its rubric score applies again, logging the "
            "owner's reason (verbatim), then recalculate the batch stats."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "set_id": _SET_ID,
                "card_id": {"type": "string"},
                "reason": {"type": "string", "description": "The owner's reason, verbatim."},
                "reason_code": {"type": "string", "enum": list(REASON_CODES)},
            },
            "required": ["set_id", "card_id", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_override_log",
        "description": "Override and revert history for a set (optionally one card), plus the currently active overrides.",
        "input_schema": {
            "type": "object",
            "properties": {
                "set_id": _SET_ID,
                "card_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Most recent events. Default 50."},
            },
            "required": ["set_id"],
            "additionalProperties": False,
        },
    },
]


# --------------------------------------------------------------------------- argument models

class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListSetsArgs(_Args):
    search: str | None = None
    include_pocket: bool = False


class ScoreSetArgs(_Args):
    set_id: str
    refresh: bool = False


class GetCardScoresArgs(_Args):
    set_id: str
    card_ids: list[str] | None = Field(default=None, max_length=50)
    min_score: StrictInt | None = Field(default=None, ge=0, le=100)
    max_score: StrictInt | None = Field(default=None, ge=0, le=100)
    tier: str | None = None
    flag: str | None = None
    limit: StrictInt = Field(default=20, ge=1, le=50)
    include_components: bool = True


class GetBatchStatsArgs(_Args):
    set_id: str


class ApplyOverrideArgs(_Args):
    set_id: str
    card_id: str
    override_score: StrictInt = Field(ge=0, le=100)
    reason_code: ReasonCode
    reason: str


class RevertOverrideArgs(_Args):
    set_id: str
    card_id: str
    reason: str
    reason_code: ReasonCode | None = None


class GetOverrideLogArgs(_Args):
    set_id: str
    card_id: str | None = None
    limit: StrictInt = Field(default=50, ge=1, le=100)


ARG_MODELS: dict[str, type[_Args]] = {
    "list_sets": ListSetsArgs,
    "score_set": ScoreSetArgs,
    "get_card_scores": GetCardScoresArgs,
    "get_batch_stats": GetBatchStatsArgs,
    "apply_override": ApplyOverrideArgs,
    "revert_override": RevertOverrideArgs,
    "get_override_log": GetOverrideLogArgs,
}


# --------------------------------------------------------------------------- views

def card_view(s: CardScore, *, components: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "card_id": s.card_id,
        "name": s.name,
        "number": s.local_id,
        "rarity": s.rarity,
        "tier": s.tier,
        "rubric_score": s.rubric_score,
        "override_score": s.override_score,
        "effective_score": s.effective_score,
        "flags": list(s.flags),
    }
    if s.override_reason:
        out["override_reason"] = s.override_reason
    if components:
        out["components"] = [{"key": c.key, "points": c.points, "detail": c.detail} for c in s.components]
    return out


def stats_view(stats: BatchStats, names: dict[str, str]) -> dict[str, Any]:
    def extreme(e: Any) -> dict[str, Any]:
        return {
            "score": e.score,
            "tied_count": len(e.card_ids),
            "cards": [{"card_id": cid, "name": names.get(cid)} for cid in e.card_ids[:MAX_EXTREME_IDS]],
        }

    return {
        "count": stats.count,
        "lowest": extreme(stats.lowest),
        "highest": extreme(stats.highest),
        "average": stats.average,
        "overridden_count": stats.overridden_count,
    }


def event_view(e: OverrideEvent) -> dict[str, Any]:
    return {
        "event_id": e.event_id,
        "timestamp": e.timestamp.isoformat(),
        "action": e.action,
        "card_id": e.card_id,
        "card_name": e.card_name,
        "rubric_score": e.rubric_score,
        "previous_effective_score": e.previous_effective_score,
        "override_score": e.override_score,
        "reason_code": e.reason_code,
        "reason": e.reason,
        "source": e.source,
    }


def _by_risk(scores: Iterable[CardScore]) -> list[CardScore]:
    return sorted(scores, key=lambda s: (-s.effective_score, s.card_id))


def _names(scores: Iterable[CardScore]) -> dict[str, str]:
    return {s.card_id: s.name for s in scores}


def _format_validation(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)


# --------------------------------------------------------------------------- runtime

class ToolRuntime:
    """Executes tool calls. `call(name, args)` returns a JSON-able dict or raises ToolError.

    `source` is recorded on every override/revert event: "agent" for Claude, "cli" for `scalp`.
    """

    def __init__(
        self,
        settings: AgentSettings,
        store: OverrideStore | None = None,
        *,
        source: Source = "agent",
    ) -> None:
        if source not in ("cli", "agent"):
            raise ValueError(f"invalid source {source!r}")
        self.settings = settings
        self.source: Source = source
        self.store = store or OverrideStore(settings.data_dir)
        self._handlers: dict[str, Callable[[Any], dict[str, Any]]] = {
            "list_sets": self._list_sets,
            "score_set": self._score_set,
            "get_card_scores": self._get_card_scores,
            "get_batch_stats": self._get_batch_stats,
            "apply_override": self._apply_override,
            "revert_override": self._revert_override,
            "get_override_log": self._get_override_log,
        }

    def call(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        handler = self._handlers.get(name)
        if handler is None:
            raise ToolError(f"unknown tool {name!r}; available: {', '.join(self._handlers)}")
        try:
            parsed = ARG_MODELS[name].model_validate(args or {})
        except ValidationError as exc:
            raise ToolError(f"invalid input for {name}: {_format_validation(exc)}") from exc
        try:
            return handler(parsed)
        except ToolError:
            raise
        except TCGdexNotFound as exc:
            raise ToolError(f"TCGdex has no such set or card ({exc}). Use list_sets to find the right id.") from exc
        except TCGdexUnavailable as exc:
            raise ToolError(f"TCGdex is unreachable right now ({exc}). Try again shortly.") from exc
        except TCGdexError as exc:
            raise ToolError(f"TCGdex returned an unexpected response: {exc}") from exc
        except EmptyBatchError as exc:
            raise ToolError(
                "No cards could be scored for this set: either no cards are listed yet "
                f"(upcoming set) or every lookup failed. ({exc})"
            ) from exc
        except BatchNotFoundError as exc:
            raise ToolError(f"{exc}. Call score_set for this set first.") from exc
        except OverrideLogError as exc:
            raise ToolError(f"The override log needs manual repair by the owner: {exc}") from exc
        except OverrideError as exc:
            raise ToolError(f"Not logged: {exc}") from exc
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    # ---- helpers -----------------------------------------------------------
    def _tcgdex(self, cache: bool) -> TCGdexClient:
        return TCGdexClient(
            self.settings.tcgdex_base_url,
            concurrency=self.settings.tcgdex_concurrency,
            timeout_s=self.settings.tcgdex_timeout_s,
            cache=CardCache(self.settings.data_dir / "cache" / "cards") if cache else None,
        )

    def _effective(self, set_id: str) -> ReplayResult:
        return load_effective_batch(self.settings.data_dir, validate_set_id(set_id), self.store)

    def _load_rubric(self) -> tuple[Rubric, str]:
        path = self.settings.rubric_path
        try:
            return Rubric.from_toml(path), rubric_file_hash(path)
        except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
            err = RubricLoadError(f"cannot load the rubric {path}: {exc}")
            err.__cause__ = exc
            raise ToolError(str(err)) from err

    def _change_view(self, res: OverrideResult) -> dict[str, Any]:
        return {
            "logged": event_view(res.event),
            "stats_before": res.stats_before,
            "stats_after": res.stats_after,
            "stats_after_detail": stats_view(res.batch.stats, _names(res.batch.scores)),
            "warnings": list(res.warnings),
        }

    # ---- handlers ----------------------------------------------------------
    def _list_sets(self, a: ListSetsArgs) -> dict[str, Any]:
        async def run() -> list[Any]:
            async with self._tcgdex(cache=False) as client:
                return await client.list_sets(include_pocket=a.include_pocket, search=a.search)

        sets = asyncio.run(run())
        return {
            "matching": len(sets),
            "truncated": len(sets) > LIST_SETS_LIMIT,
            "sets": [
                {
                    "id": s.id,
                    "name": s.name,
                    "official": s.cardCount.official if s.cardCount else None,
                    "total": s.cardCount.total if s.cardCount else None,
                }
                for s in sets[:LIST_SETS_LIMIT]
            ],
        }

    def _score_set(self, a: ScoreSetArgs) -> dict[str, Any]:
        set_id = validate_set_id(a.set_id)
        rubric, rubric_hash = self._load_rubric()

        async def run() -> Any:
            async with self._tcgdex(cache=True) as client:
                return await client.fetch_set_cards(set_id, refresh=a.refresh)

        fetched = asyncio.run(run())
        batch = score_batch(
            fetched.set, fetched.cards, rubric,
            rubric_hash=rubric_hash, failed_card_ids=fetched.failed_card_ids,
        )
        save_batch(batch, self.settings.data_dir)
        rep = replay(batch, self.store.read(set_id))
        b = rep.batch
        ranked = _by_risk(b.scores)
        flagged = [s for s in ranked if s.flags]
        unknown_labels = sorted({s.rarity or "(none)" for s in b.scores if "unknown_rarity" in s.flags})
        return {
            "batch_id": b.batch_id,
            "set_id": b.set_id,
            "set_name": b.set_name,
            "release_date": b.release_date,
            "rubric_version": b.rubric_version,
            "rubric_hash": b.rubric_hash,
            "stats": stats_view(b.stats, _names(b.scores)),
            "tier_counts": dict(sorted(Counter(s.tier for s in b.scores).items())),
            "top_cards": [card_view(s) for s in ranked[: self.settings.score_set_top_n]],
            "flagged_total": len(flagged),
            "flagged_cards": [card_view(s) for s in flagged[:FLAGGED_LIMIT]],
            "unknown_rarity_labels": unknown_labels,
            "failed_card_ids": list(b.failed_card_ids),
            "warnings": rep.warnings(),
        }

    def _get_card_scores(self, a: GetCardScoresArgs) -> dict[str, Any]:
        rep = self._effective(a.set_id)
        b = rep.batch
        scores = list(b.scores)
        missing: list[str] = []
        if a.card_ids:
            wanted = set(a.card_ids)
            scores = [s for s in scores if s.card_id in wanted]
            missing = sorted(wanted - {s.card_id for s in scores})
        if a.min_score is not None:
            scores = [s for s in scores if s.effective_score >= a.min_score]
        if a.max_score is not None:
            scores = [s for s in scores if s.effective_score <= a.max_score]
        if a.tier:
            tier = a.tier.strip().lower()
            scores = [s for s in scores if s.tier.lower() == tier]
        if a.flag:
            scores = [s for s in scores if a.flag in s.flags]
        ranked = _by_risk(scores)
        page = ranked[: a.limit]
        return {
            "batch_id": b.batch_id,
            "set_id": b.set_id,
            "total_matching": len(ranked),
            "returned": len(page),
            "cards": [card_view(s, components=a.include_components) for s in page],
            "missing_card_ids": missing,
            "stats": stats_view(b.stats, _names(b.scores)),
        }

    def _get_batch_stats(self, a: GetBatchStatsArgs) -> dict[str, Any]:
        rep = self._effective(a.set_id)
        b = rep.batch
        return {
            "batch_id": b.batch_id,
            "set_id": b.set_id,
            "set_name": b.set_name,
            "stats": stats_view(b.stats, _names(b.scores)),
            "failed_card_ids": list(b.failed_card_ids),
            "warnings": rep.warnings(),
        }

    def _apply_override(self, a: ApplyOverrideArgs) -> dict[str, Any]:
        batch = load_latest_batch(self.settings.data_dir, validate_set_id(a.set_id))
        res = record_override(
            self.store, batch, a.card_id,
            override_score=a.override_score, reason_code=a.reason_code, reason=a.reason,
            source=self.source,
        )
        return self._change_view(res)

    def _revert_override(self, a: RevertOverrideArgs) -> dict[str, Any]:
        batch = load_latest_batch(self.settings.data_dir, validate_set_id(a.set_id))
        res = revert_override(
            self.store, batch, a.card_id, reason=a.reason, reason_code=a.reason_code,
            source=self.source,
        )
        return self._change_view(res)

    def _get_override_log(self, a: GetOverrideLogArgs) -> dict[str, Any]:
        set_id = validate_set_id(a.set_id)
        all_events = self.store.read(set_id)
        events = [e for e in all_events if a.card_id is None or e.card_id == a.card_id]
        active = active_overrides(all_events)
        return {
            "set_id": set_id,
            "total_events": len(events),
            "events": [event_view(e) for e in events[-a.limit:]],
            "active_overrides": {cid: ev.override_score for cid, ev in sorted(active.items())},
        }
