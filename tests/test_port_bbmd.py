"""Entries on one local port share a client, and so its BBMD (#286)."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from custom_components.bacnet.config_flow import BACnetConfigFlow
from custom_components.bacnet.helpers import port_bbmds


def _entry(entry_id, bbmd="", port=47808, disabled_by=None):
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.disabled_by = disabled_by
    entry.data = {"local_port": port, "use_bbmd": bool(bbmd), "bbmd_address": bbmd}
    return entry


def _hass(*entries):
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = list(entries)
    return hass


def test_bbmds_of_a_port_do_not_depend_on_the_order():
    a, b = _entry("a"), _entry("b", "10.0.0.1")
    for hass in (_hass(a, b), _hass(b, a)):
        assert port_bbmds(hass, 47808) == (True, {"10.0.0.1:47808": 900})


def test_other_ports_and_disabled_entries_do_not_count():
    hass = _hass(
        _entry("a", "10.0.0.1", port=47809),
        _entry("b", "10.0.0.2", disabled_by="user"),
    )
    assert port_bbmds(hass, 47808) == (False, {})


def _add(hass, **user_input):
    flow = BACnetConfigFlow()
    flow.hass = hass
    flow.async_show_form = lambda **kw: {"type": "form", **kw}

    async def discovery():
        return {"type": "discovery"}

    flow.async_step_discovery = discovery
    data = {"local_port": 47808, "use_bbmd": True, "bbmd_address": "10.0.0.1"}
    return asyncio.run(flow.async_step_user({**data, **user_input}))


def test_adding_a_bbmd_the_port_does_not_use_is_refused():
    for other in (_entry("a"), _entry("a", "10.0.0.9")):
        assert _add(_hass(other))["errors"] == {"base": "port_bbmd_conflict"}


def test_adding_is_allowed_when_it_can_work():
    same = _entry("a", "10.0.0.1:47808")
    assert _add(_hass(same))["type"] == "discovery"
    assert _add(_hass(same), use_bbmd=False)["type"] == "discovery"
    assert _add(_hass(_entry("a")), local_port=47809)["type"] == "discovery"


def _reconfigure(entry, other, **changes):
    flow = BACnetConfigFlow()
    flow.hass = _hass(entry, other)
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.context = {"entry_id": entry.entry_id, "source": "reconfigure"}
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
    data = {**entry.data, "device_address": "192.168.1.50", **changes}
    return asyncio.run(flow.async_step_reconfigure(data))


def test_reconfigure_cannot_introduce_a_conflict():
    result = _reconfigure(
        _entry("b"), _entry("a"), use_bbmd=True, bbmd_address="10.0.0.1"
    )
    assert result["errors"] == {"base": "port_bbmd_conflict"}


def test_reconfigure_can_move_a_shared_bbmd():
    """Both entries have to be changed one after the other."""
    result = _reconfigure(
        _entry("b", "10.0.0.1"), _entry("a", "10.0.0.1"), bbmd_address="10.0.0.2"
    )
    assert result["type"] == "abort"
