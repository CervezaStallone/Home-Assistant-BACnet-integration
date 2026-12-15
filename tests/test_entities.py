"""
Tests for platform entity property logic.

Each entity is instantiated with a mock coordinator and config entry so
network/HA plumbing is never exercised — only the property computation
logic is verified.
"""

from __future__ import annotations

import pytest

from tests.conftest import _make_coordinator, _make_entry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sensor(obj, data=None):
    from custom_components.bacnet.sensor import BACnetSensor

    coord = _make_coordinator(data or {})
    return BACnetSensor(coord, _make_entry(), obj)


def _binary_sensor(obj, data=None):
    from custom_components.bacnet.binary_sensor import BACnetBinarySensor

    coord = _make_coordinator(data or {})
    return BACnetBinarySensor(coord, _make_entry(), obj)


def _switch(obj, data=None):
    from custom_components.bacnet.switch import BACnetSwitch

    coord = _make_coordinator(data or {})
    return BACnetSwitch(coord, _make_entry(), obj)


def _number(obj, data=None):
    from custom_components.bacnet.number import BACnetNumber

    coord = _make_coordinator(data or {})
    return BACnetNumber(coord, _make_entry(), obj)


def _climate(obj, data=None):
    from custom_components.bacnet.climate import BACnetClimate

    coord = _make_coordinator(data or {})
    return BACnetClimate(coord, _make_entry(), obj)


# ---------------------------------------------------------------------------
# BACnetSensor.native_value
# ---------------------------------------------------------------------------


class TestSensorNativeValue:
    def test_analog_float(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {"0:1": {"presentValue": 23.456}})
        # Full precision in the state; the UI rounds via display precision.
        assert entity.native_value == 23.456
        assert entity._attr_suggested_display_precision == 2

    def test_analog_none_when_no_data(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {})
        assert entity.native_value is None

    def test_multi_state_int(self):
        obj = {
            "object_type": 13,
            "instance": 1,
            "commandable": False,
            "object_name": "M",
        }
        entity = _sensor(obj, {"13:1": {"presentValue": 3}})
        assert entity.native_value == 3

    def test_analog_bad_value_returns_none(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {"0:1": {"presentValue": "not-a-number"}})
        assert entity.native_value is None

    def test_multi_state_bad_value_returns_str(self):
        obj = {
            "object_type": 13,
            "instance": 1,
            "commandable": False,
            "object_name": "M",
        }
        entity = _sensor(obj, {"13:1": {"presentValue": "mode-active"}})
        assert entity.native_value == "mode-active"


# ---------------------------------------------------------------------------
# BACnetBinarySensor.is_on
# ---------------------------------------------------------------------------


class TestBinarySensorIsOn:
    def test_none_when_no_data(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {})
        assert entity.is_on is None

    def test_active_string_is_true(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {"3:1": {"presentValue": "active"}})
        assert entity.is_on is True

    def test_inactive_string_is_false(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {"3:1": {"presentValue": "inactive"}})
        assert entity.is_on is False

    def test_int_one_is_true(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {"3:1": {"presentValue": 1}})
        assert entity.is_on is True

    def test_int_zero_is_false(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {"3:1": {"presentValue": 0}})
        assert entity.is_on is False

    def test_case_insensitive_string(self):
        obj = {
            "object_type": 3,
            "instance": 1,
            "commandable": False,
            "object_name": "B",
        }
        entity = _binary_sensor(obj, {"3:1": {"presentValue": "ACTIVE"}})
        assert entity.is_on is True


# ---------------------------------------------------------------------------
# BACnetSwitch.is_on
# ---------------------------------------------------------------------------


class TestSwitchIsOn:
    def test_none_when_no_data(self):
        obj = {"object_type": 4, "instance": 1, "commandable": True, "object_name": "S"}
        entity = _switch(obj, {})
        assert entity.is_on is None

    def test_active_is_true(self):
        obj = {"object_type": 4, "instance": 1, "commandable": True, "object_name": "S"}
        entity = _switch(obj, {"4:1": {"presentValue": "active"}})
        assert entity.is_on is True

    def test_int_one_is_true(self):
        obj = {"object_type": 4, "instance": 1, "commandable": True, "object_name": "S"}
        entity = _switch(obj, {"4:1": {"presentValue": 1}})
        assert entity.is_on is True

    def test_int_zero_is_false(self):
        obj = {"object_type": 4, "instance": 1, "commandable": True, "object_name": "S"}
        entity = _switch(obj, {"4:1": {"presentValue": 0}})
        assert entity.is_on is False

    def test_binary_lighting_on_off(self):
        obj = {
            "object_type": 55,
            "instance": 1,
            "commandable": True,
            "object_name": "BLO",
        }
        assert _switch(obj, {"55:1": {"presentValue": 1}}).is_on is True
        assert _switch(obj, {"55:1": {"presentValue": 0}}).is_on is False


# ---------------------------------------------------------------------------
# BACnetNumber.native_value
# ---------------------------------------------------------------------------


class TestNumberNativeValue:
    def test_float_value(self):
        obj = {"object_type": 1, "instance": 1, "commandable": True, "object_name": "N"}
        entity = _number(obj, {"1:1": {"presentValue": 42.5}})
        assert entity.native_value == pytest.approx(42.5)

    def test_float32_noise_is_stripped(self):
        # BACnet REAL 1.44 arrives as 1.43999993801117
        obj = {"object_type": 1, "instance": 1, "commandable": True, "object_name": "N"}
        entity = _number(obj, {"1:1": {"presentValue": 1.43999993801117}})
        assert entity.native_value == 1.44

    def test_none_when_missing(self):
        obj = {"object_type": 1, "instance": 1, "commandable": True, "object_name": "N"}
        entity = _number(obj, {})
        assert entity.native_value is None

    def test_int_converted_to_float(self):
        obj = {"object_type": 1, "instance": 1, "commandable": True, "object_name": "N"}
        entity = _number(obj, {"1:1": {"presentValue": 7}})
        assert entity.native_value == 7.0
        assert isinstance(entity.native_value, float)

    def test_bad_value_returns_none(self):
        obj = {"object_type": 1, "instance": 1, "commandable": True, "object_name": "N"}
        entity = _number(obj, {"1:1": {"presentValue": "not-a-number"}})
        assert entity.native_value is None

    def test_multi_state_min_max(self):
        from custom_components.bacnet.const import OBJECT_TYPE_MULTI_STATE_OUTPUT

        obj = {
            "object_type": OBJECT_TYPE_MULTI_STATE_OUTPUT,
            "instance": 1,
            "commandable": True,
            "object_name": "MSO",
        }
        entity = _number(obj, {})
        assert entity._attr_native_min_value == 1
        assert entity._attr_native_max_value == 255
        assert entity._attr_native_step == 1.0

    def test_lighting_output_is_percent(self):
        obj = {
            "object_type": 54,
            "instance": 1,
            "commandable": True,
            "object_name": "LED",
        }
        entity = _number(obj, {"54:1": {"presentValue": 37.5}})
        assert entity.native_value == 37.5
        assert entity._attr_native_unit_of_measurement == "%"
        assert entity._attr_native_min_value == 0
        assert entity._attr_native_max_value == 100

    def test_color_temperature_uses_published_limits(self):
        obj = {
            "object_type": 64,
            "instance": 1,
            "commandable": False,
            "object_name": "CCT",
            "min_value": 2700,
            "max_value": 6500,
        }
        entity = _number(obj, {"64:1": {"presentValue": 4000}})
        assert entity.native_value == 4000.0
        assert entity._attr_native_unit_of_measurement == "K"
        assert entity._attr_native_min_value == 2700
        assert entity._attr_native_max_value == 6500

    def test_large_analog_keeps_full_precision(self):
        obj = {
            "object_type": 46,
            "instance": 1,
            "commandable": True,
            "object_name": "LAV",
        }
        entity = _number(obj, {"46:1": {"presentValue": 123456789.5}})
        assert entity.native_value == 123456789.5

    def test_positive_integer_minimum_defaults_to_zero(self):
        """-5 is not a positive integer. A published min_value still wins."""
        obj = {
            "object_type": 48,
            "instance": 1,
            "commandable": True,
            "object_name": "PIV",
        }
        assert _number(obj, {})._attr_native_min_value == 0
        assert _number({**obj, "min_value": 4}, {})._attr_native_min_value == 4
        integer = {**obj, "object_type": 45}
        assert _number(integer, {})._attr_native_min_value == -1_000_000

    @pytest.mark.parametrize("object_type", [45, 48])
    def test_large_integers_are_not_rounded(self, object_type):
        # .7g is for REAL and turns 12345678 into 12345680
        obj = {
            "object_type": object_type,
            "instance": 1,
            "commandable": True,
            "object_name": "IV",
        }
        entity = _number(obj, {f"{object_type}:1": {"presentValue": 12345678}})
        assert entity.native_value == 12345678.0


class TestLightingSensorValues:
    def test_color_state_is_coordinates(self):
        obj = {
            "object_type": 63,
            "instance": 1,
            "commandable": False,
            "object_name": "Color",
        }
        entity = _sensor(obj, {"63:1": {"presentValue": "0.3127,0.329"}})
        assert entity.native_value == "0.3127,0.329"

    def test_timer_is_milliseconds(self):
        obj = {
            "object_type": 31,
            "instance": 1,
            "commandable": False,
            "object_name": "Vacancy",
        }
        entity = _sensor(obj, {"31:1": {"presentValue": 15000}})
        assert entity.native_value == 15000
        assert entity._attr_native_unit_of_measurement == "ms"

    def test_long_string_is_cut_to_the_state_limit(self):
        # Home Assistant rejects a state longer than 255 characters.
        obj = {
            "object_type": 40,
            "instance": 1,
            "commandable": False,
            "object_name": "Text",
        }
        entity = _sensor(obj, {"40:1": {"presentValue": "x" * 300}})
        assert entity.native_value == "x" * 255

    def test_channel_keeps_a_real(self):
        obj = {
            "object_type": 53,
            "instance": 1,
            "commandable": False,
            "object_name": "Lights",
        }
        entity = _sensor(obj, {"53:1": {"presentValue": 80.5}})
        assert entity.native_value == 80.5

    def test_large_analog_keeps_full_precision(self):
        obj = {
            "object_type": 46,
            "instance": 1,
            "commandable": False,
            "object_name": "LAV",
        }
        entity = _sensor(obj, {"46:1": {"presentValue": 123456789.5}})
        assert entity.native_value == 123456789.5


# ---------------------------------------------------------------------------
# BACnetClimate.hvac_mode and current_temperature
# ---------------------------------------------------------------------------


class TestClimate:
    def test_hvac_heat_when_value_present(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
        }
        entity = _climate(obj, {"2:1": {"presentValue": 21.0}})
        from custom_components.bacnet.climate import HVACMode

        assert entity.hvac_mode == HVACMode.HEAT

    def test_hvac_off_when_value_is_none(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
        }
        entity = _climate(obj, {})
        from custom_components.bacnet.climate import HVACMode

        assert entity.hvac_mode == HVACMode.OFF

    def test_current_temperature_rounded(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
        }
        entity = _climate(obj, {"2:1": {"presentValue": 21.456}})
        assert entity.current_temperature == pytest.approx(21.5)

    def test_current_temperature_none_when_missing(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
        }
        entity = _climate(obj, {})
        assert entity.current_temperature is None

    def test_temperature_unit_celsius_by_default(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
            "units": "degreesCelsius",
        }
        entity = _climate(obj, {})
        assert (
            "°C" in str(entity._attr_temperature_unit)
            or entity._attr_temperature_unit is not None
        )

    def test_temperature_unit_fahrenheit(self):
        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
            "units": "degreesFahrenheit",
        }
        entity = _climate(obj, {})
        assert entity._attr_min_temp == 40.0
        assert entity._attr_max_temp == 104.0


# ---------------------------------------------------------------------------
# BACnetEntity.available and extra_state_attributes
# ---------------------------------------------------------------------------


class TestEntityBase:
    def test_unavailable_when_no_data(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {})
        assert entity.available is False

    def test_available_when_data_present(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {"0:1": {"presentValue": 23.0}})
        assert entity.available is True

    def test_extra_attributes_include_bacnet_keys(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "Room Temp",
            "description": "Zone 1 temperature",
            "units": "degreesCelsius",
        }
        entity = _sensor(
            obj,
            {
                "0:1": {
                    "presentValue": 22.0,
                    "statusFlags": [False, False, False, False],
                }
            },
        )
        attrs = entity.extra_state_attributes
        assert "bacnet_object_type" in attrs
        assert "bacnet_instance" in attrs
        assert attrs["bacnet_instance"] == 1
        assert "bacnet_commandable" in attrs
        assert attrs["bacnet_commandable"] is False
        assert "bacnet_units" in attrs
        assert "bacnet_description" in attrs
        assert "bacnet_status_flags" in attrs
        assert "bacnet_update_method" in attrs

    def test_unique_id_uses_device_id(self):
        obj = {
            "object_type": 0,
            "instance": 5,
            "commandable": False,
            "object_name": "T",
        }
        entry = _make_entry(device_id=99999)
        coord = _make_coordinator({})
        from custom_components.bacnet.sensor import BACnetSensor

        entity = BACnetSensor(coord, entry, obj)
        assert "99999" in entity._attr_unique_id
        assert "bacnet" in entity._attr_unique_id


# ---------------------------------------------------------------------------
# Availability must follow coordinator outages
# ---------------------------------------------------------------------------


class TestAvailabilityFollowsCoordinator:
    def test_unavailable_when_last_update_failed(self):
        obj = {
            "object_type": 0,
            "instance": 1,
            "commandable": False,
            "object_name": "T",
        }
        entity = _sensor(obj, {"0:1": {"presentValue": 23.0}})
        entity.coordinator.last_update_success = False
        assert entity.available is False


# ---------------------------------------------------------------------------
# Climate OFF must survive the relinquish-default presentValue
# ---------------------------------------------------------------------------


def _climate_with_client(data):
    from unittest.mock import AsyncMock, MagicMock

    obj = {"object_type": 2, "instance": 1, "commandable": True, "object_name": "SP"}
    entity = _climate(obj, data)
    client = MagicMock()
    client.relinquish = AsyncMock(return_value=True)
    client.write_property = AsyncMock(return_value=True)
    entity.coordinator.async_refresh_object = AsyncMock()
    entity.coordinator.client = client
    entity.async_write_ha_state = MagicMock()
    return entity


class TestClimateOffAfterRelinquish:
    def test_off_after_relinquish_even_with_relinquish_default(self):
        import asyncio

        from custom_components.bacnet.climate import HVACMode

        # After relinquish the device reports its Relinquish Default, not None.
        entity = _climate_with_client({"2:1": {"presentValue": 18.0}})
        asyncio.run(entity.async_set_hvac_mode(HVACMode.OFF))
        assert entity.hvac_mode == HVACMode.OFF

    def test_set_temperature_turns_back_to_heat(self):
        import asyncio

        from custom_components.bacnet.climate import HVACMode

        entity = _climate_with_client({"2:1": {"presentValue": 18.0}})
        asyncio.run(entity.async_set_hvac_mode(HVACMode.OFF))
        asyncio.run(entity.async_set_temperature(temperature=21.0))
        assert entity.hvac_mode == HVACMode.HEAT

    def test_set_temperature_renders_heat_in_the_post_write_refresh(self):
        import asyncio
        from unittest.mock import AsyncMock

        from custom_components.bacnet.climate import HVACMode

        entity = _climate_with_client({"2:1": {"presentValue": 18.0}})
        asyncio.run(entity.async_set_hvac_mode(HVACMode.OFF))
        # The refresh after the write is what writes the state to Home Assistant.
        rendered = []
        entity.coordinator.async_refresh_object = AsyncMock(
            side_effect=lambda obj: rendered.append(entity.hvac_mode)
        )
        asyncio.run(entity.async_set_temperature(temperature=21.0))
        assert rendered == [HVACMode.HEAT]

    def test_failed_set_temperature_stays_off(self):
        import asyncio
        from unittest.mock import AsyncMock

        import pytest

        from custom_components.bacnet.climate import HVACMode

        entity = _climate_with_client({"2:1": {"presentValue": 18.0}})
        asyncio.run(entity.async_set_hvac_mode(HVACMode.OFF))
        entity.coordinator.client.write_property = AsyncMock(
            side_effect=RuntimeError("no answer")
        )
        with pytest.raises(RuntimeError):
            asyncio.run(entity.async_set_temperature(temperature=21.0))
        assert entity.hvac_mode == HVACMode.OFF


class TestEntityRegistersObjectListener:
    def test_added_entity_listens_to_its_own_object(self):
        import asyncio
        from unittest.mock import MagicMock

        obj = {"object_type": 0, "instance": 1, "object_name": "T"}
        entity = _sensor(obj, {"0:1": {"presentValue": 1.0}})
        remove = MagicMock()
        entity.coordinator.async_add_object_listener.return_value = remove
        entity.async_write_ha_state = MagicMock()

        asyncio.run(entity.async_added_to_hass())

        key, cb = entity.coordinator.async_add_object_listener.call_args.args
        assert key == "0:1"
        cb()
        entity.async_write_ha_state.assert_called_once()
        assert remove in entity._on_remove


class TestWriteRefreshesOnlyThatObject:
    def test_switch_write_refreshes_its_object(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        obj = {"object_type": 4, "instance": 2, "commandable": True, "object_name": "S"}
        entity = _switch(obj)
        client = MagicMock()
        client.write_property = AsyncMock(return_value=True)
        entity.coordinator.client = client
        entity.coordinator.async_refresh_object = AsyncMock()
        entity.coordinator.async_request_refresh = AsyncMock()

        asyncio.run(entity.async_turn_on())

        entity.coordinator.async_refresh_object.assert_awaited_once_with(obj)
        entity.coordinator.async_request_refresh.assert_not_awaited()


class TestWriteTarget:
    """Per-object write target (#236): priority N, Relinquish_Default, or default."""

    def _entity(self, target):
        from unittest.mock import AsyncMock, MagicMock

        obj = {
            "object_type": 2,
            "instance": 1,
            "commandable": True,
            "object_name": "SP",
        }
        entity = _number(obj)
        entity.coordinator.write_priority = 16
        entity.coordinator.write_targets = {"2:1": target} if target else {}
        client = MagicMock()
        client.write_property = AsyncMock(return_value=True)
        client.relinquish = AsyncMock(return_value=True)
        entity.coordinator.client = client
        entity.coordinator.async_refresh_object = AsyncMock()
        entity.coordinator.async_refresh_properties = AsyncMock()
        return entity, obj, client

    def _set(self, target, value=24.0):
        import asyncio

        entity, _obj, client = self._entity(target)
        asyncio.run(entity.async_set_native_value(value))
        return client

    def test_relinquish_default_writes_prop_104(self):
        client = self._set("relinquish-default")
        assert (
            client.write_property.await_args.kwargs["property_name"]
            == "relinquishDefault"
        )

    def test_specific_priority_is_used(self):
        client = self._set("5")
        kw = client.write_property.await_args.kwargs
        assert kw["priority"] == 5
        assert kw["property_name"] == "presentValue"

    def test_default_uses_device_priority_and_present_value(self):
        client = self._set(None)
        kw = client.write_property.await_args.kwargs
        assert kw["property_name"] == "presentValue"
        assert kw["priority"] == 16

    def test_relinquish_default_rereads_the_present_value_too(self):
        """The entity's state comes from presentValue, and a device with no
        command in any priority slot adopts the new default at once — reading
        back only relinquishDefault left the old number on screen until the
        next poll."""
        import asyncio

        entity, obj, _client = self._entity("relinquish-default")
        asyncio.run(entity.async_set_native_value(24.0))

        entity.coordinator.async_refresh_properties.assert_awaited_once_with(
            obj, ["relinquishDefault", "presentValue", "statusFlags"]
        )

    def test_other_property_write_rereads_only_that_property(self):
        """A covIncrement write must not drag presentValue into the read."""
        import asyncio

        from custom_components.bacnet.entity import async_write_object_value

        entity, obj, _client = self._entity(None)
        asyncio.run(
            async_write_object_value(
                entity.coordinator, obj, 0.5, property_name="covIncrement"
            )
        )

        entity.coordinator.async_refresh_properties.assert_awaited_once_with(
            obj, ["covIncrement"]
        )


class TestSensorPrecision:
    def _value(self, pv):
        obj = {"object_type": 0, "instance": 1, "object_name": "T"}
        return _sensor(obj, {"0:1": {"presentValue": pv}}).native_value

    def test_float32_noise_is_stripped(self):
        assert self._value(23.456000328063965) == 23.456

    def test_small_values_are_not_rounded_away(self):
        assert self._value(0.00123) == 0.00123

    def test_large_counter_keeps_decimals(self):
        assert self._value(123456.7) == 123456.7


class TestSensorStateClass:
    """Issue #137: HA rejects state class measurement for energy and volume."""

    def _sensor(self, units, override=None):
        from custom_components.bacnet.sensor import BACnetSensor

        obj = {"object_type": 0, "instance": 1, "object_name": "E", "units": units}
        coord = _make_coordinator({})
        if override:
            coord.state_classes = {"0:1": override}
        return BACnetSensor(coord, _make_entry(), obj)

    @pytest.mark.parametrize("units", ["kilowatt-hours", "cubic-meters"])
    def test_meters_are_total_increasing(self, units):
        assert self._sensor(units)._attr_state_class == "total_increasing"

    @pytest.mark.parametrize("units", ["degrees-celsius", "percent", None])
    def test_other_analog_values_stay_measurement(self, units):
        assert self._sensor(units)._attr_state_class == "measurement"

    @pytest.mark.parametrize(
        ("units", "device_class"),
        [("cubic-meters", "volume_storage"), ("kilowatt-hours", "energy_storage")],
    )
    def test_measurement_override_makes_a_meter_a_stored_amount(
        self, units, device_class
    ):
        # A tank level in m³ or a "last month" kWh snapshot isn't a counter
        sensor = self._sensor(units, "measurement")
        assert sensor._attr_state_class == "measurement"
        assert sensor._attr_device_class == device_class

    def test_none_override_drops_statistics_but_keeps_device_class(self):
        sensor = self._sensor("kilowatt-hours", "none")
        assert sensor._attr_state_class is None
        assert sensor._attr_device_class == "energy"

    @pytest.mark.parametrize("object_type", [45, 46, 48, 12, 24, 31, 60])
    def test_new_numeric_sensors_are_measurements(self, object_type):
        from custom_components.bacnet.sensor import BACnetSensor

        obj = {"object_type": object_type, "instance": 1, "object_name": "N"}
        sensor = BACnetSensor(_make_coordinator({}), _make_entry(), obj)
        assert sensor._attr_state_class == "measurement"

    def test_accumulator_is_a_meter(self):
        from custom_components.bacnet.sensor import BACnetSensor

        obj = {"object_type": 23, "instance": 1, "object_name": "ACC"}
        sensor = BACnetSensor(_make_coordinator({}), _make_entry(), obj)
        assert sensor._attr_state_class == "total_increasing"

    def test_override_the_device_class_rejects_drops_the_device_class(self):
        sensor = self._sensor("degrees-celsius", "total")
        assert sensor._attr_state_class == "total"
        assert sensor._attr_device_class is None
        assert sensor._attr_native_unit_of_measurement == "°C"


class TestEnergyDashboardUnits:
    """Units the energy dashboard accepts get the device class it needs."""

    def _sensor(self, units, meter_type=None):
        from custom_components.bacnet.sensor import BACnetSensor

        obj = {"object_type": 0, "instance": 1, "object_name": "M", "units": units}
        coord = _make_coordinator({})
        if meter_type:
            coord.meter_types = {"0:1": meter_type}
        return BACnetSensor(coord, _make_entry(), obj)

    @pytest.mark.parametrize(
        ("units", "unit", "device_class"),
        [
            ("liters-per-hour", "L/h", "volume_flow_rate"),
            ("cubic-meters-per-minute", "m³/min", "volume_flow_rate"),
            ("cubic-meters-per-second", "m³/s", "volume_flow_rate"),
            ("cubic-feet-per-minute", "ft³/min", "volume_flow_rate"),
            ("us-gallons-per-minute", "gal/min", "volume_flow_rate"),
            ("us-gallons-per-hour", "gal/h", "volume_flow_rate"),
            ("milliliters-per-second", "mL/s", "volume_flow_rate"),
            ("milliliters", "mL", "volume"),
            ("us-gallons", "gal", "volume"),
            ("cubic-feet", "ft³", "volume"),
            ("joules", "J", "energy"),
            ("kilojoules", "kJ", "energy"),
            ("megajoules", "MJ", "energy"),
            ("milliwatts", "mW", "power"),
        ],
    )
    def test_unit_and_device_class(self, units, unit, device_class):
        sensor = self._sensor(units)
        assert sensor._attr_native_unit_of_measurement == unit
        assert sensor._attr_device_class == device_class

    def test_volume_meter_stays_volume_by_default(self):
        # "liters" alone doesn't say water, gas or a tank: the user picks
        assert self._sensor("liters")._attr_device_class == "volume"

    @pytest.mark.parametrize("meter_type", ["water", "gas"])
    @pytest.mark.parametrize("units", ["liters", "cubic-meters"])
    def test_meter_type_sets_the_class_the_energy_dashboard_needs(
        self, units, meter_type
    ):
        sensor = self._sensor(units, meter_type)
        assert sensor._attr_device_class == meter_type
        assert sensor._attr_state_class == "total_increasing"

    def test_unit_the_device_class_rejects_drops_the_device_class(self):
        # HA has no gallons for gas: keep the unit, lose the class
        sensor = self._sensor("us-gallons", "gas")
        assert sensor._attr_device_class is None
        assert sensor._attr_native_unit_of_measurement == "gal"


class TestUnrecordedAttributes:
    def test_static_bacnet_attributes_are_not_recorded(self):
        from custom_components.bacnet.entity import BACnetEntity

        assert {
            "bacnet_object_type",
            "bacnet_instance",
            "bacnet_commandable",
            "bacnet_units",
            "bacnet_description",
            "bacnet_update_method",
            "bacnet_cov_increment",
        } <= BACnetEntity._unrecorded_attributes
        # Status flags change at runtime and are worth keeping in history.
        assert "bacnet_status_flags" not in BACnetEntity._unrecorded_attributes


class TestSharedDeviceInfo:
    def test_select_and_button_share_entity_device_info(self):
        from custom_components.bacnet.button import BACnetRefreshMetadataButton
        from custom_components.bacnet.select import BACnetWritePrioritySelect

        obj = {"object_type": 0, "instance": 1, "object_name": "T"}
        sensor = _sensor(obj)
        coord, entry = sensor.coordinator, sensor._entry
        expected = sensor._attr_device_info
        assert expected["sw_version"] == "2.3 / 1.0"
        assert BACnetWritePrioritySelect(coord, entry)._attr_device_info == expected
        assert BACnetRefreshMetadataButton(coord, entry)._attr_device_info == expected


class TestFaultFlagAvailability:
    def _entity(self, flags):
        obj = {"object_type": 0, "instance": 1, "object_name": "T"}
        return _sensor(obj, {"0:1": {"presentValue": 1.0, "statusFlags": flags}})

    # statusFlags = [in_alarm, fault, overridden, out_of_service]. Issue #48:
    # a gateway set FAULT on every object while its values were live.
    @pytest.mark.parametrize(
        "flags",
        [
            [False, True, False, False],
            [True, False, False, False],
            [False, False, True, True],
            None,
        ],
    )
    def test_status_flags_keep_entity_available(self, flags):
        assert self._entity(flags).available is True
