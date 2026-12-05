from __future__ import annotations

import gzip
import json
from pathlib import Path


class _ArchiveSettings:
    def __init__(self, *, enabled: bool, directory: Path, queue_max_bytes: int = 8 * 1024 * 1024) -> None:
        self.conversation_archive_enabled = enabled
        self.conversation_archive_dir = directory
        self.conversation_archive_queue_max_bytes = queue_max_bytes


def _archive_records(directory: Path) -> list[dict[str, object]]:
    files = sorted(directory.glob("*.jsonl.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh.read().splitlines()]


def _archive_lines(directory: Path) -> list[str]:
    files = sorted(directory.glob("*.jsonl.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt", encoding="utf-8") as fh:
        return fh.read().splitlines()
