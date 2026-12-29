"""Async HTTP client for the keyless TCGdex v2 API.

Endpoints (relative to base_url, default https://api.tcgdex.net/v2/en):
  GET sets              -> list of brief sets
  GET sets/{setId}      -> set detail with brief cards[]
  GET cards/{cardId}    -> full card (rarity, illustrator, variants_detailed, dexId, ...)

Every card needs its own lookup, so ``fetch_set_cards`` runs them concurrently
under a semaphore, with retries on network errors, HTTP 429 and 5xx.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from scalp_agent.models import Card, SetBrief, SetDetail
from scalp_agent.tcgdex.cache import CardCache

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.tcgdex.net/v2/en"
DEFAULT_USER_AGENT = "scalp-agent/0.1 (+card-shop scalpability scoring)"

# TCG Pocket (digital-only) set ids: A1, A1a, A2, B1, B2a, ..., P-A.
_POCKET_SET_ID = re.compile(r"^[AB]\d|^P-A$")


def is_pocket_set(set_id: str) -> bool:
    return bool(_POCKET_SET_ID.match(set_id))


class TCGdexError(Exception):
    """Base error for TCGdex calls (bad response, unexpected status, invalid JSON)."""


class TCGdexNotFound(TCGdexError):
    """The set or card does not exist (HTTP 404 or empty body)."""


class TCGdexUnavailable(TCGdexError):
    """TCGdex could not be reached after all retries (network error, 429 or 5xx)."""


@dataclass
class SetFetchResult:
    set: SetDetail
    cards: list[Card] = field(default_factory=list)
    # card_id -> error message, for lookups that failed after retries or failed validation.
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def failed_card_ids(self) -> list[str]:
        return list(self.failed)


ProgressCallback = Callable[[int, int], None]


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


class TCGdexClient:
    """Use as ``async with TCGdexClient(...) as client:``."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        concurrency: int = 8,
        timeout_s: float = 15.0,
        max_retries: int = 3,
        backoff_s: float = 0.5,
        max_backoff_s: float = 30.0,
        cache: CardCache | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        # Trailing slash so relative paths ("sets/sv08.5") append to /v2/en/.
        self._base_url = base_url.rstrip("/") + "/"
        self._max_retries = max_retries
        self._backoff = backoff_s
        self._max_backoff = max_backoff_s
        self._cache = cache
        self._sem = asyncio.Semaphore(concurrency)
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_s),
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            follow_redirects=True,
            transport=transport,
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    async def __aenter__(self) -> "TCGdexClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ HTTP

    async def _get_json(self, path: str) -> Any:
        attempts = self._max_retries + 1
        reason = "unknown error"
        for attempt in range(attempts):
            retry_after: float | None = None
            try:
                async with self._sem:
                    resp = await self._http.get(path)
            except httpx.TransportError as exc:  # includes timeouts and connection errors
                reason = f"{type(exc).__name__}: {exc}"
            else:
                status = resp.status_code
                if status == 404:
                    raise TCGdexNotFound(f"Not found: {self._base_url}{path}")
                if status == 429 or status >= 500:
                    reason = f"HTTP {status}"
                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                elif resp.is_error:
                    raise TCGdexError(f"HTTP {status} for {self._base_url}{path}")
                else:
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        raise TCGdexError(f"Invalid JSON from {self._base_url}{path}") from exc
                    if payload is None:
                        raise TCGdexNotFound(f"Empty response for {self._base_url}{path}")
                    return payload

            if attempt == attempts - 1:
                break
            base_delay = self._backoff * (2**attempt)
            delay = retry_after if retry_after is not None else base_delay
            delay = min(delay, self._max_backoff) + random.uniform(0, base_delay * 0.25)
            log.warning(
                "TCGdex %s failed (%s); retry %d/%d in %.2fs",
                path, reason, attempt + 1, self._max_retries, delay,
            )
            await asyncio.sleep(delay)

        raise TCGdexUnavailable(
            f"TCGdex unavailable for {self._base_url}{path} after {attempts} attempt(s): {reason}"
        )

    # ------------------------------------------------------------- endpoints

    async def list_sets(self, *, include_pocket: bool = False, search: str | None = None) -> list[SetBrief]:
        payload = await self._get_json("sets")
        if not isinstance(payload, list):
            raise TCGdexError("Expected a list from /sets")
        sets = [SetBrief.model_validate(item) for item in payload]
        if not include_pocket:
            sets = [s for s in sets if not is_pocket_set(s.id)]
        if search:
            needle = search.strip().lower()
            sets = [s for s in sets if needle in s.id.lower() or needle in s.name.lower()]
        return sets

    async def get_set(self, set_id: str) -> SetDetail:
        payload = await self._get_json(f"sets/{quote(set_id, safe='')}")
        if not isinstance(payload, dict):
            raise TCGdexError(f"Expected an object from /sets/{set_id}")
        return SetDetail.model_validate(payload)

    async def get_card(self, card_id: str, *, refresh: bool = False) -> Card:
        if self._cache is not None and not refresh:
            cached = self._cache.get(card_id)
            if cached is not None:
                try:
                    return Card.model_validate(cached)
                except ValidationError:
                    log.warning("Cached card %s no longer validates; refetching", card_id)

        payload = await self._get_json(f"cards/{quote(card_id, safe='')}")
        if not isinstance(payload, dict):
            raise TCGdexError(f"Expected an object from /cards/{card_id}")
        card = Card.model_validate(payload)  # validate before caching
        if self._cache is not None:
            self._cache.put(card_id, payload)
        return card

    async def fetch_set_cards(
        self,
        set_id: str,
        *,
        refresh: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> SetFetchResult:
        """Fetch a set and the full details of every card in it.

        Raises TCGdexNotFound / TCGdexUnavailable only if the *set* lookup fails.
        Per-card failures are collected in ``SetFetchResult.failed``. Card order
        follows the set's card list.
        """
        set_detail = await self.get_set(set_id)
        card_ids = list(dict.fromkeys(c.id for c in set_detail.cards))  # dedupe, keep order
        total = len(card_ids)
        done = 0

        async def fetch_one(card_id: str) -> tuple[str, Card | None, str | None]:
            nonlocal done
            try:
                card = await self.get_card(card_id, refresh=refresh)
                if card.set.cardCount is None:
                    card = card.model_copy(
                        update={"set": card.set.model_copy(update={"cardCount": set_detail.cardCount})}
                    )
                return card_id, card, None
            except (TCGdexError, ValidationError) as exc:
                log.warning("Card %s failed: %s", card_id, exc)
                return card_id, None, f"{type(exc).__name__}: {exc}"
            finally:
                done += 1
                if on_progress is not None:
                    on_progress(done, total)

        results = await asyncio.gather(*(fetch_one(cid) for cid in card_ids))

        out = SetFetchResult(set=set_detail)
        for card_id, card, error in results:
            if card is not None:
                out.cards.append(card)
            else:
                out.failed[card_id] = error or "unknown error"
        return out
