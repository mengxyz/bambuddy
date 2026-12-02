"""Tests for the preheat & heat-soak scheduler stage (#1468).

Three layered concerns the stage has to get right:

1. **Override resolution** (per-item beats global beats default).
2. **Chamber-target derivation** (item-override > filament-map max > 0).
3. **Hardware-tier branching** (chamber heater vs sensor-only vs no sensor).

The fixtures construct a queue item with `preheat_override` + the override
target both unset; tests flip those per case. `asyncio.sleep` is patched to
AsyncMock so the soak phase doesn't actually wait — assertions are on what
got scheduled, not wall-clock.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from backend.app.models.external_chamber_binding import ExternalChamberBinding
from backend.app.services.print_scheduler import PrintScheduler


@pytest.fixture
def scheduler():
    instance = PrintScheduler()
    instance._get_setting = AsyncMock(return_value=None)
    return instance


@pytest.fixture
def item():
    return SimpleNamespace(
        id=42,
        preheat_override="inherit",
        preheat_chamber_target_override=None,
    )


@pytest.fixture
def archive():
    return SimpleNamespace(file_path=None, bed_temperature=60)


def _make_printer(model: str, printer_id: int = 7, *, preheat_enabled: bool = True):
    return SimpleNamespace(id=printer_id, model=model, preheat_enabled=preheat_enabled)


def _make_client():
    client = MagicMock()
    client.set_bed_temperature = MagicMock(return_value=True)
    client.set_chamber_temperature = MagicMock(return_value=True)
    client.set_airduct_mode = MagicMock(return_value=True)
    client.set_fan_speed = MagicMock(return_value=True)
    return client


def _make_state(
    bed_temp: float = 0.0,
    chamber_temp: float = 0.0,
    trays: list[str] | None = None,
    airduct_mode: int = 0,
):
    """Build a PrinterState-shaped namespace with optional AMS tray types.

    `trays` is a list of tray_type strings (each becomes one loaded slot in
    AMS unit 0). Empty / None gives an empty AMS — the derivation falls
    through to 0. `airduct_mode` is 0 (cooling, default) or 1 (heating);
    matches the field on PrinterState that the preheat stage reads to
    decide whether to fire a redundant `set_airduct_mode` call."""
    raw_data: dict = {}
    if trays is not None:
        raw_data["ams"] = [{"tray": [{"tray_type": t} for t in trays]}]
    return SimpleNamespace(
        temperatures={"bed": bed_temp, "chamber": chamber_temp},
        raw_data=raw_data,
        airduct_mode=airduct_mode,
    )


def _ints(**values):
    """Mock side_effect for _get_int_setting that returns the kwarg value
    when the key matches, else the helper's `default` argument."""
    return AsyncMock(side_effect=lambda _db, key, default: values.get(key, default))


def _external_chamber_binding(*, printer_id: int, queue_item_id: int, target: int, strict: bool = True):
    return ExternalChamberBinding(
        id=1,
        printer_id=printer_id,
        name="External chamber",
        climate_entity_id="climate.chamber",
        duration_entity_id="number.chamber_duration",
        heater_ready_entity_id="binary_sensor.chamber_heater_ready",
        ventilation_ready_entity_id="binary_sensor.chamber_ventilation_ready",
        enabled=True,
        strict=strict,
        manual_duration_minutes=240,
        timer_renewal_enabled=True,
        owner_queue_item_id=queue_item_id,
        owned_target=target,
        owned_duration_minutes=15,
        owned_mode="heat",
        lifecycle_state="heating",
    )


# ----------------------------------------------------------------------------
# Override resolution
# ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_disabled_inherit_skips(scheduler, item, archive):
    """preheat_enabled=False + item.preheat_override='inherit' → no heater dispatch."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_not_called()
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_printer_disabled_inherit_skips(scheduler, item, archive):
    """The persistent printer gate suppresses inherited preheat only."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        await scheduler._preheat_and_soak(
            db,
            item,
            _make_printer("P1S", preheat_enabled=False),
            archive,
        )

    client.set_bed_temperature.assert_not_called()
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_item_override_off_bypasses_global_on(scheduler, item, archive):
    """preheat_enabled=True + item.preheat_override='off' → preheat suppressed."""
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "off"

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_not_called()
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_item_override_on_runs_despite_global_off(scheduler, item, archive):
    """preheat_enabled=False + item.preheat_override='on' → preheat runs (bed
    fires, chamber depends on the resolved target)."""
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 0  # explicit no-chamber so the assertion is sharp

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        await scheduler._preheat_and_soak(
            db,
            item,
            _make_printer("H2D", preheat_enabled=False),
            archive,
        )

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()
    client.set_fan_speed.assert_not_called()


# ----------------------------------------------------------------------------
# Chamber-target derivation
# ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chamber_target_override_beats_filament_map(scheduler, item, archive):
    """item.preheat_chamber_target_override is the highest-priority source —
    a PLA-only print with an explicit 50°C override still heats the chamber."""
    db = AsyncMock()
    client = _make_client()
    item.preheat_chamber_target_override = 50

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Only PLA loaded — filament map would derive 0; override forces 50.
        pm.get_status.return_value = _make_state(60.0, 52.0, trays=["PLA Basic"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_called_once_with(50)


@pytest.mark.asyncio
async def test_filament_map_picks_max_across_loaded_slots(scheduler, item, archive):
    """Mixed PA + PLA load: PA=50 + PLA=0 → chamber target 50 (the max).
    The "lowest common denominator" model is wrong here; PA's requirement
    is the binding constraint."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # `PA Basic` (note the space) normalises to `PA` which the bundled
        # map keys against; a hyphenated `PA-Generic` would normalise to
        # `PA-GENERIC` and fall through to `default` (0) — that's a separate
        # behaviour the user editor handles by adding a custom key.
        pm.get_status.return_value = _make_state(60.0, 52.0, trays=["PLA Basic", "PA Basic"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_chamber_temperature.assert_called_once_with(50)  # PA's recommendation, not PLA's


@pytest.mark.asyncio
async def test_pla_only_derives_zero_chamber_skips_the_whole_stage(scheduler, item, archive):
    """PLA-only print: the filament map returns 0, and the stage skips entirely.

    Not just the chamber phase (#3041). A derived 0 says the materials this
    print loads want no chamber conditioning, so there is nothing to soak for
    -- and the bed phase that used to run anyway put the bed warm-up plus the
    full soak ahead of the FTP upload, delaying every PLA dispatch by minutes
    for no gain. The print's own G-code sets the bed when it starts.

    The soak is left at its production default here on purpose: the old
    behaviour held for those 300s, and a test that zeroes the soak cannot see
    the difference.
    """
    db = AsyncMock()
    client = _make_client()
    sleeper = AsyncMock()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", sleeper),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["PLA", "PLA"])
        assert await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive) is True

    client.set_bed_temperature.assert_not_called()
    client.set_chamber_temperature.assert_not_called()
    sleeper.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_zero_target_still_puts_the_flap_back_to_cooling(scheduler, item, archive):
    """Skipping the stage must not skip the flap.

    The airduct decision is the one thing a no-chamber print still needs: an
    H2D left in heating mode by the ABS job before it would cook the PLA that
    follows. It costs one MQTT command and no waiting, so it survives the
    early return that everything else takes.
    """
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["PLA"], airduct_mode=1)
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_airduct_mode.assert_called_once_with("cooling")
    client.set_bed_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_an_explicit_item_zero_still_heats_the_bed_and_soaks(scheduler, item, archive):
    """A 0 typed into the per-item chamber override is not the same as a 0
    derived from the filament map.

    The map's 0 is a default nobody chose; the field's 0 is the user saying
    "warm the bed for this print, skip the chamber", which is what the queue
    documentation promises it does. Only the automatic path short-circuits.
    """
    db = AsyncMock()
    client = _make_client()
    item.preheat_chamber_target_override = 0

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["PLA"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_forcing_the_item_override_on_still_heats_the_bed(scheduler, item, archive):
    """`preheat_override='on'` for a PLA print is also an explicit act.

    The user reached past the global toggle for this one print; the only thing
    left to give them on a print with no chamber requirement is the warm bed,
    so the stage runs rather than silently doing nothing.
    """
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"

    with (
        # Global off -- 'on' is carrying the whole decision.
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["PLA"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_filament_type_falls_to_default(scheduler, item, archive):
    """A loaded tray with a type not in the map uses the `default` entry —
    keeps users with custom filament names safe.

    Asserted against a tuned map rather than the bundled one: `default` ships
    at 0, and since #3041 a derived 0 skips the stage before any command goes
    out, so the bundled map cannot tell "fell through to default" apart from
    "found nothing at all". Raising `default` makes the fallback visible.
    """
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value='{"PLA": 0, "default": 35}')),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 36.0, trays=["MyCustomFilament"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_called_once_with(35)


@pytest.mark.asyncio
async def test_custom_filament_targets_json_parses(scheduler, item, archive):
    """User-customised filament-target JSON overrides the bundled defaults —
    raising PLA to 30°C makes a PLA-only print actually heat the chamber."""
    db = AsyncMock()
    client = _make_client()
    custom_map = '{"PLA": 30, "default": 0}'

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=custom_map)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 31.0, trays=["PLA Basic"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_chamber_temperature.assert_called_once_with(30)


@pytest.mark.asyncio
async def test_malformed_filament_targets_falls_back_to_defaults(scheduler, item, archive):
    """A corrupted JSON in the setting must not break the scheduler — log
    and use bundled defaults."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value="not-json{{{")),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Bundled default for ABS = 45 → chamber should fire.
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_chamber_temperature.assert_called_once_with(45)


# ----------------------------------------------------------------------------
# Hardware-tier branching (unchanged from the first cut but updated for new
# fixtures that include AMS data so the derivation lands at a non-zero target).
# ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_bed_temperature_but_chamber_needed_heats_bed_to_configured_temp(scheduler, item):
    """Archive without bed_temperature still preheats when the chamber needs heat.

    This branch used to return early, on the reasoning that guessing a bed
    temperature could wreck a print. Two things make the fallback safe, and
    skipping actively harmful:

    * Preheat's bed target is transient. The print's own gcode issues its
      M140/M190 the moment it starts, so preheat can never set the temperature
      the print actually runs at — it only decides how warm things are while
      the file uploads.
    * The fallback is gated on a non-zero chamber target, so it only applies to
      materials the filament map says want a hot chamber (ABS/ASA/PC …). The
      original concern — inventing a bed temperature for a PLA print — is still
      guarded, and covered by the sibling test below.

    Skipping meant a chamber-heated print whose slicer metadata carries no bed
    temperature started with a cold chamber, which is what preheat exists to
    prevent.
    """
    db = AsyncMock()
    client = _make_client()
    bare_archive = SimpleNamespace(file_path=None, bed_temperature=None)

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(
            scheduler,
            "_get_int_setting",
            _ints(queue_keep_warm_bed_temp=90, preheat_soak_seconds=0, preheat_max_wait_seconds=0),
        ),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Bed/chamber already at temperature so the convergence loop exits on its
        # first pass — its deadline is wall-clock, so a mocked `asyncio.sleep`
        # would otherwise spin for the full max_wait in real time.
        pm.get_status.return_value = _make_state(90.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), bare_archive)

    client.set_bed_temperature.assert_called_once_with(90)


@pytest.mark.asyncio
async def test_no_bed_temperature_and_no_chamber_target_still_skips(scheduler, item):
    """PLA (chamber target 0) with no bed metadata → skip, as before.

    Preserves the original guard: with nothing to preheat *for*, no bed
    temperature is invented for the print.
    """
    db = AsyncMock()
    client = _make_client()
    bare_archive = SimpleNamespace(file_path=None, bed_temperature=None)

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(queue_keep_warm_bed_temp=90)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(trays=["PLA"])
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), bare_archive)

    client.set_bed_temperature.assert_not_called()
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_x1c_skips_m141_but_waits_passively(scheduler, item, archive):
    """X1C has a chamber sensor but no active heater — M141 must NOT fire even
    when the filament map derives a non-zero target."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # ABS loaded → derived target 45; sensor reads 46 (already there).
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer("X1C"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_p1s_no_chamber_sensor_uses_soak_timer_only(scheduler, item, archive):
    """P1S has no chamber sensor — derived target is ignored for the wait
    loop, only the soak timer applies."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=600)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()) as sleep_mock,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive)

    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()
    client.set_fan_speed.assert_not_called()
    # The soak is slept in slices so a cancellation landing mid-hold is noticed
    # (a single 600s sleep could not see one), so assert the total rather than a
    # single call of the full duration.
    assert sum(call.args[0] for call in sleep_mock.call_args_list) == 600


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["P1S", "P1P", "C12", "C11"])
async def test_p1_aux_fan_circulates_during_warmup_and_soak(scheduler, item, archive, model):
    """The optional P1 fan starts after M140 and stops before preheat returns."""
    db = AsyncMock()
    client = _make_client()
    events: list[tuple[str, int]] = []
    client.set_bed_temperature.side_effect = lambda target: events.append(("bed", target)) or True
    client.set_fan_speed.side_effect = lambda fan, speed: events.append((f"fan-{fan}", speed)) or True
    sleep_mock = AsyncMock(side_effect=lambda seconds: events.append(("sleep", int(seconds))))

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(
            scheduler,
            "_get_int_setting",
            _ints(preheat_soak_seconds=10, preheat_p1_aux_fan_speed=40),
        ),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", sleep_mock),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0, trays=["ABS"])
        assert await scheduler._preheat_and_soak(db, item, _make_printer(model), archive) is True

    client.set_fan_speed.assert_has_calls([call(2, 102), call(2, 0)])
    assert client.set_fan_speed.call_count == 2
    assert events[0:2] == [("bed", 60), ("fan-2", 102)]
    assert events[-1] == ("fan-2", 0)
    assert any(event[0] == "sleep" for event in events[2:-1])
    assert "aux_fan" not in scheduler._preheat_pin.get(7, set())


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["P1S", "P1P", "C12", "C11"])
async def test_p1_home_and_park_runs_before_heat_and_aux_fan(scheduler, item, archive, model):
    """The opt-in motion is one ordered command and precedes every preheat actuator."""
    db = AsyncMock()
    client = _make_client()
    events: list[tuple[str, object]] = []
    client.send_gcode = MagicMock(side_effect=lambda gcode: events.append(("park", gcode)) or True)
    client.set_bed_temperature.side_effect = lambda target: events.append(("bed", target)) or True
    client.set_fan_speed.side_effect = lambda fan, speed: events.append((f"fan-{fan}", speed)) or True
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 0

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(
            scheduler,
            "_get_int_setting",
            _ints(preheat_soak_seconds=0, preheat_p1_aux_fan_speed=40),
        ),
        patch.object(
            scheduler,
            "_get_setting",
            AsyncMock(side_effect=lambda _db, key: "true" if key == "preheat_p1_home_and_park" else None),
        ),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer(model), archive) is True

    park_gcode = client.send_gcode.call_args.args[0]
    assert park_gcode.splitlines() == [
        "G28",
        "G91",
        "G1 Z10 F1200",
        "G90",
        "G1 X230 Y15 F12000",
        "M400",
    ]
    assert events[:3] == [("park", park_gcode), ("bed", 60), ("fan-2", 102)]


@pytest.mark.asyncio
async def test_p1_home_and_park_disabled_sends_no_motion(scheduler, item, archive):
    db = AsyncMock()
    client = _make_client()
    client.send_gcode = MagicMock(return_value=True)
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 0

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is True

    client.send_gcode.assert_not_called()


@pytest.mark.asyncio
async def test_p1_home_and_park_refusal_does_not_block_preheat(scheduler, item, archive):
    db = AsyncMock()
    client = _make_client()
    client.send_gcode = MagicMock(return_value=False)
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 0

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(
            scheduler,
            "_get_setting",
            AsyncMock(side_effect=lambda _db, key: "true" if key == "preheat_p1_home_and_park" else None),
        ),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is True

    client.send_gcode.assert_called_once()
    client.set_bed_temperature.assert_called_once_with(60)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["A1", "X1C", "P2S", "H2D"])
async def test_p1_aux_fan_setting_is_ignored_on_other_models(scheduler, item, archive, model):
    """The initial rollout must not move fans on other printer families."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(
            scheduler,
            "_get_int_setting",
            _ints(preheat_soak_seconds=0, preheat_p1_aux_fan_speed=50),
        ),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 52.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer(model), archive)

    client.set_fan_speed.assert_not_called()


@pytest.mark.asyncio
async def test_p1_aux_fan_stops_when_preheat_is_cancelled(scheduler, item, archive):
    """Cancellation during warm-up cannot leave the temporary circulation fan running."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(
            scheduler,
            "_get_int_setting",
            _ints(preheat_soak_seconds=300, preheat_p1_aux_fan_speed=60),
        ),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=False)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(20.0, 0.0, trays=["ABS"])
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is False

    client.set_fan_speed.assert_has_calls([call(2, 153), call(2, 0)])
    assert client.set_fan_speed.call_count == 2
    assert "aux_fan" not in scheduler._preheat_pin.get(7, set())


@pytest.mark.asyncio
async def test_external_chamber_waits_for_ha_command_state_to_propagate(scheduler, item, archive):
    """HA can acknowledge a service call before the climate state changes.

    A stale first read is command propagation, not a human takeover.  Keep the
    preheat owned and poll again instead of failing a strict binding within a
    few milliseconds of sending the command.
    """
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 60
    binding = _external_chamber_binding(printer_id=7, queue_item_id=item.id, target=60)
    db.scalar.return_value = binding
    stale = {
        "heater_ready": True,
        "mode": "off",
        "target_temperature": 50,
        "current_temperature": 25,
    }
    applied = {
        "heater_ready": True,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 60,
    }

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=True)) as wait_for_propagation,
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.command_mode",
            AsyncMock(return_value=(True, None)),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.get_status",
            MagicMock(side_effect=[stale, applied]),
        ),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is True

    wait_for_propagation.assert_awaited_once_with(item.id, 3.0)
    client.set_bed_temperature.assert_called_once_with(60)
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_external_chamber_without_live_renewal_sends_configured_duration_once(scheduler, item, archive):
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 60
    binding = _external_chamber_binding(printer_id=7, queue_item_id=item.id, target=60)
    binding.timer_renewal_enabled = False
    binding.manual_duration_minutes = 240
    db.scalar.return_value = binding
    applied = {
        "heater_ready": True,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 60,
    }
    command_mode = AsyncMock(return_value=(True, None))

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.command_mode",
            command_mode,
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.get_status",
            MagicMock(return_value=applied),
        ),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is True

    command_mode.assert_awaited_once_with(db, binding, "heat", 60, 240, queue_item_id=item.id)


@pytest.mark.asyncio
async def test_strict_external_chamber_recovers_before_failure_is_confirmed(scheduler, item, archive):
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 60
    binding = _external_chamber_binding(printer_id=7, queue_item_id=item.id, target=60)
    db.scalar.return_value = binding
    invalid = {
        "heater_ready": False,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 25,
    }
    recovered = {
        "heater_ready": True,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 60,
    }

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=True)) as confirmation_wait,
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.external_chamber.COMMAND_PROPAGATION_GRACE_SECONDS", 0),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.command_mode",
            AsyncMock(return_value=(True, None)),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.get_status",
            MagicMock(return_value=invalid),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.refresh_binding",
            AsyncMock(side_effect=[invalid, invalid, recovered]),
        ) as refresh,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is True

    assert refresh.await_count == 3
    assert confirmation_wait.await_count == 2
    assert getattr(item, "status", None) != "failed"


@pytest.mark.asyncio
async def test_strict_external_chamber_fails_after_three_fresh_invalid_observations(scheduler, item, archive):
    db = AsyncMock()
    client = _make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 60
    binding = _external_chamber_binding(printer_id=7, queue_item_id=item.id, target=60)
    db.scalar.return_value = binding
    invalid = {
        "heater_ready": False,
        "mode": "heat",
        "target_temperature": 60,
        "current_temperature": 25,
    }

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_preheat_sleep", AsyncMock(return_value=True)) as confirmation_wait,
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.external_chamber.COMMAND_PROPAGATION_GRACE_SECONDS", 0),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.command_mode",
            AsyncMock(return_value=(True, None)),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.get_status",
            MagicMock(return_value=invalid),
        ),
        patch(
            "backend.app.services.external_chamber.external_chamber_manager.refresh_binding",
            AsyncMock(return_value=invalid),
        ) as refresh,
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 0.0)
        assert await scheduler._preheat_and_soak(db, item, _make_printer("P1S"), archive) is False

    assert refresh.await_count == 3
    assert confirmation_wait.await_count == 2
    assert item.status == "failed"
    assert item.error_message == "External chamber readiness was lost before print start"


@pytest.mark.asyncio
async def test_lost_client_skips_silently(scheduler, item, archive):
    """If the MQTT client drops, the helper returns without raising."""
    db = AsyncMock()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints()),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
    ):
        pm.get_client.return_value = None
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)
    # No exception escaping — the disable path is silent.


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["H2D", "H2D Pro"])  # an H2D Pro is stored as "H2D Pro" (#3335)
async def test_h2d_flips_airduct_to_heating_before_m141(scheduler, item, archive, model):
    """H-series + X2D have a cooling/heating airduct flap that DEFAULTS to
    cooling. If we energise M141 without first flipping to heating, the
    chamber fan actively extracts the heat we're trying to put in and the
    chamber never converges. Verify airduct=heating fires AND lands before
    the chamber-target call so the heater starts in the right airflow regime."""
    db = AsyncMock()
    client = _make_client()
    call_order = []
    client.set_airduct_mode.side_effect = lambda mode: call_order.append(("airduct", mode)) or True
    client.set_chamber_temperature.side_effect = lambda t: call_order.append(("chamber", t)) or True

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer(model), archive)

    client.set_airduct_mode.assert_called_once_with("heating")
    client.set_chamber_temperature.assert_called_once_with(45)
    # Airduct heating must precede M141 — the heater enabling first while the
    # flap is still in cooling mode wastes minutes of fan-vs-heater tug-of-war.
    assert call_order == [("airduct", "heating"), ("chamber", 45)]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["X1E", "C13"])
async def test_x1e_heats_the_chamber_without_an_airduct(scheduler, item, archive, model):
    """The X1E has a chamber heater (to 60 °C) but no airduct flap: M141 fires,
    set_airduct does not."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer(model), archive)

    client.set_chamber_temperature.assert_called_once_with(45)
    client.set_airduct_mode.assert_not_called()


@pytest.mark.asyncio
async def test_x1c_skips_airduct_no_heater_no_call(scheduler, item, archive):
    """X1C has neither an active chamber heater nor an airduct flap (the
    frontend's airduct whitelist is P2S/X2D/H2D/H2C/H2S/H2D Pro — no X1
    series). The preheat stage's airduct call is gated on supports_airduct
    AND has_heater, so X1C gets neither call regardless. Important: a
    spurious set_airduct on X1C wouldn't just be wasted MQTT — there's no
    flap to set, so the firmware response would be undefined behaviour."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"])
        await scheduler._preheat_and_soak(db, item, _make_printer("X1C"), archive)

    client.set_chamber_temperature.assert_not_called()
    client.set_airduct_mode.assert_not_called()


@pytest.mark.asyncio
async def test_normalize_filament_type_strips_at_space():
    """`PLA Basic` and `ABS Premium` should normalise to `PLA` and `ABS` so
    they match the map keys. `PA-CF` has no space and stays verbatim."""
    s = PrintScheduler
    assert s._normalize_filament_type("PLA Basic") == "PLA"
    assert s._normalize_filament_type("ABS Premium") == "ABS"
    assert s._normalize_filament_type("PA-CF") == "PA-CF"
    assert s._normalize_filament_type("") == ""
    assert s._normalize_filament_type("petg") == "PETG"  # case-folded


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "", "not json at all", "[1, 2, 3]"])
async def test_get_preheat_filament_targets_defaults_when_missing(scheduler, stored):
    """Empty / null / malformed setting → bundled defaults are used.

    Every path out of this function must honour the one contract its docstring
    states: keys upper-cased, and DEFAULT present so the resolution loop can
    index it unconditionally. The fallback paths used to hand the bundled
    constant back as declared, with its lowercase `default`, so an install that
    had never opened the setting returned a dict the loop could not read its
    fallback out of. It happened to produce the right number only because that
    default is 0 -- this test is what stops the constant changing and taking
    every unconfigured install's chamber preheat down with it.
    """
    db = AsyncMock()
    with patch.object(scheduler, "_get_setting", AsyncMock(return_value=stored)):
        targets = await scheduler._get_preheat_filament_targets(db)
    assert targets["PLA"] == 0
    assert targets["ABS"] == 45
    assert targets["PA-CF"] == 55
    assert "DEFAULT" in targets, "the resolution loop looks the fallback up by this exact key"
    assert targets["DEFAULT"] == PrintScheduler.DEFAULT_PREHEAT_FILAMENT_TARGETS["default"]
    assert all(key == key.upper() for key in targets), targets


@pytest.mark.asyncio
async def test_a_configured_map_reaches_the_loop_under_the_same_contract(scheduler):
    """The editor writes the keys it displays, lowercase `default` included, so
    the parsed path has always upper-cased. Both paths agree now."""
    db = AsyncMock()
    stored = '{"PLA": 0, "abs": 60, "default": 15}'
    with patch.object(scheduler, "_get_setting", AsyncMock(return_value=stored)):
        targets = await scheduler._get_preheat_filament_targets(db)
    assert targets["ABS"] == 60
    assert targets["DEFAULT"] == 15
    assert all(key == key.upper() for key in targets), targets


# ----------------------------------------------------------------------------
# Airduct mode switch (#1468 follow-up)
# ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h2d_chamber_heat_switches_airduct_to_heating(scheduler, item, archive):
    """H2D in cooling mode (the default; what you get after a PLA print)
    with chamber_target > 0 must switch the airduct to heating BEFORE the
    M141 dispatch — otherwise the open exhaust flap actively fights the
    chamber heater and the chamber never converges."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Currently in cooling (mode 0). ABS loaded → derived target 45.
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"], airduct_mode=0)
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_airduct_mode.assert_called_once_with("heating")
    client.set_chamber_temperature.assert_called_once_with(45)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["H2D", "H2D Pro"])
async def test_h2d_chamber_zero_switches_airduct_to_cooling(scheduler, item, archive, model):
    """H2D running a PLA print (chamber_target derives 0) on an airduct
    previously left in heating mode (from a prior ABS run) must switch
    back to cooling. Otherwise PLA prints inherit ABS's closed-flap recirc
    and run hot."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Currently in heating (mode 1). PLA loaded → derived target 0.
        pm.get_status.return_value = _make_state(60.0, 30.0, trays=["PLA"], airduct_mode=1)
        await scheduler._preheat_and_soak(db, item, _make_printer(model), archive)

    client.set_airduct_mode.assert_called_once_with("cooling")
    client.set_chamber_temperature.assert_not_called()


@pytest.mark.asyncio
async def test_h2d_airduct_already_correct_idempotent(scheduler, item, archive):
    """If the airduct is already in the desired mode, don't re-send
    `set_airduct` — the firmware accepts it but it generates needless MQTT
    chatter and could thrash the flap motor on rapid repeats."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        # Already in heating (mode 1) and ABS → derived 45 wants heating.
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"], airduct_mode=1)
        await scheduler._preheat_and_soak(db, item, _make_printer("H2D"), archive)

    client.set_airduct_mode.assert_not_called()
    # But M141 still fires — the airduct decision is independent.
    client.set_chamber_temperature.assert_called_once_with(45)


@pytest.mark.asyncio
async def test_x1c_no_airduct_flap_never_fires_set_airduct(scheduler, item, archive):
    """X1C has a chamber sensor but no airduct flap — the firmware ignores
    `set_airduct`. We gate on `supports_airduct(model)` to avoid sending the
    no-op. Regression guard: wiring this to `supports_chamber_temp` or
    `supports_chamber_heater` alone would have leaked the command to
    X1C/X1E or P2S inappropriately."""
    db = AsyncMock()
    client = _make_client()

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", _ints(preheat_soak_seconds=0)),
        patch.object(scheduler, "_get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _make_state(60.0, 46.0, trays=["ABS"], airduct_mode=0)
        await scheduler._preheat_and_soak(db, item, _make_printer("X1C"), archive)

    client.set_airduct_mode.assert_not_called()


@pytest.mark.asyncio
async def test_a_filled_variant_preheats_like_its_base_material(monkeypatch):
    """#2902 widened the type an AMS slot carries, so a slot that used to say
    "ASA" can now say "ASA-GF". The chamber map has no ASA-GF row, and an
    unknown type preheats to nothing -- so an ASA-GF print would have gone out
    with a cold chamber. The specific type is still tried first, so the rows
    that do exist for a variant (PETG-CF, PA-CF) are not traded down."""
    from backend.app.services.print_scheduler import PrintScheduler

    s = PrintScheduler()
    # The map as every read of it sees it: upper-cased, so "DEFAULT" is the
    # catch-all key rather than the lowercase one the Settings editor writes.
    targets = PrintScheduler._bundled_preheat_targets()

    # Deliberately the production method rather than a copy of its rule. This
    # test used to reimplement the lookup inline, which meant it went on passing
    # whatever _target_for_tray_type did (#3067).
    def target_for(tray_type: str) -> int:
        return s._target_for_tray_type(tray_type, targets)

    assert target_for("ASA-GF") == targets["ASA"]
    assert target_for("ASA-AERO") == targets["ASA"]
    assert target_for("ABS-GF") == targets["ABS"]
    # Variants listed in their own right keep their own row.
    assert target_for("PETG-CF") == 40
    assert target_for("PA-CF") == 55
    # And a plain type is untouched.
    assert target_for("PLA") == 0
    # The polyamide spellings reach PA's row too, now that this shares the
    # drying lookup's alias map (#3067). Stripping the suffix alone left PA6
    # and PAHT on the catch-all, so those prints preheated to nothing.
    assert target_for("PA6-CF") == targets["PA"]
    assert target_for("PA12-CF") == targets["PA"]
    assert target_for("PAHT-CF") == targets["PA"]
    assert target_for("Nylon") == targets["PA"]
    # An empty tray is not an unknown material: it reports no type at all and
    # contributes no chamber target, where an unrecognised one takes the
    # catch-all.
    assert target_for("") == 0
    assert target_for("   ") == 0
