"""Opt-in, durable delivery of local Omi events to Companion Memory."""

import asyncio
import logging
import math
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger(__name__)


def validate_events_url(url: str) -> str:
    """Keep credentials off the URL and plaintext traffic on loopback only."""
    parsed = urlsplit(url)
    if (
        parsed.path not in {"/v1/events", "/api/v1/events"}
        or parsed.query or parsed.fragment or parsed.username or parsed.password
        or not parsed.hostname
    ):
        raise ValueError("COMPANION_MEMORY_EVENTS_URL must be a plain /v1/events URL")
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return url
    raise ValueError("Companion Memory sync requires HTTPS except on loopback")


def to_capture_event(event: dict) -> dict:
    """Preserve Omi's event identity and payload under Memory's v1 schema."""
    occurred = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if occurred.tzinfo is None:
        # Existing Omi capture rows use local wall time without an offset.
        occurred = occurred.astimezone()
    occurred_at = occurred.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "device_id": event["device_id"],
        "source": event["source"],
        "data": event["data"],
    }
    for field in ("location", "session_id"):
        if event.get(field) is not None:
            payload[field] = event[field]
    record = {
        "source_system": "omi",
        "source_id": event["id"],
        "kind": f"omi.{event['event_type']}",
        "occurred_at": occurred_at,
        "payload": payload,
    }
    confidence = event.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        if math.isfinite(confidence) and 0 <= confidence <= 1:
            record["confidence_score"] = confidence
    return record


class MemorySync:
    """Retry failed deliveries from SQLite; mark only acknowledged IDs sent."""

    def __init__(self, event_logger, events_url: str, api_key: str):
        self.event_logger = event_logger
        self.events_url = validate_events_url(events_url)
        self.api_key = api_key.strip()
        if not self.api_key:
            raise ValueError("COMPANION_MEMORY_API_KEY is required for Memory sync")

    async def deliver_once(self, session: aiohttp.ClientSession) -> bool:
        events = await self.event_logger.get_pending_memory_events()
        if not events:
            return False

        ids = []
        records = []
        invalid_ids = []
        for event in events:
            try:
                records.append(to_capture_event(event))
                ids.append(event["id"])
            except (ValueError, TypeError, KeyError):
                invalid_ids.append(event["id"])
        if invalid_ids:
            await self.event_logger.defer_memory_events(invalid_ids)
            logger.warning("Memory sync retained %d unmappable events for retry", len(invalid_ids))
        if not ids:
            return True

        try:
            async with session.post(
                self.events_url,
                json={"events": records},
                headers={"x-api-key": self.api_key},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logger.warning("Memory sync deferred %d events after HTTP %d", len(ids), response.status)
                    await self.event_logger.defer_memory_events(ids)
                    return True
                receipt = await response.json()

            rejected = receipt.get("rejected")
            ingested = receipt.get("ingested")
            duplicate = receipt.get("duplicate")
            if not isinstance(rejected, list) or not isinstance(ingested, int) or not isinstance(duplicate, int):
                raise ValueError("Malformed Memory receipt")
            indexes = [item.get("index") for item in rejected if isinstance(item, dict)]
            if (
                len(indexes) != len(rejected)
                or any(not isinstance(index, int) or isinstance(index, bool) or index < 0 or index >= len(ids) for index in indexes)
                or len(set(indexes)) != len(indexes)
                or ingested < 0 or duplicate < 0
                or ingested + duplicate + len(indexes) != len(ids)
            ):
                raise ValueError("Inconsistent Memory receipt")

            rejected_indexes = set(indexes)
            accepted_ids = [event_id for index, event_id in enumerate(ids) if index not in rejected_indexes]
            rejected_ids = [ids[index] for index in indexes]
            await self.event_logger.mark_memory_synced(accepted_ids)
            await self.event_logger.defer_memory_events(rejected_ids)
            if rejected_ids:
                logger.warning("Memory sync retained %d rejected events for retry", len(rejected_ids))
            return True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, KeyError):
            # Never log a transcript, payload, response body, URL or credential.
            logger.warning("Memory sync deferred %d events after delivery failure", len(ids))
            await self.event_logger.defer_memory_events(ids)
            return True

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            while True:
                try:
                    attempted = await self.deliver_once(session)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Local DB failures must not kill the only delivery task.
                    logger.error("Memory sync paused after a local storage failure")
                    await asyncio.sleep(30)
                    continue
                if not attempted:
                    await asyncio.sleep(5)
