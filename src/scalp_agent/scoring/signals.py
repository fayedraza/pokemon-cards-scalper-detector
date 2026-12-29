"""Pure signal extractors: one function per rubric row. No I/O, no scoring."""

from __future__ import annotations

import re
from dataclasses import dataclass

from scalp_agent.models import Card
from scalp_agent.scoring.rubric import RarityTier, Rubric, normalize_text


def resolve_tier(rarity: str | None, rubric: Rubric) -> tuple[RarityTier, bool]:
    """Return (tier, known). Unknown or missing labels fall back to the default tier."""
    tier = rubric.tier_for_label(normalize_text(rarity))
    if tier is None:
        return rubric.default_tier, False
    return tier, True


def official_count(card: Card) -> int | None:
    count = card.set.cardCount
    return count.official if count is not None else None


def is_secret_number(card: Card) -> bool:
    """Numeric localId above the set's official count (e.g. 161/131).

    Skipped when the official count is unknown or 0 (promo sets).
    """
    official = official_count(card)
    local = (card.localId or "").strip()
    if not official or official <= 0 or not local.isdigit():
        return False
    return int(local) > official


def special_foils(card: Card, rubric: Rubric) -> list[str]:
    """Sorted unique special foil names found in variants_detailed."""
    wanted = set(rubric.bonus.special_foils)
    found = {
        normalize_text(v.foil)
        for v in (card.variants_detailed or [])
        if v.foil and normalize_text(v.foil) in wanted
    }
    return sorted(found)


def promo_reasons(card: Card, rubric: Rubric) -> list[str]:
    """Why the card counts as a promo; empty list if it does not."""
    cfg = rubric.promo
    reasons: list[str] = []
    rarity = normalize_text(card.rarity)
    if rarity and rarity in cfg.rarity_labels:
        reasons.append(f"rarity {card.rarity!r}")
    if cfg.official_count_zero and official_count(card) == 0:
        reasons.append("set official count is 0")
    set_name = normalize_text(card.set.name)
    for suffix in cfg.set_name_suffixes:
        if set_name.endswith(suffix):
            reasons.append(f"set name ends with {suffix!r}")
            break
    return reasons


def _is_pokemon_category(card: Card) -> bool:
    return normalize_text(card.category).replace("é", "e") == "pokemon"


@dataclass(frozen=True)
class PokemonHit:
    dex_ids: tuple[int, ...]
    names: tuple[str, ...]
    via_name: bool


def chase_pokemon(card: Card, rubric: Rubric) -> PokemonHit | None:
    """Watchlist match by dexId; by whole-word name only for Pokémon cards without dexId."""
    dex_to_name = rubric.watch_dex_to_name
    if card.dexId:
        hits = sorted({d for d in card.dexId if d in dex_to_name})
        if not hits:
            return None
        return PokemonHit(tuple(hits), tuple(dex_to_name[d] for d in hits), via_name=False)

    # No dexId (seen on newest-set cards). Name fallback for Pokémon only, so
    # Trainers like "Eevee Bag" don't pick up the chase bonus.
    if not _is_pokemon_category(card):
        return None
    lname = normalize_text(card.name)
    hits = sorted(
        d for d, n in dex_to_name.items() if re.search(rf"\b{re.escape(n)}\b", lname)
    )
    if not hits:
        return None
    return PokemonHit(tuple(hits), tuple(dex_to_name[d] for d in hits), via_name=True)


def cameo_pokemon(card: Card, rubric: Rubric) -> list[int]:
    dex_to_name = rubric.watch_dex_to_name
    return sorted({d for d in (card.cameoDexIds or []) if d in dex_to_name})


def chase_illustrator(card: Card, rubric: Rubric) -> str | None:
    name = normalize_text(card.illustrator)
    return name if name and name in rubric.watch_illustrators else None


def is_trainer(card: Card) -> bool:
    return normalize_text(card.category) == "trainer"


def tcgplayer_market_price(card: Card) -> float | None:
    """Highest per-finish TCGplayer marketPrice in USD. highPrice is never read."""
    pricing = card.pricing if isinstance(card.pricing, dict) else None
    tcg = pricing.get("tcgplayer") if pricing else None
    if not isinstance(tcg, dict):
        return None
    prices = [
        float(v["marketPrice"])
        for v in tcg.values()
        if isinstance(v, dict)
        and isinstance(v.get("marketPrice"), (int, float))
        and not isinstance(v.get("marketPrice"), bool)
        and v["marketPrice"] > 0
    ]
    return max(prices) if prices else None
