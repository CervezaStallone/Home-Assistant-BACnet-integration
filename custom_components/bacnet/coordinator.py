"""
Data update coordinator for BACnet IP integration.

Manages two update strategies per BACnet object:
  1. COV (Change of Value) — preferred, event-driven, low latency
  2. Polling fallback — used when COV is disabled, unsupported, or subscription fails

The coordinator also handles:
  - COV subscription lifecycle (subscribe, renew, unsubscribe)
  - Aggregating updates from both COV and polling into a single data dict
  - Triggering HA entity state updates via async_set_updated_data
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .bacnet_client import BACnetClient
from .const import (
    CONF_SELECTED_OBJECTS,
    COV_RESUBSCRIBE_ATTEMPTS,
    DEFAULT_COV_INCREMENT,
    DEFAULT_ENABLE_COV,
    DEFAULT_METADATA_REFRESH_INTERVAL,
    DEFAULT_POLLING_INTERVAL,
    DEFAULT_USE_DESCRIPTION,
    DEFAULT_WRITE_PRIORITY,
    DOMAIN,
    FIRST_METADATA_SWEEP_DELAY,
    LIVE_METADATA_BACNET_TO_PROPERTY,
    LIVE_METADATA_PROPERTY_TO_BACNET,
    MAX_CONCURRENT_REQUESTS,
    MAX_OUTSTANDING_REQUESTS,
    MAX_SILENT_FAILURES,
    METADATA_PERSIST_DELAY,
    OBJECT_TYPE_ANALOG_INPUT,
    OBJECT_TYPE_ANALOG_OUTPUT,
    OBJECT_TYPE_ANALOG_VALUE,
    OBJECT_TYPE_NAMES,
    OBJECT_TYPE_TREND_LOG,
    RECONNECT_THRESHOLD,
)
from .helpers import default_domain_for, mask_address

_LOGGER = logging.getLogger(__name__)

# Stored object metadata that a refresh may update. Keys a read doesn't
# return (e.g. state_text on an analog object) are never touched.
_METADATA_KEYS = (
    "object_name",
    "description",
    "units",
    "commandable",
    "state_text",
    "number_of_states",
    "min_value",
    "max_value",
    "resolution",
)


def _same(old: Any, new: Any) -> bool:
    """Equality that treats NaN as equal to NaN (entries stored before #62)."""
    if isinstance(old, float) and isinstance(new, float):
        return old == new or (math.isnan(old) and math.isnan(new))
    return old == new


# What a Trend Log entity shows: the number of records, and whether it logs.
# A Trend Log's switch is the standard property Enable (133); there is no
# "logEnable", and BACpypes3 refuses a name it does not know while building
# the request, which failed the whole poll of the object.
TREND_LOG_PROPERTIES = ("recordCount", "enable")

# COV subscription lifetime.  BACpypes3's change_of_value() context manager
# automatically renews the subscription before it expires.  Each subscription
# gets up to COV_LIFETIME_SPREAD seconds extra, so subscriptions made together
# drift apart instead of all renewing at the same moment (issue #12).
COV_LIFETIME_SECONDS = 300
COV_LIFETIME_SPREAD = 120


def _cov_lifetime() -> int:
    """Lifetime for one new COV subscription; see COV_LIFETIME_SPREAD."""
    return COV_LIFETIME_SECONDS + random.randrange(COV_LIFETIME_SPREAD)


@dataclass
class BACnetRuntimeData:
    """What a loaded config entry keeps in entry.runtime_data."""

    coordinator: BACnetCoordinator
    # Platforms forwarded at setup — unload must use exactly these, even if
    # entry.data changed since (a metadata persist reloads with new data).
    platforms: list = field(default_factory=list)


class BACnetCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate BACnet data updates for one device.

    self.data is a dict keyed by "object_type:instance", each value being a dict
    of the latest known property values for that object. Example:

        {
            "0:1": {"presentValue": 23.5, "statusFlags": [0,0,0,0]},
            "4:3": {"presentValue": 1, "statusFlags": [0,0,0,0]},
        }
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: BACnetClient,
        objects: list[dict[str, Any]],
        enable_cov: bool = DEFAULT_ENABLE_COV,
        polling_interval: int = DEFAULT_POLLING_INTERVAL,
        use_description: bool = DEFAULT_USE_DESCRIPTION,
        domain_overrides: dict[str, str] | None = None,
        cov_overrides: dict[str, bool] | None = None,
        entry: ConfigEntry | None = None,
        cov_increment: float = DEFAULT_COV_INCREMENT,
        live_metadata_properties: list[str] | None = None,
        climate_temperature_sources: dict[str, str] | None = None,
        extra_properties: dict[str, list[str]] | None = None,
        state_classes: dict[str, str] | None = None,
        meter_types: dict[str, str] | None = None,
        write_targets: dict[str, str] | None = None,
    ) -> None:
        """Initialise the coordinator.

        Args:
            hass: Home Assistant instance.
            client: Connected BACnetClient.
            objects: List of selected BACnet object dicts from config entry.
            enable_cov: Whether COV subscriptions should be attempted.
            polling_interval: Fallback polling interval in seconds.
            use_description: If True, use description (prop 28) for entity names.
            domain_overrides: Per-object HA domain overrides from options flow.
            cov_overrides: Per-object COV enable/disable overrides from options
                flow. Objects with no entry fall back to `enable_cov`.
            entry: The ConfigEntry for accessing device addressing info.
            cov_increment: COV increment for analog objects (0.0 = device default).
            live_metadata_properties: Which static properties (object_name,
                description, units) get a live SubscribeCOVProperty
                subscription instead of the hourly ReadProperty sweep. Empty by default (issue #26).
            climate_temperature_sources: climate obj_key → obj_key of the
                object whose presentValue is that climate's current
                temperature (options flow).
            extra_properties: obj_key → extra BACnet properties (camelCase)
                polled with every poll and shown as their own entities.
            state_classes: obj_key → state class of an analog sensor
                (options flow); objects with no entry use the default.
            meter_types: obj_key → "water" or "gas" for a volume sensor
                (options flow), the device class the energy dashboard needs.
            write_targets: obj_key → per-object write target (#236): a priority
                "1".."16", "relinquish-default", or absent/"default" for the
                device write priority on presentValue.
        """
        self.client = client
        self.objects = objects
        self.enable_cov = enable_cov
        self.polling_interval = polling_interval
        self.use_description = use_description
        self.domain_overrides = domain_overrides or {}
        self.cov_overrides = cov_overrides or {}
        self.entry = entry
        self.cov_increment = cov_increment
        self.live_metadata_properties = live_metadata_properties or []
        self.climate_temperature_sources = climate_temperature_sources or {}
        self.extra_properties = extra_properties or {}
        self.state_classes = state_classes or {}
        self.meter_types = meter_types or {}
        self.write_targets = write_targets or {}
        # Active alarms from GetEventInformation; None until the first fetch
        # (and for devices without the service).
        self.active_alarms: list[dict[str, Any]] | None = None
        self.write_priority: int = DEFAULT_WRITE_PRIORITY

        # Track which objects have active COV and which need polling
        self._cov_subscriptions: dict[str, str] = {}  # obj_key → sub_key
        self._cov_property_subscriptions: dict[
            str, str
        ] = {}  # "obj_key:prop" → sub_key
        self._polled_objects: list[dict[str, Any]] = []

        # Per-object listeners for COV pushes (obj_key → callbacks), so a
        # notification refreshes only the entity it concerns.
        self._object_listeners: dict[str, set[Callable[[], None]]] = {}

        # Values that reached self.data while a poll was running (a COV push,
        # or the read-back after a write): they are newer than what that poll
        # read, so the poll's result must not bury them. None while no poll is
        # in flight — updates outside a poll need no bookkeeping.
        self._updates_during_poll: dict[str, dict[str, Any]] | None = None

        # Outage-recovery state (issue #18).
        # _consecutive_failures counts polls in a row that returned no usable
        # data.  At MAX_SILENT_FAILURES we raise UpdateFailed so HA surfaces
        # the outage + applies native backoff.  At RECONNECT_THRESHOLD we
        # additionally reconnect the underlying BACnetClient once (re-registers
        # with the BBMD whose TTL has expired).  _needs_resubscribe is set
        # after a reconnect so the next successful poll re-creates COV subs.
        self._consecutive_failures: int = 0
        self._needs_resubscribe: bool = False
        # client.connection_generation at our last subscribe; differs once the
        # shared client reconnected, whichever entry caused it (issue #12).
        self._cov_generation: int = client.connection_generation
        # Resubscribes of ended COV subscriptions run in the background; a
        # failed one is tried again on the next polls (obj_key -> attempts).
        self._resubscribe_task: asyncio.Task | None = None
        self._cov_retries: dict[str, int] = {}
        self.last_successful_poll: datetime | None = None
        # Repair issues persist across restarts, so assume one may exist
        # until the first successful poll has cleared it.
        self._outage_issue_raised: bool = True

        # Metadata refresh (issue #26). Not right after setup, the config flow
        # just read the metadata. Within minutes when names are missing (#62),
        # see FIRST_METADATA_SWEEP_DELAY; otherwise after the usual interval.
        # Discovery stores "Object <instance>" when it could not read the name.
        first_sweep = (
            FIRST_METADATA_SWEEP_DELAY
            if any(
                o.get("object_name") in (None, "", f"Object {o['instance']}")
                for o in objects
            )
            else DEFAULT_METADATA_REFRESH_INTERVAL
        )
        self._last_metadata_refresh: datetime = datetime.now(UTC) - timedelta(
            seconds=DEFAULT_METADATA_REFRESH_INTERVAL - first_sweep
        )
        self._metadata_task: asyncio.Task | None = None
        self._persist_handle: asyncio.TimerHandle | None = None

        # Device address for reads/writes (from config entry data)
        self.device_address: str = ""
        if entry is not None:
            self.device_address = entry.data.get("device_address", "")

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id if entry else 'unknown'}",
            update_interval=timedelta(seconds=polling_interval),
        )

    # ------------------------------------------------------------------
    # First refresh — sets up COV subscriptions
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest data for all objects.

        On the first call this also sets up COV subscriptions and does an
        initial poll of ALL objects so that entities have state immediately.

        **Every** subsequent call polls ALL objects too, regardless of COV
        status.  COV provides faster intermediate updates between polls,
        but polling is the reliable baseline that guarantees values are
        always refreshed — even when a device accepts a COV subscription
        but never actually sends notifications.

        Outage recovery (issue #18): if every object fails to return a real
        presentValue for MAX_SILENT_FAILURES polls in a row, raise
        UpdateFailed so HA surfaces the outage and applies native backoff.
        At RECONNECT_THRESHOLD consecutive failures, additionally reconnect
        the underlying BACnetClient once (re-registers with the BBMD whose
        TTL has expired).  After a successful poll following a reconnect,
        COV subscriptions are re-created.

        Returns:
            Dict keyed by "object_type:instance" → {property: value}.

        Raises:
            UpdateFailed: when the device has been unreachable for
                          MAX_SILENT_FAILURES consecutive polls.
        """
        # From here on, record what reaches self.data while this poll runs, so
        # the result below can't bury a value that is newer than what it read.
        self._updates_during_poll = {}
        try:
            return await self._poll_cycle()
        finally:
            self._updates_during_poll = None

    async def _poll_cycle(self) -> dict[str, Any]:
        """One poll: read every value object, then account for the result."""
        # Use existing data as base (COV may have already pushed updates)
        data: dict[str, Any] = dict(self.data) if self.data else {}

        # --- First run: set up COV subscriptions ---
        first_run = not self._cov_subscriptions and not self._polled_objects
        if first_run:
            await self._setup_subscriptions()

        # Always poll ALL objects — COV is supplementary, polling is the
        # reliable baseline.  This ensures values update even when COV
        # subscriptions are accepted but notifications never arrive.
        # poll_objects() batches all objects into one ReadPropertyMultiple
        # request (single round-trip) and falls back to individual reads for
        # devices that reject RPM.
        try:
            polled = await self.client.poll_objects(
                device_address=self.device_address,
                objects=self._value_objects,
                property_names=["presentValue", "statusFlags"],
                device_id=self.entry.data.get("device_id") if self.entry else None,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Batch poll failed: %s — keeping stale data", exc)
            polled = None
            for obj in self._value_objects:
                obj_key = f"{obj['object_type']}:{obj['instance']}"
                if obj_key not in data:
                    data[obj_key] = {"presentValue": None, "statusFlags": None}

        # --- Outage detection -------------------------------------------------
        # A poll is "successful" if at least one object returned a non-None
        # presentValue.  Empty / all-None results mean the device is not
        # responding — even when poll_objects() returned without raising,
        # BACpypes3 timeouts surface as None values rather than exceptions.
        yielded = self._poll_yielded_data(polled)
        if yielded:
            # Merge rather than replace, so extra properties survive. Only a
            # poll that read something is merged: a timeout gives every object
            # presentValue None instead of raising, and merging those would
            # blank every entity for a cycle (and keep a climate "off" across
            # a restart) while _handle_poll_failure promises stale data.
            for obj_key, values in (polled or {}).items():
                data[obj_key] = {**data.get(obj_key, {}), **values}

        # With nothing that has a presentValue — a selection of Trend Logs only
        # — the poll above is empty whatever the device does, so the extra
        # properties are the only reads that can show it is there. recordCount
        # is read nowhere else, so without this such a device never got past
        # the failure path: entities unavailable, UpdateFailed from the third
        # poll, then "device unreachable" and a reconnect of the shared client.
        extra_yielded = False
        if yielded or not self._value_objects:
            extra_yielded = await self._poll_extra_properties(data)

        if yielded or extra_yielded:
            self._consecutive_failures = 0
            self.last_successful_poll = datetime.now(UTC)
            if self._outage_issue_raised:
                ir.async_delete_issue(self.hass, DOMAIN, self._outage_issue_id)
                self._outage_issue_raised = False
            await self._refresh_alarms()
            # After a reconnect, rebuild COV subscriptions once the device is
            # confirmed reachable again.
            if (
                self._needs_resubscribe
                or self._cov_generation != self.client.connection_generation
            ):
                await self._cancel_resubscribe()
                await self._restore_subscriptions()
            else:
                self._start_resubscribe()

            # Piggyback the metadata refresh on this same successful cycle
            # rather than a dedicated timer — the device is already confirmed
            # reachable, so this is the cheapest point to check for changes.
            # Runs in the background: a sweep is several reads per object and
            # must not hold up this poll (or writes waiting on a refresh).
            elapsed = datetime.now(UTC) - self._last_metadata_refresh
            sweep_running = (
                self._metadata_task is not None and not self._metadata_task.done()
            )
            if (
                elapsed >= timedelta(seconds=DEFAULT_METADATA_REFRESH_INTERVAL)
                and not sweep_running
            ):
                self._last_metadata_refresh = datetime.now(UTC)
                self._metadata_task = self.hass.async_create_background_task(
                    self.async_refresh_metadata(), name=f"{self.name} metadata sweep"
                )
        else:
            await self._handle_poll_failure()

        # A COV notification or the read-back after a write that landed while
        # this poll ran is newer than what the poll read, and self.data is
        # about to be replaced by what we return here. Let those values win.
        for obj_key, values in (self._updates_during_poll or {}).items():
            data[obj_key] = {**data.get(obj_key, {}), **values}

        return data

    @property
    def _value_objects(self) -> list[dict[str, Any]]:
        """Objects with a presentValue (Trend Logs have none; they're read
        with the extra properties)."""
        return [o for o in self.objects if o["object_type"] != OBJECT_TYPE_TREND_LOG]

    async def _refresh_alarms(self) -> None:
        """Fetch the device's active alarms and fire bacnet_alarm on changes.

        The first fetch only sets the baseline, so a restart doesn't
        announce alarms that were already active. A failed fetch keeps the
        last list.
        """
        try:
            fetched = await self.client.get_event_information(self.device_address)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("GetEventInformation failed: %s", exc)
            return
        if fetched is None:
            return
        names = {
            f"{o['object_type']}:{o['instance']}": self.get_entity_name(o)
            for o in self.objects
        }
        alarms = []
        for alarm in fetched:
            object_type, instance = alarm["object_type"], alarm["instance"]
            type_name = OBJECT_TYPE_NAMES.get(object_type, f"Type {object_type}")
            alarms.append(
                {
                    **alarm,
                    "object_name": names.get(
                        f"{object_type}:{instance}", f"{type_name} {instance}"
                    ),
                }
            )
        previous = self.active_alarms
        self.active_alarms = alarms
        if previous is None:
            return

        def _states(items: list[dict[str, Any]]) -> dict[tuple[int, int], dict]:
            return {(a["object_type"], a["instance"]): a for a in items}

        old, new = _states(previous), _states(alarms)
        for key in sorted(old.keys() | new.keys()):
            before = old[key]["event_state"] if key in old else "normal"
            current = new.get(key) or {**old[key], "event_state": "normal"}
            if current["event_state"] == before:
                continue
            self.hass.bus.async_fire(
                f"{DOMAIN}_alarm",
                {
                    "device_id": self.entry.data.get("device_id")
                    if self.entry
                    else None,
                    "object_type": key[0],
                    "instance": key[1],
                    "object_name": current["object_name"],
                    "event_state": current["event_state"],
                    "previous_event_state": before,
                },
            )

    async def _poll_extra_properties(self, data: dict[str, Any]) -> bool:
        """Poll the extra properties, one batched poll per distinct list.

        A failure only leaves those values as they were; the regular poll
        and its outage detection don't depend on them. Returns whether any
        value came back, which is what tells a device holding nothing but
        Trend Logs apart from one that has stopped answering.
        """
        answered = False
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for obj in self.objects:
            props = self.extra_properties.get(
                f"{obj['object_type']}:{obj['instance']}", []
            )
            if obj["object_type"] == OBJECT_TYPE_TREND_LOG:
                props = [*TREND_LOG_PROPERTIES, *props]
            if props:
                groups.setdefault(tuple(props), []).append(obj)
        for props, objects in groups.items():
            try:
                polled = await self.client.poll_objects(
                    device_address=self.device_address,
                    objects=objects,
                    property_names=list(props),
                    extra_properties=True,
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("Extra property poll failed: %s", exc)
                continue
            for obj_key, values in polled.items():
                # A timeout comes back as None per property, not as an error.
                # An object that returned nothing at all was not read: merging
                # it would blank its last good values, which the main poll
                # avoids for the same reason.
                if all(value is None for value in values.values()):
                    continue
                data[obj_key] = {**data.get(obj_key, {}), **values}
                answered = True
        return answered

    @property
    def _outage_issue_id(self) -> str:
        return f"device_unreachable_{self.entry.entry_id if self.entry else 'unknown'}"

    def diagnostics_summary(self) -> dict[str, Any]:
        """Health figures for the diagnostics download and diagnostic sensors."""
        return {
            "objects": len(self.objects),
            "cov_subscriptions": self.cov_subscription_count,
            "cov_property_subscriptions": len(
                self._active_cov_keys(self._cov_property_subscriptions)
            ),
            "polled_objects": len(self._polled_objects),
            "consecutive_failed_polls": self._consecutive_failures,
            "last_update_success": self.last_update_success,
            "last_successful_poll": self.last_successful_poll,
            "write_priority": self.write_priority,
            "polling_interval": self.polling_interval,
        }

    @staticmethod
    def _poll_yielded_data(
        polled: dict[str, dict[str, Any]] | None,
    ) -> bool:
        """Return True if at least one object returned a real presentValue."""
        if not polled:
            return False
        for obj_data in polled.values():
            if obj_data.get("presentValue") is not None:
                return True
        return False

    async def _handle_poll_failure(self) -> None:
        """Account for one failed poll and trigger recovery if needed.

        - Below MAX_SILENT_FAILURES: keep stale data (avoids flapping on
          brief network blips) and return normally.
        - At/above MAX_SILENT_FAILURES: raise UpdateFailed so HA surfaces
          the outage and applies native backoff.
        - At exactly RECONNECT_THRESHOLD: reconnect the BACnetClient once
          (re-registers with the BBMD after TTL expiry).
        """
        self._consecutive_failures += 1
        failures = self._consecutive_failures
        _LOGGER.warning(
            "BACnet device %s unresponsive (%d consecutive failed polls)",
            mask_address(self.device_address),
            failures,
        )

        if failures == RECONNECT_THRESHOLD:
            _LOGGER.warning(
                "Attempting BACnet client reconnect after %d failed polls",
                failures,
            )
            # Past a brief blip: tell the user in Settings → Repairs.
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._outage_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="device_unreachable",
                translation_placeholders={
                    "device": (
                        self.entry.data.get("device_name") if self.entry else None
                    )
                    or "BACnet device",
                },
            )
            self._outage_issue_raised = True
            try:
                await self.client.reconnect()
                self._needs_resubscribe = True
                _LOGGER.info(
                    "BACnet client reconnected — next poll will resubscribe COV"
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.error("BACnet client reconnect failed: %s", exc)

        if failures >= MAX_SILENT_FAILURES:
            raise UpdateFailed(
                f"BACnet device {mask_address(self.device_address)} not "
                f"responding ({failures} consecutive failed polls)"
            )

    async def _restore_subscriptions(self) -> None:
        """Re-create COV subscriptions after a reconnect.

        The previous _cov_subscriptions mapping references sub_keys whose
        reader tasks died during the outage, so we clear both bookkeeping
        dicts and re-run _setup_subscriptions() which re-subscribes COV
        where possible and rebuilds the polling fallback list.
        """
        _LOGGER.info("Restoring COV subscriptions after reconnect")
        # Cancel any lingering sub keys (tasks are already dead post-reconnect
        # but clearing the mapping ensures a clean rebuild).
        self._cov_subscriptions.clear()
        self._cov_property_subscriptions.clear()
        self._polled_objects.clear()
        self._cov_retries.clear()
        await self._setup_subscriptions()
        self._needs_resubscribe = False

    async def _cancel_resubscribe(self) -> None:
        """Stop a running resubscribe and wait until the client cleaned up."""
        task = self._resubscribe_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _start_resubscribe(self) -> None:
        """Subscribe again, in the background, to ended COV subscriptions (#12).

        The client ends a subscription when its renewal fails (a busy device);
        it then expired on the device, while the object stayed listed here as
        COV-active. The same goes for live metadata subscriptions. In the
        background, because hundreds of them at up to 10 s each would hold up
        this poll for minutes.
        """
        if self._resubscribe_task is not None and not self._resubscribe_task.done():
            return
        active = self._active_cov_keys()
        dead = [k for k in self._cov_subscriptions if k not in active]
        active_live = self._active_cov_keys(self._cov_property_subscriptions)
        dead_live = [
            k for k in self._cov_property_subscriptions if k not in active_live
        ]
        if not dead and not dead_live:
            return
        self._resubscribe_task = self.hass.async_create_background_task(
            self._resubscribe_dead_cov(dead, dead_live),
            name=f"{self.name} COV resubscribe",
        )

    async def _resubscribe_dead_cov(
        self, dead: list[str], dead_live: list[str]
    ) -> None:
        """Subscribe again to the objects in *dead* and *dead_live*.

        An object whose resubscribe fails COV_RESUBSCRIBE_ATTEMPTS polls in a
        row goes to polling for good.
        """
        _LOGGER.info(
            "Renewing %d ended COV subscriptions on %s",
            len(dead) + len(dead_live),
            mask_address(self.device_address),
        )
        by_key = {f"{o['object_type']}:{o['instance']}": o for o in self.objects}
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        renewed = False

        # The ended subscription stays listed until it is replaced or given
        # up: emptied bookkeeping made the next poll take this for a first
        # run and subscribe everything a second time.
        async def resubscribe(obj_key: str) -> None:
            nonlocal renewed
            obj = by_key.get(obj_key)
            if obj is None:
                self._cov_subscriptions.pop(obj_key, None)
                self._cov_retries.pop(obj_key, None)
                return
            async with semaphore:
                sub_key = await self.client.subscribe_cov(
                    device_address=self.device_address,
                    object_type=obj["object_type"],
                    instance=obj["instance"],
                    callback=self._handle_cov_notification,
                    lifetime=_cov_lifetime(),
                )
            if sub_key is not None:
                self._cov_retries.pop(obj_key, None)
                self._cov_subscriptions[obj_key] = sub_key
                renewed = True
                return
            attempts = self._cov_retries.get(obj_key, 0) + 1
            if attempts < COV_RESUBSCRIBE_ATTEMPTS:
                self._cov_retries[obj_key] = attempts
            else:
                self._cov_retries.pop(obj_key, None)
                self._cov_subscriptions.pop(obj_key, None)
                self._polled_objects.append(obj)

        async def resubscribe_live(key: str) -> None:
            # Without a live subscription the hourly sweep covers the property.
            del self._cov_property_subscriptions[key]
            obj_key, prop_key = key.rsplit(":", 1)
            obj = by_key.get(obj_key)
            bacnet_prop = LIVE_METADATA_PROPERTY_TO_BACNET.get(prop_key)
            if obj is None or bacnet_prop is None:
                return
            async with semaphore:
                sub_key = await self.client.subscribe_cov_property(
                    device_address=self.device_address,
                    object_type=obj["object_type"],
                    instance=obj["instance"],
                    property_name=bacnet_prop,
                    callback=self._handle_cov_property_notification,
                    lifetime=_cov_lifetime(),
                )
            if sub_key is not None:
                self._cov_property_subscriptions[key] = sub_key

        # An error (client reconnecting) must not end this task while the
        # other resubscribes run on, out of reach of _cancel_resubscribe();
        # those objects are tried again after the next poll.
        await asyncio.gather(
            *(resubscribe(k) for k in dead),
            *(resubscribe_live(k) for k in dead_live),
            return_exceptions=True,
        )
        if renewed:
            self.async_update_listeners()

    # ------------------------------------------------------------------
    # Static metadata refresh — issue #26
    # ------------------------------------------------------------------

    @staticmethod
    def _diff_metadata(obj: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
        """Return the _METADATA_KEYS fields that differ between *obj* and
        *fresh* (empty dict if nothing changed).

        Deliberately does NOT mutate *obj*. self.objects is the SAME list
        of dicts as entry.data[CONF_SELECTED_OBJECTS] (assigned once by
        async_setup_entry) — HA's async_update_entry only fires the reload
        listener when `entry.data != data`, so mutating these dicts in
        place before that comparison makes old and new data compare equal
        and the reload silently never fires. unit_of_measurement/
        device_class then stay stale forever, even though
        extra_state_attributes (a live read of the mutated dict) looks
        correct. Confirmed on the v1.0.42-beta pre-release via issue #26.
        Callers must build a genuinely new dict/list instead — see
        _replace_object().
        """
        changed: dict[str, Any] = {}
        for key in _METADATA_KEYS:
            if key in fresh and not _same(obj.get(key), fresh[key]):
                changed[key] = fresh[key]
        return changed

    def _replace_object(self, obj_key: str, updates: dict[str, Any]) -> None:
        """Point self.objects at a new list with obj_key's dict replaced by
        a copy carrying *updates* merged in — see _diff_metadata for why
        this must be a genuinely new object, not an in-place mutation.
        """
        self.objects = [
            {**o, **updates} if f"{o['object_type']}:{o['instance']}" == obj_key else o
            for o in self.objects
        ]

    def _persist_metadata_change(self) -> None:
        """Reload the config entry so entities pick up new units/device_class.

        A reload (not just an in-place dict mutation) is required because HA
        sensor entities read units/device_class once at __init__. Reuses the
        same options-update-listener path already used when the user edits
        options. Persists self.objects as a whole, so it also covers any
        change still waiting in _schedule_metadata_persist().
        """
        if self._persist_handle is not None:
            self._persist_handle.cancel()
            self._persist_handle = None
        if self.entry is None:
            return
        _LOGGER.info("BACnet object metadata changed on device — reloading entry")
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_SELECTED_OBJECTS: self.objects},
        )

    def _schedule_metadata_persist(self) -> None:
        """Persist after METADATA_PERSIST_DELAY, coalescing live metadata changes.

        Live COV-Property notifications arrive one object at a time; persisting
        each immediately would reload the entry once per changed object.
        """
        if self._persist_handle is None:
            self._persist_handle = self.hass.loop.call_later(
                METADATA_PERSIST_DELAY, self._persist_metadata_change
            )

    async def async_refresh_metadata(self) -> bool:
        """Re-read the metadata of every object (one batched client call).

        Runs on DEFAULT_METADATA_REFRESH_INTERVAL, piggybacked on the regular
        poll cycle rather than a dedicated timer (issue #26). This batched
        sweep is the only periodic check: a check per COV notification cost
        one request per object and dominated the CPU on large sites (#12).

        Returns True if any object's metadata changed.
        """
        self._last_metadata_refresh = datetime.now(UTC)
        snapshot = self.objects
        try:
            fresh_by_key = await self.client.read_objects_metadata(
                self.device_address, snapshot
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Metadata refresh failed: %s", exc)
            return False

        all_updates = []
        for obj in snapshot:
            fresh = fresh_by_key.get(f"{obj['object_type']}:{obj['instance']}")
            updates = self._diff_metadata(obj, fresh) if fresh else {}
            for key, value in updates.items():
                _LOGGER.info(
                    "BACnet object %s:%s metadata changed: %s %r → %r",
                    obj["object_type"],
                    obj["instance"],
                    key,
                    obj.get(key),
                    value,
                )
            all_updates.append(updates)

        # Apply onto the CURRENT list, not the snapshot: a COV-triggered
        # check may have replaced self.objects while this sweep was awaiting.
        changed = False
        for obj, updates in zip(snapshot, all_updates, strict=True):
            if updates:
                self._replace_object(f"{obj['object_type']}:{obj['instance']}", updates)
                changed = True

        if changed:
            self._persist_metadata_change()

        return changed

    # ------------------------------------------------------------------
    # COV subscription management
    # ------------------------------------------------------------------

    # Analog object types that support covIncrement
    _ANALOG_TYPES: ClassVar = {
        OBJECT_TYPE_ANALOG_INPUT,
        OBJECT_TYPE_ANALOG_OUTPUT,
        OBJECT_TYPE_ANALOG_VALUE,
    }

    async def _setup_subscriptions(self) -> None:
        """Attempt COV subscriptions for all objects. Objects that fail get polled.

        Runs up to MAX_CONCURRENT_REQUESTS objects in parallel. If none of
        the first batch gets a subscription, the device evidently doesn't do
        COV and the rest go straight to polling — otherwise every object
        would wait out its own subscribe timeout during setup.
        """
        self._cov_generation = self.client.connection_generation
        self._polled_objects = []
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def _setup(obj: dict[str, Any]) -> bool:
            async with semaphore:
                return await self._setup_object_subscription(obj)

        wants_cov = []
        for obj in self._value_objects:
            obj_key = f"{obj['object_type']}:{obj['instance']}"
            if self.cov_overrides.get(obj_key, self.enable_cov):
                wants_cov.append(obj)
            else:
                self._polled_objects.append(obj)
                _LOGGER.debug("Polling fallback for %s", obj_key)

        probe = wants_cov[:MAX_CONCURRENT_REQUESTS]
        rest = wants_cov[MAX_CONCURRENT_REQUESTS:]
        results = await asyncio.gather(*(_setup(o) for o in probe))
        if probe and not any(results):
            _LOGGER.info(
                "Device %s rejected COV for the first %d objects — polling the rest",
                mask_address(self.device_address),
                len(probe),
            )
            self._polled_objects.extend(rest)
        else:
            await asyncio.gather(*(_setup(o) for o in rest))

        _LOGGER.info(
            "COV subscriptions: %d active, %d polling fallback",
            len(self._cov_subscriptions),
            len(self._polled_objects),
        )

        # BACpypes3 change_of_value() context manager handles renewal
        # automatically — no background renewal task needed.

    async def _setup_object_subscription(self, obj: dict[str, Any]) -> bool:
        """Set up COV (+ optional live metadata) for one object.

        Returns True if the value COV subscription is active; otherwise the
        object is added to the polling fallback list.
        """
        obj_key = f"{obj['object_type']}:{obj['instance']}"

        # For analog objects, set the covIncrement on the device before
        # subscribing so the device uses the user's threshold.
        if self.cov_increment > 0 and obj["object_type"] in self._ANALOG_TYPES:
            await self._ensure_cov_increment(obj, obj_key)

        # Live metadata push (issue #26) — opt-in per property since
        # each one is a SEPARATE COV subscription on the device.
        # Rejected/unsupported properties simply keep using the
        # existing poll-cycle/COV-triggered ReadProperty refresh.
        for prop_key in self.live_metadata_properties:
            bacnet_prop = LIVE_METADATA_PROPERTY_TO_BACNET.get(prop_key)
            if bacnet_prop is None:
                continue
            prop_sub_key = await self.client.subscribe_cov_property(
                device_address=self.device_address,
                object_type=obj["object_type"],
                instance=obj["instance"],
                property_name=bacnet_prop,
                callback=self._handle_cov_property_notification,
                lifetime=_cov_lifetime(),
            )
            if prop_sub_key is not None:
                self._cov_property_subscriptions[f"{obj_key}:{prop_key}"] = prop_sub_key
                _LOGGER.debug("Live COV-Property active: %s for %s", prop_key, obj_key)

        sub_key = await self.client.subscribe_cov(
            device_address=self.device_address,
            object_type=obj["object_type"],
            instance=obj["instance"],
            callback=self._handle_cov_notification,
            lifetime=_cov_lifetime(),
        )
        if sub_key is not None:
            self._cov_subscriptions[obj_key] = sub_key
            _LOGGER.debug("COV active for %s", obj_key)
            return True

        self._polled_objects.append(obj)
        _LOGGER.debug("Polling fallback for %s", obj_key)
        return False

    async def _ensure_cov_increment(self, obj: dict[str, Any], obj_key: str) -> None:
        """Write covIncrement only if the device holds a different value.

        Setup runs on every reload (options change, metadata change), and
        many controllers persist covIncrement to non-volatile memory, so an
        unconditional write wears it out for nothing.
        """
        try:
            current = await self.client.read_property(
                device_address=self.device_address,
                object_type=obj["object_type"],
                instance=obj["instance"],
                property_name="covIncrement",
            )
            # Device stores a float32 REAL — compare with tolerance.
            if current is not None and math.isclose(
                float(current), self.cov_increment, rel_tol=1e-6, abs_tol=1e-6
            ):
                return
            await self.client.write_property(
                device_address=self.device_address,
                object_type=obj["object_type"],
                instance=obj["instance"],
                property_name="covIncrement",
                value=self.cov_increment,
            )
            _LOGGER.debug("Set covIncrement=%.2f for %s", self.cov_increment, obj_key)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Could not write covIncrement for %s (device may "
                "not support it — using device default)",
                obj_key,
            )

    @callback
    def _handle_cov_notification(
        self, obj_key: str, changed_values: dict[str, Any]
    ) -> None:
        """Process an incoming COV notification and push update to entities.

        Called by the BACnetClient COV reader task whenever a property
        change is received.  We merge the changed properties into our
        data dict and tell HA to update affected entities.

        IMPORTANT: We update self.data directly and notify only this
        object's listeners instead of using async_set_updated_data(): that
        resets the polling timer (frequent COV would starve the scheduled
        poll) and would re-render every entity of the device for a change
        to one object.

        Args:
            obj_key: Object identifier string ("object_type:instance").
            changed_values: Dict of changed property names → new values,
                            e.g. {"presentValue": 23.5}.
        """
        if self.data is None:
            return

        self._merge_object_data(obj_key, changed_values)

    def _merge_object_data(self, obj_key: str, values: dict[str, Any]) -> None:
        """Merge *values* into one object's data and notify only its listeners."""
        # New outer AND inner dict: the previous snapshot stays untouched.
        self.data = {
            **(self.data or {}),
            obj_key: {**(self.data or {}).get(obj_key, {}), **values},
        }
        if self._updates_during_poll is not None:
            self._updates_during_poll[obj_key] = {
                **self._updates_during_poll.get(obj_key, {}),
                **values,
            }
        for update_callback in list(self._object_listeners.get(obj_key, ())):
            update_callback()

    async def async_refresh_object(self, obj: dict[str, Any]) -> None:
        """Re-read one object after a write instead of polling the whole device.

        Falls back to a regular (debounced) full refresh when the read
        returns nothing, so a flaky read never leaves a stale state behind.
        """
        obj_key = f"{obj['object_type']}:{obj['instance']}"
        try:
            polled = await self.client.poll_objects(
                device_address=self.device_address,
                objects=[obj],
                property_names=["presentValue", "statusFlags"],
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Post-write read failed for %s: %s", obj_key, exc)
            polled = None

        values = (polled or {}).get(obj_key)
        if not values or values.get("presentValue") is None:
            await self.async_request_refresh()
            return
        self._merge_object_data(obj_key, values)

    async def async_refresh_properties(
        self, obj: dict[str, Any], properties: list[str]
    ) -> None:
        """Re-read some properties of one object after writing one of them.

        In a read-back, None never means "the value is gone" — a timeout
        surfaces as None instead of an error — so a None is dropped rather
        than stored over what we know. A read that yielded nothing at all
        falls back to a regular (debounced) refresh, as async_refresh_object
        does, so a flaky read never leaves a stale state behind.
        """
        obj_key = f"{obj['object_type']}:{obj['instance']}"
        try:
            polled = await self.client.poll_objects(
                device_address=self.device_address,
                objects=[obj],
                property_names=properties,
                extra_properties=True,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Post-write read failed for %s: %s", obj_key, exc)
            polled = None

        values = {
            prop: value
            for prop, value in (((polled or {}).get(obj_key)) or {}).items()
            if value is not None
        }
        if not values:
            await self.async_request_refresh()
            return
        self._merge_object_data(obj_key, values)

    @callback
    def async_add_object_listener(
        self, obj_key: str, update_callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Call *update_callback* on COV pushes for *obj_key*; returns remover."""
        listeners = self._object_listeners.setdefault(obj_key, set())
        listeners.add(update_callback)

        @callback
        def remove() -> None:
            listeners.discard(update_callback)

        return remove

    @callback
    def _handle_cov_property_notification(
        self, obj_key: str, bacnet_property_name: str, value: Any
    ) -> None:
        """Process a live COV-Property notification (issue #26).

        Unlike _handle_cov_notification (presentValue/statusFlags →
        coordinator data), this replaces the object's own metadata dict
        with an updated copy and, if the value actually changed, reloads
        the entry the same way async_refresh_metadata does —
        units/device_class are read once at entity __init__, so an
        in-place dict mutation alone wouldn't update an already-created
        sensor entity (see _diff_metadata for why it must be a genuinely
        new dict, not a mutation).
        """
        internal_key = LIVE_METADATA_BACNET_TO_PROPERTY.get(bacnet_property_name)
        if internal_key is None:
            return

        obj = next(
            (
                o
                for o in self.objects
                if f"{o['object_type']}:{o['instance']}" == obj_key
            ),
            None,
        )
        if obj is None:
            return

        if obj.get(internal_key) == value:
            return

        _LOGGER.info(
            "BACnet object %s metadata changed via live COV-Property: %s %r → %r",
            obj_key,
            internal_key,
            obj.get(internal_key),
            value,
        )
        self._replace_object(obj_key, {internal_key: value})
        self._schedule_metadata_persist()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    async def async_shutdown(self) -> None:
        """Cancel this coordinator's COV subscriptions and clean up.

        Only unsubscribes subscriptions owned by this coordinator so that a
        shared BACnetClient (used by multiple coordinators on the same port)
        is not disrupted when one config entry is unloaded.
        """
        if self._metadata_task is not None and not self._metadata_task.done():
            self._metadata_task.cancel()
        await self._cancel_resubscribe()
        # Dropped, not flushed: the device still holds the new metadata, so
        # the next coordinator picks it up on its first sweep.
        if self._persist_handle is not None:
            self._persist_handle.cancel()
            self._persist_handle = None

        # Together, not one after another: each graceful cancel waits up to
        # _COV_CANCEL_TIMEOUT for a device that may be gone, and a controller
        # with hundreds of COV objects then held up the unload for as many
        # times that long. But no more at once than the request throttle lets
        # out: a cancel's wait starts when it is called, so one still queued
        # behind the throttle when its time ran out was dropped and left the
        # subscription on a slow device until it expired.
        semaphore = asyncio.Semaphore(MAX_OUTSTANDING_REQUESTS)

        async def _cancel(unsubscribe, sub_key: str) -> None:
            async with semaphore:
                try:
                    await unsubscribe(sub_key)
                except Exception as exc:  # noqa: BLE001
                    # One failure must not leave the rest subscribed.
                    _LOGGER.debug(
                        "COV cancel failed for %s: %s", mask_address(sub_key), exc
                    )

        await asyncio.gather(
            *(
                _cancel(self.client.unsubscribe_cov, sub_key)
                for sub_key in list(self._cov_subscriptions.values())
            ),
            *(
                _cancel(self.client.unsubscribe_cov_property, sub_key)
                for sub_key in list(self._cov_property_subscriptions.values())
            ),
        )
        self._cov_subscriptions.clear()
        self._cov_property_subscriptions.clear()

        self._polled_objects.clear()

        _LOGGER.debug("Coordinator shutdown complete")

    # ------------------------------------------------------------------
    # Helpers for entity access
    # ------------------------------------------------------------------

    def get_object_value(self, obj_key: str, prop: str = "presentValue") -> Any:
        """Get the latest value for a specific object and property."""
        if self.data is None:
            return None
        obj_data = self.data.get(obj_key, {})
        return obj_data.get(prop)

    def get_domain_for_object(self, obj: dict[str, Any]) -> str:
        """Determine the HA domain for a BACnet object, respecting user overrides.

        For Value-type objects (AV, BV, MSV) the default domain depends on
        whether the object is commandable (has a Priority Array).  Non-commandable
        Value objects must not be mapped to writable domains (switch/number)
        because the device will reject writes or behave incorrectly.
        """
        obj_key = f"{obj['object_type']}:{obj['instance']}"
        if obj["object_type"] == OBJECT_TYPE_TREND_LOG:
            return "sensor"  # nothing to write; see _value_objects
        if obj_key in self.domain_overrides:
            return self.domain_overrides[obj_key]
        return self._default_domain_for(obj)

    @staticmethod
    def _default_domain_for(obj: dict[str, Any]) -> str:
        """Return the default HA domain for a BACnet object based on type + commandability."""
        return default_domain_for(obj)

    def get_entity_name(self, obj: dict[str, Any]) -> str:
        """Return the entity display name, respecting the use_description option."""
        if self.use_description and obj.get("description"):
            return obj["description"]
        return obj.get("object_name", f"BACnet {obj['object_type']}:{obj['instance']}")

    def _active_cov_keys(self, subscriptions: dict[str, str] | None = None) -> set[str]:
        """Return the keys in *subscriptions* whose COV subscription is still active."""
        subs = self._cov_subscriptions if subscriptions is None else subscriptions
        active = self.client.cov_subscription_active
        return {k for k, sub in subs.items() if active(sub)}

    @property
    def cov_subscription_count(self) -> int:
        """Return the number of objects with an active COV subscription."""
        return len(self._active_cov_keys())

    @property
    def cov_active(self) -> bool:
        """Return True if any object of this device has a COV subscription."""
        return bool(self._cov_subscriptions)

    def is_cov_subscribed(self, obj_key: str) -> bool:
        """Return True if this object has an active COV subscription."""
        sub = self._cov_subscriptions.get(obj_key)
        return sub is not None and bool(self.client.cov_subscription_active(sub))

    def get_update_method(self, obj_key: str) -> str:
        """Return 'COV' or 'polling' for how this object is updated."""
        return "COV" if self.is_cov_subscribed(obj_key) else "polling"

    def get_cov_increment_for(self, obj_key: str) -> float | None:
        """Return the configured COV increment for analog objects, None for binary."""
        if not self.is_cov_subscribed(obj_key):
            return None
        parts = obj_key.split(":")
        if len(parts) == 2:
            obj_type = int(parts[0])
            if obj_type in self._ANALOG_TYPES:
                return self.cov_increment if self.cov_increment > 0 else None
        return None
