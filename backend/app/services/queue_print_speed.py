"""Apply a queued speed setting once, using printer telemetry as confirmation."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from backend.app.core.database import async_session
from backend.app.models.archive import PrintArchive
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
RETRY_INTERVAL = timedelta(seconds=5)
TERMINAL = {"completed", "failed", "cancelled", "skipped", "aborted"}


def queue_speed_status(item: PrintQueueItem):
    if item.print_speed_mode is None:
        return None
    if item.print_speed_applied:
        return "applied"
    if item.status in TERMINAL:
        return "unconfirmed" if item.print_speed_attempts else "not_triggered"
    if item.print_speed_attempts >= MAX_ATTEMPTS and item.print_speed_last_attempt:
        last = item.print_speed_last_attempt.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - last >= RETRY_INTERVAL:
            return "unconfirmed"
    return "verifying" if item.print_speed_attempts else "waiting"


class QueuePrintSpeed:
    def __init__(self):
        self.starts: dict[int, tuple[str, float]] = {}

    def bind_start(self, printer_id: int, run_id: str | None, observed_at: float | None):
        if run_id and observed_at:
            self.starts[printer_id] = (run_id, observed_at)

    def _matches(self, item, archive, state):
        if not state or not state.connected or not item.billing_run_id or item.billing_run_id != archive.billing_run_id:
            return False
        if (
            not item.started_at
            or state.print_status_report_at < item.started_at.replace(tzinfo=timezone.utc).timestamp()
            or time.time() - state.print_status_report_at > 15
        ):
            return False
        task = str(state.subtask_id or "").strip()
        if task not in ("", "0"):
            return task == archive.subtask_id and archive.status == "printing"
        return bool(state.print_start_observed_at) and self.starts.get(item.printer_id) == (
            item.billing_run_id,
            state.print_start_observed_at,
        )

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Queue print speed check failed")
            await asyncio.sleep(1)

    async def tick(self):
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(PrintQueueItem, PrintArchive)
                    .join(PrintArchive, PrintQueueItem.archive_id == PrintArchive.id)
                    .where(
                        PrintQueueItem.status == "printing",
                        PrintArchive.deleted_at.is_(None),
                        PrintQueueItem.print_speed_mode.is_not(None),
                        PrintQueueItem.print_speed_applied.is_(False),
                        PrintQueueItem.printer_id.is_not(None),
                    )
                )
            ).all()
            # Keep subsequent writes in short transactions, including on SQLite.
            db.expunge_all()
            await db.rollback()
            for item, archive in rows:
                await self._observe(db, item, archive)

    async def _observe(self, db, item, archive):
        state = printer_manager.get_status(item.printer_id)
        if not self._matches(item, archive, state):
            return
        last = item.print_speed_last_attempt
        last = last.replace(tzinfo=timezone.utc) if last else None
        now = datetime.now(timezone.utc)
        eligible = (
            state.state == "RUNNING"
            and state.mc_print_sub_stage in (0, None)
            and state.stg_cur in (None, 0, -1, 255)
            and (item.print_speed_after_layer is None or state.layer_num > item.print_speed_after_layer)
        )
        guarded = update(PrintQueueItem).where(
            PrintQueueItem.id == item.id,
            PrintQueueItem.billing_run_id == item.billing_run_id,
            PrintQueueItem.status == "printing",
            PrintQueueItem.print_speed_applied.is_(False),
            PrintQueueItem.print_speed_attempts == item.print_speed_attempts,
        )
        report = state.speed_report
        started = item.started_at.replace(tzinfo=timezone.utc).timestamp() if item.started_at else 0
        report_after = max(started, state.print_start_observed_at, last.timestamp() if last else 0)
        if (
            (eligible or (last and state.state in ("RUNNING", "PAUSE")))
            and report
            and report[0] >= report_after
            and report[1] == item.print_speed_mode
            and (
                not last or item.print_speed_attempts < MAX_ATTEMPTS or report[0] <= (last + RETRY_INTERVAL).timestamp()
            )
        ):
            await db.execute(guarded.values(print_speed_applied=True))
            await db.commit()
            return
        if not eligible or item.print_speed_attempts >= MAX_ATTEMPTS or (last and now - last < RETRY_INTERVAL):
            return
        claimed = await db.execute(
            guarded.values(print_speed_attempts=item.print_speed_attempts + 1, print_speed_last_attempt=now)
        )
        await db.commit()
        if claimed.rowcount != 1:
            return
        current = printer_manager.get_status(item.printer_id)
        client = printer_manager.get_client(item.printer_id)
        if (
            client
            and self._matches(item, archive, current)
            and current.state == "RUNNING"
            and current.mc_print_sub_stage in (0, None)
            and current.stg_cur in (None, 0, -1, 255)
        ):
            client.set_print_speed(item.print_speed_mode)
            client.request_status_update()


queue_print_speed = QueuePrintSpeed()
