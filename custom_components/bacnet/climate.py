"""
Climate platform for BACnet IP integration.

Creates HA climate entities for BACnet objects mapped to "climate".
This is the most complex mapping because a single HA climate entity
typically requires multiple BACnet points (setpoint, temperature, mode).

For simplicity, this integration maps ONE BACnet object (typically an
Analog Value representing a temperature setpoint) to a climate entity.
The entity provides:
  - Current temperature: read from presentValue
  - Target temperature: read/write presentValue (with Priority Array)
  - HVAC mode: heating-only by default (can be extended)

Map the setpoint object to "climate" in the options, and pick the room
temperature object there as its temperature sensor; without one, the
setpoint's own value is shown as the current temperature.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import BACnetCoordinator
from .entity import BACnetEntity
from .helpers import object_key

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BACnet climate entities from a config entry."""
    coordinator: BACnetCoordinator = entry.runtime_data.coordinator
    objects: list[dict[str, Any]] = coordinator.objects

    entities: list[BACnetClimate] = []
    for obj in objects:
        domain = coordinator.get_domain_for_object(obj)
        if domain == "climate":
            entities.append(BACnetClimate(coordinator, entry, obj))

    if entities:
        async_add_entities(entities)
        _LOGGER.debug("Added %d BACnet climate entities", len(entities))


class BACnetClimate(BACnetEntity, ClimateEntity, RestoreEntity):
    """Representation of a BACnet setpoint object as a HA climate entity.

    Maps a single BACnet object (usually an Analog Value/Output used as
    a temperature setpoint) to the HA climate platform.

    Features:
      - TARGET_TEMPERATURE:    writable setpoint via presentValue
      - HVAC modes:            HEAT + OFF (OFF relinquishes the setpoint)
      - Temperature unit:      derived from BACnet engineering units
    """

    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_hvac_modes: ClassVar = [HVACMode.HEAT, HVACMode.OFF]
    _attr_target_temperature_step = 0.5
    _attr_min_temp = 5.0
    _attr_max_temp = 40.0

    def __init__(
        self,
        coordinator: BACnetCoordinator,
        entry: ConfigEntry,
        obj: dict[str, Any],
    ) -> None:
        super().__init__(coordinator, entry, obj)

        # True once HA relinquished its priority slot. Can't be derived from
        # presentValue: after a relinquish the device reports its Relinquish
        # Default (or a lower-priority command), never None. Restored across
        # restarts in async_added_to_hass.
        self._relinquished = False

        # Determine temperature unit from BACnet engineering units
        units = obj.get("units", "")
        if "fahrenheit" in str(units).lower():
            self._attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
            self._attr_min_temp = 40.0
            self._attr_max_temp = 104.0
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS

        # The setpoint's own limits (minPresValue/maxPresValue) when known.
        if obj.get("min_value") is not None:
            self._attr_min_temp = obj["min_value"]
        if obj.get("max_value") is not None:
            self._attr_max_temp = obj["max_value"]

    # ------------------------------------------------------------------
    # State properties
    # ------------------------------------------------------------------

    @property
    def _temperature_source(self) -> str | None:
        """obj_key of the object providing the room temperature, if configured.

        The setting outlives the object (issue #30), so an object that is no
        longer imported counts as not configured: it never gets a value.
        """
        source = self.coordinator.climate_temperature_sources.get(self._obj_key)
        if any(object_key(obj) == source for obj in self.coordinator.objects):
            return source
        return None

    @staticmethod
    def _as_temperature(value: Any) -> float | None:
        try:
            return round(float(value), 1) if value is not None else None
        except (ValueError, TypeError):
            return None

    @property
    def current_temperature(self) -> float | None:
        """Return the room temperature.

        Comes from the temperature object chosen in the options, or — when
        none is configured — falls back to the setpoint's own presentValue.
        """
        source = self._temperature_source
        if source is None:
            return self.target_temperature
        return self._as_temperature(self.coordinator.get_object_value(source))

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature (setpoint)."""
        return self._as_temperature(self.get_present_value())

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode.

        OFF = HA relinquished its setpoint, or no presentValue is known
        HEAT = otherwise
        """
        if self._relinquished or self.get_present_value() is None:
            return HVACMode.OFF
        return HVACMode.HEAT

    async def async_added_to_hass(self) -> None:
        """Restore the relinquished flag; also follow the temperature object."""
        await super().async_added_to_hass()
        if self._temperature_source is not None:
            self.async_on_remove(
                self.coordinator.async_add_object_listener(
                    self._temperature_source, self.async_write_ha_state
                )
            )
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == HVACMode.OFF:
            self._relinquished = True

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the target temperature by writing to the BACnet setpoint object.

        Uses the Priority Array for commandable objects.
        """
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        # Flag first: the post-write refresh renders the new state.
        relinquished = self._relinquished
        self._relinquished = False
        try:
            await self.async_write_present_value(float(temperature))
        except Exception:
            self._relinquished = relinquished
            raise

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode.

        HEAT: Re-write the last known setpoint (or do nothing if already active).
        OFF:  Relinquish the setpoint by writing Null at the current priority,
              releasing the override and allowing the Relinquish Default to
              take effect on the BACnet device.
        """
        if hvac_mode == HVACMode.OFF:
            # Flag first: the post-write refresh renders the new state.
            self._relinquished = True
            try:
                await self.async_write_present_value(None)
            except Exception:
                self._relinquished = False
                raise

        elif hvac_mode == HVACMode.HEAT:
            # Re-activate: write the current target temperature (if known)
            current = self.target_temperature
            if current is not None:
                await self.async_set_temperature(temperature=current)
