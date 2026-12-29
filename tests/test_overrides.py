import json
from datetime import datetime, timezone

import pytest

from scalp_agent.batches import BatchNotFoundError, load_latest_batch, save_batch
from scalp_agent.models import Batch, CardScore
from scalp_agent.overrides import (
    InvalidOverrideError,
    NoActiveOverrideError,
    OverrideLogError,
    OverrideStore,
    UnknownCardError,
    load_effective_batch,
    record_override,
    replay,
    revert_override,
)
from scalp_agent.stats import compute_stats

SET_ID = "sv08.5"
BASE = [("sv08.5-001", 5), ("sv08.5-060", 40), ("sv08.5-161", 95), ("sv08.5-180", 50)]


def make_score(card_id: str, score: int) -> CardScore:
    return CardScore(
        card_id=card_id,
        name=f"Card {card_id}",
        local_id=card_id.rsplit("-", 1)[-1],
        rarity="Common",
        tier="T0",
        rubric_score=score,
        components=[],
        flags=[],
    )


def make_batch(pairs=BASE, *, stamp="20250101T000000", failed=()) -> Batch:
    scores = [make_score(c, s) for c, s in pairs]
    return Batch(
        batch_id=f"{SET_ID}-{stamp}",
        set_id=SET_ID,
        set_name="Prismatic Evolutions",
        release_date=None,
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        rubric_version="draft-1",
        rubric_hash="aaaaaaaaaaaa",
        scores=scores,
        failed_card_ids=list(failed),
        stats=compute_stats(scores),
    )


@pytest.fixture
def store(tmp_path):
    return OverrideStore(tmp_path)


def effective(batch: Batch, card_id: str) -> int:
    return next(s.effective_score for s in batch.scores if s.card_id == card_id)


def test_override_recalculates_stats_and_logs(store):
    batch = make_batch()
    res = record_override(
        store, batch, "sv08.5-161", override_score=20, reason_code="overprinted",
        reason="  Distributor has cases of these  ",
    )
    assert res.stats_before == {"count": 4, "lowest": 5, "highest": 95, "average": 47.5}
    assert res.stats_after == {"count": 4, "lowest": 5, "highest": 50, "average": 28.8}
    assert res.batch.stats.highest.card_ids == ["sv08.5-180"]
    assert res.batch.stats.overridden_count == 1
    assert effective(res.batch, "sv08.5-161") == 20

    # input batch untouched
    assert batch.scores[2].override_score is None
    assert batch.stats.highest.score == 95

    events = store.read(SET_ID)
    assert len(events) == 1
    ev = events[0]
    assert ev.reason == "Distributor has cases of these"
    assert ev.rubric_score == 95 and ev.previous_effective_score == 95
    assert ev.stats_after == res.stats_after

    line = store.path_for(SET_ID).read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(line)["override_score"] == 20


def test_last_override_wins(store):
    batch = make_batch()
    record_override(store, batch, "sv08.5-161", override_score=20, reason_code="overprinted", reason="first look")
    res = record_override(store, batch, "sv08.5-161", override_score=70, reason_code="other", reason="second thoughts")
    assert res.event.previous_effective_score == 20
    assert effective(replay(batch, store.read(SET_ID)).batch, "sv08.5-161") == 70


def test_revert_restores_rubric_score(store):
    batch = make_batch()
    record_override(store, batch, "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    res = revert_override(store, batch, "sv08.5-161", reason="restock fell through")
    assert res.event.action == "revert" and res.event.override_score is None
    assert res.stats_after["average"] == 47.5
    assert effective(res.batch, "sv08.5-161") == 95
    assert len(store.read(SET_ID)) == 2


def test_revert_without_active_override_writes_nothing(store):
    with pytest.raises(NoActiveOverrideError):
        revert_override(store, make_batch(), "sv08.5-161", reason="nothing to undo")
    assert not store.path_for(SET_ID).exists()


def test_unknown_and_failed_cards_rejected(store):
    batch = make_batch(failed=["sv08.5-999"])
    with pytest.raises(UnknownCardError):
        record_override(store, batch, "sv08.5-500", override_score=1, reason_code="other", reason="nope")
    with pytest.raises(UnknownCardError, match="failed to load"):
        record_override(store, batch, "sv08.5-999", override_score=1, reason_code="other", reason="nope")
    assert store.read(SET_ID) == []


@pytest.mark.parametrize(
    "score,code,reason",
    [(101, "other", "too high"), (-1, "other", "too low"), (True, "other", "bool score"),
     (10, "nope", "bad code"), (10, "other", "  a  ")],
)
def test_invalid_inputs_write_nothing(store, score, code, reason):
    with pytest.raises(InvalidOverrideError):
        record_override(store, make_batch(), "sv08.5-161", override_score=score, reason_code=code, reason=reason)
    assert store.read(SET_ID) == []


def test_overrides_survive_rescore_and_flag_stale(store):
    record_override(store, make_batch(), "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    rescored = make_batch([("sv08.5-001", 5), ("sv08.5-060", 40), ("sv08.5-161", 90), ("sv08.5-180", 50)], stamp="20250201T000000")
    result = replay(rescored, store.read(SET_ID))
    assert effective(result.batch, "sv08.5-161") == 20
    assert result.stale_card_ids == ["sv08.5-161"]
    assert any("now scores 90" in w for w in result.warnings())


def test_orphaned_override_excluded_from_stats(store):
    record_override(store, make_batch(), "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    smaller = make_batch([("sv08.5-001", 5), ("sv08.5-060", 40)])
    result = replay(smaller, store.read(SET_ID))
    assert [e.card_id for e in result.orphaned] == ["sv08.5-161"]
    assert result.batch.stats.count == 2 and result.batch.stats.overridden_count == 0


def test_set_id_traversal_rejected(store):
    with pytest.raises(ValueError):
        store.path_for("../etc")


def test_truncated_tail_is_skipped_but_blocks_append(store):
    batch = make_batch()
    record_override(store, batch, "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    path = store.path_for(SET_ID)
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"event_id": "half')
    assert len(store.read(SET_ID)) == 1
    with pytest.raises(OverrideLogError, match="incomplete line"):
        record_override(store, batch, "sv08.5-001", override_score=0, reason_code="other", reason="blocked")


def test_valid_unterminated_tail_gets_newline(store):
    batch = make_batch()
    record_override(store, batch, "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    path = store.path_for(SET_ID)
    path.write_text(path.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
    record_override(store, batch, "sv08.5-001", override_score=0, reason_code="low_demand", reason="bulk")
    assert len(store.read(SET_ID)) == 2


def test_corrupt_middle_line_raises(store):
    batch = make_batch()
    record_override(store, batch, "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    path = store.path_for(SET_ID)
    good = path.read_text(encoding="utf-8")
    path.write_text("not json\n" + good, encoding="utf-8")
    with pytest.raises(OverrideLogError, match=":1:"):
        store.read(SET_ID)


def test_snapshot_strips_overrides_and_latest_is_replayed(tmp_path):
    store = OverrideStore(tmp_path)
    old = make_batch(stamp="20250101T000000")
    new = make_batch(stamp="20250301T000000")
    res = record_override(store, new, "sv08.5-161", override_score=20, reason_code="overprinted", reason="overprint")
    save_batch(old, tmp_path)
    save_batch(res.batch, tmp_path)  # carries an override; must be stripped on save

    latest = load_latest_batch(tmp_path, SET_ID)
    assert latest.batch_id == new.batch_id
    assert all(s.override_score is None for s in latest.scores)
    assert latest.stats.highest.score == 95

    effective_batch = load_effective_batch(tmp_path, SET_ID).batch
    assert effective(effective_batch, "sv08.5-161") == 20
    assert effective_batch.stats.average == 28.8


def test_missing_batch_raises(tmp_path):
    with pytest.raises(BatchNotFoundError):
        load_latest_batch(tmp_path, SET_ID)
