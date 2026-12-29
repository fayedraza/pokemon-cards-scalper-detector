"""Turn card signals into a 0-100 Scalpability Risk score.

Order: rarity base -> bonuses/penalty -> optional market -> promo cap -> clamp.
Every step that changes the score records a ScoreComponent, so the components
always sum to rubric_score.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timezone

from scalp_agent.models import Batch, Card, CardScore, ScoreComponent, SetDetail
from scalp_agent.scoring import signals
from scalp_agent.scoring.rubric import Rubric
from scalp_agent.stats import compute_stats

logger = logging.getLogger(__name__)

FLAG_UNKNOWN_RARITY = "unknown_rarity"
FLAG_NAME_MATCH = "no_dexid_name_match"


def score_card(card: Card, rubric: Rubric) -> CardScore:
    components: list[ScoreComponent] = []
    flags: list[str] = []

    def add(key: str, points: int, detail: str) -> None:
        components.append(ScoreComponent(key=key, points=points, detail=detail))

    # 1. Rarity base
    tier, known = signals.resolve_tier(card.rarity, rubric)
    if known:
        add(f"rarity:{tier.id}", tier.points, f"rarity {card.rarity!r} -> tier {tier.id}")
    else:
        label = card.rarity if card.rarity else "(none)"
        flags.append(FLAG_UNKNOWN_RARITY)
        logger.warning("card %s: unrecognised rarity %r, using tier %s", card.id, label, tier.id)
        add(f"rarity:{tier.id}", tier.points, f"unrecognised rarity {label!r} -> default tier {tier.id}")

    b = rubric.bonus

    # 2. Secret number
    if b.secret_number and signals.is_secret_number(card):
        add(
            "secret_number",
            b.secret_number,
            f"number {card.localId} above official count {signals.official_count(card)}",
        )

    # 3. Special foil
    foils = signals.special_foils(card, rubric)
    if b.special_foil and foils:
        add("special_foil", b.special_foil, f"special foil variant: {', '.join(foils)}")

    # 4. Chase Pokémon
    hit = signals.chase_pokemon(card, rubric)
    if b.chase_pokemon and hit:
        how = "name match (no dexId)" if hit.via_name else "dexId"
        add(
            "chase_pokemon:" + ",".join(str(d) for d in hit.dex_ids),
            b.chase_pokemon,
            f"watchlist Pokémon {', '.join(hit.names)} via {how}",
        )
    if hit and hit.via_name:
        flags.append(FLAG_NAME_MATCH)

    # 5. Cameo
    cameos = signals.cameo_pokemon(card, rubric)
    if b.cameo_pokemon and cameos:
        names = rubric.watch_dex_to_name
        add(
            "cameo_pokemon:" + ",".join(str(d) for d in cameos),
            b.cameo_pokemon,
            "watchlist cameo: " + ", ".join(names[d] for d in cameos),
        )

    # 6. Illustrator
    illus = signals.chase_illustrator(card, rubric)
    if b.chase_illustrator and illus:
        add("chase_illustrator", b.chase_illustrator, f"watchlist illustrator {card.illustrator!r}")

    # 7. Trainer penalty
    if b.trainer_penalty and signals.is_trainer(card) and tier.id not in b.trainer_exempt_tiers:
        add("trainer_penalty", b.trainer_penalty, f"Trainer card outside exempt tiers {b.trainer_exempt_tiers}")

    # 8. Market price (off by default)
    m = rubric.market
    if m.enabled:
        price = signals.tcgplayer_market_price(card)
        if price is not None:
            pts = min(m.max_points, int(price / 100 * m.points_per_100_usd))
            if pts:
                add("market", pts, f"TCGplayer market ${price:,.2f}")

    total = sum(c.points for c in components)

    # 9. Promo cap
    reasons = signals.promo_reasons(card, rubric)
    if reasons:
        flags.append(rubric.promo.flag)
        if total > rubric.promo.cap:
            delta = rubric.promo.cap - total
            add("promo_cap", delta, f"promo ({'; '.join(reasons)}) capped at {rubric.promo.cap}")
            total += delta

    # 10. Clamp
    lo, hi = rubric.score.min, rubric.score.max
    clamped = max(lo, min(hi, total))
    if clamped != total:
        add("clamp", clamped - total, f"clamped {total} to [{lo}, {hi}]")
        total = clamped

    return CardScore(
        card_id=card.id,
        name=card.name,
        local_id=card.localId,
        rarity=card.rarity,
        tier=tier.id,
        rubric_score=total,
        components=components,
        flags=list(dict.fromkeys(flags)),
    )


def score_cards(cards: Iterable[Card], rubric: Rubric) -> list[CardScore]:
    return [score_card(c, rubric) for c in cards]


def score_batch(
    set_detail: SetDetail,
    cards: Iterable[Card],
    rubric: Rubric,
    *,
    rubric_hash: str,
    failed_card_ids: Iterable[str] = (),
    created_at: datetime | None = None,
) -> Batch:
    """Score every card of a set and compute batch stats (no overrides applied yet).

    Raises stats.EmptyBatchError if no card could be scored.
    """
    created = created_at or datetime.now(timezone.utc)
    scores = score_cards(cards, rubric)
    return Batch(
        batch_id=f"{set_detail.id}-{created:%Y%m%dT%H%M%S}",
        set_id=set_detail.id,
        set_name=set_detail.name,
        release_date=set_detail.releaseDate,
        created_at=created,
        rubric_version=rubric.rubric_version,
        rubric_hash=rubric_hash,
        scores=scores,
        failed_card_ids=list(failed_card_ids),
        stats=compute_stats(scores),
    )
