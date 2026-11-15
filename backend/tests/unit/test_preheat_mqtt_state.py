"""Retained MQTT state for Bambuddy's pre-print heat-soak stage."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.external_chamber_binding import ExternalChamberBinding
from backend.app.services.mqtt_relay import MQTTRelayService
from backend.app.services.print_scheduler import PrintScheduler


def _relay() -> MQTTRelayService:
    relay = MQTTRelayService()
    relay.enabled = True
    relay.connected = True
    relay.client = MagicMock()
    return relay


@pytest.mark.asyncio
async def test_preheat_topic_is_retained_and_carries_readiness():
    relay = _relay()

    await relay.on_preheat_state(
        printer_id=7,
        printer_name="Workshop P1S",
        printer_serial="01P199572300031",
        queue_item_id=412,
        active=True,
        phase="heating",
        bed={"current": 98.2, "target": 100, "ready": True},
        chamber={
            "current": 59.9,
            "target": 60,
            "mode": "heat",
            "ready": True,
            "sensor_available": True,
            "heater_available": True,
            "external": True,
            "controller_ready": True,
            "source": "item-override",
        },
        toolhead={
            "parking_supported": True,
            "parking_enabled": True,
            "parking_state": "command_sent",
            "park_position": {"x": 230, "y": 15},
        },
        soak={"total_seconds": 300, "remaining_seconds": None, "ends_at": None},
        max_wait_seconds=900,
    )

    publish = relay.client.publish.call_args
    assert publish.args[0] == "bambuddy/printers/01P199572300031/preheat"
    assert publish.kwargs == {"qos": 1, "retain": True}
    payload = json.loads(publish.args[1])
    assert payload["active"] is True
    assert payload["phase"] == "heating"
    assert payload["queue_item_id"] == 412
    assert payload["bed"]["ready"] is True
    assert payload["chamber"]["controller_ready"] is True
    assert payload["chamber"]["current"] == 59.9
    assert payload["toolhead"]["parking_state"] == "command_sent"
    assert payload["toolhead"]["park_position"] == {"x": 230, "y": 15}
    assert payload["timestamp"].endswith("+00:00")


@pytest.mark.asyncio
async def test_scheduler_publishes_heating_soaking_and_terminal_state():
    scheduler = PrintScheduler()
    db = AsyncMock()
    db.scalar.return_value = None
    item = SimpleNamespace(
        id=42,
        preheat_override="on",
        preheat_chamber_target_override=0,
        preheat_chamber_mode_override=None,
    )
    printer = SimpleNamespace(
        id=7,
        name="Workshop P1S",
        serial_number="01P199572300031",
        model="P1S",
    )
    archive = SimpleNamespace(file_path=None, bed_temperature=60)
    client = MagicMock()
    client.send_gcode.return_value = True
    client.set_bed_temperature.return_value = True
    client.set_fan_speed.return_value = True
    state = SimpleNamespace(
        temperatures={"bed": 60.0, "chamber": 0.0},
        raw_data={},
        airduct_mode=0,
    )
    publish = AsyncMock()

    async def int_setting(_db, key, default):
        return {"preheat_soak_seconds": 300}.get(key, default)

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", side_effect=int_setting),
        patch.object(
            scheduler,
            "_get_setting",
            AsyncMock(side_effect=lambda _db, key: "true" if key == "preheat_p1_home_and_park" else None),
        ),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager") as printer_manager,
        patch("backend.app.services.print_scheduler.mqtt_relay.on_preheat_state", publish),
    ):
        printer_manager.get_client.return_value = client
        printer_manager.get_status.return_value = state
        assert await scheduler._preheat_and_soak(db, item, printer, archive) is True

    phases = [call.kwargs["phase"] for call in publish.await_args_list]
    assert phases == ["preparing", "heating", "heating", "soaking", "complete"]

    heating = publish.await_args_list[2].kwargs
    assert heating["active"] is True
    assert heating["bed"] == {"current": 60.0, "target": 60, "ready": True}
    assert heating["chamber"]["sensor_available"] is False
    assert heating["chamber"]["ready"] is True
    assert heating["toolhead"]["parking_enabled"] is True
    assert heating["toolhead"]["parking_state"] == "command_sent"
    assert heating["toolhead"]["park_position"] == {"x": 230, "y": 15}

    soaking = publish.await_args_list[3].kwargs
    assert soaking["soak"]["remaining_seconds"] == 300
    assert soaking["soak"]["ends_at"].endswith("+00:00")

    terminal = publish.await_args_list[-1].kwargs
    assert terminal["active"] is False
    assert terminal["phase"] == "complete"
    assert terminal["soak"]["remaining_seconds"] == 0


@pytest.mark.asyncio
async def test_scheduler_publishes_cancelled_terminal_state():
    scheduler = PrintScheduler()
    db = AsyncMock()
    db.scalar.return_value = None
    item = SimpleNamespace(
        id=43,
        preheat_override="on",
        preheat_chamber_target_override=0,
        preheat_chamber_mode_override=None,
    )
    printer = SimpleNamespace(
        id=7,
        name="Workshop P1S",
        serial_number="01P199572300031",
        model="P1S",
    )
    archive = SimpleNamespace(file_path=None, bed_temperature=60)
    client = MagicMock()
    client.set_bed_temperature.return_value = True
    client.set_fan_speed.return_value = True
    state = SimpleNamespace(
        temperatures={"bed": 20.0, "chamber": 0.0},
        raw_data={},
        airduct_mode=0,
    )
    publish = AsyncMock()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", AsyncMock(side_effect=lambda _db, _key, default: default)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=False)),
        patch("backend.app.services.print_scheduler.printer_manager") as printer_manager,
        patch("backend.app.services.print_scheduler.mqtt_relay.on_preheat_state", publish),
    ):
        printer_manager.get_client.return_value = client
        printer_manager.get_status.return_value = state
        assert await scheduler._preheat_and_soak(db, item, printer, archive) is False

    terminal = publish.await_args_list[-1].kwargs
    assert terminal["phase"] == "cancelled"
    assert terminal["active"] is False
    assert terminal["bed"] == {"current": 20.0, "target": 60, "ready": False}
    assert terminal["reason"] == "Queue item was cancelled while waiting for temperature"


@pytest.mark.asyncio
async def test_scheduler_exports_external_controller_readiness():
    scheduler = PrintScheduler()
    item = SimpleNamespace(
        id=44,
        preheat_override="on",
        preheat_chamber_target_override=60,
        preheat_chamber_mode_override="heat",
    )
    printer = SimpleNamespace(
        id=7,
        name="Workshop P1S",
        serial_number="01P199572300031",
        model="P1S",
    )
    archive = SimpleNamespace(file_path=None, bed_temperature=60)
    binding = ExternalChamberBinding(
        id=1,
        printer_id=printer.id,
        name="External chamber",
        climate_entity_id="climate.chamber",
        duration_entity_id="number.chamber_duration",
        heater_ready_entity_id="binary_sensor.chamber_heater_ready",
        ventilation_ready_entity_id="binary_sensor.chamber_ventilation_ready",
        enabled=True,
        strict=True,
        manual_duration_minutes=240,
        timer_renewal_enabled=False,
        owner_queue_item_id=item.id,
        owned_target=60,
        owned_duration_minutes=240,
        owned_mode="heat",
        lifecycle_state="heating",
    )
    db = AsyncMock()
    db.scalar.return_value = binding
    client = MagicMock()
    client.set_bed_temperature.return_value = True
    state = SimpleNamespace(
        temperatures={"bed": 60.0, "chamber": 0.0},
        raw_data={},
        airduct_mode=0,
    )
    external_status = {
        "heater_ready": True,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 59.9,
    }
    publish = AsyncMock()

    async def int_setting(_db, key, default):
        return {"preheat_soak_seconds": 0}.get(key, default)

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", side_effect=int_setting),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as printer_manager,
        patch("backend.app.services.print_scheduler.mqtt_relay.on_preheat_state", publish),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.command_mode",
            AsyncMock(return_value=(True, None)),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.get_status",
            MagicMock(return_value=external_status),
        ),
    ):
        printer_manager.get_client.return_value = client
        printer_manager.get_status.return_value = state
        assert await scheduler._preheat_and_soak(db, item, printer, archive) is True

    live = next(
        call.kwargs
        for call in publish.await_args_list
        if call.kwargs["phase"] == "heating" and call.kwargs["chamber"]["current"] is not None
    )
    assert live["chamber"]["external"] is True
    assert live["chamber"]["controller_ready"] is True
    assert live["chamber"]["current"] == 59.9
    assert live["chamber"]["ready"] is True
