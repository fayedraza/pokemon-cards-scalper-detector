"""On-disk JSON cache for full TCGdex card payloads.

Layout: ``{directory}/{url-quoted card id}.json`` containing
``{"fetched_at": <ISO UTC>, "updated": <card.updated or null>, "card": <raw payload>}``.

Entries expire after ``ttl_seconds`` (``None`` = never expire). Set details are
never cached here because an upcoming set's card list can still change.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

log = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 24 * 60 * 60


class CardCache:
    def __init__(self, directory: str | Path, ttl_seconds: float | None = DEFAULT_TTL_SECONDS) -> None:
        self._dir = Path(directory)
        self._ttl = ttl_seconds

    @property
    def directory(self) -> Path:
        return self._dir

    def _path(self, card_id: str) -> Path:
        # Quote everything so ids like "mep-Museum" or anything with "/" are filesystem-safe.
        return self._dir / f"{quote(card_id, safe='-_.')}.json"

    def get(self, card_id: str) -> dict[str, Any] | None:
        """Return the cached raw card payload, or None if missing, expired or unreadable."""
        path = self._path(card_id)
        try:
            with path.open("r", encoding="utf-8") as fh:
                entry = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable cache entry %s: %s", path, exc)
            return None

        card = entry.get("card") if isinstance(entry, dict) else None
        if not isinstance(card, dict):
            return None

        if self._ttl is not None:
            try:
                fetched_at = datetime.fromisoformat(entry["fetched_at"])
            except (KeyError, TypeError, ValueError):
                return None
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - fetched_at).total_seconds()
            if age > self._ttl:
                return None
        return card

    def put(self, card_id: str, payload: dict[str, Any]) -> None:
        """Atomically write a raw card payload. Failures are logged, never raised."""
        entry = {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "updated": payload.get("updated"),
            "card": payload,
        }
        path = self._path(card_id)
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=self._dir, prefix=".tmp-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(entry, fh, ensure_ascii=False)
                os.replace(tmp_name, path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            log.warning("Could not write cache entry %s: %s", path, exc)
