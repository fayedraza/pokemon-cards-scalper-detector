"""`scalp` entry point end to end against the TCGdex stand-in (no network, no API key)."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from netstubs import (
    CHASE_CARD_ID,
    EMPTY_SET_ID,
    MISSING_CARD_ID,
    RUBRIC_PATH,
    SET_ID,
    SETTINGS_PATH,
    STANDARD_CARDS,
    TCGDEX_BASE,
)
from scalp_agent.cli import app
from scalp_agent.overrides import OverrideStore

runner = CliRunner()


def invoke(tmp_path, *args, extra_env=None):
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    env = {
        "SCALP_DATA_DIR": str(tmp_path / "data"),
        "SCALP_RUBRIC": str(RUBRIC_PATH),
        "SCALP_SETTINGS": str(SETTINGS_PATH),
        "TCGDEX_BASE_URL": TCGDEX_BASE,
        "TCGDEX_CONCURRENCY": "4",
    }
    env.update(extra_env or {})
    return runner.invoke(app, ["--env-file", str(env_file), *args], env=env)


def json_out(result):
    text = result.stdout
    return json.loads(text[text.index("{\n"):])


def test_score_json_end_to_end(fake_tcgdex, tmp_path):
    result = invoke(tmp_path, "score", SET_ID, "--json")
    assert result.exit_code == 0, result.output
    batch = json_out(result)
    assert batch["set_id"] == SET_ID
    assert len(batch["scores"]) == len(STANDARD_CARDS)
    assert batch["failed_card_ids"] == [MISSING_CARD_ID]
    assert CHASE_CARD_ID in batch["stats"]["highest"]["card_ids"]
    for s in batch["scores"]:
        assert 0 <= s["rubric_score"] <= 100


def test_score_table_shows_stats(fake_tcgdex, tmp_path):
    result = invoke(tmp_path, "score", SET_ID, "--top", "2")
    assert result.exit_code == 0, result.output
    assert "Average" in result.output
    assert f"showing 2 of {len(STANDARD_CARDS)}" in result.output


def test_override_recalculates_and_survives_rescore(fake_tcgdex, tmp_path):
    assert invoke(tmp_path, "score", SET_ID, "--json").exit_code == 0
    before = json_out(invoke(tmp_path, "stats", SET_ID, "--json"))["stats"]

    result = invoke(tmp_path, "override", SET_ID, "161", "--score", "0",
                    "--reason-code", "overprinted", "--reason", "Distributor has cases")
    assert result.exit_code == 0, result.output
    after = json_out(invoke(tmp_path, "stats", SET_ID, "--json"))["stats"]
    assert after["lowest"]["score"] == 0
    assert [c["card_id"] for c in after["lowest"]["cards"]] == [CHASE_CARD_ID]
    assert after["overridden_count"] == 1
    assert after["average"] < before["average"]

    rescored = json_out(invoke(tmp_path, "score", SET_ID, "--json"))
    chase = next(s for s in rescored["scores"] if s["card_id"] == CHASE_CARD_ID)
    assert chase["override_score"] == 0
    events = OverrideStore(tmp_path / "data").read(SET_ID)
    assert [(e.source, e.override_score) for e in events] == [("cli", 0)]


@pytest.mark.parametrize("setup,args,code", [
    ("outage", ["score", SET_ID], 3),
    (None, ["score", "nosuchset"], 2),
    (None, ["score", EMPTY_SET_ID], 1),
    (None, ["stats", SET_ID], 2),  # no batch saved yet: "run scalp score first"
], ids=["outage", "unknown-set", "empty-set", "stats-before-score"])
def test_exit_codes(fake_tcgdex, tmp_path, setup, args, code):
    if setup == "outage":
        fake_tcgdex.status_overrides[f"sets/{SET_ID}"] = 503
    result = invoke(tmp_path, *args)
    assert result.exit_code == code, result.output


def test_agent_without_api_key_exits_2_and_touches_nothing(fake_tcgdex, tmp_path):
    result = invoke(tmp_path, "agent", SET_ID, extra_env={"ANTHROPIC_API_KEY": None})
    assert result.exit_code == 2
    assert "ANTHROPIC_API_KEY" in result.output
    assert fake_tcgdex.calls == []
