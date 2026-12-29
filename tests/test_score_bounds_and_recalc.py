"""Score bounds (clamp, promo cap) and override/stat recalculation cases."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from netstubs import RUBRIC_PATH
from scalp_agent.models import Batch, Card, CardScore
from scalp_agent.overrides import OverrideStore, record_override, replay, revert_override
from scalp_agent.scoring.rubric import Rubric
from scalp_agent.scoring.scorer import score_card
from scalp_agent.stats import compute_stats, stats_snapshot

SET_ID = "sv08.5"


@pytest.fixture(scope="module")
def rubric() -> Rubric:
    return Rubric.from_toml(RUBRIC_PATH)


def make_card(card_id, name, rarity, *, official, category="Pokemon", illustrator=None,
              dex=None, cameo=None, foils=(), set_name="Bounds Test Set") -> Card:
    set_id, local = card_id.rsplit("-", 1)
    return Card.model_validate({
        "id": card_id,
        "localId": local,
        "name": name,
        "category": category,
        "rarity": rarity,
        "illustrator": illustrator,
        "dexId": dex,
        "cameoDexIds": cameo,
        "variants_detailed": [{"type": "holo", "foil": f} for f in foils] or None,
        "set": {"id": set_id, "name": set_name, "cardCount": {"official": official, "total": official + 60}},
        "pricing": None,
    })


def clamp(r: Rubric, value: int) -> int:
    return max(r.score.min, min(r.score.max, value))


def top_tier(r: Rubric):
    candidates = [t for t in r.rarity.tier
                  if t.labels and not any(lbl in r.promo.rarity_labels for lbl in t.labels)]
    return max(candidates, key=lambda t: t.points)


def maximal_card(r: Rubric, set_name="Bounds Test Set"):
    """Card hitting every positive rubric row; returns (card, unclamped sum)."""
    b = r.bonus
    tier = top_tier(r)
    pokemon = r.watchlist.pokemon[0] if r.watchlist.pokemon else None
    illus = sorted(r.watch_illustrators)[0] if r.watch_illustrators else None
    foils = tuple(b.special_foils[:1])
    card = make_card(
        "bt-150", pokemon.name.title() if pokemon else "Mystery", tier.labels[0], official=100,
        illustrator=illus, dex=[pokemon.dex] if pokemon else None,
        cameo=[pokemon.dex] if pokemon else None, foils=foils, set_name=set_name,
    )
    raw = tier.points + b.secret_number
    raw += b.special_foil if foils else 0
    raw += (b.chase_pokemon + b.cameo_pokemon) if pokemon else 0
    raw += b.chase_illustrator if illus else 0
    return card, raw


# --------------------------------------------------------------------------- score bounds

def test_maximal_card_clamps_to_max(rubric):
    card, raw = maximal_card(rubric)
    result = score_card(card, rubric)
    assert result.rubric_score == clamp(rubric, raw)
    assert sum(c.points for c in result.components) == result.rubric_score
    clamps = [c for c in result.components if c.key == "clamp"]
    if raw > rubric.score.max:
        assert result.rubric_score == rubric.score.max
        assert clamps and clamps[0].points == rubric.score.max - raw
    else:
        assert not clamps


def test_maximal_promo_is_capped(rubric):
    if not rubric.promo.set_name_suffixes:
        pytest.skip("rubric defines no promo set-name suffix")
    card, raw = maximal_card(rubric, set_name="Bounds " + rubric.promo.set_name_suffixes[0])
    result = score_card(card, rubric)
    assert rubric.promo.flag in result.flags
    assert result.rubric_score == clamp(rubric, min(raw, rubric.promo.cap))
    assert result.rubric_score <= rubric.promo.cap
    assert sum(c.points for c in result.components) == result.rubric_score


def test_unknown_rarity_trainer_clamps_to_min(rubric):
    card = make_card("bt-010", "Zzz Gadget", "Zzz Not A Rarity", official=100, category="Trainer")
    result = score_card(card, rubric)
    penalty = 0 if rubric.rarity.default_tier in rubric.bonus.trainer_exempt_tiers else rubric.bonus.trainer_penalty
    raw = rubric.default_tier.points + penalty
    assert result.tier == rubric.rarity.default_tier
    assert result.rubric_score == clamp(rubric, raw)
    assert result.rubric_score >= rubric.score.min
    assert sum(c.points for c in result.components) == result.rubric_score


@pytest.mark.parametrize("category", ["Pokemon", "Trainer"])
@pytest.mark.parametrize("promo", [False, True])
@pytest.mark.parametrize("secret", [False, True])
def test_every_tier_stays_in_bounds(rubric, category, promo, secret):
    suffix = rubric.promo.set_name_suffixes[0] if rubric.promo.set_name_suffixes else None
    if promo and suffix is None:
        pytest.skip("rubric defines no promo set-name suffix")
    pokemon = rubric.watchlist.pokemon[0] if rubric.watchlist.pokemon else None
    local = "150" if secret else "050"
    for tier in rubric.rarity.tier:
        for label in tier.labels or [None]:
            card = make_card(
                f"bt-{local}", "Gadget" if category == "Trainer" else "Mystery", label, official=100,
                category=category,
                dex=[pokemon.dex] if (pokemon and category == "Pokemon") else None,
                set_name=f"Bounds {suffix}" if promo else "Bounds Test Set",
            )
            result = score_card(card, rubric)
            assert rubric.score.min <= result.rubric_score <= rubric.score.max, (tier.id, label)
            assert sum(c.points for c in result.components) == result.rubric_score
            if label is not None:
                assert result.tier == tier.id
            if promo:
                assert rubric.promo.flag in result.flags
                assert result.rubric_score <= rubric.promo.cap


# --------------------------------------------------------------------------- stats

def make_score(card_id: str, score: int, override: int | None = None) -> CardScore:
    return CardScore(
        card_id=card_id, name=f"Card {card_id}", local_id=card_id.rsplit("-", 1)[-1],
        rarity="Common", tier="T0", rubric_score=score, components=[], flags=[],
        override_score=override, override_reason="test reason" if override is not None else None,
    )


def test_single_card_is_both_extremes():
    stats = compute_stats([make_score("s-001", 42)])
    assert stats.lowest.card_ids == stats.highest.card_ids == ["s-001"]
    assert stats.lowest.score == stats.highest.score == 42 and stats.average == 42.0


def test_all_tied_lists_every_card_in_order():
    ids = ["s-003", "s-001", "s-002"]
    stats = compute_stats([make_score(i, 30) for i in ids])
    assert stats.lowest.card_ids == stats.highest.card_ids == ids


@pytest.mark.parametrize("values,expected", [
    ([0, 0, 0, 1], 0.3),            # 0.25 half-up
    ([1, 2], 1.5),
    ([0, 0, 1], 0.3),
    ([0, 1, 1], 0.7),
    ([3] + [0] * 19, 0.2),          # 0.15: float round() would give 0.1
    ([7] + [0] * 19, 0.4),          # 0.35: float round() would give 0.3
    ([100, 100, 100], 100.0),
    ([0, 0, 0], 0.0),
])
def test_average_rounding(values, expected):
    assert compute_stats([make_score(f"s-{i:03d}", v) for i, v in enumerate(values)]).average == expected


def test_override_bounds_drive_extremes():
    scores = [make_score("s-001", 5, override=100), make_score("s-002", 95, override=0), make_score("s-003", 50)]
    stats = compute_stats(scores)
    assert (stats.lowest.score, stats.lowest.card_ids) == (0, ["s-002"])
    assert (stats.highest.score, stats.highest.card_ids) == (100, ["s-001"])
    assert stats.average == 50.0 and stats.overridden_count == 2


# --------------------------------------------------------------------------- override recalculation

def make_batch(pairs) -> Batch:
    scores = [make_score(c, s) for c, s in pairs]
    return Batch(
        batch_id=f"{SET_ID}-20250101T000000", set_id=SET_ID, set_name="Prismatic Evolutions",
        release_date=None, created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        rubric_version="draft-1", rubric_hash="aaaaaaaaaaaa", scores=scores, stats=compute_stats(scores),
    )


BASE = [("sv08.5-001", 5), ("sv08.5-060", 40), ("sv08.5-161", 95), ("sv08.5-180", 50)]


def override(store, batch, card_id, score, reason="test reason"):
    return record_override(store, batch, card_id, override_score=score, reason_code="other", reason=reason)


def test_raising_lowest_card_moves_both_extremes(tmp_path):
    res = override(OverrideStore(tmp_path), make_batch(BASE), "sv08.5-001", 100)
    s = res.batch.stats
    assert (s.highest.score, s.highest.card_ids) == (100, ["sv08.5-001"])
    assert (s.lowest.score, s.lowest.card_ids) == (40, ["sv08.5-060"])
    assert s.average == 71.3  # 285 / 4 = 71.25
    assert next(c for c in res.batch.scores if c.card_id == "sv08.5-001").rubric_score == 5


def test_override_equal_to_rubric_score_counts_but_changes_nothing(tmp_path):
    res = override(OverrideStore(tmp_path), make_batch(BASE), "sv08.5-161", 95)
    assert res.stats_before == res.stats_after
    assert res.batch.stats.overridden_count == 1


def test_overriding_tied_highest_cards_one_by_one(tmp_path):
    store = OverrideStore(tmp_path)
    batch = make_batch([("sv08.5-201", 95), ("sv08.5-202", 95), ("sv08.5-203", 10)])
    first = override(store, batch, "sv08.5-201", 30)
    assert (first.batch.stats.highest.score, first.batch.stats.highest.card_ids) == (95, ["sv08.5-202"])
    assert first.stats_after["average"] == 45.0
    second = override(store, batch, "sv08.5-202", 30)
    assert second.batch.stats.highest.card_ids == ["sv08.5-201", "sv08.5-202"]
    assert second.stats_after == {"count": 3, "lowest": 10, "highest": 30, "average": 23.3}


def test_boundary_override_scores_are_accepted(tmp_path):
    store = OverrideStore(tmp_path)
    batch = make_batch(BASE)
    low = override(store, batch, "sv08.5-001", 0)
    assert low.stats_after == {"count": 4, "lowest": 0, "highest": 95, "average": 46.3}
    high = override(store, batch, "sv08.5-161", 100)
    assert high.stats_after == {"count": 4, "lowest": 0, "highest": 100, "average": 47.5}


def test_override_sequence_is_chained_and_matches_replay(tmp_path):
    store = OverrideStore(tmp_path)
    batch = make_batch(BASE)
    ops = [("o", "sv08.5-161", 20), ("o", "sv08.5-001", 60), ("r", "sv08.5-161", None),
           ("o", "sv08.5-161", 0), ("o", "sv08.5-001", 5)]
    prev_after = None
    for kind, card_id, score in ops:
        if kind == "o":
            res = override(store, batch, card_id, score)
        else:
            res = revert_override(store, batch, card_id, reason="changed my mind")
        if prev_after is not None:
            assert res.stats_before == prev_after
        prev_after = res.stats_after
        replayed = replay(batch, store.read(SET_ID))
        assert stats_snapshot(replayed.batch.stats) == res.stats_after

    final = replay(batch, store.read(SET_ID)).batch
    assert len(store.read(SET_ID)) == len(ops)
    assert final.stats.overridden_count == 2
    assert (final.stats.lowest.score, final.stats.lowest.card_ids) == (0, ["sv08.5-161"])
    assert final.stats.average == 23.8  # (5 + 40 + 0 + 50) / 4 = 23.75
    # replaying onto an already-replayed batch is idempotent
    again = replay(final, store.read(SET_ID)).batch
    assert stats_snapshot(again.stats) == stats_snapshot(final.stats)
