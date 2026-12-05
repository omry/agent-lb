from __future__ import annotations

from app.core import conversation_archive
from app.core.utils.request_id import reset_request_id, set_request_id
from tests.floor.conversation_archive_support import (
    _archive_lines,
    _archive_records,
    _ArchiveSettings,
)


def test_archive_json_writes_redacted_jsonl_record(monkeypatch, tmp_path):
    monkeypatch.setattr(
        conversation_archive,
        "get_settings",
        lambda: _ArchiveSettings(enabled=True, directory=tmp_path),
    )

    token = set_request_id("req_archive_1")
    try:
        conversation_archive.archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            account_id="acc_1",
            method="POST",
            url="https://chatgpt.com/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer secret",
                "api-key": "bare-secret",
                "api_key": "underscore-secret",
                "session_id": "sid_1",
                "x-session-token": "tok_1",
            },
            payload={"model": "gpt-5.4", "input": "привет без юникод-эскейпов"},
        )
    finally:
        reset_request_id(token)
    conversation_archive.flush_archive_writer()

    [record] = _archive_records(tmp_path)
    assert record["request_id"] == "req_archive_1"
    assert record["direction"] == "codex_to_server"
    assert record["kind"] == "responses"
    assert record["transport"] == "http"
    assert record["account_id"] == "acc_1"
    assert record["payload"] == {"model": "gpt-5.4", "input": "привет без юникод-эскейпов"}
    assert record["headers"] == {
        "Authorization": "[redacted]",
        "api-key": "[redacted]",
        "api_key": "[redacted]",
        "session_id": "sid_1",
        "x-session-token": "[redacted]",
    }
    [line] = _archive_lines(tmp_path)
    assert "привет без юникод-эскейпов" in line
    assert "\\u043f" not in line
