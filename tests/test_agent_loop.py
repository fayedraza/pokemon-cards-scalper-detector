import copy
import tomllib
from datetime import datetime, timezone

import pytest

from scalp_agent.agent.loop import AgentSession, reason_from_owner, score_from_owner
from scalp_agent.agent.model_client import resolve_api_key
from scalp_agent.agent.settings import AgentConfigError, AgentSettings
from scalp_agent.agent.tools import ARG_MODELS, TOOL_DEFINITIONS, ToolError, ToolRuntime
from scalp_agent.batches import save_batch
from scalp_agent.models import Batch, CardScore
from scalp_agent.overrides import OverrideStore
from scalp_agent.stats import compute_stats


# --------------------------------------------------------------------------- fakes

class FakeResponse:
    def __init__(self, *blocks, stop="end_turn"):
        self.content = list(blocks)
        self.stop_reason = stop


def text(t):
    return {"type": "text", "text": t}


def tool_use(tid, name, args):
    return {"type": "tool_use", "id": tid, "name": name, "input": args}


class FakeMessages:
    def __init__(self, responses, fail_first=False):
        self.responses = list(responses)
        self.calls = []
        self.fail_first = fail_first

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError("boom")
        return self.responses.pop(0)


class FakeClient:
    def __init__(self, responses, fail_first=False):
        self.messages = FakeMessages(responses, fail_first)


class RecordingExecutor:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result if result is not None else {"ok": True}
        self.error = error

    def __call__(self, name, args):
        self.calls.append((name, args))
        if self.error:
            raise self.error
        return self.result


SETTINGS = AgentSettings(max_tool_rounds=2)


def tool_results(message):
    return [b for b in message["content"] if b["type"] == "tool_result"]


# --------------------------------------------------------------------------- loop

def test_tool_round_trip_and_request_params():
    client = FakeClient([
        FakeResponse(text("Scoring now."), tool_use("t1", "score_set", {"set_id": "sv08.5"}), stop="tool_use"),
        FakeResponse(text("Umbreon ex SIR is the hotspot.")),
    ])
    ex = RecordingExecutor({"stats": {"average": 12.0}})
    session = AgentSession(client, SETTINGS, ex)
    result = session.send("Score sv08.5")

    assert ex.calls == [("score_set", {"set_id": "sv08.5"})]
    assert result.tool_calls == ["score_set"]
    assert "hotspot" in result.text
    second = client.messages.calls[1]
    assert set(second) == {"model", "max_tokens", "system", "tools", "messages"}
    res = tool_results(second["messages"][-1])
    assert res[0]["tool_use_id"] == "t1" and res[0]["is_error"] is False
    assert '"average": 12.0' in res[0]["content"]


def test_tool_error_becomes_is_error():
    client = FakeClient([
        FakeResponse(tool_use("t1", "get_batch_stats", {"set_id": "zz"}), stop="tool_use"),
        FakeResponse(text("That set has not been scored yet.")),
    ])
    session = AgentSession(client, SETTINGS, RecordingExecutor(error=ToolError("call score_set first")))
    session.send("stats for zz")
    res = tool_results(client.messages.calls[1]["messages"][-1])[0]
    assert res["is_error"] is True and "score_set first" in res["content"]


def test_override_refused_without_owner_reason():
    client = FakeClient([
        FakeResponse(tool_use("t1", "apply_override", {
            "set_id": "mep", "card_id": "mep-023", "override_score": 10,
            "reason_code": "restockable_promo", "reason": "easily restocked"}), stop="tool_use"),
        FakeResponse(text("What's your reason?")),
    ])
    ex = RecordingExecutor()
    session = AgentSession(client, SETTINGS, ex)
    session.send("Set mep-023 to 10")
    assert ex.calls == []
    res = tool_results(client.messages.calls[1]["messages"][-1])[0]
    assert res["is_error"] is True and "owner's own words" in res["content"]


def test_override_refused_when_score_not_stated():
    client = FakeClient([
        FakeResponse(tool_use("t1", "apply_override", {
            "set_id": "mep", "card_id": "mep-023", "override_score": 15,
            "reason_code": "restockable_promo", "reason": "distributor restocks monthly"}), stop="tool_use"),
        FakeResponse(text("Which score?")),
    ])
    ex = RecordingExecutor()
    AgentSession(client, SETTINGS, ex).send("mep-023 is too high, distributor restocks monthly")
    assert ex.calls == []


@pytest.mark.parametrize("answer,expected_calls", [(True, 1), (False, 0)])
def test_override_with_owner_words_and_confirmation(answer, expected_calls):
    args = {"set_id": "mep", "card_id": "mep-023", "override_score": 10,
            "reason_code": "restockable_promo", "reason": "Distributor restocks monthly."}
    client = FakeClient([
        FakeResponse(tool_use("t1", "apply_override", args), stop="tool_use"),
        FakeResponse(text("Done.")),
    ])
    ex = RecordingExecutor()
    prompts = []
    session = AgentSession(client, SETTINGS, ex, confirm=lambda p: prompts.append(p) or answer)
    session.send("Make mep-023 a 10 — my distributor   restocks monthly")
    assert len(ex.calls) == expected_calls
    assert prompts and "mep-023" in prompts[0]


def test_round_limit_and_dangling_calls_answered_next_turn():
    responses = [FakeResponse(tool_use(f"t{i}", "get_batch_stats", {"set_id": "s"}), stop="tool_use") for i in range(4)]
    responses.append(FakeResponse(text("ok")))
    client = FakeClient(responses)
    ex = RecordingExecutor()
    session = AgentSession(client, SETTINGS, ex)

    result = session.send("loop forever")
    assert len(ex.calls) == 2
    assert result.hit_round_limit is True
    limit_msg = tool_results(client.messages.calls[3]["messages"][-1])[0]
    assert limit_msg["is_error"] and "limit" in limit_msg["content"]

    session.send("next question")
    last_user = client.messages.calls[4]["messages"][-1]
    assert last_user["role"] == "user"
    assert last_user["content"][0]["type"] == "tool_result" and last_user["content"][0]["tool_use_id"] == "t3"
    assert last_user["content"][-1] == {"type": "text", "text": "next question"}


def test_api_error_on_first_call_rolls_back():
    client = FakeClient([FakeResponse(text("hi"))], fail_first=True)
    session = AgentSession(client, SETTINGS, RecordingExecutor())
    with pytest.raises(RuntimeError):
        session.send("hello")
    assert session.messages == [] and session.owner_texts == []
    assert session.send("hello").text == "hi"
    assert len(session.messages) == 2


def test_guard_helpers():
    owner = ['Mega Charizard promo: set it to 10, "they restock it every month!"']
    assert reason_from_owner("They restock it every month", owner)
    assert not reason_from_owner("restocks monthly", owner)
    assert not reason_from_owner("it", owner)
    assert score_from_owner(10, owner)
    assert not score_from_owner(1, owner)
    assert not score_from_owner(True, owner)


# --------------------------------------------------------------------------- schemas & settings

def test_schemas_match_argument_models():
    assert {t["name"] for t in TOOL_DEFINITIONS} == set(ARG_MODELS)
    for tool in TOOL_DEFINITIONS:
        schema = tool["input_schema"]
        fields = ARG_MODELS[tool["name"]].model_fields
        assert set(schema["properties"]) == set(fields), tool["name"]
        for req in schema.get("required", []):
            assert fields[req].is_required(), (tool["name"], req)


def test_settings_file_and_env_override(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text('[agent]\nmodel = "from-file"\nmax_tool_rounds = 5\n[paths]\ndata_dir = "d"\n', encoding="utf-8")
    s = AgentSettings.load(path, env={"SCALP_MODEL": "from-env"})
    assert s.model == "from-env" and s.max_tool_rounds == 5 and str(s.data_dir) == "d"
    with pytest.raises(AgentConfigError):
        AgentSettings.load(tmp_path / "missing.toml", env={})
    with pytest.raises(AgentConfigError):
        AgentSettings.load(path, env={"TCGDEX_CONCURRENCY": "lots"})


def test_shipped_settings_parse():
    with open("config/settings.toml", "rb") as fh:
        tomllib.load(fh)
    assert AgentSettings.load("config/settings.toml", env={}).model


def test_missing_api_key_is_clear():
    with pytest.raises(AgentConfigError, match="ANTHROPIC_API_KEY"):
        resolve_api_key(env={})
    assert resolve_api_key(env={"ANTHROPIC_API_KEY": " k "}) == "k"


# --------------------------------------------------------------------------- runtime against real modules

def make_score(card_id, score, flags=()):
    return CardScore(card_id=card_id, name=f"Card {card_id}", local_id=card_id.rsplit("-", 1)[-1],
                     rarity="Common", tier="T0", rubric_score=score, components=[], flags=list(flags))


@pytest.fixture
def runtime(tmp_path):
    scores = [make_score("sv08.5-001", 5), make_score("sv08.5-060", 40),
              make_score("sv08.5-161", 95), make_score("sv08.5-180", 50, ["restockable?"])]
    batch = Batch(batch_id="sv08.5-20250101T000000", set_id="sv08.5", set_name="Prismatic Evolutions",
                  release_date=None, created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                  rubric_version="draft-1", rubric_hash="aaaaaaaaaaaa", scores=scores,
                  stats=compute_stats(scores))
    save_batch(batch, tmp_path)
    return ToolRuntime(AgentSettings(data_dir=tmp_path))


def test_runtime_override_flow(runtime, tmp_path):
    out = runtime.call("apply_override", {"set_id": "sv08.5", "card_id": "sv08.5-161", "override_score": 20,
                                          "reason_code": "overprinted", "reason": "Distributor has cases"})
    assert out["stats_before"]["highest"] == 95
    assert out["stats_after"] == {"count": 4, "lowest": 5, "highest": 50, "average": 28.8}
    assert out["logged"]["source"] == "agent"

    stats = runtime.call("get_batch_stats", {"set_id": "sv08.5"})["stats"]
    assert stats["highest"]["cards"][0]["card_id"] == "sv08.5-180" and stats["overridden_count"] == 1

    flagged = runtime.call("get_card_scores", {"set_id": "sv08.5", "flag": "restockable?"})
    assert [c["card_id"] for c in flagged["cards"]] == ["sv08.5-180"]

    log = runtime.call("get_override_log", {"set_id": "sv08.5"})
    assert log["active_overrides"] == {"sv08.5-161": 20}
    assert OverrideStore(tmp_path).read("sv08.5")[0].source == "agent"


@pytest.mark.parametrize("name,args", [
    ("apply_override", {"set_id": "sv08.5", "card_id": "sv08.5-500", "override_score": 1,
                        "reason_code": "other", "reason": "not a card"}),
    ("apply_override", {"set_id": "sv08.5", "card_id": "sv08.5-161", "override_score": 101,
                        "reason_code": "other", "reason": "too high"}),
    ("apply_override", {"set_id": "sv08.5", "card_id": "sv08.5-161", "override_score": 10,
                        "reason_code": "other", "reason": "x", "extra": 1}),
    ("revert_override", {"set_id": "sv08.5", "card_id": "sv08.5-161", "reason": "nothing active"}),
    ("get_batch_stats", {"set_id": "../etc"}),
    ("get_batch_stats", {"set_id": "nosuchset"}),
    ("no_such_tool", {}),
])
def test_runtime_errors_become_tool_errors(runtime, name, args):
    with pytest.raises(ToolError):
        runtime.call(name, args)
