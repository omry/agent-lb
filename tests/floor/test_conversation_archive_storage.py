from __future__ import annotations

import os
import stat

from app.core import conversation_archive
from tests.floor.conversation_archive_support import (
    _ArchiveSettings,
)


def test_archive_files_are_operator_only_even_with_permissive_umask(monkeypatch, tmp_path):
    archive_dir = tmp_path / "archive"
    monkeypatch.setattr(
        conversation_archive,
        "get_settings",
        lambda: _ArchiveSettings(enabled=True, directory=archive_dir),
    )
    old_umask = os.umask(0o022)
    try:
        conversation_archive.archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            payload={"text": "private"},
        )
        conversation_archive.flush_archive_writer()
    finally:
        os.umask(old_umask)

    [path] = list(archive_dir.glob("*.jsonl.gz"))
    assert stat.S_IMODE(archive_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
