from __future__ import annotations

from app.modules.conversation_archive import service as conversation_archive_service
from tests.floor.conversation_archive_support import (
    _ArchiveSettings,
)


def test_archive_service_rejects_path_traversal(monkeypatch, tmp_path):
    monkeypatch.setattr(
        conversation_archive_service,
        "get_settings",
        lambda: _ArchiveSettings(enabled=True, directory=tmp_path),
    )

    try:
        conversation_archive_service.read_archive_records(
            filename="../2026-04-29.jsonl.gz",
            limit=10,
            offset=0,
        )
    except conversation_archive_service.ConversationArchiveInvalidFileError:
        pass
    else:
        raise AssertionError("expected invalid archive file error")
