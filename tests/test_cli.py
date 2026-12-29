import json
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from scalp_agent.batches import save_batch
from scalp_agent.cli import app
from scalp_agent.envfile import load_env_file
from scalp_agent.models import Batch, CardScore
from scalp_agent.overrides import OverrideStore
from scalp_agent.stats import compute_stats

runner = CliRunner()


def make_score(card_id, score, flags=()):
    return CardScore(card_id=card_id, name=f"Card {card_id}", local_id=card_id.rsplit("-", 1)[-1],
                     rarity="Common", tier="T0", rubric_score=score, components=[], flags=list(flags))


@pytest.fixture
def data_dir(tmp_path):
    scores = [make_score("sv08.5-001", 5), make_score("sv08.5-060", 40),
              make_score("sv08.5-161", 95), make_score("sv08.5-180", 50, ["restockable?"])]
    batch = Batch(batch_id="sv08.5-20250101T000000", set_id="sv08.5", set_name="Prismatic Evolutions",
                  release_date=None, created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                  rubric_version="draft-1", rubric_hash="aaaaaaaaaaaa", scores=scores,
                  stats=compute_stats(scores))
    d = tmp_path / "data"
    save_batch(batch, d)
    return d


def invoke(data_dir, *args):
    empty_env = data_dir.parent / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    return runner.invoke(app, ["--env-file", str(empty_env), *args], env={"SCALP_DATA_DIR": str(data_dir)})


def test_stats_json(data_dir):
    result = invoke(data_dir, "stats", "sv08.5", "--json")
    assert result.exit_code == 0, result.output
    stats = json.loads(result.stdout)["stats"]
    assert stats["highest"]["score"] == 95 and stats["lowest"]["score"] == 5


def test_override_then_stats_recalculated(data_dir):
    result = invoke(data_dir, "override", "sv08.5", "161", "--score", "20",
                    "--reason-code", "overprinted", "--reason", "Distributor has cases")
    assert result.exit_code == 0, result.output
    events = OverrideStore(data_dir).read("sv08.5")
    assert events[-1].source == "cli" and events[-1].override_score == 20
    assert events[-1].reason == "Distributor has cases"

    stats = json.loads(invoke(data_dir, "stats", "sv08.5", "--json").stdout)["stats"]
    assert stats["highest"]["score"] == 50 and stats["overridden_count"] == 1


@pytest.mark.parametrize("args", [
    ["override", "sv08.5", "sv08.5-999", "--score", "10", "--reason-code", "other", "--reason", "nope"],
    ["override", "sv08.5", "161", "--score", "10", "--reason-code", "bogus", "--reason", "nope"],
    ["override", "sv08.5", "161", "--score", "101", "--reason-code", "other", "--reason", "nope"],
    ["stats", "nosuchset"],
    ["explain", "sv08.5", "999"],
])
def test_bad_arguments_exit_2(data_dir, args):
    assert invoke(data_dir, *args).exit_code == 2


def test_env_file_parsing(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        "# comment\n"
        "export A=1\n"
        "B=\"two words\"\n"
        "C=plain # trailing comment\n"
        "EXISTING=new\n",
        encoding="utf-8",
    )
    env = {"EXISTING": "old"}
    loaded = load_env_file(p, environ=env)
    assert env == {"A": "1", "B": "two words", "C": "plain", "EXISTING": "old"}
    assert sorted(loaded) == ["A", "B", "C"]


def test_env_file_missing_and_malformed(tmp_path):
    assert load_env_file(tmp_path / "none.env", environ={}) == []
    with pytest.raises(FileNotFoundError):
        load_env_file(tmp_path / "none.env", required=True, environ={})
    bad = tmp_path / "bad.env"
    bad.write_text("not a pair\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_env_file(bad, environ={})
