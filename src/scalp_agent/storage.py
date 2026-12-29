"""Small filesystem helpers shared by the override log and batch snapshots."""

from __future__ import annotations

import os
import re
from pathlib import Path

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_set_id(set_id: str) -> str:
    """Reject ids that could escape the data directory (e.g. '../x').

    TCGdex ids such as 'sv08.5', 'swsh7', 'mep' and 'P-A' all pass.
    """
    if not isinstance(set_id, str) or not _SAFE_ID_RE.match(set_id) or ".." in set_id:
        raise ValueError(f"invalid set id {set_id!r}")
    return set_id


def validate_file_id(value: str, what: str = "id") -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise ValueError(f"invalid {what} {value!r}")
    return value


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a temp file + os.replace so readers never see a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
