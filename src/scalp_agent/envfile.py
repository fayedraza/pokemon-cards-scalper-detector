"""Minimal .env loader (no dependency).

Lines are KEY=VALUE, optionally prefixed with `export `. Blank lines and
lines starting with # are skipped. Values may be wrapped in single or double
quotes; unquoted values may end with a ` # comment`. Variables already set in
the environment are never overridden. Values are never logged.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path


def load_env_file(
    path: str | Path,
    *,
    required: bool = False,
    environ: MutableMapping[str, str] | None = None,
) -> list[str]:
    """Load variables from `path` into `environ`; return the names that were set."""
    environ = os.environ if environ is None else environ
    p = Path(path)
    if not p.is_file():
        if required:
            raise FileNotFoundError(f"env file not found: {p}")
        return []

    loaded: list[str] = []
    for lineno, raw in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            raise ValueError(f"{p}:{lineno}: expected KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        else:
            hash_at = value.find(" #")
            if hash_at != -1:
                value = value[:hash_at].rstrip()
        if key in environ:
            continue
        environ[key] = value
        loaded.append(key)
    return loaded
