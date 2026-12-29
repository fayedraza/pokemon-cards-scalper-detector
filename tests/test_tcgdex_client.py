import asyncio

import httpx
import pytest

from scalp_agent.tcgdex import (
    CardCache,
    TCGdexClient,
    TCGdexNotFound,
    TCGdexUnavailable,
)

BASE = "https://api.tcgdex.net/v2/en"

SET_PAYLOAD = {
    "id": "sv08.5",
    "name": "Prismatic Evolutions",
    "releaseDate": "2025-01-17",
    "cardCount": {"total": 180, "official": 131},
    "cards": [
        {"id": "sv08.5-001", "localId": "001", "name": "Exeggcute"},
        {"id": "sv08.5-161", "localId": "161", "name": "Umbreon ex"},
        {"id": "sv08.5-999", "localId": "999", "name": "Missing"},
    ],
}


def card_payload(card_id: str, local_id: str, name: str, rarity: str) -> dict:
    return {
        "id": card_id,
        "localId": local_id,
        "name": name,
        "category": "Pokemon",
        "rarity": rarity,
        "set": {"id": "sv08.5", "name": "Prismatic Evolutions", "cardCount": {"total": 180, "official": 131}},
    }


CARDS = {
    "sv08.5-001": card_payload("sv08.5-001", "001", "Exeggcute", "Common"),
    "sv08.5-161": card_payload("sv08.5-161", "161", "Umbreon ex", "Special illustration rare"),
}


def make_handler(calls: list[str], flaky: dict[str, int] | None = None):
    flaky = dict(flaky or {})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if flaky.get(path, 0) > 0:
            flaky[path] -= 1
            return httpx.Response(503)
        if path == "/v2/en/sets":
            return httpx.Response(200, json=[
                {"id": "sv08.5", "name": "Prismatic Evolutions", "cardCount": {"total": 180, "official": 131}},
                {"id": "A1", "name": "Genetic Apex", "cardCount": {"total": 286, "official": 226}},
                {"id": "P-A", "name": "Promo-A", "cardCount": {"total": 100, "official": 0}},
            ])
        if path == "/v2/en/sets/sv08.5":
            return httpx.Response(200, json=SET_PAYLOAD)
        if path.startswith("/v2/en/cards/"):
            card_id = path.rsplit("/", 1)[1]
            if card_id in CARDS:
                return httpx.Response(200, json=CARDS[card_id])
        return httpx.Response(404, json={"error": "not found"})

    return handler


def make_client(handler, **kwargs) -> TCGdexClient:
    return TCGdexClient(BASE, transport=httpx.MockTransport(handler), backoff_s=0, **kwargs)


def test_list_sets_excludes_pocket_by_default():
    async def run():
        async with make_client(make_handler([])) as client:
            physical = await client.list_sets()
            everything = await client.list_sets(include_pocket=True)
            searched = await client.list_sets(search="prismatic")
        return physical, everything, searched

    physical, everything, searched = asyncio.run(run())
    assert [s.id for s in physical] == ["sv08.5"]
    assert {s.id for s in everything} == {"sv08.5", "A1", "P-A"}
    assert [s.id for s in searched] == ["sv08.5"]


def test_fetch_set_cards_retries_and_reports_failures():
    calls: list[str] = []
    handler = make_handler(calls, flaky={"/v2/en/cards/sv08.5-161": 2})

    async def run():
        async with make_client(handler) as client:
            return await client.fetch_set_cards("sv08.5")

    result = asyncio.run(run())
    assert [c.id for c in result.cards] == ["sv08.5-001", "sv08.5-161"]
    assert result.failed_card_ids == ["sv08.5-999"]
    assert calls.count("/v2/en/cards/sv08.5-161") == 3  # two 503s, then success
    assert calls.count("/v2/en/cards/sv08.5-999") == 1  # 404 is not retried


def test_unknown_set_raises_not_found():
    async def run():
        async with make_client(make_handler([])) as client:
            await client.get_set("nope")

    with pytest.raises(TCGdexNotFound):
        asyncio.run(run())


def test_persistent_5xx_raises_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    async def run():
        async with make_client(handler, max_retries=2) as client:
            await client.get_set("sv08.5")

    with pytest.raises(TCGdexUnavailable):
        asyncio.run(run())


def test_cache_avoids_second_request(tmp_path):
    calls: list[str] = []
    cache = CardCache(tmp_path / "cards")

    async def run():
        async with make_client(make_handler(calls), cache=cache) as client:
            await client.get_card("sv08.5-161")
            await client.get_card("sv08.5-161")
            await client.get_card("sv08.5-161", refresh=True)

    asyncio.run(run())
    assert calls.count("/v2/en/cards/sv08.5-161") == 2  # first fetch + forced refresh
