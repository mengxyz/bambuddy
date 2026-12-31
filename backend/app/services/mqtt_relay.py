"""MQTT Relay Service for publishing BamBuddy events to external MQTT brokers.

This service enables integration with external automation systems like
Node-RED, Home Assistant, and other MQTT-based platforms.
"""

import asyncio
import json
import logging
import math
import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as mqtt
from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services import mqtt_ha_discovery as ha_discovery
from backend.app.utils.ams_humidity import ams_humidity_percent
from backend.app.utils.paho_teardown import retire_paho_client
from backend.app.utils.tray_ids import TrayLayout

logger = logging.getLogger(__name__)


def _relay_int(value: Any, default: int = 0) -> int:
    """Parse printer JSON integers without letting one malformed field drop a relay update."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _relay_float(value: Any) -> float | None:
    """Parse a finite numeric value while rejecting bools and malformed strings."""
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _build_ams_relay_status(state: Any, linked_spools: dict[int, dict[str, Any]] | None = None) -> dict:
    """Build a compact, stable AMS snapshot suitable for small MQTT consumers."""
    raw_data = getattr(state, "raw_data", None) or {}
    tray_now = _relay_int(getattr(state, "tray_now", 255), 255)
    linked_spools = linked_spools or {}
    units = []
    layout = TrayLayout.from_state(state)

    raw_units = raw_data.get("ams")
    if isinstance(raw_units, list):
        for raw_unit in raw_units:
            if not isinstance(raw_unit, dict):
                continue
            ams_id = _relay_int(raw_unit.get("id"))
            trays = []
            raw_trays = raw_unit.get("tray")
            if isinstance(raw_trays, list):
                for raw_tray in raw_trays:
                    if not isinstance(raw_tray, dict):
                        continue
                    tray_id = _relay_int(raw_tray.get("id"))
                    global_id = layout.global_tray_id(ams_id, tray_id)
                    tray_payload = {
                        "id": tray_id,
                        "global_id": global_id,
                        "exists": raw_tray.get("exists"),
                        "active": global_id == tray_now,
                        "type": raw_tray.get("tray_type") or "",
                        "sub_brand": raw_tray.get("tray_sub_brands") or "",
                        "name": raw_tray.get("tray_id_name") or "",
                        "color": raw_tray.get("tray_color") or "",
                        "remaining_percent": _relay_int(raw_tray.get("remain")),
                    }
                    if linked_spool := linked_spools.get(global_id):
                        tray_payload.update(linked_spool)
                    trays.append(tray_payload)

            humidity = ams_humidity_percent(raw_unit)
            units.append(
                {
                    "id": ams_id,
                    "temperature": raw_unit.get("temp"),
                    "humidity_percent": round(humidity) if humidity is not None else None,
                    "is_ams_ht": len(trays) == 1,
                    "trays": trays,
                }
            )

    external_trays = []
    raw_external = raw_data.get("vt_tray")
    if isinstance(raw_external, dict):
        raw_external = [raw_external]
    if isinstance(raw_external, list):
        for raw_tray in raw_external:
            if not isinstance(raw_tray, dict):
                continue
            tray_id = _relay_int(raw_tray.get("id"), 254)
            tray_payload = {
                "id": tray_id,
                "active": tray_id == tray_now,
                "type": raw_tray.get("tray_type") or "",
                "sub_brand": raw_tray.get("tray_sub_brands") or "",
                "name": raw_tray.get("tray_id_name") or "",
                "color": raw_tray.get("tray_color") or "",
                "remaining_percent": _relay_int(raw_tray.get("remain")),
            }
            if linked_spool := linked_spools.get(tray_id):
                tray_payload.update(linked_spool)
            external_trays.append(tray_payload)

    return {
        "tray_now": tray_now,
        "status_main": _relay_int(getattr(state, "ams_status_main", 0)),
        "status_sub": _relay_int(getattr(state, "ams_status_sub", 0)),
        "filament_backup": getattr(state, "ams_filament_backup", None),
        "units": units,
        "external_trays": external_trays,
    }


def _build_extruder_relay_status(state: Any) -> dict:
    """Build physical filament-sensor and per-hotend feed state."""
    slots = {}
    for extruder_id, slot in (getattr(state, "extruder_slots", None) or {}).items():
        slots[str(extruder_id)] = {
            "ams_id": getattr(slot, "ams_id", None),
            "tray_id": getattr(slot, "slot_id", None),
            "filament_present": bool(getattr(slot, "has_filament", False)),
        }
    connected = bool(getattr(state, "connected", False))
    return {
        "active": _relay_int(getattr(state, "active_extruder", 0)),
        "filament_present": getattr(state, "filament_at_extruder", None) if connected else None,
        "slots": slots,
    }


# Fields the printer status topic takes from the same dict the REST status and the
# WebSocket send, so a subscriber reads them in the shape it already knows (#3401).
# Internal setting: the prefixes whose discovery configs are still to be swept (#3724).
STALE_SCOPES_SETTING = "mqtt_ha_discovery_stale_scopes"

_STATUS_FIELDS_FROM_STATE = ("door_open", "active_extruder", "tray_now", "vt_tray", "hms_errors")


# A1 filament-change main status (1), plus the sub-status used by Studio.
_A1_FILAMENT_PHASES = {
    0x0102: "heat",
    0x0103: "cut",
    0x0104: "retract",
    0x0105: "feed",
    0x0106: "check",
    0x0107: "purge",
}


class MQTTRelayService:
    """Publishes BamBuddy events to an external MQTT broker."""

    # Minimum interval between status updates per printer (seconds)
    STATUS_THROTTLE_SECONDS = 1.0
    LINKED_SPOOL_CACHE_SECONDS = 10.0

    def __init__(self):
        self.client: mqtt.Client | None = None
        self.enabled = False
        self.connected = False
        self.topic_prefix = "bambuddy"
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._broker = ""
        self._port = 1883
        self._last_printer_status: dict[int, float] = {}  # printer_id -> last publish timestamp
        self._linked_spool_cache: dict[int, tuple[float, dict[int, dict[str, Any]], TrayLayout]] = {}
        self._last_printer_connected: dict[int, bool] = {}  # printer_id -> `connected` in the last publish
        self._smart_plug_service = None  # Lazy import to avoid circular dependency
        self._settings: dict = {}  # Store settings for smart plug service
        self._disconnection_event: threading.Event | None = None
        # Home Assistant MQTT discovery (#3724)
        self.ha_discovery_enabled = False
        self.ha_discovery_prefix = ha_discovery.DEFAULT_DISCOVERY_PREFIX
        self._external_url = ""
        # Guards the three below: the paho thread reads and writes them too.
        self._discovery_lock = threading.Lock()
        self._discovery_sent: dict[str, dict] = {}  # discovery topic -> the config published on it
        # Our retained configs as the broker holds them, which is what is left
        # of them after a restart: cleared along with _discovery_sent.
        self._discovery_seen: set[str] = set()
        self._discovery_signatures: dict[str, tuple] = {}  # printer serial -> what its configs were built from
        # (discovery prefix, topic prefix) pairs whose configs must go: published
        # under prefixes that are no longer in use, possibly while the broker was
        # unreachable. Swept on every connect, and kept in the settings table so
        # a restart before the broker is back does not forget them.
        self._stale_scopes: set[tuple[str, str]] = set()
        self._stale_scopes_loaded = False

    async def configure(self, settings: dict) -> bool:
        """Configure MQTT connection from settings.

        Returns True if connection was successful or MQTT is disabled.
        """
        enabled = settings.get("mqtt_enabled", False)
        topic_prefix = settings.get("mqtt_topic_prefix", "bambuddy")
        discovery_prefix = ha_discovery.normalize_prefix(
            settings.get("mqtt_ha_discovery_prefix"), ha_discovery.DEFAULT_DISCOVERY_PREFIX
        )
        discovery_enabled = bool(enabled and settings.get("mqtt_ha_discovery_enabled", False))
        if discovery_enabled and ha_discovery.normalize_prefix(topic_prefix) == discovery_prefix:
            # The settings route refuses this; a restored or hand-edited value
            # must not put printer status under Home Assistant's discovery topics.
            logger.warning(
                "Home Assistant discovery is off: the topic prefix and the discovery prefix are both %r",
                discovery_prefix,
            )
            discovery_enabled = False

        # What Home Assistant was told so far is wrong from here on: clear it
        # over the connection that is still up, before the prefixes change.
        if not self._stale_scopes_loaded:
            self._stale_scopes |= await self._load_stale_scopes()
            self._stale_scopes_loaded = True
        stale_before = set(self._stale_scopes)
        old_scope = (self.ha_discovery_prefix, self.topic_prefix)
        if self.ha_discovery_enabled and (not discovery_enabled or (discovery_prefix, topic_prefix) != old_scope):
            await self._clear_discovery()
            # The clear above reaches nothing while the broker is down: sweep
            # the old prefixes once it is back.
            self._stale_scopes.add(old_scope)
        # Back to prefixes used before: what is there now is ours to keep.
        if discovery_enabled:
            self._stale_scopes.discard((discovery_prefix, topic_prefix))
        if self._stale_scopes != stale_before:
            await self._save_stale_scopes()

        self._loop = asyncio.get_running_loop()
        self.enabled = enabled
        self.ha_discovery_enabled = discovery_enabled
        self.ha_discovery_prefix = discovery_prefix
        self._external_url = (settings.get("external_url") or "").strip()
        self._settings = settings  # Store for smart plug service
        # Panda Breath heaters (#1466) use this broker too; it decides on its own
        # whether to connect, so it is told on every path below, including a
        # broker that was cleared.
        await self._configure_panda_breath(settings)

        if not self.enabled:
            await self.disconnect()
            # Also configure smart plug service (will disable it)
            await self._configure_smart_plug_service(settings)
            logger.info("MQTT relay disabled")
            return True

        broker = settings.get("mqtt_broker", "")
        port = settings.get("mqtt_port", 1883)
        username = settings.get("mqtt_username", "")
        password = settings.get("mqtt_password", "")
        self.topic_prefix = topic_prefix
        use_tls = settings.get("mqtt_use_tls", False)

        if not broker:
            logger.warning("MQTT enabled but no broker configured")
            return False

        # Store for status endpoint
        self._broker = broker
        self._port = port

        # Disconnect existing connection if settings changed
        if self.client:
            await self.disconnect()

        # Create and connect client
        result = await self._connect(broker, port, username, password, use_tls)

        # Configure smart plug service with same settings
        await self._configure_smart_plug_service(settings)

        return result

    async def _configure_smart_plug_service(self, settings: dict):
        """Configure the MQTT smart plug service with the same broker settings."""
        try:
            if self._smart_plug_service is None:
                from backend.app.services.mqtt_smart_plug import mqtt_smart_plug_service

                self._smart_plug_service = mqtt_smart_plug_service

            await self._smart_plug_service.configure(settings)
        except Exception as e:
            logger.error("Failed to configure MQTT smart plug service: %s", e)

    @staticmethod
    async def _configure_panda_breath(settings: dict):
        try:
            from backend.app.services.panda_breath import panda_breath_service

            await panda_breath_service.configure(settings)
        except Exception as e:
            logger.error("Failed to configure Panda Breath: %s", e)

    @property
    def smart_plug_service(self):
        """Get the MQTT smart plug service instance."""
        if self._smart_plug_service is None:
            from backend.app.services.mqtt_smart_plug import mqtt_smart_plug_service

            self._smart_plug_service = mqtt_smart_plug_service
        return self._smart_plug_service

    async def _connect(self, broker: str, port: int, username: str, password: str, use_tls: bool) -> bool:
        """Establish MQTT connection."""
        try:
            # Create client with callback API version 2 (use MQTTv311 for broader compatibility)
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=f"bambuddy-{id(self)}",
                protocol=mqtt.MQTTv311,
            )

            # Last Will: the broker publishes this when the connection drops without a
            # clean disconnect (crash, killed container), which would otherwise leave the
            # retained "online" in place for good (#3401). It replaces that retained message.
            self.client.will_set(f"{self.topic_prefix}/status", json.dumps({"status": "offline"}), qos=1, retain=True)

            # Set up callbacks
            self.client.on_connect = self._on_connect
            self.client.on_disconnect = self._on_disconnect
            self.client.on_message = self._on_message

            # Configure authentication
            if username:
                self.client.username_pw_set(username, password)

            # Configure TLS (allow self-signed certs for testing)
            if use_tls:
                self.client.tls_set(cert_reqs=ssl.CERT_NONE)
                self.client.tls_insecure_set(True)  # Allow self-signed certs

            # Run connect_async in thread pool with timeout to avoid blocking
            # on unreachable brokers (connect_async does synchronous socket creation)
            try:
                await asyncio.wait_for(asyncio.to_thread(self.client.connect_async, broker, port, 60), timeout=3.0)
            except TimeoutError:
                logger.warning("MQTT relay connection to %s:%s timed out", broker, port)
                return False

            self.client.loop_start()

            # Wait for the connect callback, at most 1 s. A fixed 1 s sleep
            # held up startup for a broker that answers in milliseconds.
            for _ in range(50):
                if self.connected:
                    break
                await asyncio.sleep(0.02)

            if self.connected:
                logger.info("MQTT relay connected to %s:%s", broker, port)
                # Publish online status
                self._publish_status("online")
                return True
            else:
                logger.warning("MQTT relay connection pending to %s:%s", broker, port)
                return True  # Connection is async, may succeed later

        except Exception as e:
            logger.error("MQTT relay connection failed: %s", e)
            self.connected = False
            return False

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: dict,
        reason_code: int | mqtt.ReasonCode,
        properties: mqtt.Properties | None = None,
    ):
        """Callback when connected to broker."""
        # Handle both MQTTv311 (int) and MQTTv5 (ReasonCode) return codes
        rc = reason_code if isinstance(reason_code, int) else reason_code.value
        if rc == 0:
            self.connected = True
            logger.info("MQTT relay connected successfully")
            # Publish online status
            self._publish_status("online")
            # Here rather than once after connecting: paho reconnects on its
            # own, and a broker that restarted has lost the subscriptions.
            self._subscribe_discovery(client)
            if self.ha_discovery_enabled:
                self._resend_discovery()
        else:
            self.connected = False
            logger.error("MQTT relay connection failed: %s", reason_code)

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags_or_rc: dict | int | mqtt.ReasonCode,
        reason_code: int | mqtt.ReasonCode | None = None,
        properties: mqtt.Properties | None = None,
    ):
        """Callback when disconnected from broker."""
        self.connected = False
        # Handle both MQTTv311 (rc as 3rd param) and MQTTv5 (flags, rc, props)
        rc = reason_code if reason_code is not None else flags_or_rc
        rc_val = rc if isinstance(rc, int) else getattr(rc, "value", 0)
        if rc_val != 0:
            logger.warning("MQTT relay disconnected: %s", rc)
        else:
            logger.info("MQTT relay disconnected cleanly")
        if self._disconnection_event:
            self._disconnection_event.set()

    async def disconnect(self, timeout: float = 0):
        """Disconnect from MQTT broker."""
        if self.client:
            try:
                # Publish offline status before disconnecting
                self._publish_status("offline")
                self._disconnection_event = threading.Event()
                self.client.disconnect()
                await asyncio.to_thread(self._disconnection_event.wait, timeout=timeout)
                retire_paho_client(self.client, "relay")
            except Exception as e:
                logger.debug("MQTT disconnect error (ignored): %s", e)
            finally:
                self.client = None
                self.connected = False

    def _publish_status(self, status: str):
        """Publish BamBuddy status (online/offline)."""
        self._publish(
            f"{self.topic_prefix}/status",
            {"status": status, "timestamp": datetime.now(timezone.utc).isoformat()},
            retain=True,
        )

    def _publish(self, topic: str, payload: dict, retain: bool = False):
        """Publish message to MQTT broker."""
        if not self.client or not self.connected:
            return

        try:
            with self._lock:
                self.client.publish(topic, json.dumps(payload, default=str), qos=1, retain=retain)
        except Exception as e:
            logger.debug("MQTT publish error: %s", e)

    # =========================================================================
    # Home Assistant discovery (#3724)
    # =========================================================================

    def _publish_clear(self, topic: str):
        """Remove a retained message: an empty retained payload on its topic."""
        if not self.client or not self.connected:
            return None
        try:
            with self._lock:
                return self.client.publish(topic, b"", qos=1, retain=True)
        except Exception as e:
            logger.debug("MQTT publish error: %s", e)
            return None

    # How long a prefix that is only swept stays subscribed: long enough for the
    # broker to send its retained configs.
    SWEEP_SECONDS = 10.0

    def _sweep_scopes(self) -> set[tuple[str, str]]:
        """The (discovery prefix, topic prefix) pairs whose configs of ours must go."""
        scopes = set(self._stale_scopes)
        if not self.ha_discovery_enabled:
            # Turned off, possibly while the broker was down or before a restart.
            scopes.add((self.ha_discovery_prefix, self.topic_prefix))
        return scopes

    def _subscribe_discovery(self, client: mqtt.Client):
        """Subscribe to what discovery reads, and to the configs to sweep.

        A prefix that is only swept is unsubscribed again after a while: with
        discovery off there is no reason to keep receiving every device config
        other integrations keep on the broker.
        """
        active = {self.ha_discovery_prefix} if self.ha_discovery_enabled else set()
        sweep_only = {prefix for prefix, _ in self._sweep_scopes()} - active
        topics = [(f"{prefix}/device/+/config", 1) for prefix in sorted(active | sweep_only)]
        if self.ha_discovery_enabled:
            topics.append((f"{self.ha_discovery_prefix}/status", 1))
        if not topics:
            return
        try:
            client.subscribe(topics)
        except Exception as e:
            logger.debug("MQTT discovery subscribe error: %s", e)
            return
        if sweep_only:
            timer = threading.Timer(
                self.SWEEP_SECONDS,
                self._end_sweep,
                args=(client, [f"{prefix}/device/+/config" for prefix in sorted(sweep_only)]),
            )
            timer.daemon = True
            timer.start()

    def _end_sweep(self, client: mqtt.Client, topics: list[str]):
        if client is not self.client:
            return
        active = f"{self.ha_discovery_prefix}/device/+/config" if self.ha_discovery_enabled else None
        topics = [topic for topic in topics if topic != active]
        try:
            if topics:
                client.unsubscribe(topics)
        except Exception as e:
            logger.debug("MQTT discovery unsubscribe error: %s", e)

    def _on_message(self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage):
        """Home Assistant's birth message, and retained discovery configs of ours."""
        try:
            topic = message.topic
            if self.ha_discovery_enabled and topic == f"{self.ha_discovery_prefix}/status":
                # Home Assistant (re)started and has forgotten every device.
                if message.payload.decode("utf-8", errors="replace").strip() == "online":
                    self._resend_discovery()
                return
            if not topic.endswith("/config") or "/device/" not in topic:
                return
            discovery_prefix = topic[: topic.rindex("/device/")]
            if ha_discovery.device_id_from_topic(discovery_prefix, topic) is None:
                return
            if not message.payload:
                with self._discovery_lock:
                    self._discovery_seen.discard(topic)
                return
            config = json.loads(message.payload)
            # Whose it is, from what it reads: <topic prefix>/printers/<serial>/status.
            # A Bambuddy with another topic prefix reads other topics.
            state_topic = config.get("state_topic") if isinstance(config, dict) else None
            if (
                not isinstance(state_topic, str)
                or not state_topic.endswith("/status")
                or "/printers/" not in state_topic
            ):
                return
            topic_prefix, serial = state_topic[: -len("/status")].rsplit("/printers/", 1)
            if not serial or "/" in serial:
                return

            if (discovery_prefix, topic_prefix) in self._sweep_scopes():
                self._publish_clear(topic)
                with self._discovery_lock:
                    self._discovery_seen.discard(topic)
                return
            if not self.ha_discovery_enabled or (discovery_prefix, topic_prefix) != (
                self.ha_discovery_prefix,
                self.topic_prefix,
            ):
                return
            with self._discovery_lock:
                self._discovery_seen.add(topic)
                if topic in self._discovery_sent:
                    return
                # Left from before a restart, and its printer may have been
                # announced already: have the next status compare again, so an
                # AMS that went meanwhile is cleared.
                self._discovery_signatures.clear()
            # Possibly a printer deleted while the broker was unreachable, which
            # no status will ever come for: ask the database.
            if self._loop is not None and not self._loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._clear_if_orphaned(topic, serial), self._loop)
        except Exception as e:
            logger.debug("MQTT discovery message ignored: %s", e)

    @staticmethod
    async def _load_stale_scopes() -> set[tuple[str, str]]:
        try:
            from sqlalchemy import select

            from backend.app.core import database
            from backend.app.models.settings import Settings

            async with database.async_session() as db:
                value = await db.scalar(select(Settings.value).where(Settings.key == STALE_SCOPES_SETTING))
            pairs = json.loads(value) if value else []
            return {
                (str(pair[0]), str(pair[1]))
                for pair in pairs
                if isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) for p in pair)
            }
        except Exception as e:
            logger.debug("Could not read the stale Home Assistant discovery prefixes: %s", e)
            return set()

    async def _save_stale_scopes(self):
        try:
            from backend.app.core import database
            from backend.app.core.db_dialect import upsert_setting
            from backend.app.models.settings import Settings

            async with database.async_session() as db:
                await upsert_setting(db, Settings, STALE_SCOPES_SETTING, json.dumps(sorted(self._stale_scopes)))
                await db.commit()
        except Exception as e:
            logger.debug("Could not store the stale Home Assistant discovery prefixes: %s", e)

    @staticmethod
    async def _printer_exists(serial: str) -> bool | None:
        """Whether a printer with this serial is in the database; None if it can't be told."""
        try:
            from sqlalchemy import func, select

            from backend.app.core import database
            from backend.app.models.printer import Printer

            async with database.async_session() as db:
                count = await db.scalar(
                    select(func.count())
                    .select_from(Printer)
                    .where(func.upper(func.trim(Printer.serial_number)) == serial.strip().upper())
                )
            return bool(count)
        except Exception as e:
            logger.debug("Could not look up printer %s: %s", serial, e)
            return None

    async def _clear_if_orphaned(self, topic: str, serial: str):
        """Clear a retained config of ours whose printer is not in the database."""
        if await self._printer_exists(serial) is not False:
            return
        with self._discovery_lock:
            if topic in self._discovery_sent:
                return
            self._discovery_seen.discard(topic)
        logger.info("Removing Home Assistant discovery config of deleted printer %s", serial)
        self._publish_clear(topic)

    def _resend_discovery(self):
        """Publish every discovery config again, as it was last published."""
        with self._discovery_lock:
            configs = list(self._discovery_sent.items())
        for topic, config in configs:
            self._publish(topic, config, retain=True)

    async def _clear_discovery(self, printer_serial: str | None = None):
        """Remove our discovery configs from the broker, so Home Assistant drops
        the devices: all of them, or one printer's with its AMS units."""
        prefix = self.ha_discovery_prefix
        with self._discovery_lock:
            topics = set(self._discovery_sent) | self._discovery_seen
            if printer_serial is not None:
                # Also when nothing is known of it: its config may be on the
                # broker from before a restart, the subscription not answered yet.
                topics.add(ha_discovery.discovery_topic(prefix, ha_discovery.printer_device_id(printer_serial)))
                topics = {
                    topic
                    for topic in topics
                    if ha_discovery.belongs_to_printer(
                        ha_discovery.device_id_from_topic(prefix, topic) or "", printer_serial
                    )
                }
                self._discovery_signatures.pop(printer_serial, None)
            else:
                self._discovery_signatures.clear()
            for topic in topics:
                self._discovery_sent.pop(topic, None)
                self._discovery_seen.discard(topic)
        # AMS units before their printer, so no device is left pointing at one that is gone.
        pending = [self._publish_clear(topic) for topic in sorted(topics, key=len, reverse=True)]
        pending = [info for info in pending if info is not None]
        if not pending:
            return

        def wait():
            # configure() disconnects right after this: let the broker have them first.
            deadline = time.monotonic() + 2.0
            for info in pending:
                try:
                    info.wait_for_publish(timeout=max(0.0, deadline - time.monotonic()))
                except Exception:
                    return

        await asyncio.to_thread(wait)

    async def _sync_discovery(
        self,
        printer_name: str,
        printer_serial: str,
        printer_model: str | None,
        snapshot: dict,
        temperatures: dict | None,
    ):
        """Publish a printer's discovery configs when they are new or have changed.

        Called with every status: a rename, a firmware update and an AMS added
        or removed all change what the configs are built from. An AMS that is
        gone has its config cleared.
        """
        units = snapshot.get("ams") or []
        signature = (
            self.ha_discovery_prefix,
            self.topic_prefix,
            self._external_url,
            printer_name,
            printer_model,
            snapshot.get("firmware_version"),
            "nozzle_2" in (temperatures or {}),
            tuple(
                (
                    unit.get("id"),
                    unit.get("is_ams_ht"),
                    unit.get("module_type"),
                    unit.get("ams_type"),
                    unit.get("serial_number"),
                    unit.get("sw_ver"),
                    tuple(tray.get("id") for tray in unit.get("tray") or []),
                )
                for unit in units
            ),
            tuple(tray.get("id") for tray in snapshot.get("vt_tray") or []),
        )
        with self._discovery_lock:
            if self._discovery_signatures.get(printer_serial) == signature:
                return

        configs = ha_discovery.build_configs(
            discovery_prefix=self.ha_discovery_prefix,
            topic_prefix=self.topic_prefix,
            serial=printer_serial,
            name=printer_name,
            model=printer_model,
            snapshot=snapshot,
            temperatures=temperatures,
            external_url=self._external_url or None,
        )
        with self._discovery_lock:
            self._discovery_signatures[printer_serial] = signature
            changed = {topic: config for topic, config in configs.items() if self._discovery_sent.get(topic) != config}
            gone = [
                topic
                for topic in set(self._discovery_sent) | self._discovery_seen
                if topic not in configs
                and ha_discovery.belongs_to_printer(
                    ha_discovery.device_id_from_topic(self.ha_discovery_prefix, topic) or "", printer_serial
                )
            ]
            self._discovery_sent.update(changed)
            for topic in gone:
                self._discovery_sent.pop(topic, None)
                self._discovery_seen.discard(topic)
        # The printer first: its AMS units name it as their via_device.
        for topic, config in changed.items():
            self._publish(topic, config, retain=True)
        for topic in gone:
            self._publish_clear(topic)

    async def on_printer_removed(self, printer_serial: str):
        """A printer was deleted: remove it and its AMS units from Home Assistant.

        With the broker unreachable this only forgets them, so a reconnect does
        not announce them again; their retained configs are cleared once the
        broker is back, when they arrive over the subscription (_on_message).
        """
        if not self.ha_discovery_enabled:
            return
        await self._clear_discovery(printer_serial)

    def get_status(self) -> dict:
        """Get current MQTT relay status for API."""
        return {
            "enabled": self.enabled,
            "connected": self.connected,
            "broker": self._broker if self.enabled else "",
            "port": self._port if self.enabled else 0,
            "topic_prefix": self.topic_prefix,
        }

    # =========================================================================
    # Printer Events
    # =========================================================================

    async def _get_linked_spools(self, printer_id: int, layout: TrayLayout = TrayLayout()) -> dict[int, dict[str, Any]]:
        """Return global tray id -> compact linked-spool values, with a short cache."""
        cached = self._linked_spool_cache.get(printer_id)
        if cached and cached[2] != layout:
            cached = None
        now = time.monotonic()
        if cached and now - cached[0] < self.LINKED_SPOOL_CACHE_SECONDS:
            return cached[1]

        try:
            async with async_session() as db:
                from backend.app.services.inventory_mode import spoolman_owns_assignments

                if await spoolman_owns_assignments(db):
                    assignment_result = await db.execute(
                        select(
                            SpoolmanSlotAssignment.ams_id,
                            SpoolmanSlotAssignment.tray_id,
                            SpoolmanSlotAssignment.spoolman_spool_id,
                        ).where(SpoolmanSlotAssignment.printer_id == printer_id)
                    )
                    assignments = list(assignment_result.all())
                    linked = {
                        layout.tray_from_slot_key(row.ams_id, row.tray_id): {
                            "spool_id": row.spoolman_spool_id,
                            "spool_weight": None,
                            "spool_weight_percent": None,
                        }
                        for row in assignments
                    }

                    if assignments:
                        from backend.app.services.spoolman import get_spoolman_client

                        client = await get_spoolman_client()
                        if client is not None:
                            try:
                                fetched_spools = await asyncio.wait_for(client.get_spools(), timeout=2.0)
                            except Exception as exc:  # noqa: BLE001 - keep spool IDs when Spoolman is unavailable
                                logger.debug("Could not fetch Spoolman weights for MQTT status: %s", exc)
                            else:
                                spools = {_relay_int(spool.get("id"), -1): spool for spool in fetched_spools}
                                for row in assignments:
                                    spool = spools.get(row.spoolman_spool_id)
                                    if not spool:
                                        continue
                                    filament = spool.get("filament") or {}
                                    total = _relay_float(spool.get("initial_weight"))
                                    if not total or total <= 0:
                                        total = _relay_float(filament.get("weight"))
                                    remaining = _relay_float(spool.get("remaining_weight"))
                                    if remaining is None:
                                        used = _relay_float(spool.get("used_weight"))
                                        if total is not None and total > 0 and used is not None:
                                            remaining = max(0.0, total - used)
                                    global_id = layout.tray_from_slot_key(row.ams_id, row.tray_id)
                                    if remaining is not None:
                                        linked[global_id]["spool_weight"] = round(max(0.0, remaining))
                                    if total is not None and total > 0 and remaining is not None:
                                        linked[global_id]["spool_weight_percent"] = round(
                                            min(100.0, max(0.0, remaining / total * 100))
                                        )
                else:
                    assignment_result = await db.execute(
                        select(
                            SpoolAssignment.ams_id,
                            SpoolAssignment.tray_id,
                            Spool.id,
                            Spool.label_weight,
                            Spool.weight_used,
                        )
                        .join(Spool, Spool.id == SpoolAssignment.spool_id)
                        .where(SpoolAssignment.printer_id == printer_id)
                    )
                    linked = {}
                    for row in assignment_result.all():
                        total = float(row.label_weight or 0)
                        remaining = max(0.0, total - float(row.weight_used or 0))
                        linked[layout.tray_from_slot_key(row.ams_id, row.tray_id)] = {
                            "spool_id": row.id,
                            "spool_weight": round(remaining),
                            "spool_weight_percent": round(min(100.0, remaining / total * 100)) if total > 0 else 0,
                        }
        except Exception as exc:  # noqa: BLE001 - status publishing must survive inventory failures
            logger.debug("Could not enrich MQTT status with linked spools for printer %s: %s", printer_id, exc)
            return cached[1] if cached else {}

        self._linked_spool_cache[printer_id] = (now, linked, layout)
        return linked

    async def on_printer_status(
        self,
        printer_id: int,
        state: Any,
        printer_name: str,
        printer_serial: str,
        awaiting_plate_clear: bool = False,
        printer_model: str | None = None,
    ):
        """Publish printer status change (throttled to 1 update/sec per printer).

        A change of ``connected`` is never throttled: the update that says a printer
        dropped is retained, and held back it would leave the previous status
        standing for as long as the printer stays quiet (#3401).
        """
        if not self.enabled or not self.connected:
            return

        # Throttle status updates to avoid flooding MQTT broker
        now = time.time()
        last_publish = self._last_printer_status.get(printer_id, 0)
        last_connected = self._last_printer_connected.get(printer_id)
        connected_changed = last_connected is not None and last_connected != state.connected
        if not connected_changed and now - last_publish < self.STATUS_THROTTLE_SECONDS:
            return  # Skip this update, too soon since last publish
        self._last_printer_status[printer_id] = now
        self._last_printer_connected[printer_id] = state.connected

        if printer_model == "A1":
            self._publish_filament_state(printer_serial, state)

        from backend.app.services.printer_manager import printer_state_to_dict

        snapshot = printer_state_to_dict(state, printer_id, printer_model)

        linked_spools = await self._get_linked_spools(printer_id, TrayLayout.from_state(state))

        # Build status payload from PrinterState
        payload = {
            "printer_id": printer_id,
            "printer_name": printer_name,
            "printer_serial": printer_serial,
            # For the device Home Assistant discovery describes (#3724).
            "model": printer_model,
            "firmware_version": snapshot["firmware_version"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "connected": state.connected,
            "state": state.state,
            # What the printer is doing within that state, as the printer card names it.
            "stg_cur_name": snapshot["stg_cur_name"],
            "progress": state.progress,
            "remaining_time": state.remaining_time,
            "layer_num": state.layer_num,
            "total_layers": state.total_layers,
            "current_print": state.current_print,
            "subtask_name": state.subtask_name,
            "gcode_file": state.gcode_file,
            "temperatures": state.temperatures,
            "wifi_signal": state.wifi_signal,
            "chamber_light": state.chamber_light,
            "speed_level": state.speed_level,
            "cooling_fan_speed": state.cooling_fan_speed,
            "big_fan1_speed": state.big_fan1_speed,
            "big_fan2_speed": state.big_fan2_speed,
            "heatbreak_fan_speed": state.heatbreak_fan_speed,
            "left_aux_fan_speed": state.left_aux_fan_speed,
            "exhaust_fan_present": state.exhaust_fan_present,
            **{field: snapshot[field] for field in _STATUS_FIELDS_FROM_STATE},
            # Compact snapshots for dashboards and embedded displays. These are
            # deliberately normalized rather than forwarding firmware-specific
            # raw MQTT keys, so P1/X1/H2 families share one consumer contract.
            "ams": _build_ams_relay_status(state, linked_spools),
            "ams_units": snapshot["ams"],
            "extruder": _build_extruder_relay_status(state),
            # Bambuddy-side gate, not printer telemetry (#2525). Mirrors what the
            # Web UI already receives via printer_state_to_dict, so an external
            # automation can tell "finished" from "finished and still waiting for
            # someone to clear the bed". Edge changes are also published on
            # printers/{serial}/plate_clear — this topic only refreshes when the
            # printer pushes telemetry, which stops entirely after Auto Off.
            "awaiting_plate_clear": awaiting_plate_clear,
        }

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/status",
            payload,
            retain=True,
        )

        # Only once the printer has reported: before that its AMS units are not
        # known, and Home Assistant would be told of a printer without any.
        if self.ha_discovery_enabled and state.connected and state.state != "unknown":
            try:
                await self._sync_discovery(printer_name, printer_serial, printer_model, snapshot, state.temperatures)
            except Exception as e:
                logger.warning("Home Assistant discovery failed for printer %s: %s", printer_serial, e)

    def _publish_filament_state(self, printer_serial: str, state: Any) -> None:
        payload = {"op": "idle"}
        if not state.connected:
            payload = {"op": "offline"}
        elif state.stg_cur in (22, 24):
            loading = state.stg_cur == 24
            payload = {"op": "load" if loading else "unload"}
            phase = _A1_FILAMENT_PHASES.get(state.ams_status)
            if phase:
                payload["phase"] = phase
            codes = {error.full_code for error in state.hms_errors or []}
            if loading and "07FF8007" in codes:
                payload.update(step=5, action="check_extrusion", code="07FF8007")
            elif loading and "07FFC006" in codes:
                payload.update(step=5, action="push_filament", code="07FFC006")
            elif "07FFC003" in codes:
                payload.update(step=4, action="pull_filament", code="07FFC003")
            elif loading and state.ams_status == 263:
                payload.update(step=6)
            elif loading and state.ams_status in (261, 262):
                payload.update(step=5)
            else:
                current = state.temperatures.get("nozzle", 0)
                target = state.temperatures.get("nozzle_target", 0)
                # In the A1 capture, 259 and 260 followed the heating phase.
                if target > 0 and current < target and state.ams_status not in (259, 260):
                    payload.update(step=1, temp=round(current), target=round(target))

        self._publish(f"{self.topic_prefix}/printers/{printer_serial}/filament", payload, retain=True)

    async def on_preheat_state(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        queue_item_id: int,
        *,
        active: bool,
        phase: str,
        bed: dict[str, Any],
        chamber: dict[str, Any],
        toolhead: dict[str, Any],
        soak: dict[str, Any],
        max_wait_seconds: int,
        timed_out: bool = False,
        reason: str | None = None,
    ) -> None:
        """Publish Bambuddy's retained preheat state for one printer.

        This is intentionally separate from the printer's raw status topic:
        preheat happens before the firmware knows about the print, and external
        chamber readiness only exists inside Bambuddy. Retaining the latest
        state lets Home Assistant and other consumers join mid-soak without
        waiting for another transition.
        """
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/preheat",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "queue_item_id": queue_item_id,
                "active": active,
                "phase": phase,
                "bed": bed,
                "chamber": chamber,
                "toolhead": toolhead,
                "soak": soak,
                "max_wait_seconds": max_wait_seconds,
                "timed_out": timed_out,
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            retain=True,
        )

    async def on_plate_clear_state(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        awaiting: bool,
    ):
        """Publish the plate-clear gate as it flips (#2525).

        Retained, unlike the other per-printer event topics, because this is a
        *state* an automation needs on subscribe rather than a moment it might
        have missed. The status topic carries the same field, but only refreshes
        when the printer pushes telemetry — after Auto Off cycles the printer the
        retained status payload would sit at ``awaiting_plate_clear: false``
        indefinitely while the gate is in fact still up.
        """
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/plate_clear",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "awaiting": awaiting,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            retain=True,
        )

    async def on_printer_online(self, printer_id: int, printer_name: str, printer_serial: str):
        """Publish printer came online event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/online",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_printer_offline(self, printer_id: int, printer_name: str, printer_serial: str):
        """Publish printer went offline event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/offline",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_print_start(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        filename: str,
        subtask_name: str,
    ):
        """Publish print started event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/print/started",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "filename": filename,
                "subtask_name": subtask_name,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_print_complete(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        filename: str,
        subtask_name: str,
        status: str,
    ):
        """Publish print completed event."""
        if not self.enabled or not self.connected:
            return

        # Determine topic based on status
        if status == "completed":
            topic = f"{self.topic_prefix}/printers/{printer_serial}/print/completed"
        else:
            topic = f"{self.topic_prefix}/printers/{printer_serial}/print/failed"

        self._publish(
            topic,
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "filename": filename,
                "subtask_name": subtask_name,
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_ams_change(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        ams_data: list,
    ):
        """Publish AMS filament change event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/ams/changed",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "ams_units": ams_data,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_printer_error(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        errors: list,
    ):
        """Publish printer HMS error event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/error",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "errors": errors,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # =========================================================================
    # Print Queue Events
    # =========================================================================

    async def on_queue_job_added(
        self,
        job_id: int,
        filename: str,
        printer_id: int | None,
        printer_name: str | None,
    ):
        """Publish job added to queue event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/queue/job_added",
            {
                "job_id": job_id,
                "filename": filename,
                "printer_id": printer_id,
                "printer_name": printer_name,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_queue_job_started(
        self,
        job_id: int,
        filename: str,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
    ):
        """Publish queued job started printing event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/queue/job_started",
            {
                "job_id": job_id,
                "filename": filename,
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_queue_job_completed(
        self,
        job_id: int,
        filename: str,
        printer_id: int,
        printer_name: str,
        status: str,
    ):
        """Publish queued job finished event."""
        if not self.enabled or not self.connected:
            return

        topic = (
            f"{self.topic_prefix}/queue/job_completed"
            if status == "completed"
            else f"{self.topic_prefix}/queue/job_failed"
        )

        self._publish(
            topic,
            {
                "job_id": job_id,
                "filename": filename,
                "printer_id": printer_id,
                "printer_name": printer_name,
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # =========================================================================
    # Maintenance Events
    # =========================================================================

    async def on_maintenance_alert(
        self,
        printer_id: int,
        printer_name: str,
        maintenance_type: str,
        current_value: float,
        threshold: float,
        unit: str,
    ):
        """Publish that a maintenance item is due or nearly due.

        current_value is how much has passed since it was last done, threshold
        its interval, and unit says in what: "hours", "days", "prints" or "g"
        (grams of filament, #3086).
        """
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/maintenance/alert",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "maintenance_type": maintenance_type,
                "current_value": current_value,
                "threshold": threshold,
                "unit": unit,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_maintenance_reset(
        self,
        printer_id: int,
        printer_name: str,
        maintenance_type: str,
    ):
        """Publish maintenance counter reset event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/maintenance/reset",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "maintenance_type": maintenance_type,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # =========================================================================
    # Archive Events
    # =========================================================================

    async def on_archive_created(
        self,
        archive_id: int,
        print_name: str,
        printer_name: str,
        status: str,
    ):
        """Publish print archived event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/archive/created",
            {
                "archive_id": archive_id,
                "print_name": print_name,
                "printer_name": printer_name,
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_archive_updated(
        self,
        archive_id: int,
        print_name: str,
        status: str,
    ):
        """Publish archive record updated event."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/archive/updated",
            {
                "archive_id": archive_id,
                "print_name": print_name,
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # =========================================================================
    # Run Events (archive redesign: each print of an archive is a run)
    # =========================================================================

    @staticmethod
    def _run_payload(run, archive, printer_name: str | None) -> dict:
        def iso(moment):
            # Stored as naive UTC: say so.
            if moment is None:
                return None
            return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).isoformat()

        return {
            "run_id": run.id,
            "archive_id": run.archive_id,
            "print_name": run.print_name or (archive.print_name if archive is not None else None),
            "printer_id": run.printer_id,
            "printer_name": printer_name or run.printer_name,
            "plate_id": run.plate_id,
            "status": run.status,
            "started_at": iso(run.started_at),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    async def on_run_started(self, run, archive, printer_serial: str, printer_name: str | None):
        """Publish a print's run opened at its start: the print of an archive,
        which the print and archive events above do not name yet."""
        if not self.enabled or not self.connected:
            return
        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/run/started",
            self._run_payload(run, archive, printer_name),
        )

    async def on_run_completed(self, run, archive, printer_serial: str, printer_name: str | None):
        """Publish a print's run as its end wrote it: outcome and figures."""
        if not self.enabled or not self.connected:
            return
        payload = self._run_payload(run, archive, printer_name)
        completed_at = run.completed_at
        if completed_at is not None and completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=timezone.utc)
        payload.update(
            {
                "completed_at": completed_at.isoformat() if completed_at is not None else None,
                "duration_seconds": run.duration_seconds,
                # Not measured: an end found at a reconnect, its time the
                # estimate or nothing (0).
                "duration_unmeasured": bool(run.duration_unmeasured),
                "failure_reason": run.failure_reason,
                "filament_used_grams": run.filament_used_grams,
                "cost": run.cost,
                "energy_kwh": run.energy_kwh,
            }
        )
        self._publish(f"{self.topic_prefix}/printers/{printer_serial}/run/completed", payload)

    async def on_run_discarded(self, run, printer_serial: str, printer_name: str | None):
        """Publish a run dropped without an end: its print ended unseen (a new
        print started on the printer) or its archive was deleted. Its id is
        gone after this."""
        if not self.enabled or not self.connected:
            return
        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/run/discarded",
            self._run_payload(run, None, printer_name),
        )

    # =========================================================================
    # Filament/Spoolman Events
    # =========================================================================

    async def on_filament_low(
        self,
        printer_id: int,
        printer_name: str,
        printer_serial: str,
        slot: str,
        remaining_percent: int,
        color: str | None,
        spool_id: int,
    ):
        """Publish that the spool in an AMS slot crossed its low-stock threshold.

        Sent once per crossing, at the same point as the Low Filament
        notification (print_scheduler._emit_filament_low).
        """
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/printers/{printer_serial}/filament/low",
            {
                "printer_id": printer_id,
                "printer_name": printer_name,
                "printer_serial": printer_serial,
                "slot": slot,
                "remaining_percent": remaining_percent,
                "color": color,
                "spool_id": spool_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # =========================================================================
    # Smart Plug Events
    # =========================================================================

    async def on_smart_plug_state(
        self,
        plug_id: int,
        plug_name: str,
        state: str,
        printer_id: int | None = None,
        printer_name: str | None = None,
    ):
        """Publish smart plug state change event."""
        if not self.enabled or not self.connected:
            return

        topic = f"{self.topic_prefix}/smart_plugs/on" if state == "on" else f"{self.topic_prefix}/smart_plugs/off"

        self._publish(
            topic,
            {
                "plug_id": plug_id,
                "plug_name": plug_name,
                "state": state,
                "printer_id": printer_id,
                "printer_name": printer_name,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def on_smart_plug_energy(
        self,
        plug_id: int,
        plug_name: str,
        power: float | None,
        energy_today: float | None,
        energy_total: float | None,
    ):
        """Publish a plug's power and energy; a value the plug doesn't report is null."""
        if not self.enabled or not self.connected:
            return

        self._publish(
            f"{self.topic_prefix}/smart_plugs/energy",
            {
                "plug_id": plug_id,
                "plug_name": plug_name,
                "power_watts": power,
                "energy_today_kwh": energy_today,
                "energy_total_kwh": energy_total,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )


# Global instance
mqtt_relay = MQTTRelayService()
