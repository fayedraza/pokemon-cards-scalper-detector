"""Regression tests for the fixes applied when finishing the run."""

from __future__ import annotations

import tomllib
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from scalp_agent.agent.loop import score_from_owner
from scalp_agent.agent.settings import AgentSettings
from scalp_agent.agent.tools import RubricLoadError, ToolError, ToolRuntime
from scalp_agent.batches import BatchNotFoundError
from scalp_agent.cli import EXIT_ERROR, EXIT_USAGE, exit_code_for
from scalp_agent.models import Batch, CardScore
from scalp_agent.overrides import OverrideStore, record_override, replay, revert_override
from scalp_agent.scoring.rubric import Rubric
from scalp_agent.stats import EmptyBatchError, compute_stats

RUBRIC_PATH = Path(__file__).resolve().parents[1] / "config" / "scalpability_rubric.toml"
SET_ID = "swsh7"


def wrapped(cause: BaseException) -> ToolError:
    try:
        raise ToolError("x") from cause
    except ToolError as exc:
        return exc


# --------------------------------------------------------------------------- exit codes

def test_exit_codes_follow_the_cause():
    assert exit_code_for(wrapped(BatchNotFoundError("no batch"))) == EXIT_USAGE
    assert exit_code_for(wrapped(EmptyBatchError("empty"))) == EXIT_ERROR
    assert exit_code_for(wrapped(RubricLoadError("bad rubric"))) == EXIT_ERROR
    assert exit_code_for(wrapped(ValueError("bad input"))) == EXIT_USAGE


def test_bad_rubric_is_a_rubric_load_error(tmp_path):
    bad = tmp_path / "rubric.toml"
    bad.write_text("this is = not [valid toml", encoding="utf-8")
    rt = ToolRuntime(AgentSettings(data_dir=tmp_path / "data", rubric_path=bad))
    with pytest.raises(ToolError) as exc:
        rt.call("score_set", {"set_id": "sv08.5"})
    assert isinstance(exc.value.__cause__, RubricLoadError)
    assert exit_code_for(exc.value) == EXIT_ERROR


# --------------------------------------------------------------------------- rubric bounds / signs

def raw() -> dict:
    with RUBRIC_PATH.open("rb") as fh:
        return tomllib.load(fh)


@pytest.mark.parametrize("mutate", [
    lambda d: d["score"].__setitem__("max", 150),
    lambda d: d["score"].__setitem__("min", -5),
    lambda d: d["bonus"].__setitem__("trainer_penalty", 10),
    lambda d: d["bonus"].__setitem__("chase_pokemon", -20),
])
def test_rubric_rejects_out_of_range_values(mutate):
    data = raw()
    mutate(data)
    with pytest.raises(ValidationError):
        Rubric.model_validate(data)


# --------------------------------------------------------------------------- override warnings / orphan revert

def make_batch(pairs, stamp="20250101T000000") -> Batch:
    scores = [CardScore(card_id=c, name=c, tier="T0", rubric_score=s) for c, s in pairs]
    return Batch(batch_id=f"{SET_ID}-{stamp}", set_id=SET_ID, set_name="Evolving Skies",
                 created_at=datetime(2025, 1, 1, tzinfo=timezone.utc), rubric_version="v",
                 rubric_hash="aaaaaaaaaaaa", scores=scores, stats=compute_stats(scores))


def test_warning_filter_uses_exact_card_id(tmp_path):
    store = OverrideStore(tmp_path)
    first = make_batch([("swsh7-1", 5), ("swsh7-10", 40)])
    record_override(store, first, "swsh7-10", override_score=0, reason_code="other", reason="overprint")
    rescored = make_batch([("swsh7-1", 5), ("swsh7-10", 50)], stamp="20250201T000000")
    res = record_override(store, rescored, "swsh7-1", override_score=0, reason_code="other", reason="bulk")
    assert any("swsh7-10" in w and "now scores 50" in w for w in res.warnings)


def test_orphaned_override_can_be_reverted(tmp_path):
    store = OverrideStore(tmp_path)
    full = make_batch([("swsh7-1", 5), ("swsh7-10", 40)])
    record_override(store, full, "swsh7-10", override_score=0, reason_code="other", reason="overprint")
    smaller = make_batch([("swsh7-1", 5)], stamp="20250201T000000")
    res = revert_override(store, smaller, "swsh7-10", reason="card was removed")
    assert res.event.action == "revert" and res.event.previous_effective_score == 0
    assert res.stats_before == res.stats_after
    assert replay(full, store.read(SET_ID)).active == {}


# --------------------------------------------------------------------------- score guard

def test_score_guard_ignores_digits_inside_ids():
    assert not score_from_owner(5, ["lower sv08.5-161 please"])
    assert not score_from_owner(161, ["lower sv08.5-161 please"])
    assert not score_from_owner(23, ["mep-023 is restockable"])
    assert score_from_owner(20, ["Set sv08.5-161 to 20, reason: overprinted"])
    assert score_from_owner(10, ["make mep-023 a 10"])
