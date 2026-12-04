"""The startup migration gives a database from before #2915 the printers.dispatch_priority column."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import run_migrations


@pytest.fixture(autouse=True)
def force_sqlite_dialect(monkeypatch):
    from backend.app.core import database as database_module, db_dialect

    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    monkeypatch.setattr(database_module, "is_sqlite", lambda: True)


async def _columns(engine) -> list[str]:
    async with engine.connect() as conn:
        return [row[1] for row in (await conn.execute(text("PRAGMA table_info(printers)"))).all()]


@pytest.mark.asyncio
async def test_the_column_is_added_once_and_existing_printers_keep_no_priority():
    import importlib
    import pkgutil

    from sqlalchemy.ext.asyncio import AsyncSession

    import backend.app.models as models_pkg
    from backend.app.core.database import Base

    # Every table the migrations touch, not just those the package imports.
    for module in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f"backend.app.models.{module.name}")
    from backend.app.models.printer import Printer

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as db:
        db.add(Printer(name="P", serial_number="S", ip_address="1.2.3.4", access_code="x"))
        await db.commit()
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE printers DROP COLUMN dispatch_priority"))
    assert "dispatch_priority" not in await _columns(engine)

    for _ in range(2):  # idempotent
        async with engine.begin() as conn:
            await run_migrations(conn)

    assert "dispatch_priority" in await _columns(engine)
    async with engine.connect() as conn:
        value = (await conn.execute(text("SELECT dispatch_priority FROM printers"))).scalar_one()
    await engine.dispose()
    assert value is None


@pytest.mark.asyncio
async def test_upgrade_preserves_preheat_preference_and_external_chamber_binding():
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.app.core.database import Base
    from backend.app.models.external_chamber_binding import ExternalChamberBinding
    from backend.app.models.printer import Printer

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as db:
            printer = Printer(name="P", serial_number="S", ip_address="1.2.3.4", access_code="x", preheat_enabled=False)
            printer.external_chamber_binding = ExternalChamberBinding(
                name="Chamber",
                climate_entity_id="climate.chamber",
                duration_entity_id="number.chamber_duration",
                heater_ready_entity_id="binary_sensor.heater_ready",
                timer_renewal_enabled=False,
            )
            db.add(printer)
            await db.commit()
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE printers DROP COLUMN dispatch_priority"))
        for _ in range(2):
            async with engine.begin() as conn:
                await run_migrations(conn)

        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT p.preheat_enabled, p.dispatch_priority, b.climate_entity_id, b.timer_renewal_enabled "
                    "FROM printers p JOIN external_chamber_bindings b ON b.printer_id = p.id"
                )
            )
            assert result.one() == (False, None, "climate.chamber", False)
    finally:
        await engine.dispose()
