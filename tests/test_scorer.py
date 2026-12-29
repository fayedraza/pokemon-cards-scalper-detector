import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from scalp_agent.models import Card
from scalp_agent.scoring.rubric import Rubric, rubric_file_hash
from scalp_agent.scoring.scorer import score_card

RUBRIC_PATH = Path(__file__).resolve().parents[1] / "config" / "scalpability_rubric.toml"


def raw_rubric() -> dict:
    with RUBRIC_PATH.open("rb") as fh:
        return tomllib.load(fh)


@pytest.fixture(scope="module")
def rubric() -> Rubric:
    return Rubric.from_toml(RUBRIC_PATH)


def make_card(
    card_id,
    name,
    rarity,
    *,
    illustrator=None,
    official,
    set_name="Test Set",
    category="Pokemon",
    dex=None,
    cameo=None,
    foils=(),
    pricing=None,
    local_id=None,
):
    set_id, local = card_id.rsplit("-", 1)
    return Card.model_validate(
        {
            "id": card_id,
            "localId": local_id or local,
            "name": name,
            "category": category,
            "rarity": rarity,
            "illustrator": illustrator,
            "dexId": dex,
            "cameoDexIds": cameo,
            "variants_detailed": [{"type": "holo", "foil": f} for f in foils] or None,
            "set": {"id": set_id, "name": set_name, "cardCount": {"official": official, "total": official}},
            "pricing": pricing,
        }
    )


# Researcher samples (docs/tcgdex-scoring-fields.md §4) with hand-computed scores.
SAMPLES = [
    (make_card("sv08.5-001", "Exeggcute", "Common", illustrator="Iori Suzuki", official=131, dex=[102], foils=["pokeball", "masterball"]), 5, []),
    (make_card("sv08.5-060", "Umbreon ex", "Double rare", illustrator="takuyoa", official=131, dex=[197]), 40, []),
    (make_card("sv08.5-131", "Treasure Tracker", "ACE SPEC Rare", illustrator="inose yukie", official=131, category="Trainer"), 10, []),
    (make_card("sv08.5-141", "Ortega", "Ultra Rare", illustrator="Teeziro", official=131, category="Trainer"), 30, []),
    (make_card("sv08.5-161", "Umbreon ex", "Special illustration rare", illustrator="YASHIRO Nanaco", official=131, dex=[197], cameo=[1024]), 95, []),
    (make_card("sv08.5-180", "Terapagos ex", "Hyper rare", illustrator="5ban Graphics", official=131, dex=[1024], foils=["gold"]), 50, []),
    (make_card("me02-095", "Ludicolo", "Illustration rare", illustrator="Jerky", official=94, dex=[272]), 40, []),
    (make_card("me02-109", "Mega Charizard X ex", "Ultra Rare", illustrator="takuyoa", official=94, dex=[6]), 60, []),
    (make_card("me02-125", "Mega Charizard X ex", "Special illustration rare", illustrator="danciao", official=94, dex=[6], cameo=[4, 5, 6]), 100, []),
    (make_card("me02-130", "Mega Charizard X ex", "Mega Hyper Rare", illustrator="Takuyoa", official=94, dex=[6], foils=["gold"]), 90, []),
    (make_card("me06-138", "Mega Rayquaza ex", "Special illustration rare", illustrator="Kazuki Minami", official=103), 95, ["no_dexid_name_match"]),
    (make_card("mep-023", "Mega Charizard X ex", "Promo", illustrator="Saboteri", official=0, set_name="MEP Black Star Promos", dex=[6]), 30, ["restockable?"]),
    (make_card("swsh7-215", "Umbreon VMAX", "Secret Rare", illustrator="KEIICHIRO ITO", official=203, dex=[197]), 95, []),
    (make_card("sv10.5b-172", "Zekrom ex", "Black White Rare", illustrator="takuyoa", official=86, dex=[644]), 65, []),
    (make_card("sv04.5-234", "Charizard ex", "Special illustration rare", illustrator="AKIRA EGAWA", official=91, dex=[6]), 95, []),
]


@pytest.mark.parametrize("card,expected,expected_flags", SAMPLES, ids=[c.id for c, _, _ in SAMPLES])
def test_sample_scores(rubric, card, expected, expected_flags):
    result = score_card(card, rubric)
    assert result.rubric_score == expected
    assert result.flags == expected_flags
    assert sum(c.points for c in result.components) == result.rubric_score


def test_unknown_rarity_uses_default_and_flags(rubric):
    result = score_card(make_card("x-001", "Ditto", "Amazing Rare", official=10, dex=[132]), rubric)
    assert result.tier == "unknown"
    assert result.rubric_score == 10
    assert "unknown_rarity" in result.flags


def test_missing_rarity_is_unknown(rubric):
    result = score_card(make_card("x-002", "Ditto", None, official=10, dex=[132]), rubric)
    assert result.tier == "unknown"
    assert "unknown_rarity" in result.flags


def test_trainer_without_dexid_gets_no_name_match_and_clamps_to_zero(rubric):
    result = score_card(make_card("x-003", "Eevee Bag", "Uncommon", official=10, category="Trainer"), rubric)
    keys = [c.key for c in result.components]
    assert not any(k.startswith("chase_pokemon") for k in keys)
    assert "no_dexid_name_match" not in result.flags
    assert result.rubric_score == 0
    assert "clamp" in keys


def test_trainer_sir_is_exempt_from_penalty(rubric):
    result = score_card(make_card("x-120", "Lillie's Resolve", "Special illustration rare", official=100, category="Trainer"), rubric)
    assert result.rubric_score == 65  # 60 + 5, no penalty


def test_promo_cap_records_delta(rubric):
    card = make_card("mep-050", "Umbreon ex", "Promo", illustrator="YASHIRO Nanaco", official=0, set_name="MEP Black Star Promos", dex=[197])
    result = score_card(card, rubric)
    assert result.rubric_score == 30
    cap = [c for c in result.components if c.key == "promo_cap"]
    assert cap and cap[0].points == -10
    assert "restockable?" in result.flags


def test_promo_detected_by_set_name_suffix(rubric):
    card = make_card("xyp-010", "Pikachu", "Rare", official=40, set_name="XY Black Star Promos", dex=[25])
    result = score_card(card, rubric)
    assert "restockable?" in result.flags
    assert result.rubric_score == 30  # 10 + 20, exactly at cap


def test_non_numeric_local_id_is_not_secret(rubric):
    card = make_card("mep-Museum", "Pikachu", "Promo", official=0, set_name="MEP Black Star Promos", dex=[25])
    keys = [c.key for c in score_card(card, rubric).components]
    assert "secret_number" not in keys


def test_market_ignored_when_disabled(rubric):
    pricing = {"tcgplayer": {"unit": "USD", "holofoil": {"marketPrice": 1003.99, "highPrice": 5000}}}
    card = make_card("x-005", "Ditto", "Common", official=10, pricing=pricing)
    assert score_card(card, rubric).rubric_score == 0


def test_market_enabled_uses_market_price_only_and_caps():
    data = raw_rubric()
    data["market"]["enabled"] = True
    rubric = Rubric.model_validate(data)
    pricing = {"tcgplayer": {"unit": "USD", "holofoil": {"marketPrice": 1003.99, "highPrice": 5000}}}
    result = score_card(make_card("x-006", "Ditto", "Common", official=10, pricing=pricing), rubric)
    assert result.rubric_score == 10  # 2 per $100 -> 20, capped at max_points 10

    cheap = {"tcgplayer": {"normal": {"marketPrice": 6.0, "highPrice": 5000}}}
    assert score_card(make_card("x-007", "Ditto", "Common", official=10, pricing=cheap), rubric).rubric_score == 0


def test_rubric_rejects_unknown_default_tier():
    data = raw_rubric()
    data["rarity"]["default_tier"] = "nope"
    with pytest.raises(ValidationError):
        Rubric.model_validate(data)


def test_rubric_rejects_duplicate_label():
    data = raw_rubric()
    data["rarity"]["tier"][1]["labels"].append("Common")
    with pytest.raises(ValidationError):
        Rubric.model_validate(data)


def test_rubric_rejects_typo_key():
    data = raw_rubric()
    data["bonus"]["chase_pokemom"] = 20
    with pytest.raises(ValidationError):
        Rubric.model_validate(data)


def test_rubric_hash_is_short_hex():
    h = rubric_file_hash(RUBRIC_PATH)
    assert len(h) == 12
    int(h, 16)
