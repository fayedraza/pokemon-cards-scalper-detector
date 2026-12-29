"""Replay the override log onto a batch and record new overrides/reverts.

Stats are never updated incrementally: every operation replays the full log
onto the rubric scores and recomputes lowest / highest / average.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from scalp_agent.batches import load_latest_batch
from scalp_agent.models import Batch, CardScore
from scalp_agent.overrides.log import OverrideEvent, OverrideStore
from scalp_agent.stats import refresh_stats, stats_snapshot


class OverrideError(ValueError):
    """Base class for owner-facing override problems (CLI exit 2, tool is_error)."""


class InvalidOverrideError(OverrideError):
    """Score, reason or reason code failed validation. Nothing was written."""


class UnknownCardError(OverrideError):
    """The card is not part of the batch. Nothing was written."""


class NoActiveOverrideError(OverrideError):
    """Revert requested for a card that has no active override. Nothing was written."""


@dataclass(frozen=True)
class ReplayResult:
    batch: Batch                              # scores carry overrides, stats recomputed
    active: dict[str, OverrideEvent]          # card_id -> active override event
    orphaned: list[OverrideEvent] = field(default_factory=list)  # active, card not in batch
    stale_card_ids: list[str] = field(default_factory=list)      # rubric score changed since override

    def warning_items(self) -> list[tuple[str, str]]:
        """(card_id, message) pairs, so callers can filter by exact card id."""
        out = [
            (e.card_id,
             f"override on {e.card_id} ({e.card_name}) ignored: card not in batch {self.batch.batch_id}")
            for e in self.orphaned
        ]
        for card_id in self.stale_card_ids:
            ev = self.active[card_id]
            now = next(s.rubric_score for s in self.batch.scores if s.card_id == card_id)
            out.append((
                card_id,
                f"override on {card_id} was made when the rubric scored it {ev.rubric_score}; "
                f"it now scores {now}. Review whether the override still applies.",
            ))
        return out

    def warnings(self) -> list[str]:
        return [msg for _, msg in self.warning_items()]


@dataclass(frozen=True)
class OverrideResult:
    event: OverrideEvent
    batch: Batch                 # batch after the change, overrides applied
    stats_before: dict[str, Any]
    stats_after: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


def active_overrides(events: Iterable[OverrideEvent]) -> dict[str, OverrideEvent]:
    """Last event per card wins; a revert clears the card's override."""
    active: dict[str, OverrideEvent] = {}
    for event in events:
        if event.action == "override":
            active[event.card_id] = event
        else:
            active.pop(event.card_id, None)
    return active


def replay(batch: Batch, events: Iterable[OverrideEvent]) -> ReplayResult:
    """Apply the log to a batch without mutating it. Any existing overrides are reset first."""
    active = active_overrides(e for e in events if e.set_id == batch.set_id)
    scores: list[CardScore] = []
    stale: list[str] = []
    present: set[str] = set()
    for s in batch.scores:
        present.add(s.card_id)
        ev = active.get(s.card_id)
        scores.append(
            s.model_copy(
                update={
                    "override_score": ev.override_score if ev else None,
                    "override_reason": ev.reason if ev else None,
                }
            )
        )
        if ev is not None and ev.rubric_score != s.rubric_score:
            stale.append(s.card_id)
    orphaned = [ev for cid, ev in active.items() if cid not in present]
    new_batch = refresh_stats(batch.model_copy(update={"scores": scores}))
    return ReplayResult(batch=new_batch, active=active, orphaned=orphaned, stale_card_ids=stale)


def load_effective_batch(
    data_dir: str | Path, set_id: str, store: OverrideStore | None = None
) -> ReplayResult:
    """Latest saved snapshot for a set with the override log replayed onto it."""
    store = store or OverrideStore(data_dir)
    return replay(load_latest_batch(data_dir, set_id), store.read(set_id))


# ---- helpers ---------------------------------------------------------------
def _get_card(batch: Batch, card_id: str) -> CardScore | None:
    for s in batch.scores:
        if s.card_id == card_id:
            return s
    return None


def _find_card(batch: Batch, card_id: str) -> CardScore:
    card = _get_card(batch, card_id)
    if card is not None:
        return card
    if card_id in batch.failed_card_ids:
        raise UnknownCardError(
            f"{card_id} failed to load from TCGdex in batch {batch.batch_id}; "
            f"re-run `scalp score {batch.set_id} --refresh` before overriding it"
        )
    raise UnknownCardError(f"card {card_id!r} is not in batch {batch.batch_id} ({batch.set_name})")


def _with_override(batch: Batch, card_id: str, score: int | None, reason: str | None) -> Batch:
    scores = [
        s.model_copy(update={"override_score": score, "override_reason": reason})
        if s.card_id == card_id
        else s
        for s in batch.scores
    ]
    return refresh_stats(batch.model_copy(update={"scores": scores}))


def _build_event(**fields: Any) -> OverrideEvent:
    try:
        return OverrideEvent.model_validate(fields)
    except ValidationError as exc:
        msgs = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()) if p != "__root__")
            msgs.append(f"{loc}: {err['msg']}" if loc else err["msg"])
        raise InvalidOverrideError("; ".join(msgs)) from exc


def _batch_fields(batch: Batch, before: dict[str, Any], source: str) -> dict[str, Any]:
    return {
        "set_id": batch.set_id,
        "batch_id": batch.batch_id,
        "rubric_version": batch.rubric_version,
        "rubric_hash": batch.rubric_hash,
        "source": source,
        "stats_before": before,
        "stats_after": {},
    }


def _base_fields(batch: Batch, card: CardScore, before: dict[str, Any], source: str) -> dict[str, Any]:
    return {
        **_batch_fields(batch, before, source),
        "card_id": card.card_id,
        "card_name": card.name,
        "rubric_score": card.rubric_score,
        "previous_effective_score": card.effective_score,
    }


def _other_warnings(current: ReplayResult, card_id: str) -> list[str]:
    return [msg for cid, msg in current.warning_items() if cid != card_id]


# ---- operations ------------------------------------------------------------
def record_override(
    store: OverrideStore,
    batch: Batch,
    card_id: str,
    *,
    override_score: int,
    reason_code: str,
    reason: str,
    source: str = "cli",
) -> OverrideResult:
    """Validate, log and apply an owner override; return stats before and after.

    `reason` must be the owner's own words; it is stored trimmed but otherwise verbatim.
    """
    current = replay(batch, store.read(batch.set_id))
    card = _find_card(current.batch, card_id)
    before = stats_snapshot(current.batch.stats)

    event = _build_event(
        action="override",
        override_score=override_score,
        reason_code=reason_code,
        reason=reason,
        **_base_fields(current.batch, card, before, source),
    )
    after_batch = _with_override(current.batch, card_id, event.override_score, event.reason)
    after = stats_snapshot(after_batch.stats)
    event = event.model_copy(update={"stats_after": after})
    store.append(event)

    return OverrideResult(event=event, batch=after_batch, stats_before=before, stats_after=after,
                          warnings=_other_warnings(current, card_id))


def revert_override(
    store: OverrideStore,
    batch: Batch,
    card_id: str,
    *,
    reason: str,
    reason_code: str | None = None,
    source: str = "cli",
) -> OverrideResult:
    """Remove a card's active override (logged with a reason) and recompute stats.

    An active override on a card that is no longer in the batch (e.g. a failed
    lookup) can also be reverted, so it does not silently come back later.
    """
    current = replay(batch, store.read(batch.set_id))
    card = _get_card(current.batch, card_id)
    active_event = current.active.get(card_id)
    if card is None and active_event is None:
        _find_card(current.batch, card_id)  # raises UnknownCardError with the right message
    if active_event is None:
        raise NoActiveOverrideError(f"{card_id} has no active override to revert")
    before = stats_snapshot(current.batch.stats)

    if card is not None:
        fields = _base_fields(current.batch, card, before, source)
        after_batch = _with_override(current.batch, card_id, None, None)
    else:
        fields = {
            **_batch_fields(current.batch, before, source),
            "card_id": card_id,
            "card_name": active_event.card_name,
            "rubric_score": active_event.rubric_score,
            "previous_effective_score": active_event.override_score,
        }
        after_batch = current.batch  # card not in batch: stats unchanged

    event = _build_event(
        action="revert",
        override_score=None,
        reason_code=reason_code,
        reason=reason,
        **fields,
    )
    after = stats_snapshot(after_batch.stats)
    event = event.model_copy(update={"stats_after": after})
    store.append(event)

    return OverrideResult(event=event, batch=after_batch, stats_before=before, stats_after=after,
                          warnings=_other_warnings(current, card_id))
