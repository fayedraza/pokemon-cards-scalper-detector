"""Shared data models: TCGdex payloads, card scores and scored batches.

Reconstructed from every usage in tcgdex/, scoring/, stats.py, overrides/,
agent/ and cli.py. Keep these names and fields; reconcile wording with
docs/architecture.md §3.

All models ignore unknown keys: TCGdex adds fields over time, and saved batch
snapshots contain the computed `effective_score`, which must be accepted on reload.
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field

SCORE_MIN = 0
SCORE_MAX = 100


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------- TCGdex payloads

class CardCount(_Lenient):
    total: int | None = None
    official: int | None = None


class SetBrief(_Lenient):
    """Item of GET /sets."""

    id: str
    name: str
    cardCount: CardCount | None = None


class CardBrief(_Lenient):
    """Item of SetDetail.cards (GET /sets/{id})."""

    id: str
    localId: str | None = None
    name: str | None = None


class SetDetail(_Lenient):
    """GET /sets/{id}. `cards` may be empty for a set that is not fully listed yet."""

    id: str
    name: str
    releaseDate: str | None = None
    cardCount: CardCount | None = None
    cards: list[CardBrief] = Field(default_factory=list)


class CardSetRef(_Lenient):
    """The `set` object embedded in a full card."""

    id: str
    name: str | None = None
    cardCount: CardCount | None = None


class VariantDetail(_Lenient):
    """Item of Card.variants_detailed (e.g. {"type": "reverse", "foil": "pokeball"})."""

    type: str | None = None
    size: str | None = None
    foil: str | None = None


class Card(_Lenient):
    """GET /cards/{id}. Only the fields the scorer reads are modelled."""

    id: str
    localId: str | None = None
    name: str
    category: str | None = None
    rarity: str | None = None
    illustrator: str | None = None
    dexId: list[int] | None = None
    # Not part of standard TCGdex payloads as far as known; only scored when present.
    cameoDexIds: list[int] | None = None
    variants_detailed: list[VariantDetail] | None = None
    set: CardSetRef
    pricing: dict[str, Any] | None = None
    updated: str | None = None


# --------------------------------------------------------------------------- scores and batches

class ScoreComponent(_Lenient):
    key: str
    points: int
    detail: str


class CardScore(_Lenient):
    card_id: str
    name: str
    local_id: str | None = None
    rarity: str | None = None
    tier: str
    rubric_score: int = Field(ge=SCORE_MIN, le=SCORE_MAX)
    components: list[ScoreComponent] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    override_score: int | None = Field(default=None, ge=SCORE_MIN, le=SCORE_MAX)
    override_reason: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_score(self) -> int:
        """The owner's override when active, otherwise the rubric score."""
        return self.override_score if self.override_score is not None else self.rubric_score


class Extreme(_Lenient):
    score: int
    card_ids: list[str] = Field(default_factory=list)


class BatchStats(_Lenient):
    count: int
    lowest: Extreme
    highest: Extreme
    average: float
    overridden_count: int = 0


class Batch(_Lenient):
    batch_id: str
    set_id: str
    set_name: str
    release_date: str | None = None
    created_at: datetime
    rubric_version: str
    rubric_hash: str
    scores: list[CardScore]
    failed_card_ids: list[str] = Field(default_factory=list)
    stats: BatchStats
