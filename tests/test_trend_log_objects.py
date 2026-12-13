"""Trend Log objects can be imported (setup wizard, rescan).

They have no presentValue: the entity shows how many records the log
holds, and bacnet.read_trend_log can target it instead of a device plus
instance number.
"""

from __future__ import annotations

from custom_components.bacnet import bacnet_client as bc
from custom_components.bacnet.helpers import default_domain_for, object_label


def test_trend_log_is_a_supported_sensor_object():
    assert 20 in bc.SUPPORTED_OBJECT_TYPES
    assert default_domain_for({"object_type": 20, "instance": 4}) == "sensor"
    assert object_label(
        {"object_type": 20, "instance": 4, "object_name": "TL Supply"}
    ).startswith("Trend Log (TL 4)")


def test_coordinator_polls_record_count_not_present_value():
    import asyncio
    from unittest.mock import AsyncMock

    from tests.test_coordinator import _make_coordinator

    ai = {"object_type": 0, "instance": 1}
    tl = {"object_type": 20, "instance": 4}
    coord = _make_coordinator(objects=[ai, tl])
    coord._polled_objects = [ai]
    calls = []

    async def _poll(device_address, objects, property_names, device_id=None, **kw):
        calls.append(([o["object_type"] for o in objects], property_names))
        if property_names == ["presentValue", "statusFlags"]:
            return {"0:1": {"presentValue": 21.0, "statusFlags": [False] * 4}}
        return {"20:4": {"recordCount": 1440, "enable": True}}

    coord.client.poll_objects = AsyncMock(side_effect=_poll)
    data = asyncio.run(coord._async_update_data())
    assert calls == [
        ([0], ["presentValue", "statusFlags"]),
        ([20], ["recordCount", "enable"]),
    ]
    assert data["20:4"] == {"recordCount": 1440, "enable": True}


def test_trend_log_sensor_shows_record_count():
    import asyncio
    from unittest.mock import MagicMock

    from custom_components.bacnet import sensor
    from tests.conftest import _make_coordinator, _make_entry

    tl = {"object_type": 20, "instance": 4, "object_name": "TL Supply"}
    coord = _make_coordinator({"20:4": {"recordCount": 1440, "enable": True}})
    coord.objects = [tl]
    coord.get_domain_for_object.return_value = "sensor"
    coord.extra_properties = {}
    entry = _make_entry()
    entry.runtime_data.coordinator = coord
    added = []
    asyncio.run(sensor.async_setup_entry(MagicMock(), entry, added.extend))
    (trend,) = [e for e in added if getattr(e, "_obj_key", None) == "20:4"]
    assert trend.native_value == 1440
    assert trend.extra_state_attributes["bacnet_log_enabled"] is True


def test_trend_log_ignores_type_override():
    from custom_components.bacnet.__init__ import _domain_for_object
    from tests.test_coordinator import _make_coordinator

    tl = {"object_type": 20, "instance": 4}
    coord = _make_coordinator(objects=[tl], domain_overrides={"20:4": "number"})
    assert coord.get_domain_for_object(tl) == "sensor"
    assert _domain_for_object(tl, {"20:4": "number"}) == "sensor"


def test_every_property_name_the_integration_reads_exists_in_bacpypes3():
    """BACpypes3 resolves a property name while building the request and
    raises ValueError for one it does not know, which fails the whole read of
    that object: "logEnable" cost every Trend Log its enable state and one
    wasted ReadPropertyMultiple per poll. A Trend Log's switch is Enable (133).
    """
    from bacpypes3.vendor import get_vendor_info

    from custom_components.bacnet.bacnet_client import (
        _SCHEDULE_PROPERTIES,
        BACnetClient,
    )
    from custom_components.bacnet.coordinator import TREND_LOG_PROPERTIES

    vendor_info = get_vendor_info(0)
    names = {
        *TREND_LOG_PROPERTIES,
        *_SCHEDULE_PROPERTIES,
        *BACnetClient._CAMEL_TO_HYPHEN,
        *BACnetClient._metadata_properties(0),
        *BACnetClient._metadata_properties(2),
        *BACnetClient._metadata_properties(19),
        "relinquishDefault",
        "logBuffer",
        "objectList",
        "objectIdentifier",
    }
    unknown = []
    for name in sorted(names):
        try:
            vendor_info.property_identifier(name)
        except ValueError:
            unknown.append(name)
    assert unknown == []


class TestTrendLogOnlyDeviceIsNotUnreachable:
    """A Trend Log has no presentValue, so for a selection of Trend Logs only
    the main poll is empty whatever the device does. That counted as a failed
    poll: entities unavailable, UpdateFailed from the third poll, "device
    unreachable" and a reconnect of the shared client — and _poll_extra_
    properties, the only place recordCount is read, never ran."""

    def _coord(self, answer):
        import asyncio
        from unittest.mock import AsyncMock

        from tests.test_coordinator import _make_coordinator

        coord = _make_coordinator(objects=[{"object_type": 20, "instance": 4}])
        coord._setup_subscriptions = AsyncMock()
        coord._refresh_alarms = AsyncMock()
        coord._start_resubscribe = lambda: None

        async def _poll(device_address, objects, property_names, device_id=None, **kw):
            if property_names == ["presentValue", "statusFlags"]:
                return {}  # nothing with a presentValue to read
            return answer

        coord.client.poll_objects = AsyncMock(side_effect=_poll)
        self.run = lambda: asyncio.run(coord._async_update_data())
        return coord

    def test_a_device_that_answers_is_reachable(self):
        coord = self._coord({"20:4": {"recordCount": 1440, "enable": True}})
        data = self.run()
        assert data["20:4"]["recordCount"] == 1440
        assert coord._consecutive_failures == 0
        assert coord.last_successful_poll is not None

    def test_a_device_that_does_not_answer_still_counts_as_failed(self):
        coord = self._coord({"20:4": {"recordCount": None, "enable": None}})
        self.run()
        assert coord._consecutive_failures == 1

    def test_a_timed_out_poll_keeps_the_last_values(self):
        """The extra poll now also runs when the device may be silent; a
        timeout there must not write None over what was read before."""
        coord = self._coord({"20:4": {"recordCount": None, "enable": None}})
        coord.data = {"20:4": {"recordCount": 1440, "enable": True}}
        data = self.run()
        assert data["20:4"] == {"recordCount": 1440, "enable": True}
        assert coord._consecutive_failures == 1
