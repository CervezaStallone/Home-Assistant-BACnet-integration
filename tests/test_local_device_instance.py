"""The device instance Home Assistant announces on the BACnet network (#264).

Deriving it from local IP and port gave every installation that leaves the
local IP empty the same instance, 4089125. A new entry now draws a random one
and stores it; entries from before that keep the derived one. Entries on one
port share a client, so they must agree on the instance whatever the order
they are set up in.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

from custom_components.bacnet.config_flow import BACnetConfigFlow
from custom_components.bacnet.const import (
    CONF_LOCAL_DEVICE_INSTANCE,
    LOCAL_DEVICE_INSTANCE_MAX,
    LOCAL_DEVICE_INSTANCE_MIN,
)
from custom_components.bacnet.helpers import port_device_instance


def _entry(entry_id, port=47808, instance=None):
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.data = {"local_port": port}
    if instance is not None:
        entry.data[CONF_LOCAL_DEVICE_INSTANCE] = instance
    entry.options = {}
    return entry


def _hass(*entries):
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = list(entries)
    return hass


class TestPortDeviceInstance:
    def test_no_entry_on_the_port(self):
        assert port_device_instance(_hass(), 47808) == (False, None)
        hass = _hass(_entry("a", port=47809, instance=4000001))
        assert port_device_instance(hass, 47808) == (False, None)

    def test_an_entry_without_a_port_is_on_the_default_port(self):
        entry = _entry("a")
        del entry.data["local_port"]
        assert port_device_instance(_hass(entry), 47808) == (True, None)

    def test_a_stored_instance_is_taken_over(self):
        hass = _hass(_entry("a", instance=4000001))
        assert port_device_instance(hass, 47808) == (True, 4000001)

    def test_an_entry_from_before_264_keeps_the_port_on_the_derived_instance(self):
        """...whichever entry happens to be set up first."""
        old, new = _entry("old"), _entry("new", instance=4000001)
        assert port_device_instance(_hass(old, new), 47808) == (True, None)
        assert port_device_instance(_hass(new, old), 47808) == (True, None)

    def test_the_answer_does_not_depend_on_the_order_of_the_entries(self):
        a, b = _entry("a", instance=4000002), _entry("b", instance=4000001)
        assert port_device_instance(_hass(a, b), 47808) == (True, 4000001)
        assert port_device_instance(_hass(b, a), 47808) == (True, 4000001)

    def test_an_entry_can_be_left_out(self):
        hass = _hass(_entry("a", instance=4000001))
        assert port_device_instance(hass, 47808, exclude_entry_id="a") == (
            False,
            None,
        )


def _finish(hass, network_config=None):
    flow = BACnetConfigFlow()
    flow.hass = hass
    flow._network_config = network_config or {"local_port": 47808}
    flow._selected_device = {"device_id": 1, "address": "10.0.0.5"}
    flow._discovered_objects = [{"object_type": 0, "instance": 1}]
    flow._cleanup_client = AsyncMock()
    flow.async_create_entry = lambda **kw: kw
    created = asyncio.run(flow.async_step_select_objects({"selected_objects": ["0:1"]}))
    return flow, created["data"]


class TestNewEntry:
    def test_the_first_entry_on_a_port_draws_and_stores_an_instance(self):
        _, data = _finish(_hass())
        instance = data[CONF_LOCAL_DEVICE_INSTANCE]
        assert LOCAL_DEVICE_INSTANCE_MIN <= instance <= LOCAL_DEVICE_INSTANCE_MAX

    def test_two_installations_do_not_get_the_same_instance(self):
        """The bug: every default installation announced itself as 4089125."""
        drawn = {_finish(_hass())[1][CONF_LOCAL_DEVICE_INSTANCE] for _ in range(20)}
        assert len(drawn) > 1

    def test_the_flows_own_client_uses_the_instance_the_entry_stores(self):
        flow, data = _finish(_hass())
        assert flow._local_device_instance(47808) == data[CONF_LOCAL_DEVICE_INSTANCE]

    def test_a_second_entry_takes_over_the_instance_in_use_on_the_port(self):
        _, data = _finish(_hass(_entry("a", instance=4000001)))
        assert data[CONF_LOCAL_DEVICE_INSTANCE] == 4000001

    def test_a_second_entry_next_to_one_from_before_264_stores_nothing(self):
        """The shared client keeps the derived instance; storing a number
        here would change it as soon as this entry is set up first."""
        _, data = _finish(_hass(_entry("old")))
        assert CONF_LOCAL_DEVICE_INSTANCE not in data


class TestSetupUsesThePortsInstance:
    def _setup(self, monkeypatch, entries, first):
        import custom_components.bacnet as integration
        import custom_components.bacnet.bacnet_client as client_mod
        import custom_components.bacnet.coordinator as coord_mod

        client = MagicMock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        factory = MagicMock(return_value=client)
        monkeypatch.setattr(client_mod, "BACnetClient", factory)
        # Stop setup right after the client is acquired.
        monkeypatch.setattr(
            coord_mod, "BACnetCoordinator", MagicMock(side_effect=RuntimeError)
        )
        monkeypatch.setattr(
            integration, "async_local_interface", AsyncMock(return_value=None)
        )
        hass = _hass(*entries)

        # The coordinator stub raises; by then the client has been built.
        with contextlib.suppress(Exception):
            asyncio.run(integration.async_setup_entry(hass, first))
        return factory.call_args.kwargs["device_instance"]

    def test_the_stored_instance_reaches_the_client(self, monkeypatch):
        entry = _entry("a", instance=4000001)
        assert self._setup(monkeypatch, [entry], entry) == 4000001

    def test_an_entry_from_before_264_keeps_the_derived_instance(self, monkeypatch):
        entry = _entry("old")
        assert self._setup(monkeypatch, [entry], entry) is None

    def test_setup_order_does_not_change_the_instance(self, monkeypatch):
        old, new = _entry("old"), _entry("new", instance=4000001)
        assert self._setup(monkeypatch, [old, new], new) is None
        assert self._setup(monkeypatch, [old, new], old) is None


class TestReconfigure:
    def _submit(self, own, others, port):
        flow = BACnetConfigFlow()
        flow.hass = _hass(own, *others)
        flow.hass.config_entries.async_get_entry.return_value = own
        flow.context = {"entry_id": own.entry_id, "source": "reconfigure"}
        flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
        asyncio.run(
            flow.async_step_reconfigure(
                {
                    "local_ip": "",
                    "local_port": port,
                    "use_bbmd": False,
                    "bbmd_address": "",
                    "bbmd_ttl": 900,
                    "device_address": "192.168.1.50",
                }
            )
        )
        return flow.async_update_reload_and_abort.call_args.kwargs["data"]

    def test_an_entry_on_its_own_port_keeps_what_it_has(self):
        data = self._submit(_entry("a", instance=4000001), [], 47809)
        assert data[CONF_LOCAL_DEVICE_INSTANCE] == 4000001
        data = self._submit(_entry("old"), [], 47809)
        assert CONF_LOCAL_DEVICE_INSTANCE not in data

    def test_moving_to_a_port_in_use_takes_over_its_instance(self):
        other = _entry("b", port=47809, instance=4000002)
        data = self._submit(_entry("a", instance=4000001), [other], 47809)
        assert data[CONF_LOCAL_DEVICE_INSTANCE] == 4000002

    def test_moving_next_to_an_entry_from_before_264_drops_the_instance(self):
        other = _entry("old", port=47809)
        data = self._submit(_entry("a", instance=4000001), [other], 47809)
        assert CONF_LOCAL_DEVICE_INSTANCE not in data
