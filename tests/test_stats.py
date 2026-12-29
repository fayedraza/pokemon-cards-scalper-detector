from datetime import datetime, timezone

import pytest

from scalp_agent.models import Batch, CardScore
from scalp_agent.stats import EmptyBatchError, compute_stats, refresh_stats, stats_snapshot


def make_score(card_id: str, score: int, override: int | None = None) -> CardScore:
    return CardScore(
        card_id=card_id,
        name=card_id,
        local_id=card_id.rsplit("-", 1)[-1],
        rarity="Common",
        tier="T0",
        rubric_score=score,
        components=[],
        flags=[],
        override_score=override,
        override_reason="test" if override is not None else None,
    )


def test_basic_stats_with_ties():
    scores = [make_score("s-001", 5), make_score("s-060", 40), make_score("s-161", 95), make_score("s-215", 95), make_score("s-023", 30)]
    stats = compute_stats(scores)
    assert stats.count == 5
    assert stats.lowest.score == 5 and stats.lowest.card_ids == ["s-001"]
    assert stats.highest.score == 95 and stats.highest.card_ids == ["s-161", "s-215"]
    assert stats.average == 53.0
    assert stats.overridden_count == 0


def test_override_changes_effective_stats():
    scores = [make_score("s-001", 5), make_score("s-161", 95), make_score("s-023", 30, override=0)]
    stats = compute_stats(scores)
    assert stats.lowest.score == 0 and stats.lowest.card_ids == ["s-023"]
    assert stats.highest.card_ids == ["s-161"]
    assert stats.average == 33.3  # (5 + 95 + 0) / 3 = 33.33
    assert stats.overridden_count == 1


def test_average_rounds_half_up():
    scores = [make_score(f"s-{i}", v) for i, v in enumerate([41, 41, 41, 42])]
    assert compute_stats(scores).average == 41.3  # 41.25


def test_empty_batch_raises():
    with pytest.raises(EmptyBatchError):
        compute_stats([])


def test_refresh_stats_recomputes_after_override():
    scores = [make_score("s-001", 5), make_score("s-161", 95)]
    batch = Batch(
        batch_id="s-20250101T000000",
        set_id="s",
        set_name="Test",
        release_date=None,
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        rubric_version="draft-1",
        rubric_hash="000000000000",
        scores=scores,
        stats=compute_stats(scores),
    )
    assert batch.stats.highest.score == 95
    batch.scores[1].override_score = 20
    refreshed = refresh_stats(batch)
    assert refreshed.stats.highest.score == 20
    assert refreshed.stats.average == 12.5
    assert stats_snapshot(refreshed.stats) == {"count": 2, "lowest": 5, "highest": 20, "average": 12.5}
