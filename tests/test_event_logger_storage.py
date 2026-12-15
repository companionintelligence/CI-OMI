"""The backend boots and logs events without a checked-in SQLite database."""

import asyncio

from utils.event_logger import EventLogger


def test_event_logger_creates_a_fresh_private_database(tmp_path):
    db_path = tmp_path / "data" / "events.db"
    backup_path = tmp_path / "data" / "events_backup.json"
    assert not db_path.exists()

    async def exercise_storage():
        logger = EventLogger(str(db_path), str(backup_path))
        try:
            await logger.initialize()
            assert await logger.get_event_count() == 0
            await logger.log_event({
                "id": "synthetic-event",
                "timestamp": "2026-01-01T00:00:00Z",
                "device_id": "test-device",
                "source": "test",
                "event_type": "test_event",
                "data": {"message": "synthetic fixture"},
            })
            assert await logger.get_event_count() == 1
        finally:
            await logger.close()

    asyncio.run(exercise_storage())
    assert db_path.exists()


def test_backend_passes_configured_storage_paths_to_logger(main_module):
    main_module.EventLogger.reset_mock()
    system = main_module.OmiCompanionSystem()

    assert main_module.EventLogger.call_args.args == (
        system.config.database_path,
        system.config.json_backup_path,
    )
    assert main_module.EventLogger.call_args.kwargs == {
        "memory_sync_enabled": bool(system.config.memory_events_url.strip()),
    }
