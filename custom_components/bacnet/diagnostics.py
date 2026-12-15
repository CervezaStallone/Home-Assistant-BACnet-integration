"""Diagnostics download for the BACnet IP integration.

Settings → Devices & services → BACnet IP → ⋮ → Download diagnostics. The
file is meant to be attached to a public bug report, so it must not say whose
building it is:

- network addresses are redacted;
- object names, descriptions, the device name and a CharacterString Value
  present value are replaced by a short hash, wherever they appear (entry
  data, options, coordinator data). In a real building they read like
  "Room 2.14 Dr. Jansen setpoint". Identical texts give identical hashes,
  so duplicates and mix-ups stay visible.

Object types, instance numbers, units, other values, options and health
figures stay as they are: they are what a bug report needs.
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
    OBJECT_TYPE_CHARACTER_STRING_VALUE,
)

TO_REDACT = {CONF_LOCAL_IP, CONF_BBMD_ADDRESS, CONF_DEVICE_ADDRESS, CONF_TARGET_ADDRESS}

# Free text that names a room, a person or a site. Both spellings: the entry
# stores object_name, the coordinator data holds the BACnet property objectName.
TO_HASH = {CONF_DEVICE_NAME, "object_name", "objectName", "description"}

# A CharacterString Value is the same kind of free text. Coordinator rows
# spell it presentValue; the stored object spells it present_value.
_CHARACTER_STRING_VALUE_KEYS = {"presentValue", "present_value"}


def _object_key_type(key: Any) -> int | None:
    """``"40:1"`` is object type 40. Other keys are not an object row."""
    if not isinstance(key, str):
        return None
    head, sep, tail = key.partition(":")
    if sep and head.isdigit() and tail.isdigit():
        return int(head)
    return None


def _hash_names(data: Any, salt: str, *, object_type: int | None = None) -> Any:
    """Replace every value under a TO_HASH key by a short hash, at any depth.

    The salt is the config entry id, which is not in the download: without it
    a short hash of a guessable name ("Room 1") could simply be looked up. It
    is the same at every download, so two files from one entry can be compared.
    An empty name stays empty; there is nothing in it to hide.

    A CharacterString Value present value is hashed the same way. The type
    comes from an ``object_type`` field, or from a coordinator key ``"40:1"``.
    """
    if isinstance(data, dict):
        own = data.get("object_type")
        if type(own) is int:
            object_type = own
        hashed: dict[Any, Any] = {}
        for key, value in data.items():
            row_type = _object_key_type(key)
            if key in TO_HASH or (
                key in _CHARACTER_STRING_VALUE_KEYS
                and object_type == OBJECT_TYPE_CHARACTER_STRING_VALUE
            ):
                hashed[key] = _hashed(value, salt)
            elif row_type is not None:
                hashed[key] = _hash_names(value, salt, object_type=row_type)
            else:
                hashed[key] = _hash_names(value, salt)
        return hashed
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
