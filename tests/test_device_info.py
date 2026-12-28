"""Device registry info shared by every entity of a device."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.bacnet import entity


@pytest.mark.parametrize(
    ("firmware", "software", "expected"),
    [("1.2", "3.4", "1.2 / 3.4"), ("1.2", "", "1.2"), ("", "3.4", "3.4")],
)
def test_sw_version_is_passed_to_the_constructor(
    monkeypatch, firmware, software, expected
):
    """HA 2027.12 makes DeviceInfo a dataclass: no item assignment."""
    monkeypatch.setattr(entity, "DeviceInfo", SimpleNamespace)
    entry = SimpleNamespace(
        data={"firmware_version": firmware, "software_version": software}
    )
    assert entity.bacnet_device_info(entry).sw_version == expected
