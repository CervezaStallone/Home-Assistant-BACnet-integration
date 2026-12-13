"""Diagnostics download for the BACnet IP integration.

Settings → Devices & services → BACnet IP → ⋮ → Download diagnostics. The
file is meant to be attached to a public bug report, so it must not say whose
building it is:

- network addresses are redacted;
- object names, descriptions and the device name are replaced by a short
  hash, wherever they appear (entry data, options, coordinator data). In a
  real building they read like "Room 2.14 Dr. Jansen setpoint". Identical
  names give identical hashes, so duplicates and mix-ups stay visible.

Object types, instance numbers, units, values, options and health figures
stay as they are: they are what a bug report needs.
"""

from __future__ import annotations

import hashlib
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_BBMD_ADDRESS,
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_NAME,
    CONF_LOCAL_IP,
    CONF_TARGET_ADDRESS,
)

TO_REDACT = {CONF_LOCAL_IP, CONF_BBMD_ADDRESS, CONF_DEVICE_ADDRESS, CONF_TARGET_ADDRESS}

# Free text that names a room, a person or a site. Both spellings: the entry
# stores object_name, the coordinator data holds the BACnet property objectName.
TO_HASH = {CONF_DEVICE_NAME, "object_name", "objectName", "description"}


def _hash_names(data: Any, salt: str) -> Any:
    """Replace every value under a TO_HASH key by a short hash, at any depth.

    The salt is the config entry id, which is not in the download: without it
    a short hash of a guessable name ("Room 1") could simply be looked up. It
    is the same at every download, so two files from one entry can be compared.
    An empty name stays empty; there is nothing in it to hide.
    """
    if isinstance(data, dict):
        return {
            key: _hashed(value, salt) if key in TO_HASH else _hash_names(value, salt)
            for key, value in data.items()
        }
    if isinstance(data, list | tuple):
        return [_hash_names(item, salt) for item in data]
    return data


def _hashed(value: Any, salt: str) -> Any:
    if value is None or value == "":
        return value
    digest = hashlib.sha256(f"{salt}\0{value}".encode()).hexdigest()
    return f"name-{digest[:8]}"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data.coordinator
    client = coordinator.client
    address = entry.data.get(CONF_DEVICE_ADDRESS, "")
    diagnostics = {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "coordinator": {
            **coordinator.diagnostics_summary(),
            "rpm_supported": client._rpm_supported.get(address, True),
            "rpm_chunk_size": client._rpm_chunk_size.get(address),
            "cov_subscribed_objects": sorted(coordinator._active_cov_keys()),
        },
        "data": coordinator.data,
    }
    return _hash_names(diagnostics, str(entry.entry_id))
