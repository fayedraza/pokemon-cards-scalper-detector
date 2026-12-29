"""Batch snapshots: data/batches/{set_id}/{batch_id}.json.

Snapshots hold rubric scores only. Overrides live exclusively in the override
log and are re-applied by scalp_agent.overrides.replay(), so the log is the
single source of truth.
"""

from __future__ import annotations

from pathlib import Path

from scalp_agent.models import Batch
from scalp_agent.stats import refresh_stats
from scalp_agent.storage import atomic_write_text, validate_file_id, validate_set_id


class BatchNotFoundError(FileNotFoundError):
    """No saved batch exists for the requested set."""


def batches_dir(data_dir: str | Path, set_id: str) -> Path:
    return Path(data_dir) / "batches" / validate_set_id(set_id)


def strip_overrides(batch: Batch) -> Batch:
    """Copy of the batch with every override cleared and stats recomputed."""
    scores = [
        s.model_copy(update={"override_score": None, "override_reason": None}) for s in batch.scores
    ]
    return refresh_stats(batch.model_copy(update={"scores": scores}))


def save_batch(batch: Batch, data_dir: str | Path) -> Path:
    """Persist the rubric-only snapshot atomically. Returns the file path."""
    validate_file_id(batch.batch_id, "batch id")
    clean = strip_overrides(batch)
    path = batches_dir(data_dir, batch.set_id) / f"{batch.batch_id}.json"
    atomic_write_text(path, clean.model_dump_json(indent=2) + "\n")
    return path


def load_batch(path: str | Path) -> Batch:
    return Batch.model_validate_json(Path(path).read_text(encoding="utf-8"))


def list_batch_paths(data_dir: str | Path, set_id: str) -> list[Path]:
    """Saved snapshots for a set, oldest first (batch ids end in a sortable UTC timestamp)."""
    directory = batches_dir(data_dir, set_id)
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.json") if p.is_file())


def latest_batch_path(data_dir: str | Path, set_id: str) -> Path | None:
    paths = list_batch_paths(data_dir, set_id)
    return paths[-1] if paths else None


def load_latest_batch(data_dir: str | Path, set_id: str) -> Batch:
    path = latest_batch_path(data_dir, set_id)
    if path is None:
        raise BatchNotFoundError(
            f"no saved batch for set {set_id!r}; run `scalp score {set_id}` first"
        )
    return load_batch(path)
