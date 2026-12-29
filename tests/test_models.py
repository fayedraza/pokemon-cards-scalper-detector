from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from scalp_agent.models import Batch, Card, CardScore
from scalp_agent.stats import compute_stats


def make_score(card_id="x-001", rubric=40, override=None):
    return CardScore(card_id=card_id, name="X", tier="T0", rubric_score=rubric,
                     override_score=override, override_reason="r" if override is not None else None)


def test_effective_score_is_dumped_and_reloads():
    s = make_score(override=10)
    dumped = s.model_dump(mode="json")
    assert dumped["effective_score"] == 10
    assert CardScore.model_validate(dumped).effective_score == 10
    assert make_score().effective_score == 40


@pytest.mark.parametrize("kwargs", [{"rubric": 101}, {"rubric": -1}, {"override": 101}, {"override": -5}])
def test_score_bounds(kwargs):
    with pytest.raises(ValidationError):
        make_score(**kwargs)


def test_batch_snapshot_round_trip():
    scores = [make_score("x-001", 5), make_score("x-002", 95, override=20)]
    batch = Batch(batch_id="x-20250101T000000", set_id="x", set_name="X", created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                  rubric_version="v", rubric_hash="aaaaaaaaaaaa", scores=scores, stats=compute_stats(scores))
    again = Batch.model_validate_json(batch.model_dump_json())
    assert again == batch
    assert again.failed_card_ids == []


def test_card_tolerates_extra_and_missing_fields():
    card = Card.model_validate({
        "id": "sv08.5-001", "localId": "001", "name": "Exeggcute", "set": {"id": "sv08.5"},
        "boosters": [], "variants_detailed": [{"type": "reverse", "foil": "pokeball", "stamp": ["x"]}],
    })
    assert card.set.cardCount is None
    assert card.variants_detailed[0].foil == "pokeball"
    assert card.dexId is None and card.category is None
