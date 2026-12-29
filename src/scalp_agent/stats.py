"""Batch lowest / highest / average over effective scores.

Always recomputed from the scores (never stored incrementally), so replaying
the override log and calling refresh_stats() is the single source of truth.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

from scalp_agent.models import Batch, BatchStats, CardScore, Extreme


class EmptyBatchError(ValueError):
    """Raised when there are no successfully scored cards to summarise."""


def _average(values: Sequence[int]) -> float:
    mean = Decimal(sum(values)) / Decimal(len(values))
    return float(mean.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def compute_stats(scores: Sequence[CardScore]) -> BatchStats:
    if not scores:
        raise EmptyBatchError("no scored cards in batch: cannot compute lowest/highest/average")
    effective = [s.effective_score for s in scores]
    low, high = min(effective), max(effective)
    return BatchStats(
        count=len(scores),
        lowest=Extreme(score=low, card_ids=[s.card_id for s in scores if s.effective_score == low]),
        highest=Extreme(score=high, card_ids=[s.card_id for s in scores if s.effective_score == high]),
        average=_average(effective),
        overridden_count=sum(1 for s in scores if s.override_score is not None),
    )


def refresh_stats(batch: Batch) -> Batch:
    """Return a copy of the batch with stats recomputed from its current scores."""
    return batch.model_copy(update={"stats": compute_stats(batch.scores)})


def stats_snapshot(stats: BatchStats) -> dict:
    """Compact form used for stats_before / stats_after in the override log."""
    return {
        "count": stats.count,
        "lowest": stats.lowest.score,
        "highest": stats.highest.score,
        "average": stats.average,
    }
