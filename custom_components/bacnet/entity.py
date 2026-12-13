"""
Base entity for all BACnet platform entities.

Provides common functionality shared across sensor, switch, number, etc.:
  - Device info for the HA device registry
  - Coordinator-based state updates
  - Common properties (unique_id, name, available)
  - Helper for reading the current present value
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bacnet_client import BACnetPropertyError
from .const import (
    DOMAIN,
    OBJECT_TYPE_NAMES,
    WRITE_TARGET_DEFAULT,
    WRITE_TARGET_RELINQUISH,
)
from .coordinator import BACnetCoordinator

_LOGGER = logging.getLogger(__name__)


def bacnet_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Build the HA device-registry info shared by every entity of a device."""
    device_id = entry.data.get("device_id", "unknown")
    model_name = entry.data.get("model_name", "")
    fw_version = entry.data.get("firmware_version", "")
    sw_version = entry.data.get("software_version", "")

    device_info = DeviceInfo(
        identifiers={(DOMAIN, str(device_id))},
        name=entry.data.get("device_name", "BACnet Device"),
        manufacturer=entry.data.get("vendor_name", "BACnet"),
        model=model_name or f"BACnet Device {device_id}",
    )
    # BACnet firmwareRevision (Property 44) is the device firmware version.
    # applicationSoftwareVersion (Property 12) is the app layer version.
    # HA's sw_version field is the right place for firmware; there is no
    # BACnet property for hardware revision so hw_version is left unset.
    if fw_version and sw_version:
        device_info["sw_version"] = f"{fw_version} / {sw_version}"
    elif fw_version or sw_version:
        device_info["sw_version"] = fw_version or sw_version
    return device_info


async def async_write_object_value(
    coordinator: BACnetCoordinator,
    obj: dict[str, Any],
    value: Any,
    *,
    priority: int | None = None,
    label: str | None = None,
    property_name: str = "presentValue",
) -> None:
    """Write an object's presentValue (None = relinquish), then re-read it.

    *property_name* writes another property instead (no priority is sent
    for those). *priority* defaults to the device's write priority. Raises
    HomeAssistantError when the device rejects the write, so the UI shows
    an error instead of silently keeping the old state.
    """
    client = coordinator.client
    # A priority the caller spelled out is sent even when this object's
    # commandability was never probed (an object reached by device + object_type
    # that isn't imported): the caller asking for a priority is a better guess
    # than "not commandable". A probed object keeps its answer.
    commandable = obj.get("commandable", False) or bool(
        priority is not None and obj.get("commandable_unknown")
    )
    target = {
        "device_address": coordinator.device_address,
        "object_type": obj["object_type"],
        "instance": obj["instance"],
        "priority": priority or coordinator.write_priority,
        "commandable": commandable,
    }
    try:
        if value is None:
            success = await client.relinquish(**target)
        else:
            success = await client.write_property(
                property_name=property_name, value=value, **target
            )
    except BACnetPropertyError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="invalid_value",
            translation_placeholders={"error": str(err)},
        ) from err
    if not success:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="write_failed",
            translation_placeholders={
                "object": label or f"{obj['object_type']}:{obj['instance']}"
            },
        )
    if property_name == "presentValue":
        await coordinator.async_refresh_object(obj)
    else:
        properties = [property_name]
        if property_name == "relinquishDefault":
            # With no command in any priority slot the device falls back to its
            # Relinquish_Default at once, so presentValue — the entity's state —
            # follows the write. Read it in the same round-trip (#236).
            properties += ["presentValue", "statusFlags"]
        await coordinator.async_refresh_properties(obj, properties)


class BACnetEntity(CoordinatorEntity[BACnetCoordinator]):
    """Base class for BACnet entities.

    Each entity represents one BACnet object (e.g. Analog Input 1)
    on a specific BACnet device.
    """

    _attr_has_entity_name = True
    # Static per-object metadata: don't store it again with every state change.
    _unrecorded_attributes = frozenset(
        {
            "bacnet_object_type",
            "bacnet_instance",
            "bacnet_commandable",
            "bacnet_units",
            "bacnet_description",
            "bacnet_update_method",
            "bacnet_cov_increment",
        }
    )

    def __init__(
        self,
        coordinator: BACnetCoordinator,
        entry: ConfigEntry,
        obj: dict[str, Any],
    ) -> None:
        """Initialise the base entity.

        Args:
            coordinator: The BACnetCoordinator for this device.
            entry: The config entry this entity belongs to.
            obj: The BACnet object dict from the config entry data, containing
                 object_type, instance, object_name, description, units, etc.
        """
        super().__init__(coordinator)

        self._entry = entry
        self._obj = obj
        self._object_type: int = obj["object_type"]
        self._instance: int = obj["instance"]
        self._obj_key: str = f"{self._object_type}:{self._instance}"

        # Device info for HA device registry — groups all entities under one device
        device_id = entry.data.get("device_id", "unknown")
        self._attr_device_info = bacnet_device_info(entry)

        # Unique ID: BACnet device instance + object type + instance.
        # Using the BACnet device_id (not entry_id) makes the unique_id stable
        # across config entry recreation — entity history and automations survive
        # a remove-and-re-add of the integration.
        self._attr_unique_id = (
            f"{DOMAIN}_{device_id}_{self._object_type}_{self._instance}"
        )

        # Entity name — respects the "use description" option
        self._attr_name = coordinator.get_entity_name(obj)

    async def async_added_to_hass(self) -> None:
        """Also listen for COV pushes that concern only this object."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_object_listener(
                self._obj_key, self.async_write_ha_state
            )
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def obj_key(self) -> str:
        """Return the object key used in coordinator data (e.g. '0:1')."""
        return self._obj_key

    @property
    def object_type(self) -> int:
        """Return the BACnet object type integer."""
        return self._object_type

    @property
    def instance(self) -> int:
        """Return the BACnet object instance number."""
        return self._instance

    @property
    def bacnet_object(self) -> dict[str, Any]:
        """Return the full BACnet object configuration dict."""
        return self._obj

    @property
    def is_commandable(self) -> bool:
        """Return True if this object is commandable (has a Priority Array)."""
        return self._obj.get("commandable", False)

    @property
    def available(self) -> bool:
        """Return True if the last poll succeeded and it has data for this object.

        super().available carries the coordinator's last_update_success, so
        an outage (UpdateFailed) marks entities unavailable instead of
        showing stale values as if the device were still online.

        statusFlags (FAULT included) do not affect availability: some
        gateways set FAULT on every object while reporting live values
        (issue #48). The flags stay visible as bacnet_status_flags.
        """
        if not super().available or self.coordinator.data is None:
            return False
        return self._obj_key in self.coordinator.data

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def async_write_present_value(self, value: Any) -> None:
        """Write the object's value, honouring its per-object write target (#236).

        Default target: presentValue at the device write priority. A numeric
        target pins that priority. "relinquish-default" writes the object's
        Relinquish_Default property instead, so a controller's local HMI keeps
        control. Relinquish (value None) always goes through a priority slot.
        """
        target = self.coordinator.write_targets.get(self.obj_key, WRITE_TARGET_DEFAULT)
        property_name = "presentValue"
        priority: int | None = None
        if value is not None and target == WRITE_TARGET_RELINQUISH:
            property_name = "relinquishDefault"
        elif target not in (WRITE_TARGET_DEFAULT, WRITE_TARGET_RELINQUISH):
            priority = int(target)
        await async_write_object_value(
            self.coordinator,
            self._obj,
            value,
            priority=priority,
            label=self._attr_name,
            property_name=property_name,
        )

    def state_text_for(self, value: Any) -> str | None:
        """Return the stateText label for a 1-based multi-state value."""
        texts = self._obj.get("state_text")
        try:
            index = int(value) - 1
        except (TypeError, ValueError):
            return None
        if texts and 0 <= index < len(texts):
            return texts[index]
        return None

    def get_present_value(self) -> Any:
        """Return the current presentValue from the coordinator data."""
        return self.coordinator.get_object_value(self._obj_key, "presentValue")

    def get_status_flags(self) -> list | None:
        """Return the current statusFlags from the coordinator data."""
        return self.coordinator.get_object_value(self._obj_key, "statusFlags")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes with BACnet-specific metadata."""
        type_name = OBJECT_TYPE_NAMES.get(
            self._object_type, f"Type {self._object_type}"
        )
        attrs: dict[str, Any] = {
            "bacnet_object_type": type_name,
            "bacnet_instance": self._instance,
            "bacnet_commandable": self.is_commandable,
        }
        if self._obj.get("units"):
            attrs["bacnet_units"] = self._obj["units"]
        if self._obj.get("description"):
            attrs["bacnet_description"] = self._obj["description"]

        state_text = self.state_text_for(self.get_present_value())
        if state_text is not None:
            attrs["bacnet_state_text"] = state_text

        status_flags = self.get_status_flags()
        if status_flags is not None:
            attrs["bacnet_status_flags"] = status_flags
            # statusFlags = [IN_ALARM, FAULT, OVERRIDDEN, OUT_OF_SERVICE]
            attrs["bacnet_in_alarm"] = bool(status_flags and status_flags[0])

        # Update method & COV details
        attrs["bacnet_update_method"] = self.coordinator.get_update_method(
            self._obj_key
        )
        cov_inc = self.coordinator.get_cov_increment_for(self._obj_key)
        if cov_inc is not None:
            attrs["bacnet_cov_increment"] = cov_inc

        return attrs
