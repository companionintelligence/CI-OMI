"""The local event database remains the source of truth until Memory accepts it."""

import asyncio
import logging
import time
from unittest.mock import patch

import pytest

from utils.event_logger import EventLogger
from utils.memory_sync import MemorySync, to_capture_event, validate_events_url


def event(event_id: str, timestamp: str = "2026-01-01T00:00:00-08:00") -> dict:
    return {
        "id": event_id,
        "timestamp": timestamp,
        "device_id": "test-device",
        "source": "microphone",
        "event_type": "speech_transcribed",
        "data": {"transcription": "PRIVATE-TRANSCRIPT-SENTINEL"},
        "confidence": 0.9,
    }


class Response:
    def __init__(self, status: int, receipt: dict):
        self.status = status
        self.receipt = receipt

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.receipt


class Session:
    def __init__(self, response: Response):
        self.response = response
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.response


def test_memory_endpoint_must_keep_payload_and_key_off_plain_networks():
    assert validate_events_url("https://memory.example/v1/events")
    assert validate_events_url("http://127.0.0.1:3000/api/v1/events")
    for url in (
        "http://memory.example/v1/events",
        "https://user:pass@memory.example/v1/events",
        "https://memory.example/v1/events?token=secret",
        "https://memory.example/other",
    ):
        with pytest.raises(ValueError):
            validate_events_url(url)


def test_event_mapping_keeps_stable_identity_and_normalizes_time():
    record = to_capture_event(event("source-123"))
    assert record == {
        "source_system": "omi",
        "source_id": "source-123",
        "kind": "omi.speech_transcribed",
        "occurred_at": "2026-01-01T08:00:00Z",
        "payload": {
            "device_id": "test-device",
            "source": "microphone",
            "data": {"transcription": "PRIVATE-TRANSCRIPT-SENTINEL"},
        },
        "confidence_score": 0.9,
    }


def test_partial_receipt_retries_only_rejected_rows_after_restart(tmp_path, caplog):
    db = tmp_path / "data" / "events.db"
    backup = tmp_path / "data" / "backup.json"
    caplog.set_level(logging.WARNING)

    async def exercise():
        logger = EventLogger(str(db), str(backup), memory_sync_enabled=True)
        try:
            await logger.initialize()
            await logger.log_event(event("one"))
            await logger.log_event(event("two"))

            worker = MemorySync(logger, "https://memory.example/v1/events", "test-api-key")
            session = Session(Response(200, {
                "ingested": 1, "duplicate": 0,
                "rejected": [{"index": 1, "reason": "retry later"}],
            }))
            assert await worker.deliver_once(session)
            assert session.requests[0][1]["headers"] == {"x-api-key": "test-api-key"}
            assert session.requests[0][1]["allow_redirects"] is False
            assert [row["source_id"] for row in session.requests[0][1]["json"]["events"]] == ["one", "two"]
            assert await logger.get_pending_memory_events() == []
        finally:
            await logger.close()

        # Delivery state survives process restart. A due retry contains only
        # the rejected row; Memory's source triple makes replay idempotent.
        reopened = EventLogger(str(db), str(backup), memory_sync_enabled=True)
        try:
            await reopened.initialize()
            after_retry = time.time() + 31
            with patch.object(time, "time", return_value=after_retry):
                pending = await reopened.get_pending_memory_events()
            assert [row["id"] for row in pending] == ["two"]

            retry = MemorySync(reopened, "https://memory.example/v1/events", "test-api-key")
            session = Session(Response(200, {"ingested": 1, "duplicate": 0, "rejected": []}))
            with patch.object(time, "time", return_value=after_retry):
                assert await retry.deliver_once(session)
            assert await reopened.get_pending_memory_events() == []
        finally:
            await reopened.close()

    asyncio.run(exercise())
    assert "PRIVATE-TRANSCRIPT-SENTINEL" not in caplog.text


def test_bad_receipt_never_acknowledges_and_retention_preserves_unsent(tmp_path, caplog):
    db = tmp_path / "data" / "events.db"
    backup = tmp_path / "data" / "backup.json"
    caplog.set_level(logging.WARNING)

    async def exercise():
        logger = EventLogger(str(db), str(backup), memory_sync_enabled=True)
        try:
            await logger.initialize()
            await logger.log_event(event("old", "2020-01-01T00:00:00Z"))
            await logger.log_event(event("old-sent", "2020-01-01T00:00:00Z"))
            await logger.mark_memory_synced(["old-sent"])
            worker = MemorySync(logger, "https://memory.example/v1/events", "test-api-key")
            session = Session(Response(200, {"ingested": 1, "duplicate": 0, "rejected": [{"index": 0}]}))
            assert await worker.deliver_once(session)
            await logger.cleanup_old_events(days=30)
            assert await logger.get_event_count() == 1
            with patch.object(time, "time", return_value=time.time() + 31):
                assert [row["id"] for row in await logger.get_pending_memory_events()] == ["old"]
        finally:
            await logger.close()

    asyncio.run(exercise())
    assert "PRIVATE-TRANSCRIPT-SENTINEL" not in caplog.text


def test_legacy_bad_timestamp_does_not_block_other_events(tmp_path, caplog):
    db = tmp_path / "data" / "events.db"
    backup = tmp_path / "data" / "backup.json"
    caplog.set_level(logging.WARNING)

    async def exercise():
        logger = EventLogger(str(db), str(backup), memory_sync_enabled=True)
        try:
            await logger.initialize()
            await logger.log_event(event("bad-time", "not-a-timestamp"))
            await logger.log_event(event("good-time"))
            worker = MemorySync(logger, "https://memory.example/v1/events", "test-api-key")
            session = Session(Response(200, {"ingested": 1, "duplicate": 0, "rejected": []}))
            assert await worker.deliver_once(session)
            assert [row["source_id"] for row in session.requests[0][1]["json"]["events"]] == ["good-time"]
            assert await logger.get_pending_memory_events() == []
            with patch.object(time, "time", return_value=time.time() + 31):
                assert [row["id"] for row in await logger.get_pending_memory_events()] == ["bad-time"]
        finally:
            await logger.close()

    asyncio.run(exercise())
    assert "PRIVATE-TRANSCRIPT-SENTINEL" not in caplog.text
