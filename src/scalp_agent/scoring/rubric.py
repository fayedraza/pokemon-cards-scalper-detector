"""Rubric model mirroring config/scalpability_rubric.toml.

Every weight and watchlist lives in the TOML file; this module only validates
and indexes it. Unknown keys are rejected so typos in the owner-edited file
fail loudly instead of being silently ignored.

Sign convention: bonuses are >= 0 and are added; trainer_penalty is <= 0 and
is added as-is (e.g. -10). Scores are always within 0-100, the same bounds
that overrides use.
"""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

ABS_SCORE_MIN = 0
ABS_SCORE_MAX = 100


def normalize_text(value: str | None) -> str:
    """Trim, lowercase and collapse internal whitespace. None -> ''."""
    if value is None:
        return ""
    return " ".join(value.strip().lower().split())


def _normalize_list(values: list[str]) -> list[str]:
    return [normalize_text(v) for v in values if normalize_text(v)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScoreRange(_Strict):
    min: int = Field(default=ABS_SCORE_MIN, ge=ABS_SCORE_MIN)
    max: int = Field(default=ABS_SCORE_MAX, le=ABS_SCORE_MAX)

    @model_validator(mode="after")
    def check_order(self) -> "ScoreRange":
        if self.min >= self.max:
            raise ValueError(f"score.min ({self.min}) must be below score.max ({self.max})")
        return self


class RarityTier(_Strict):
    id: str
    points: int
    labels: list[str] = Field(default_factory=list)

    @field_validator("labels")
    @classmethod
    def normalize_labels(cls, v: list[str]) -> list[str]:
        return _normalize_list(v)


class RarityConfig(_Strict):
    default_tier: str
    tier: list[RarityTier]

    @model_validator(mode="after")
    def check_tiers(self) -> "RarityConfig":
        ids = [t.id for t in self.tier]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate rarity tier ids: {sorted(dupes)}")
        if self.default_tier not in ids:
            raise ValueError(f"rarity.default_tier {self.default_tier!r} is not a defined tier")
        seen: dict[str, str] = {}
        for t in self.tier:
            for label in t.labels:
                if label in seen:
                    raise ValueError(
                        f"rarity label {label!r} appears in tiers {seen[label]!r} and {t.id!r}"
                    )
                seen[label] = t.id
        return self


class BonusConfig(_Strict):
    secret_number: int = Field(default=0, ge=0)
    special_foil: int = Field(default=0, ge=0)
    special_foils: list[str] = Field(default_factory=list)
    chase_pokemon: int = Field(default=0, ge=0)
    cameo_pokemon: int = Field(default=0, ge=0)
    chase_illustrator: int = Field(default=0, ge=0)
    # A penalty: write it as a negative number (e.g. -10).
    trainer_penalty: int = Field(default=0, le=0)
    trainer_exempt_tiers: list[str] = Field(default_factory=list)

    @field_validator("special_foils")
    @classmethod
    def normalize_foils(cls, v: list[str]) -> list[str]:
        return _normalize_list(v)


class PromoConfig(_Strict):
    cap: int
    flag: str = "restockable?"
    rarity_labels: list[str] = Field(default_factory=list)
    official_count_zero: bool = True
    set_name_suffixes: list[str] = Field(default_factory=list)

    @field_validator("rarity_labels", "set_name_suffixes")
    @classmethod
    def normalize_promo_lists(cls, v: list[str]) -> list[str]:
        return _normalize_list(v)


class MarketConfig(_Strict):
    enabled: bool = False
    source: Literal["tcgplayer"] = "tcgplayer"
    points_per_100_usd: float = Field(default=2, ge=0)
    max_points: int = Field(default=10, ge=0)


class WatchPokemon(_Strict):
    dex: int = Field(ge=1)
    name: str

    @field_validator("name")
    @classmethod
    def normalize_name(cls, v: str) -> str:
        n = normalize_text(v)
        if not n:
            raise ValueError("watchlist pokemon name must not be empty")
        return n


class Watchlist(_Strict):
    pokemon: list[WatchPokemon] = Field(default_factory=list)
    illustrators: list[str] = Field(default_factory=list)

    @field_validator("illustrators")
    @classmethod
    def normalize_illustrators(cls, v: list[str]) -> list[str]:
        return _normalize_list(v)


class Rubric(_Strict):
    rubric_version: str
    score: ScoreRange = Field(default_factory=ScoreRange)
    rarity: RarityConfig
    bonus: BonusConfig = Field(default_factory=BonusConfig)
    promo: PromoConfig
    market: MarketConfig = Field(default_factory=MarketConfig)
    watchlist: Watchlist = Field(default_factory=Watchlist)

    _tier_by_id: dict[str, RarityTier] = PrivateAttr(default_factory=dict)
    _tier_by_label: dict[str, RarityTier] = PrivateAttr(default_factory=dict)
    _dex_to_name: dict[int, str] = PrivateAttr(default_factory=dict)
    _illustrators: frozenset[str] = PrivateAttr(default_factory=frozenset)

    @model_validator(mode="after")
    def check_cross_refs(self) -> "Rubric":
        ids = {t.id for t in self.rarity.tier}
        missing = [t for t in self.bonus.trainer_exempt_tiers if t not in ids]
        if missing:
            raise ValueError(f"bonus.trainer_exempt_tiers references unknown tiers: {missing}")
        if not (self.score.min <= self.promo.cap <= self.score.max):
            raise ValueError("promo.cap must lie within [score.min, score.max]")
        return self

    def model_post_init(self, context: Any) -> None:
        self._tier_by_id = {t.id: t for t in self.rarity.tier}
        self._tier_by_label = {label: t for t in self.rarity.tier for label in t.labels}
        self._dex_to_name = {p.dex: p.name for p in self.watchlist.pokemon}
        self._illustrators = frozenset(self.watchlist.illustrators)

    # ---- lookups -----------------------------------------------------------
    def tier_for_label(self, normalized_label: str) -> RarityTier | None:
        return self._tier_by_label.get(normalized_label)

    def tier(self, tier_id: str) -> RarityTier:
        return self._tier_by_id[tier_id]

    @property
    def default_tier(self) -> RarityTier:
        return self._tier_by_id[self.rarity.default_tier]

    @property
    def watch_dex_to_name(self) -> dict[int, str]:
        return dict(self._dex_to_name)

    @property
    def watch_illustrators(self) -> frozenset[str]:
        return self._illustrators

    # ---- loading -----------------------------------------------------------
    @classmethod
    def from_toml(cls, path: str | Path) -> "Rubric":
        with Path(path).open("rb") as fh:
            data = tomllib.load(fh)
        return cls.model_validate(data)


def rubric_file_hash(path: str | Path) -> str:
    """First 12 hex chars of sha256 over the rubric file bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
