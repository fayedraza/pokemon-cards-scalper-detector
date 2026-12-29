"""Fetch -> score -> save -> override -> stats, through the real httpx and anthropic
clients talking to in-process stand-ins (no network, no API key)."""

from __future__ import annotations

import copy
import json

import anthropic
import pytest

from netstubs import (
    CARD_COUNT,
    CHASE_CARD_ID,
    EMPTY_SET_ID,
    MISSING_CARD_ID,
    RUBRIC_PATH,
    SET_ID,
    STANDARD_CARDS,
    claude_error,
    claude_message,
    text_block,
    tool_use_block,
)
from scalp_agent.agent.loop import AgentSession, run_interactive
from scalp_agent.agent.tools import TOOL_DEFINITIONS, ToolError, ToolRuntime
from scalp_agent.models import Card
from scalp_agent.overrides import OverrideStore
from scalp_agent.scoring import Rubric, score_cards
from scalp_agent.stats import EmptyBatchError, compute_stats
from scalp_agent.tcgdex import TCGdexNotFound, TCGdexUnavailable

FORBIDDEN_PARAMS = {"temperature", "top_p", "top_k", "tool_choice"}
OWNER_OVERRIDE = "Set sv08.5-161 to 20, reason: Distributor has cases."
OVERRIDE_ARGS = {
    "set_id": SET_ID,
    "card_id": CHASE_CARD_ID,
    "override_score": 20,
    "reason_code": "overprinted",
    "reason": "distributor has cases",
}


def expected_scores(fake, skip=()):
    """Score the stub payloads with the pure scorer (cardCount filled as the client does)."""
    rubric = Rubric.from_toml(RUBRIC_PATH)
    cards = []
    for brief in fake.sets[SET_ID]["cards"]:
        payload = fake.cards.get(brief["id"])
        if payload is None or brief["id"] in skip:
            continue
        p = copy.deepcopy(payload)
        p["set"].setdefault("cardCount", dict(CARD_COUNT))
        cards.append(Card.model_validate(p))
    return score_cards(cards, rubric)


def tool_results_in(body):
    last = body["messages"][-1]
    assert last["role"] == "user"
    return [b for b in last["content"] if b.get("type") == "tool_result"]


def scripted_input(*answers):
    it = iter(answers)

    def fn(_prompt):
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None

    return fn


# --------------------------------------------------------------------------- tools vs stub TCGdex

def test_score_set_matches_pure_scoring(fake_tcgdex, net_settings):
    rt = ToolRuntime(net_settings)
    out = rt.call("score_set", {"set_id": SET_ID})

    scores = expected_scores(fake_tcgdex)
    exp = compute_stats(scores)
    stats = out["stats"]
    assert stats["count"] == exp.count == len(STANDARD_CARDS)
    assert stats["lowest"]["score"] == exp.lowest.score
    assert stats["highest"]["score"] == exp.highest.score
    assert stats["average"] == exp.average
    assert [c["card_id"] for c in stats["highest"]["cards"]] == exp.highest.card_ids
    assert CHASE_CARD_ID in exp.highest.card_ids  # the SIR chase card is the hotspot
    assert out["failed_card_ids"] == [MISSING_CARD_ID]
    assert out["unknown_rarity_labels"] == []
    assert list((net_settings.data_dir / "batches" / SET_ID).glob("*.json"))

    by_id = {s.card_id: s for s in scores}
    detail = rt.call("get_card_scores", {"set_id": SET_ID, "card_ids": [CHASE_CARD_ID]})
    card = detail["cards"][0]
    assert card["rubric_score"] == by_id[CHASE_CARD_ID].rubric_score
    assert sum(c["points"] for c in card["components"]) == card["rubric_score"]
    if Rubric.from_toml(RUBRIC_PATH).bonus.secret_number:
        # set.cardCount was missing on this card; the client filled it from the set detail
        assert any(c["key"] == "secret_number" for c in card["components"])


def test_card_cache_skips_network_on_rescore(fake_tcgdex, net_settings):
    rt = ToolRuntime(net_settings)
    rt.call("score_set", {"set_id": SET_ID})
    assert len(fake_tcgdex.card_calls()) == len(STANDARD_CARDS) + 1

    fake_tcgdex.calls.clear()
    rt.call("score_set", {"set_id": SET_ID})
    assert fake_tcgdex.card_calls() == [f"cards/{MISSING_CARD_ID}"]  # 404s are never cached
    assert f"sets/{SET_ID}" in fake_tcgdex.calls  # set detail is always re-read

    fake_tcgdex.calls.clear()
    rt.call("score_set", {"set_id": SET_ID, "refresh": True})
    assert len(fake_tcgdex.card_calls()) == len(STANDARD_CARDS) + 1


def test_set_outage_becomes_tool_error(fake_tcgdex, net_settings):
    fake_tcgdex.status_overrides[f"sets/{SET_ID}"] = 503
    with pytest.raises(ToolError) as exc:
        ToolRuntime(net_settings).call("score_set", {"set_id": SET_ID})
    assert isinstance(exc.value.__cause__, TCGdexUnavailable)
    assert fake_tcgdex.calls.count(f"sets/{SET_ID}") == 2  # first try + one retry


def test_card_outage_is_reported_not_dropped(fake_tcgdex, net_settings):
    fake_tcgdex.status_overrides["cards/sv08.5-060"] = 503
    out = ToolRuntime(net_settings).call("score_set", {"set_id": SET_ID})
    assert out["failed_card_ids"] == ["sv08.5-060", MISSING_CARD_ID]
    exp = compute_stats(expected_scores(fake_tcgdex, skip={"sv08.5-060"}))
    assert out["stats"]["count"] == exp.count == len(STANDARD_CARDS) - 1
    assert out["stats"]["average"] == exp.average


def test_unknown_set_becomes_tool_error(fake_tcgdex, net_settings):
    with pytest.raises(ToolError, match="list_sets") as exc:
        ToolRuntime(net_settings).call("score_set", {"set_id": "nosuchset"})
    assert isinstance(exc.value.__cause__, TCGdexNotFound)


def test_empty_upcoming_set_becomes_tool_error(fake_tcgdex, net_settings):
    with pytest.raises(ToolError) as exc:
        ToolRuntime(net_settings).call("score_set", {"set_id": EMPTY_SET_ID})
    assert isinstance(exc.value.__cause__, EmptyBatchError)
    assert not (net_settings.data_dir / "batches" / EMPTY_SET_ID).exists()


def test_list_sets_via_stub(fake_tcgdex, net_settings):
    rt = ToolRuntime(net_settings)
    assert [s["id"] for s in rt.call("list_sets", {})["sets"]] == [SET_ID, EMPTY_SET_ID]
    assert "A1" in [s["id"] for s in rt.call("list_sets", {"include_pocket": True})["sets"]]
    assert [s["id"] for s in rt.call("list_sets", {"search": "prismatic"})["sets"]] == [SET_ID]


# --------------------------------------------------------------------------- agent over the real SDK

def test_agent_scores_and_overrides_over_real_sdk(fake_tcgdex, fake_claude, net_settings):
    fake_claude.queue(
        claude_message(text_block("Scoring the set."),
                       tool_use_block("toolu_01", "score_set", {"set_id": SET_ID}), stop_reason="tool_use"),
        claude_message(text_block("Umbreon ex SIR is the hotspot.")),
        claude_message(tool_use_block("toolu_02", "apply_override", OVERRIDE_ARGS), stop_reason="tool_use"),
        claude_message(text_block("Logged.")),
    )
    runtime = ToolRuntime(net_settings)
    prompts: list[str] = []
    session = AgentSession(fake_claude.client(), net_settings, runtime.call,
                           confirm=lambda p: prompts.append(p) or True)

    r1 = session.send("Score sv08.5 and show me the hotspots")
    assert r1.tool_calls == ["score_set"]
    assert "hotspot" in r1.text

    req2 = fake_claude.requests[1]["body"]
    echoed = req2["messages"][1]
    assert echoed["role"] == "assistant"
    tu = next(b for b in echoed["content"] if b["type"] == "tool_use")
    assert (tu["id"], tu["name"], tu["input"]) == ("toolu_01", "score_set", {"set_id": SET_ID})
    res = tool_results_in(req2)
    assert res[0]["tool_use_id"] == "toolu_01" and res[0]["is_error"] is False
    payload = json.loads(res[0]["content"])
    exp = compute_stats(expected_scores(fake_tcgdex))
    assert payload["stats"]["highest"]["score"] == exp.highest.score
    assert payload["stats"]["average"] == exp.average
    assert payload["failed_card_ids"] == [MISSING_CARD_ID]

    r2 = session.send(OWNER_OVERRIDE)
    assert r2.tool_calls == ["apply_override"]
    assert prompts and CHASE_CARD_ID in prompts[0]
    events = OverrideStore(net_settings.data_dir).read(SET_ID)
    assert len(events) == 1
    assert events[0].source == "agent" and events[0].override_score == 20

    change = json.loads(tool_results_in(fake_claude.requests[3]["body"])[0]["content"])
    remaining = [s.rubric_score for s in expected_scores(fake_tcgdex) if s.card_id != CHASE_CARD_ID] + [20]
    assert change["stats_before"]["highest"] == exp.highest.score
    assert change["stats_after"]["highest"] == max(remaining)
    assert change["stats_after"]["lowest"] == min(remaining)
    current = runtime.call("get_batch_stats", {"set_id": SET_ID})["stats"]
    assert current["average"] == change["stats_after"]["average"]
    assert current["overridden_count"] == 1

    assert len(fake_claude.requests) == 4
    tool_names = {t["name"] for t in TOOL_DEFINITIONS}
    for req in fake_claude.requests:
        assert req["method"] == "POST" and req["path"] == "/v1/messages"
        assert req["api_key"] == "test-key"
        body = req["body"]
        assert not FORBIDDEN_PARAMS & set(body), body.keys()
        assert body["model"] == net_settings.model
        assert body["max_tokens"] == net_settings.max_tokens
        assert {t["name"] for t in body["tools"]} == tool_names
        assert isinstance(body["system"], str) and body["system"]


def test_override_guard_refuses_paraphrase_over_real_sdk(fake_claude, net_settings):
    args = dict(OVERRIDE_ARGS, reason="the distributor restocks it")
    fake_claude.queue(
        claude_message(tool_use_block("toolu_01", "apply_override", args), stop_reason="tool_use"),
        claude_message(text_block("What is your reason?")),
    )
    calls = []
    session = AgentSession(fake_claude.client(), net_settings, lambda n, a: calls.append(n) or {})
    session.send("Set sv08.5-161 to 20 please")
    assert calls == []
    res = tool_results_in(fake_claude.requests[1]["body"])[0]
    assert res["is_error"] is True and "owner's own words" in res["content"]
    assert OverrideStore(net_settings.data_dir).read(SET_ID) == []


def test_api_error_rolls_back_then_retry_works(fake_claude, net_settings):
    fake_claude.queue(
        (500, claude_error("api_error", "overloaded")),
        claude_message(text_block("hi")),
    )
    session = AgentSession(fake_claude.client(), net_settings, lambda n, a: {})
    with pytest.raises(anthropic.APIStatusError):
        session.send("hello")
    assert session.messages == [] and session.owner_texts == []
    assert session.send("hello").text == "hi"


@pytest.mark.parametrize("status,kind,expected", [
    (401, "authentication_error", "API key"),
    (404, "not_found_error", "not found"),
])
def test_run_interactive_fatal_api_errors_exit_2(fake_claude, net_settings, status, kind, expected):
    fake_claude.queue((status, claude_error(kind, "stub")))
    out: list[str] = []
    code = run_interactive(None, settings=net_settings, client=fake_claude.client("bad-key"),
                           runtime=ToolRuntime(net_settings), input_fn=scripted_input("hello"),
                           print_fn=out.append)
    assert code == 2
    assert any(expected in line for line in out)


def test_run_interactive_rate_limit_keeps_session(fake_claude, net_settings):
    fake_claude.queue((429, claude_error("rate_limit_error", "slow down")))
    out: list[str] = []
    code = run_interactive(None, settings=net_settings, client=fake_claude.client(),
                           runtime=ToolRuntime(net_settings), input_fn=scripted_input("hello", "quit"),
                           print_fn=out.append)
    assert code == 0
    assert any("rate limit" in line.lower() for line in out)


def test_run_interactive_full_session(fake_tcgdex, fake_claude, net_settings):
    fake_claude.queue(
        claude_message(tool_use_block("toolu_01", "score_set", {"set_id": SET_ID}), stop_reason="tool_use"),
        claude_message(text_block("Hotspot: Umbreon ex SIR.")),
        claude_message(tool_use_block("toolu_02", "apply_override", OVERRIDE_ARGS), stop_reason="tool_use"),
        claude_message(text_block("Logged.")),
    )
    out: list[str] = []
    code = run_interactive(SET_ID, settings=net_settings, client=fake_claude.client(),
                           runtime=ToolRuntime(net_settings),
                           input_fn=scripted_input(OWNER_OVERRIDE, "y", "quit"), print_fn=out.append)
    assert code == 0
    assert any("[tool] score_set" in line for line in out)
    first_user = fake_claude.requests[0]["body"]["messages"][0]["content"][-1]["text"]
    assert SET_ID in first_user
    events = OverrideStore(net_settings.data_dir).read(SET_ID)
    assert [(e.card_id, e.override_score, e.source) for e in events] == [(CHASE_CARD_ID, 20, "agent")]
