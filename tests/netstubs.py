"""Network stand-ins for TCGdex and the Claude Messages API.

Both are plain httpx.MockTransport handlers, so the real httpx and anthropic
client libraries run unchanged and nothing leaves the machine.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

ROOT = Path(__file__).resolve().parents[1]
RUBRIC_PATH = ROOT / "config" / "scalpability_rubric.toml"
SETTINGS_PATH = ROOT / "config" / "settings.toml"

TCGDEX_BASE = "https://api.tcgdex.net/v2/en"
TCGDEX_PREFIX = "/v2/en/"
SET_ID = "sv08.5"
SET_NAME = "Prismatic Evolutions"
CARD_COUNT = {"total": 180, "official": 131}
MISSING_CARD_ID = "sv08.5-999"
EMPTY_SET_ID = "sv99"
CHASE_CARD_ID = "sv08.5-161"


# --------------------------------------------------------------------------- TCGdex payloads

def tcgdex_card(
    local_id: str,
    name: str,
    rarity: str | None,
    *,
    category: str = "Pokemon",
    illustrator: str | None = None,
    dex: list[int] | None = None,
    cameo: list[int] | None = None,
    foils: tuple[str, ...] = (),
    set_card_count: dict[str, int] | None = CARD_COUNT,
    set_id: str = SET_ID,
    set_name: str = SET_NAME,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": f"{set_id}-{local_id}",
        "localId": local_id,
        "name": name,
        "category": category,
        "rarity": rarity,
        "set": {"id": set_id, "name": set_name},
        "updated": "2025-01-20T00:00:00+00:00",
    }
    if set_card_count is not None:
        payload["set"]["cardCount"] = dict(set_card_count)
    if illustrator:
        payload["illustrator"] = illustrator
    if dex:
        payload["dexId"] = list(dex)
    if cameo:
        payload["cameoDexIds"] = list(cameo)
    if foils:
        payload["variants_detailed"] = [{"type": "holo", "foil": f} for f in foils]
    return payload


STANDARD_CARDS: list[dict[str, Any]] = [
    tcgdex_card("001", "Exeggcute", "Common", illustrator="Iori Suzuki", dex=[102],
                foils=("pokeball", "masterball")),
    tcgdex_card("060", "Umbreon ex", "Double rare", illustrator="takuyoa", dex=[197]),
    tcgdex_card("131", "Treasure Tracker", "ACE SPEC Rare", category="Trainer", illustrator="inose yukie"),
    # No set.cardCount on purpose: the client must fill it from the set detail so the
    # secret-number rule (161 > 131) still fires.
    tcgdex_card("161", "Umbreon ex", "Special illustration rare", illustrator="YASHIRO Nanaco",
                dex=[197], cameo=[1024], set_card_count=None),
    tcgdex_card("180", "Terapagos ex", "Hyper rare", illustrator="5ban Graphics", dex=[1024],
                foils=("gold",)),
]


def standard_set() -> dict[str, Any]:
    briefs = [{"id": c["id"], "localId": c["localId"], "name": c["name"]} for c in STANDARD_CARDS]
    briefs.append({"id": MISSING_CARD_ID, "localId": "999", "name": "Not Yet Revealed"})
    return {
        "id": SET_ID,
        "name": SET_NAME,
        "releaseDate": "2025-01-17",
        "cardCount": dict(CARD_COUNT),
        "cards": briefs,
    }


def empty_set() -> dict[str, Any]:
    return {
        "id": EMPTY_SET_ID,
        "name": "Upcoming Set",
        "releaseDate": "2099-01-01",
        "cardCount": {"total": 0, "official": 0},
        "cards": [],
    }


class FakeTCGdex:
    """Stand-in for api.tcgdex.net/v2/en. Records every relative path requested."""

    def __init__(self) -> None:
        self.sets: dict[str, dict[str, Any]] = {SET_ID: standard_set(), EMPTY_SET_ID: empty_set()}
        self.cards: dict[str, dict[str, Any]] = {c["id"]: copy.deepcopy(c) for c in STANDARD_CARDS}
        self.calls: list[str] = []
        # relative path -> HTTP status returned on every request (e.g. 503 outage)
        self.status_overrides: dict[str, int] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", request.method
        assert request.url.host == "api.tcgdex.net", request.url
        assert "authorization" not in request.headers, "TCGdex is keyless; no auth header expected"
        path = request.url.path
        rel = path[len(TCGDEX_PREFIX):] if path.startswith(TCGDEX_PREFIX) else path
        rel = unquote(rel)
        self.calls.append(rel)

        if rel in self.status_overrides:
            return httpx.Response(self.status_overrides[rel], json={"error": "stubbed failure"})
        if rel == "sets":
            briefs = [
                {"id": s["id"], "name": s["name"], "cardCount": s["cardCount"]} for s in self.sets.values()
            ]
            briefs.append({"id": "A1", "name": "Genetic Apex", "cardCount": {"total": 286, "official": 226}})
            return httpx.Response(200, json=briefs)
        if rel.startswith("sets/"):
            found = self.sets.get(rel[len("sets/"):])
            if found is not None:
                return httpx.Response(200, json=found)
        if rel.startswith("cards/"):
            found = self.cards.get(rel[len("cards/"):])
            if found is not None:
                return httpx.Response(200, json=found)
        return httpx.Response(404, json={"error": "not found"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def card_calls(self) -> list[str]:
        return [c for c in self.calls if c.startswith("cards/")]


# --------------------------------------------------------------------------- Claude payloads

def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def tool_use_block(tool_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": args}


def claude_message(*content: dict[str, Any], stop_reason: str = "end_turn",
                   model: str = "claude-opus-5-5") -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


def claude_error(kind: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": message}}


class FakeClaude:
    """Scripted stand-in for POST /v1/messages behind a real anthropic.Anthropic client.

    queue() takes message dicts (HTTP 200) or (status, body) tuples for errors.
    """

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []

    def queue(self, *items: Any) -> None:
        self.script.extend(items)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append({
            "method": request.method,
            "path": request.url.path,
            "api_key": request.headers.get("x-api-key"),
            "body": body,
        })
        if not self.script:
            return httpx.Response(500, json=claude_error("api_error", "test script exhausted"))
        item = self.script.pop(0)
        if isinstance(item, tuple):
            status, payload = item
            return httpx.Response(status, json=payload)
        return httpx.Response(200, json=item)

    def client(self, api_key: str = "test-key") -> Any:
        import anthropic

        return anthropic.Anthropic(
            api_key=api_key,
            base_url="https://api.anthropic.test",
            http_client=httpx.Client(transport=httpx.MockTransport(self.handler)),
            max_retries=0,
        )
