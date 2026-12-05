"""Persistent control-repository index handling."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import MirrorRecord


class IndexStore:
    """Read and write the control repository's mirror relationship index."""

    def __init__(self, path: str | Path) -> None:
        """Initialize an index store for the given JSON path."""
        self.path = Path(path)

    def load(self) -> dict[int, MirrorRecord]:
        """Load records keyed by source repository ID."""
        if not self.path.exists():
            return {}
        payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        records = payload.get("repositories") or {}
        return {int(repository_id): MirrorRecord.from_dict(record) for repository_id, record in records.items()}

    def save(self, records: dict[int, MirrorRecord]) -> None:
        """Write the index atomically with stable formatting."""
        payload: dict[str, Any] = {
            "schema_version": 2,
            "repositories": {
                str(repository_id): record.to_dict()
                for repository_id, record in sorted(records.items())
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8-sig",
        )
        temporary_path.replace(self.path)
