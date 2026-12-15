"""Diagnostics download, diagnostic sensors and the outage repair issue."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from custom_components.bacnet.coordinator import UpdateFailed
from tests.test_coordinator import _make_coordinator as _real_coordinator


def _polling_coordinator(present_value):
    coord = _real_coordinator(objects=[{"object_type": 0, "instance": 1}])
    coord._setup_subscriptions = AsyncMock()
    coord.client.poll_objects = AsyncMock(
        return_value={"0:1": {"presentValue": present_value, "statusFlags": None}}
    )
    coord.client.reconnect = AsyncMock()
    return coord


class TestCoordinatorHealth:
    def test_successful_poll_records_timestamp(self):
        coord = _polling_coordinator(1.0)
        assert coord.last_successful_poll is None
        asyncio.run(coord._async_update_data())
        assert isinstance(coord.last_successful_poll, datetime)

    def test_summary_reports_subscriptions_and_failures(self):
        coord = _polling_coordinator(1.0)
        coord._cov_subscriptions = {"0:1": "sub"}
        coord._consecutive_failures = 2
        summary = coord.diagnostics_summary()
        assert summary["cov_subscriptions"] == 1
        assert summary["consecutive_failed_polls"] == 2
        assert summary["objects"] == 1


class TestOutageIssue:
    def _run_polls(self, monkeypatch, n, present_value=None):
        import custom_components.bacnet.coordinator as coord_mod

        ir = MagicMock()
        monkeypatch.setattr(coord_mod, "ir", ir)
        coord = _polling_coordinator(present_value)
        for _ in range(n):
            with contextlib.suppress(UpdateFailed):  # after MAX_SILENT_FAILURES
                asyncio.run(coord._async_update_data())
        return coord, ir

    def test_issue_raised_once_outage_lasts(self, monkeypatch):
        from custom_components.bacnet.const import RECONNECT_THRESHOLD

        _, ir = self._run_polls(monkeypatch, RECONNECT_THRESHOLD - 1)
        ir.async_create_issue.assert_not_called()
        _, ir = self._run_polls(monkeypatch, RECONNECT_THRESHOLD)
        ir.async_create_issue.assert_called_once()
        assert ir.async_create_issue.call_args.kwargs["translation_key"] == (
            "device_unreachable"
        )

    def test_issue_cleared_by_successful_poll(self, monkeypatch):
        _, ir = self._run_polls(monkeypatch, 1, present_value=1.0)
        ir.async_delete_issue.assert_called()


class TestDiagnosticsDownload:
    def test_addresses_are_redacted(self):
        from custom_components.bacnet.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        coord = _polling_coordinator(1.0)
        entry = MagicMock()
        entry.data = {
            "local_ip": "192.168.1.10/24",
            "device_address": "192.168.1.50",
            "bbmd_address": "10.0.0.1:47808",
            "device_id": 1001,
        }
        entry.options = {"polling_interval": 30}
        entry.runtime_data.coordinator = coord
        result = asyncio.run(async_get_config_entry_diagnostics(MagicMock(), entry))
        text = str(result)
        assert "192.168.1.50" not in text
        assert "10.0.0.1" not in text
        assert result["entry"]["data"]["device_id"] == 1001
        assert result["coordinator"]["objects"] == 1


class TestDiagnosticsHidesNames:
    """The download is attached to public bug reports. Object names,
    descriptions and the device name say whose building it is (#273)."""

    # Every text here must be gone from the download, wherever it was put.
    NAMES = (
        "Room 2.14 Dr. Jansen setpoint",
        "Office of Dr. Jansen, second floor",
        "St. Mary Hospital AHU-3",
        "Live name Dr. Jansen",
        "Live description, ward 4",
        "Name tucked into an option",
    )

    def _download(self, entry_id="entry-1"):
        from custom_components.bacnet.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        coord = _polling_coordinator(1.0)
        coord.data = {
            "0:1": {
                "presentValue": 21.5,
                "objectName": self.NAMES[3],
                "description": self.NAMES[4],
                "units": "degreesCelsius",
            },
            "0:2": {"presentValue": 3.0, "objectName": self.NAMES[3]},
        }
        entry = MagicMock()
        entry.entry_id = entry_id
        entry.data = {
            "device_id": 1001,
            "device_name": self.NAMES[2],
            "selected_objects": [
                {
                    "object_type": 0,
                    "instance": 1,
                    "object_name": self.NAMES[0],
                    "description": self.NAMES[1],
                    "units": "degreesCelsius",
                },
                {"object_type": 0, "instance": 2, "object_name": self.NAMES[0]},
                {"object_type": 0, "instance": 3, "object_name": "", "description": ""},
            ],
        }
        entry.options = {
            "polling_interval": 30,
            "nested": [{"deeper": {"object_name": self.NAMES[5]}}],
        }
        entry.runtime_data.coordinator = coord
        return asyncio.run(async_get_config_entry_diagnostics(MagicMock(), entry))

    def test_no_name_shows_up_anywhere_in_the_download(self):
        import json

        text = json.dumps(self._download(), default=str)
        for name in self.NAMES:
            assert name not in text
        assert "Jansen" not in text
        assert "Hospital" not in text

    def test_no_name_key_holds_anything_but_a_hash_or_nothing(self):
        """Walks the whole download, so a name added in a new place fails here."""
        from custom_components.bacnet.diagnostics import TO_HASH

        seen = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in TO_HASH:
                        seen.append(value)
                    else:
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(self._download())
        assert len(seen) == 10
        for value in seen:
            assert value in ("", None) or (
                value.startswith("name-") and len(value) == len("name-") + 8
            )

    def test_identical_names_still_look_identical(self):
        objects = self._download()["entry"]["data"]["selected_objects"]
        assert objects[0]["object_name"] == objects[1]["object_name"]
        assert objects[0]["object_name"] != objects[0]["description"]
        data = self._download()["data"]
        assert data["0:1"]["objectName"] == data["0:2"]["objectName"]

    def test_two_downloads_of_one_entry_can_be_compared(self):
        one, other = self._download(), self._download()
        assert one["entry"] == other["entry"]
        assert one["data"] == other["data"]

    def test_the_hash_cannot_be_looked_up_from_the_name_alone(self):
        """Salted with the entry id, which is not in the download."""
        one = self._download("entry-1")["entry"]["data"]["device_name"]
        other = self._download("entry-2")["entry"]["data"]["device_name"]
        assert one != other
        assert "entry-1" not in str(self._download("entry-1"))

    def test_a_character_string_value_is_hashed_and_other_values_stay(self):
        """Object type 40 is free text, in both spellings of the property.

        Coordinator data uses presentValue. The stored object uses
        present_value. An analog value and an octet string stay readable.
        """
        from custom_components.bacnet.const import (
            OBJECT_TYPE_ANALOG_INPUT,
            OBJECT_TYPE_CHARACTER_STRING_VALUE,
            OBJECT_TYPE_OCTETSTRING_VALUE,
        )
        from custom_components.bacnet.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        secret = "Room 2.14 Dr. Jansen"
        coord = _polling_coordinator(1.0)
        coord.data = {
            f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:1": {"presentValue": secret},
            f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:2": {"presentValue": secret},
            f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:3": {"presentValue": ""},
            f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:4": {"presentValue": None},
            f"{OBJECT_TYPE_ANALOG_INPUT}:1": {"presentValue": 21.5},
            f"{OBJECT_TYPE_OCTETSTRING_VALUE}:1": {"presentValue": "0aff"},
        }
        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.data = {
            "device_id": 1001,
            "selected_objects": [
                {
                    "object_type": OBJECT_TYPE_CHARACTER_STRING_VALUE,
                    "instance": 1,
                    "present_value": secret,
                },
                {
                    "object_type": OBJECT_TYPE_ANALOG_INPUT,
                    "instance": 1,
                    "present_value": 21.5,
                },
            ],
        }
        entry.options = {}
        entry.runtime_data.coordinator = coord
        result = asyncio.run(async_get_config_entry_diagnostics(MagicMock(), entry))

        assert secret not in str(result)
        data = result["data"]
        hashed = data[f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:1"]["presentValue"]
        assert hashed.startswith("name-") and len(hashed) == len("name-") + 8
        assert hashed == data[f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:2"]["presentValue"]
        assert data[f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:3"]["presentValue"] == ""
        assert data[f"{OBJECT_TYPE_CHARACTER_STRING_VALUE}:4"]["presentValue"] is None
        assert data[f"{OBJECT_TYPE_ANALOG_INPUT}:1"]["presentValue"] == 21.5
        assert data[f"{OBJECT_TYPE_OCTETSTRING_VALUE}:1"]["presentValue"] == "0aff"
        stored = result["entry"]["data"]["selected_objects"]
        assert stored[0]["present_value"] == hashed
        assert stored[1]["present_value"] == 21.5

    def test_what_a_bug_report_needs_is_kept(self):
        result = self._download()
        first = result["entry"]["data"]["selected_objects"][0]
        assert (first["object_type"], first["instance"]) == (0, 1)
        assert first["units"] == "degreesCelsius"
        assert result["entry"]["data"]["device_id"] == 1001
        assert result["entry"]["options"]["polling_interval"] == 30
        assert result["data"]["0:1"]["presentValue"] == 21.5
        assert result["data"]["0:1"]["units"] == "degreesCelsius"
        empty = result["entry"]["data"]["selected_objects"][2]
        assert (empty["object_name"], empty["description"]) == ("", "")


class TestDiagnosticSensors:
    def _sensors(self, coord):
        from custom_components.bacnet.sensor import (
            DIAGNOSTIC_SENSORS,
            BACnetDiagnosticSensor,
        )
        from tests.conftest import _make_entry

        return {
            d.key: BACnetDiagnosticSensor(coord, _make_entry(), d)
            for d in DIAGNOSTIC_SENSORS
        }

    def test_values_and_categories(self):
        coord = _polling_coordinator(1.0)
        coord.last_successful_poll = datetime(2026, 9, 25, tzinfo=UTC)
        coord._cov_subscriptions = {"a": 1, "b": 2}
        coord._consecutive_failures = 3
        sensors = self._sensors(coord)
        assert (
            sensors["last_successful_poll"].native_value == coord.last_successful_poll
        )
        assert sensors["cov_subscriptions"].native_value == 2
        assert sensors["consecutive_failed_polls"].native_value == 3
        assert all(s._attr_entity_category == "diagnostic" for s in sensors.values())

    def test_stay_available_during_outage(self):
        coord = _polling_coordinator(None)
        coord.last_update_success = False
        assert all(s.available for s in self._sensors(coord).values())

    def test_cov_subscriptions_excludes_ended_subscriptions(self):
        """Issue #223: ended subscriptions kept for retry are not counted."""
        from custom_components.bacnet.diagnostics import (
            async_get_config_entry_diagnostics,
        )
        from tests.conftest import _make_entry

        coord = _polling_coordinator(1.0)
        coord._cov_subscriptions = {"0:1": "dead", "0:2": "alive"}
        coord._cov_property_subscriptions = {"0:1:units": "dead", "0:2:units": "alive"}
        coord.client.cov_subscription_active = MagicMock(
            side_effect=lambda sub: sub == "alive"
        )

        sensors = self._sensors(coord)
        assert sensors["cov_subscriptions"].native_value == 1

        summary = coord.diagnostics_summary()
        assert summary["cov_subscriptions"] == 1
        assert summary["cov_property_subscriptions"] == 1

        entry = _make_entry()
        entry.runtime_data.coordinator = coord
        result = asyncio.run(async_get_config_entry_diagnostics(MagicMock(), entry))
        assert result["coordinator"]["cov_subscribed_objects"] == ["0:2"]


def test_failed_polls_sensor_enabled_by_default():
    """Feedback in #50: the count makes a struggling gateway visible early."""
    from custom_components.bacnet.sensor import DIAGNOSTIC_SENSORS

    sensors = {s.key: s for s in DIAGNOSTIC_SENSORS}
    assert sensors["consecutive_failed_polls"].enabled_default is True
    assert sensors["cov_subscriptions"].enabled_default is False
