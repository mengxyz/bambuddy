import time
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import queue_print_speed as speed
from backend.app.services.bambu_mqtt import PrinterState


@pytest.fixture
async def job(db_session, test_engine, printer_factory, archive_factory, monkeypatch):
    printer = await printer_factory()
    archive = await archive_factory(
        printer.id, status="printing", subtask_id="1234", billing_run_id="run", with_run=False
    )
    item = PrintQueueItem(
        printer_id=printer.id,
        archive_id=archive.id,
        status="printing",
        billing_run_id="run",
        started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        print_speed_mode=4,
        print_speed_after_layer=1,
    )
    db_session.add(item)
    await db_session.commit()
    state = PrinterState(
        connected=True, state="RUNNING", subtask_id="1234", layer_num=1, print_status_report_at=time.time()
    )
    client = Mock()
    monkeypatch.setattr(speed, "async_session", async_sessionmaker(test_engine, expire_on_commit=False))
    monkeypatch.setattr(speed.printer_manager, "get_status", lambda _: state)
    monkeypatch.setattr(speed.printer_manager, "get_client", lambda _: client)
    return item, state, client


async def test_switches_after_layer_then_leaves_manual_changes_alone(job, db_session):
    item, state, client = job
    observer = speed.QueuePrintSpeed()
    await observer.tick()
    client.set_print_speed.assert_not_called()
    state.layer_num = 3
    await observer.tick()
    client.set_print_speed.assert_called_once_with(4)
    client.request_status_update.assert_called_once()
    await db_session.refresh(item)
    assert speed.queue_speed_status(item) == "verifying"

    state.speed_report = (time.time(), 4)
    await observer.tick()
    await db_session.refresh(item)
    assert speed.queue_speed_status(item) == "applied"

    state.speed_report = (time.time(), 2)
    await speed.QueuePrintSpeed().tick()
    client.set_print_speed.assert_called_once_with(4)


async def test_at_start_waits_for_matching_active_print_and_bounds_retries(job, db_session):
    item, state, client = job
    item.print_speed_after_layer = None
    await db_session.commit()
    observer = speed.QueuePrintSpeed()
    state.subtask_id = "other"
    await observer.tick()
    state.subtask_id = "1234"
    state.state = "PAUSE"
    await observer.tick()
    state.state = "RUNNING"
    state.mc_print_sub_stage = 9
    await observer.tick()
    client.set_print_speed.assert_not_called()

    state.mc_print_sub_stage = 0
    state.speed_report = (time.time() - 60, 4)
    for _ in range(3):
        await observer.tick()
        await db_session.refresh(item)
        item.print_speed_last_attempt = datetime.now(timezone.utc) - timedelta(seconds=10)
        await db_session.commit()
    await observer.tick()
    assert client.set_print_speed.call_count == 3
    assert speed.queue_speed_status(item) == "unconfirmed"


async def test_missing_task_id_requires_live_start_binding(job):
    item, state, client = job
    state.layer_num = 2
    state.subtask_id = "0"
    state.print_start_observed_at = time.time()
    observer = speed.QueuePrintSpeed()
    await observer.tick()
    client.set_print_speed.assert_not_called()

    observer.bind_start(item.printer_id, item.billing_run_id, state.print_start_observed_at)
    state.connected = False
    await observer.tick()
    client.set_print_speed.assert_not_called()
    state.connected = True
    await observer.tick()
    client.set_print_speed.assert_called_once_with(4)


async def test_migration_leaves_existing_jobs_disabled(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from backend.app.core import database, db_dialect

    monkeypatch.setattr(database, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        async with async_sessionmaker(engine)() as db:
            db.add(PrintQueueItem(position=1, status="pending"))
            await db.commit()
        async with engine.begin() as conn:
            for column in (
                "print_speed_mode",
                "print_speed_after_layer",
                "print_speed_attempts",
                "print_speed_last_attempt",
                "print_speed_applied",
            ):
                await conn.execute(text(f"ALTER TABLE print_queue DROP COLUMN {column}"))
        for _ in range(2):
            async with engine.begin() as conn:
                await database.run_migrations(conn)
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT print_speed_mode, print_speed_after_layer, print_speed_attempts, print_speed_applied"
                    " FROM print_queue"
                )
            )
            assert result.one() == (None, None, 0, False)
    finally:
        await engine.dispose()


async def test_fresh_target_at_trigger_needs_no_command(job, db_session):
    item, state, client = job
    state.layer_num = 2
    state.speed_report = (time.time(), 4)
    await speed.QueuePrintSpeed().tick()
    await db_session.refresh(item)
    assert speed.queue_speed_status(item) == "applied"
    client.set_print_speed.assert_not_called()
