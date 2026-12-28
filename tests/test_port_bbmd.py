"""Entries on one local port share a client, and so its BBMD (#286)."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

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


def _set_up(monkeypatch, entries, *order):
    """Run setup for *order* up to the point where the client is acquired."""
    import custom_components.bacnet as integration
    import custom_components.bacnet.bacnet_client as client_mod
    import custom_components.bacnet.coordinator as coord_mod

    client = MagicMock()
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    monkeypatch.setattr(client_mod, "BACnetClient", MagicMock(return_value=client))
    monkeypatch.setattr(
        coord_mod, "BACnetCoordinator", MagicMock(side_effect=RuntimeError)
    )
    monkeypatch.setattr(
        integration, "async_local_interface", AsyncMock(return_value=None)
    )
    # Keep the client in the pool although the coordinator stub fails.
    monkeypatch.setattr(integration, "_async_release_client", AsyncMock())
    hass = _hass(*entries)
    hass.data = {}

    async def run():
        for entry in order:
            entry.options = {}
            with contextlib.suppress(RuntimeError):
                await integration.async_setup_entry(hass, entry)

    asyncio.run(run())
    return client


def test_an_entry_without_bbmd_registers_the_one_of_its_port(monkeypatch):
    plain, behind = _entry("a"), _entry("b", "10.0.0.1")
    client = _set_up(monkeypatch, [plain, behind], plain)
    client.connect.assert_awaited_once_with(bbmd_address="10.0.0.1:47808", bbmd_ttl=900)


def test_a_bbmd_the_running_client_does_not_use_is_logged(monkeypatch, caplog):
    """A running client keeps its BBMD until Home Assistant restarts."""
    first, second = _entry("a", "10.0.0.1"), _entry("b", "10.0.0.2")
    client = _set_up(monkeypatch, [first, second], first)
    assert "restart Home Assistant" not in caplog.text

    client = _set_up(monkeypatch, [first, second], first, second)
    assert client.connect.await_count == 1
    assert "restart Home Assistant" in caplog.text
