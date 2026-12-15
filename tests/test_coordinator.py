"""Tests for BACnetCoordinator domain mapping and helper methods."""

from __future__ import annotations

from datetime import UTC

import pytest

from custom_components.bacnet.const import (
    CONF_SELECTED_OBJECTS,
    OBJECT_TYPE_ANALOG_INPUT,
    OBJECT_TYPE_ANALOG_OUTPUT,
    OBJECT_TYPE_ANALOG_VALUE,
    OBJECT_TYPE_BINARY_INPUT,
    OBJECT_TYPE_BINARY_OUTPUT,
    OBJECT_TYPE_BINARY_VALUE,
    OBJECT_TYPE_MULTI_STATE_INPUT,
    OBJECT_TYPE_MULTI_STATE_OUTPUT,
    OBJECT_TYPE_MULTI_STATE_VALUE,
)
from custom_components.bacnet.coordinator import BACnetCoordinator


def _batch_metadata(coord, per_object):
    """Mock client.read_objects_metadata from a per-object AsyncMock."""
    from unittest.mock import AsyncMock

    async def _batch(device_address, objects):
        result = {}
        for obj in objects:
            key = f"{obj['object_type']}:{obj['instance']}"
            result[key] = await per_object(
                device_address=device_address,
                object_type=obj["object_type"],
                instance=obj["instance"],
            )
        return result

    coord.client.read_objects_metadata = AsyncMock(side_effect=_batch)


def _make_coordinator(
    objects=None, domain_overrides=None, cov_overrides=None, enable_cov=True
):
    """Return a BACnetCoordinator with mocked dependencies."""
    from unittest.mock import MagicMock

    client = MagicMock()
    entry = MagicMock()
    entry.entry_id = "test"
    entry.data = {"device_address": "192.168.1.100"}

    hass = MagicMock()
    # Real HA schedules the coroutine; tests that don't care about the
    # COV-triggered metadata check (most of them) just need it not to leak
    # an "never awaited" warning. Tests that DO care override this.
    hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    # Debounced metadata persists fire immediately unless a test captures them.
    hass.loop.call_later = MagicMock(side_effect=lambda delay, cb: cb() or MagicMock())

    coord = BACnetCoordinator(
        hass=hass,
        client=client,
        objects=objects or [],
        domain_overrides=domain_overrides or {},
        cov_overrides=cov_overrides or {},
        enable_cov=enable_cov,
        entry=entry,
    )
    return coord


def _run_background_tasks(coord):
    """Run background tasks (resubscribes, sweeps) on the running loop."""
    import asyncio

    coord.hass.async_create_background_task = lambda coro, name=None: (
        asyncio.get_running_loop().create_task(coro)
    )


async def _poll_and_resubscribe(coord):
    """One update cycle, then wait for the resubscribes it started."""
    _run_background_tasks(coord)
    await coord._async_update_data()
    if coord._resubscribe_task is not None:
        await coord._resubscribe_task


def _run_metadata_sweep_inline(coord):
    """A COV-found change starts a full sweep (issue #62); run it right away.

    The device reports nothing new beyond what the single check found.
    """
    import asyncio
    from unittest.mock import AsyncMock

    coord.client.read_objects_metadata = AsyncMock(return_value={})
    coord.hass.async_create_background_task = lambda coro, name=None: (
        asyncio.get_running_loop().create_task(coro)
    )


# ---------------------------------------------------------------------------
# _default_domain_for — commandable-aware domain selection
# ---------------------------------------------------------------------------


class TestDefaultDomainFor:
    @pytest.mark.parametrize(
        "obj_type, commandable, expected",
        [
            # Input types — always read-only
            (OBJECT_TYPE_ANALOG_INPUT, False, "sensor"),
            (OBJECT_TYPE_BINARY_INPUT, False, "binary_sensor"),
            (OBJECT_TYPE_MULTI_STATE_INPUT, False, "sensor"),
            # Output types — always commandable
            (OBJECT_TYPE_ANALOG_OUTPUT, True, "number"),
            (OBJECT_TYPE_BINARY_OUTPUT, True, "switch"),
            (OBJECT_TYPE_MULTI_STATE_OUTPUT, True, "number"),
            # Value types: commandable → writable domain
            (OBJECT_TYPE_ANALOG_VALUE, True, "number"),
            (OBJECT_TYPE_ANALOG_VALUE, False, "sensor"),
            (OBJECT_TYPE_BINARY_VALUE, True, "switch"),
            (OBJECT_TYPE_BINARY_VALUE, False, "binary_sensor"),
            (OBJECT_TYPE_MULTI_STATE_VALUE, True, "number"),
            (OBJECT_TYPE_MULTI_STATE_VALUE, False, "sensor"),
            # Blinkt demo: lighting is a commandable percent; the rest are
            # readable without a priority array.
            (54, True, "number"),
            (64, False, "number"),
            (63, False, "sensor"),
            (53, False, "number"),
            (31, False, "sensor"),
            (45, True, "number"),
            (45, False, "sensor"),
            (46, True, "number"),
            (48, False, "sensor"),
            (6, False, "binary_sensor"),
            (60, False, "number"),
            (55, True, "switch"),
        ],
    )
    def test_domain(self, obj_type, commandable, expected):
        coord = _make_coordinator()
        obj = {"object_type": obj_type, "instance": 1, "commandable": commandable}
        assert coord._default_domain_for(obj) == expected

    def test_non_commandable_bv_is_not_switch(self):
        """Critical: non-commandable BV must NOT become a switch."""
        coord = _make_coordinator()
        obj = {
            "object_type": OBJECT_TYPE_BINARY_VALUE,
            "instance": 5,
            "commandable": False,
        }
        assert coord._default_domain_for(obj) == "binary_sensor"
        assert coord._default_domain_for(obj) != "switch"


# ---------------------------------------------------------------------------
# get_domain_for_object — overrides take precedence
# ---------------------------------------------------------------------------


class TestGetDomainForObject:
    def test_override_wins(self):
        coord = _make_coordinator(domain_overrides={"2:1": "climate"})
        obj = {
            "object_type": OBJECT_TYPE_ANALOG_VALUE,
            "instance": 1,
            "commandable": False,
        }
        assert coord.get_domain_for_object(obj) == "climate"

    def test_no_override_uses_default(self):
        coord = _make_coordinator()
        obj = {
            "object_type": OBJECT_TYPE_ANALOG_INPUT,
            "instance": 3,
            "commandable": False,
        }
        assert coord.get_domain_for_object(obj) == "sensor"

    def test_override_key_is_type_colon_instance(self):
        coord = _make_coordinator(domain_overrides={"5:10": "sensor"})
        obj = {
            "object_type": OBJECT_TYPE_BINARY_VALUE,
            "instance": 10,
            "commandable": True,
        }
        # Override should win over commandable-based default (switch)
        assert coord.get_domain_for_object(obj) == "sensor"


# ---------------------------------------------------------------------------
# get_entity_name
# ---------------------------------------------------------------------------


class TestGetEntityName:
    def test_returns_object_name_by_default(self):
        coord = _make_coordinator()
        obj = {
            "object_type": 0,
            "instance": 1,
            "object_name": "Room Temp",
            "description": "Room temperature sensor",
        }
        assert coord.get_entity_name(obj) == "Room Temp"

    def test_returns_description_when_use_description_enabled(self):
        coord = _make_coordinator()
        coord.use_description = True
        obj = {
            "object_type": 0,
            "instance": 1,
            "object_name": "Room Temp",
            "description": "Room temperature sensor",
        }
        assert coord.get_entity_name(obj) == "Room temperature sensor"

    def test_falls_back_to_object_name_when_no_description(self):
        coord = _make_coordinator()
        coord.use_description = True
        obj = {
            "object_type": 0,
            "instance": 1,
            "object_name": "Zone 1",
            "description": "",
        }
        assert coord.get_entity_name(obj) == "Zone 1"

    def test_fallback_when_no_object_name(self):
        coord = _make_coordinator()
        obj = {"object_type": 0, "instance": 5}
        assert "0:5" in coord.get_entity_name(obj) or "BACnet" in coord.get_entity_name(
            obj
        )


# ---------------------------------------------------------------------------
# get_update_method / is_cov_subscribed
# ---------------------------------------------------------------------------


class TestUpdateMethod:
    def test_polling_by_default(self):
        coord = _make_coordinator()
        assert coord.get_update_method("0:1") == "polling"

    def test_cov_when_subscribed(self):
        coord = _make_coordinator()
        coord._cov_subscriptions["0:1"] = "sub_key"
        assert coord.is_cov_subscribed("0:1") is True
        assert coord.get_update_method("0:1") == "COV"

    def test_polling_while_listed_subscription_is_inactive(self):
        """Issue #223: an ended subscription stays in _cov_subscriptions until
        resubscribe replaces or drops it, so is_cov_subscribed, update method,
        and cov increment must check whether the subscription is still active."""
        from unittest.mock import MagicMock

        from custom_components.bacnet.sensor import BACnetSensor
        from tests.conftest import _make_entry

        obj = {"object_type": 0, "instance": 1, "object_name": "Room Temp"}
        coord = _make_coordinator(objects=[obj])
        coord.cov_increment = 0.5
        coord.data = {"0:1": {"presentValue": 21.0}}
        coord._cov_subscriptions["0:1"] = "dead"
        coord.client.cov_subscription_active = MagicMock(
            side_effect=lambda sub: sub == "alive"
        )

        entity = BACnetSensor(coord, _make_entry(), obj)

        assert coord.is_cov_subscribed("0:1") is False
        assert coord.get_update_method("0:1") == "polling"
        assert coord.get_cov_increment_for("0:1") is None
        attrs = entity.extra_state_attributes
        assert attrs["bacnet_update_method"] == "polling"
        assert "bacnet_cov_increment" not in attrs

        coord._cov_subscriptions["0:1"] = "alive"
        assert coord.is_cov_subscribed("0:1") is True
        assert coord.get_update_method("0:1") == "COV"
        assert coord.get_cov_increment_for("0:1") == 0.5
        attrs = entity.extra_state_attributes
        assert attrs["bacnet_update_method"] == "COV"
        assert attrs["bacnet_cov_increment"] == 0.5


# ---------------------------------------------------------------------------
# COV notification merge
# ---------------------------------------------------------------------------


class TestCOVNotification:
    def test_merges_into_existing_data(self):
        coord = _make_coordinator()
        coord.data = {"0:1": {"presentValue": 20.0, "statusFlags": [False] * 4}}
        coord._handle_cov_notification("0:1", {"presentValue": 25.0})
        assert coord.data["0:1"]["presentValue"] == 25.0
        assert coord.data["0:1"]["statusFlags"] == [False] * 4  # untouched

    def test_creates_new_key_if_missing(self):
        coord = _make_coordinator()
        coord.data = {}
        coord._handle_cov_notification("2:3", {"presentValue": 1.0})
        assert coord.data["2:3"]["presentValue"] == 1.0

    def test_noop_when_data_is_none(self):
        coord = _make_coordinator()
        coord.data = None
        coord._handle_cov_notification("0:1", {"presentValue": 5.0})
        assert coord.data is None


# ---------------------------------------------------------------------------
# Outage recovery — issue #18
# ---------------------------------------------------------------------------


# UpdateFailed is imported via the HA update_coordinator stub. The stub maps
# UpdateFailed to a real Exception subclass in conftest.py via the
# DataUpdateCoordinator stub module; fetch it lazily so this file imports
# cleanly whether or not the symbol is present.
def _update_failed_type():
    from homeassistant.helpers.update_coordinator import UpdateFailed

    return UpdateFailed


class TestPollYieldCheck:
    """The _poll_yielded_data static method defines what counts as a successful poll."""

    def test_none_polled_is_failure(self):
        assert BACnetCoordinator._poll_yielded_data(None) is False

    def test_empty_polled_is_failure(self):
        assert BACnetCoordinator._poll_yielded_data({}) is False

    def test_all_none_present_values_is_failure(self):
        polled = {"0:1": {"presentValue": None}, "4:2": {"presentValue": None}}
        assert BACnetCoordinator._poll_yielded_data(polled) is False

    def test_one_real_value_is_success(self):
        polled = {
            "0:1": {"presentValue": None},
            "4:2": {"presentValue": 1},
        }
        assert BACnetCoordinator._poll_yielded_data(polled) is True


class TestFailureTracking:
    """Consecutive failed polls must raise UpdateFailed after MAX_SILENT_FAILURES."""

    def test_first_failure_keeps_stale_data(self):
        """Below threshold, _handle_poll_failure returns normally."""
        import asyncio

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        # Should not raise.
        asyncio.run(coord._handle_poll_failure())
        assert coord._consecutive_failures == 1

    def test_third_failure_raises_update_failed(self):
        import asyncio

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 2  # already at 2

        UpdateFailed = _update_failed_type()
        with pytest.raises(UpdateFailed):
            asyncio.run(coord._handle_poll_failure())
        assert coord._consecutive_failures == 3

    def test_success_resets_counter(self):
        """A successful poll path must reset _consecutive_failures to 0."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 5
        # Stub setup so we test the poll path in isolation.
        coord._setup_subscriptions = AsyncMock()
        # Make poll_objects return real data.
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 23.5, "statusFlags": [False] * 4}}
        )

        asyncio.run(coord._async_update_data())

        assert coord._consecutive_failures == 0


class TestReconnectTrigger:
    """At RECONNECT_THRESHOLD failures, client.reconnect() is called exactly once."""

    def test_reconnect_called_at_threshold(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 9  # one away from RECONNECT_THRESHOLD (10)
        coord.client.reconnect = AsyncMock()

        # failures become 10 → triggers reconnect AND raises UpdateFailed.
        UpdateFailed = _update_failed_type()
        with pytest.raises(UpdateFailed):
            asyncio.run(coord._handle_poll_failure())

        coord.client.reconnect.assert_awaited_once()
        assert coord._needs_resubscribe is True

    def test_reconnect_not_called_below_threshold(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 0
        coord.client.reconnect = AsyncMock()

        asyncio.run(coord._handle_poll_failure())

        coord.client.reconnect.assert_not_awaited()
        assert coord._needs_resubscribe is False

    def test_reconnect_called_only_once_per_outage(self):
        """Past RECONNECT_THRESHOLD, subsequent failures must NOT re-trigger."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 20  # well past threshold
        coord.client.reconnect = AsyncMock()

        UpdateFailed = _update_failed_type()
        with pytest.raises(UpdateFailed):
            asyncio.run(coord._handle_poll_failure())

        coord.client.reconnect.assert_not_awaited()

    def test_reconnect_failure_does_not_crash_coordinator(self):
        """If client.reconnect() raises, _handle_poll_failure must absorb it."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._consecutive_failures = 9
        coord.client.reconnect = AsyncMock(side_effect=RuntimeError("boom"))

        # Should not raise the inner RuntimeError; it surfaces as UpdateFailed
        # because failures (10) >= MAX_SILENT_FAILURES (3).
        UpdateFailed = _update_failed_type()
        with pytest.raises(UpdateFailed):
            asyncio.run(coord._handle_poll_failure())
        # needs_resubscribe stays False because reconnect threw.
        assert coord._needs_resubscribe is False


class TestRestoreSubscriptions:
    """After reconnect + first successful poll, COV subs are rebuilt."""

    def test_successful_poll_after_reconnect_calls_setup(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        # Pretend an earlier setup already ran so first_run does not double-call.
        coord._cov_subscriptions = {"0:1": "stale_key"}
        coord._polled_objects = [{"object_type": 0, "instance": 1}]
        coord._needs_resubscribe = True
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 23.5, "statusFlags": [False] * 4}}
        )
        # _setup_subscriptions would try to subscribe via the client; stub it
        # so we can assert it was invoked without doing real BACnet I/O.
        coord._setup_subscriptions = AsyncMock()

        asyncio.run(coord._async_update_data())

        # Restore path calls setup exactly once (first_run was False).
        coord._setup_subscriptions.assert_awaited_once()
        assert coord._needs_resubscribe is False
        # _restore_subscriptions cleared the stale mapping before re-setup.
        # (Setup itself is mocked, so it stays empty after the clear.)
        assert coord._cov_subscriptions == {}

    def test_resubscribes_after_shared_client_reconnected_by_other_entry(self):
        """Issue #12: another entry on the same port reconnected the shared
        client, which cancelled our COV tasks too. The next successful poll
        must rebuild our subscriptions, not keep stale ones."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord.client.connection_generation = 0
        coord._cov_subscriptions = {"0:1": "sub"}
        coord._polled_objects = []
        coord._cov_generation = 0
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 23.5, "statusFlags": [False] * 4}}
        )
        coord._setup_subscriptions = AsyncMock()

        coord.client.connection_generation = 1  # the other entry reconnected
        asyncio.run(coord._async_update_data())

        coord._setup_subscriptions.assert_awaited_once()

    def test_dead_subscription_is_renewed_after_a_successful_poll(self):
        """Issue #12: a subscription whose renewal failed must not stay
        listed as active for good; the next successful poll subscribes it
        again."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(
            objects=[
                {"object_type": 0, "instance": 1},
                {"object_type": 0, "instance": 2},
            ]
        )
        coord._cov_subscriptions = {"0:1": "dead", "0:2": "alive"}
        coord.client.cov_subscription_active = MagicMock(
            side_effect=lambda sub: sub == "alive"
        )
        coord.client.subscribe_cov = AsyncMock(return_value="new")
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        asyncio.run(_poll_and_resubscribe(coord))

        assert coord._cov_subscriptions == {"0:1": "new", "0:2": "alive"}
        coord.client.subscribe_cov.assert_awaited_once()

    def test_dead_live_metadata_subscription_is_renewed(self):
        """The opt-in live metadata subscriptions renew the same way."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord.live_metadata_properties = ["units"]
        coord._cov_subscriptions = {"0:1": "alive"}
        coord._cov_property_subscriptions = {"0:1:units": "dead"}
        coord.client.cov_subscription_active = MagicMock(
            side_effect=lambda sub: sub == "alive"
        )
        coord.client.subscribe_cov = AsyncMock()
        coord.client.subscribe_cov_property = AsyncMock(return_value="new")
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        asyncio.run(_poll_and_resubscribe(coord))

        assert coord._cov_property_subscriptions == {"0:1:units": "new"}
        kwargs = coord.client.subscribe_cov_property.await_args.kwargs
        assert (kwargs["object_type"], kwargs["instance"]) == (0, 1)
        assert kwargs["property_name"] == "units"
        coord.client.subscribe_cov.assert_not_awaited()

    def test_resubscribe_does_not_hold_up_the_poll(self):
        """Hundreds of failed renewals at 10 s each would block the update
        for minutes; the resubscribes run in the background."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._cov_subscriptions = {"0:1": "dead"}
        coord.client.cov_subscription_active = MagicMock(return_value=False)
        release = None

        async def slow_subscribe(**_kwargs):
            await release.wait()
            return "new"

        coord.client.subscribe_cov = slow_subscribe
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        async def run():
            nonlocal release
            release = asyncio.Event()
            _run_background_tasks(coord)
            await asyncio.wait_for(coord._async_update_data(), timeout=1)
            release.set()
            await coord._resubscribe_task

        asyncio.run(run())
        assert coord._cov_subscriptions == {"0:1": "new"}

    def test_running_resubscribe_does_not_trigger_a_full_setup(self):
        """With every object on COV, the next poll must not take the
        resubscribe in progress for a first run and subscribe all again."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._cov_subscriptions = {"0:1": "dead"}
        coord.client.cov_subscription_active = MagicMock(return_value=False)
        coord._setup_subscriptions = AsyncMock()
        release = None

        async def slow_subscribe(**_kwargs):
            await release.wait()
            return "new"

        coord.client.subscribe_cov = slow_subscribe
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        async def run():
            nonlocal release
            release = asyncio.Event()
            _run_background_tasks(coord)
            await coord._async_update_data()
            await asyncio.sleep(0.01)  # resubscribes are waiting on the device
            await coord._async_update_data()
            release.set()
            await coord._resubscribe_task

        asyncio.run(run())
        coord._setup_subscriptions.assert_not_awaited()
        assert coord._cov_subscriptions == {"0:1": "new"}

    def test_failed_resubscribe_is_retried_before_polling_for_good(self):
        """A timeout on a busy device must not move the object off COV
        for good; only repeated failures do."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        obj = {"object_type": 0, "instance": 1}
        coord = _make_coordinator(objects=[obj])
        coord._cov_subscriptions = {"0:1": "dead"}
        coord.client.cov_subscription_active = MagicMock(return_value=False)
        coord.client.subscribe_cov = AsyncMock(side_effect=[None, "new"])
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        asyncio.run(_poll_and_resubscribe(coord))
        assert obj not in coord._polled_objects

        asyncio.run(_poll_and_resubscribe(coord))
        assert coord._cov_subscriptions == {"0:1": "new"}
        assert obj not in coord._polled_objects

    def test_resubscribe_error_does_not_leave_others_running(self):
        """A subscribe that raises (client reconnecting) ended the resubscribe
        while the others kept running unowned, beyond _cancel_resubscribe."""
        import asyncio
        from unittest.mock import MagicMock

        objs = [{"object_type": 0, "instance": n} for n in (1, 2)]
        coord = _make_coordinator(objects=objs)
        coord._cov_subscriptions = {"0:1": "dead", "0:2": "dead"}
        coord.client.cov_subscription_active = MagicMock(return_value=False)

        async def subscribe_cov(instance, **_kw):
            if instance == 1:
                raise RuntimeError("Client not connected")
            await asyncio.sleep(0.01)
            return "new"

        coord.client.subscribe_cov = subscribe_cov

        async def run():
            await coord._resubscribe_dead_cov(["0:1", "0:2"], [])
            assert coord._cov_subscriptions["0:2"] == "new"

        asyncio.run(run())

    def test_resubscribe_gives_up_after_repeated_failures(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from custom_components.bacnet.const import COV_RESUBSCRIBE_ATTEMPTS

        obj = {"object_type": 0, "instance": 1}
        coord = _make_coordinator(objects=[obj])
        coord._cov_subscriptions = {"0:1": "dead"}
        coord.client.cov_subscription_active = MagicMock(return_value=False)
        coord.client.subscribe_cov = AsyncMock(return_value=None)
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )

        for _ in range(COV_RESUBSCRIBE_ATTEMPTS + 2):
            asyncio.run(_poll_and_resubscribe(coord))

        assert coord._polled_objects == [obj]
        assert coord.client.subscribe_cov.await_count == COV_RESUBSCRIBE_ATTEMPTS

    def test_resubscribe_updates_listeners_when_renewed(self):
        """Issue #223: once a background resubscribe succeeds, notify listeners
        so entities switch back from polling to COV without waiting for the
        next poll."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from custom_components.bacnet.sensor import BACnetSensor
        from tests.conftest import _make_entry

        objs = [
            {"object_type": 0, "instance": n, "object_name": f"T{n}"} for n in (1, 2)
        ]
        coord = _make_coordinator(objects=objs)
        coord.data = {"0:1": {"presentValue": 21.0}, "0:2": {"presentValue": 22.0}}
        coord._cov_subscriptions = {"0:1": "dead", "0:2": "dead"}
        coord.client.cov_subscription_active = MagicMock(
            side_effect=lambda sub: sub == "new"
        )
        entity = BACnetSensor(coord, _make_entry(), objs[0])

        coord.async_update_listeners = MagicMock()
        coord.client.subscribe_cov = AsyncMock(return_value=None)
        asyncio.run(coord._resubscribe_dead_cov(["0:1", "0:2"], []))
        coord.async_update_listeners.assert_not_called()
        assert entity.extra_state_attributes["bacnet_update_method"] == "polling"

        seen_on_notify = []
        coord.async_update_listeners = MagicMock(
            side_effect=lambda: seen_on_notify.append(
                entity.extra_state_attributes["bacnet_update_method"]
            )
        )
        coord.client.subscribe_cov = AsyncMock(return_value="new")
        asyncio.run(coord._resubscribe_dead_cov(["0:1", "0:2"], []))

        coord.async_update_listeners.assert_called_once()
        assert seen_on_notify == ["COV"]

    def test_no_resubscribe_without_reconnect(self):
        """Normal successful polls must NOT rebuild subscriptions every cycle."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._needs_resubscribe = False
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 23.5, "statusFlags": [False] * 4}}
        )
        # Stubbed so first_run setup also doesn't run real COV I/O.
        called = {"count": 0}

        async def fake_setup():
            called["count"] += 1
            coord._polled_objects = list(coord.objects)

        coord._setup_subscriptions = fake_setup

        asyncio.run(coord._async_update_data())

        # first_run triggers setup exactly once; restore path did not.
        assert called["count"] == 1


# ---------------------------------------------------------------------------
# Per-object COV override
# ---------------------------------------------------------------------------


class TestCovOverrides:
    def test_override_false_skips_subscribe_even_if_global_enabled(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1}],
            enable_cov=True,
            cov_overrides={"0:1": False},
        )
        coord.client.subscribe_cov = AsyncMock(return_value="sub_key")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov.assert_not_awaited()
        assert "0:1" not in coord._cov_subscriptions
        assert coord._polled_objects == [{"object_type": 0, "instance": 1}]

    def test_override_true_subscribes_even_if_global_disabled(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1}],
            enable_cov=False,
            cov_overrides={"0:1": True},
        )
        coord.client.subscribe_cov = AsyncMock(return_value="sub_key")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov.assert_awaited_once()
        assert coord._cov_subscriptions["0:1"] == "sub_key"

    def test_no_override_falls_back_to_global_flag(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1}],
            enable_cov=False,
            cov_overrides={},
        )
        coord.client.subscribe_cov = AsyncMock(return_value="sub_key")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov.assert_not_awaited()
        assert coord._polled_objects == [{"object_type": 0, "instance": 1}]

    def test_mixed_overrides_per_object(self):
        """Two objects, opposite overrides, both diverging from the global flag."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[
                {"object_type": 0, "instance": 1},
                {"object_type": 0, "instance": 2},
            ],
            enable_cov=True,
            cov_overrides={"0:1": False, "0:2": True},
        )
        coord.client.subscribe_cov = AsyncMock(return_value="sub_key")

        asyncio.run(coord._setup_subscriptions())

        assert "0:1" not in coord._cov_subscriptions
        assert coord._cov_subscriptions["0:2"] == "sub_key"
        assert coord._polled_objects == [{"object_type": 0, "instance": 1}]


# ---------------------------------------------------------------------------
# async_refresh_metadata — issue #26 (stale metadata after discovery)
# ---------------------------------------------------------------------------


class TestRefreshMetadata:
    def test_updates_changed_fields_and_persists(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {
            "object_type": 0,
            "instance": 1,
            "object_name": "Old Name",
            "description": "",
            "units": None,
            "commandable": False,
        }
        coord = _make_coordinator(objects=[obj])
        _batch_metadata(
            coord,
            AsyncMock(
                return_value={
                    "object_name": "New Name",
                    "description": "",
                    "units": "degrees-celsius",
                    "commandable": False,
                }
            ),
        )

        changed = asyncio.run(coord.async_refresh_metadata())

        assert changed is True
        # A genuinely new dict replaces the original — see _diff_metadata's
        # docstring for why the original `obj` reference must NOT be mutated.
        assert coord.objects[0]["object_name"] == "New Name"
        assert coord.objects[0]["units"] == "degrees-celsius"
        coord.hass.config_entries.async_update_entry.assert_called_once()

    def test_no_change_skips_persist(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {
            "object_type": 0,
            "instance": 1,
            "object_name": "Same",
            "description": "",
            "units": None,
            "commandable": False,
        }
        coord = _make_coordinator(objects=[obj])
        _batch_metadata(coord, AsyncMock(return_value=dict(obj)))

        changed = asyncio.run(coord.async_refresh_metadata())

        assert changed is False
        coord.hass.config_entries.async_update_entry.assert_not_called()

    def test_none_result_is_skipped(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {"object_type": 0, "instance": 1, "object_name": "Same"}
        coord = _make_coordinator(objects=[obj])
        _batch_metadata(coord, AsyncMock(return_value=None))

        changed = asyncio.run(coord.async_refresh_metadata())

        assert changed is False
        assert obj["object_name"] == "Same"

    def test_read_error_does_not_crash(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {"object_type": 0, "instance": 1}
        coord = _make_coordinator(objects=[obj])
        _batch_metadata(coord, AsyncMock(side_effect=RuntimeError("boom")))

        changed = asyncio.run(coord.async_refresh_metadata())

        assert changed is False


class TestMetadataRefreshTiming:
    """_async_update_data must only trigger a metadata refresh once the
    DEFAULT_METADATA_REFRESH_INTERVAL has elapsed since the last one."""

    def test_not_triggered_before_interval_elapses(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._setup_subscriptions = AsyncMock()
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )
        coord.async_refresh_metadata = AsyncMock()

        asyncio.run(coord._async_update_data())

        coord.async_refresh_metadata.assert_not_awaited()

    def test_triggered_once_interval_elapses(self):
        import asyncio
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._setup_subscriptions = AsyncMock()
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )
        coord.async_refresh_metadata = AsyncMock()
        coord._last_metadata_refresh = datetime.now(UTC) - timedelta(hours=2)
        scheduled = []
        coord.hass.async_create_background_task = MagicMock(
            side_effect=lambda coro, name: scheduled.append(coro)
        )

        asyncio.run(coord._async_update_data())

        # Scheduled in the background — the poll cycle does not wait for it.
        coord.async_refresh_metadata.assert_called_once()
        assert len(scheduled) == 1
        scheduled[0].close()

    def test_not_triggered_on_failed_poll(self):
        """A failed poll must not attempt a metadata refresh either."""
        import asyncio
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._setup_subscriptions = AsyncMock()
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": None, "statusFlags": None}}
        )
        coord.async_refresh_metadata = AsyncMock()
        coord._last_metadata_refresh = datetime.now(UTC) - timedelta(hours=2)

        asyncio.run(coord._async_update_data())

        coord.async_refresh_metadata.assert_not_awaited()


# ---------------------------------------------------------------------------
# COV-triggered metadata check — issue #26
# ---------------------------------------------------------------------------


def test_cov_notification_sends_no_metadata_read():
    """Issue #12: a metadata check per COV notification meant one
    ReadPropertyMultiple per object every 5 minutes, about 9000 per 5 minutes
    on a 14-controller site, and the biggest CPU cost in a load test. The
    hourly sweep reads the same metadata 25 objects per request."""
    from unittest.mock import MagicMock

    coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
    coord.data = {"0:1": {"presentValue": 20.0}}
    coord.hass.async_create_task = MagicMock()
    coord.hass.async_create_background_task = MagicMock()

    coord._handle_cov_notification("0:1", {"presentValue": 25.0})

    coord.hass.async_create_task.assert_not_called()
    coord.hass.async_create_background_task.assert_not_called()
    assert coord.data["0:1"]["presentValue"] == 25.0


# ---------------------------------------------------------------------------
# Live SubscribeCOVProperty wiring — issue #26
# ---------------------------------------------------------------------------


class TestLiveMetadataPropertySubscriptions:
    def test_disabled_by_default_no_property_subscriptions_attempted(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1, "commandable": False}]
        )
        coord.client.subscribe_cov = AsyncMock(return_value=None)
        coord.client.subscribe_cov_property = AsyncMock(return_value="prop-sub")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov_property.assert_not_awaited()

    def test_enabled_property_is_attempted_and_tracked(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1, "commandable": False}]
        )
        coord.live_metadata_properties = ["units"]
        coord.client.subscribe_cov = AsyncMock(return_value=None)
        coord.client.subscribe_cov_property = AsyncMock(return_value="prop-sub-key")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov_property.assert_awaited_once()
        kwargs = coord.client.subscribe_cov_property.call_args.kwargs
        assert kwargs["property_name"] == "units"
        assert kwargs["object_type"] == 0
        assert kwargs["instance"] == 1
        assert coord._cov_property_subscriptions["0:1:units"] == "prop-sub-key"

    def test_rejected_property_subscription_is_not_tracked(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1, "commandable": False}]
        )
        coord.live_metadata_properties = ["units", "description"]
        coord.client.subscribe_cov = AsyncMock(return_value=None)
        coord.client.subscribe_cov_property = AsyncMock(return_value=None)

        asyncio.run(coord._setup_subscriptions())

        assert coord.client.subscribe_cov_property.await_count == 2
        assert coord._cov_property_subscriptions == {}

    def test_disabled_cov_for_object_skips_property_subscriptions_too(self):
        """COV off for an object means no COV mechanism at all for it."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": 1, "commandable": False}],
            enable_cov=False,
        )
        coord.live_metadata_properties = ["units"]
        coord.client.subscribe_cov_property = AsyncMock(return_value="sub")

        asyncio.run(coord._setup_subscriptions())

        coord.client.subscribe_cov_property.assert_not_awaited()


class TestHandleCovPropertyNotification:
    def test_updates_and_persists_on_change(self):
        obj = {"object_type": 0, "instance": 1, "units": None}
        coord = _make_coordinator(objects=[obj])

        coord._handle_cov_property_notification("0:1", "units", "degrees-celsius")

        assert coord.objects[0]["units"] == "degrees-celsius"
        coord.hass.config_entries.async_update_entry.assert_called_once()

    def test_noop_when_value_unchanged(self):
        obj = {"object_type": 0, "instance": 1, "units": "degrees-celsius"}
        coord = _make_coordinator(objects=[obj])

        coord._handle_cov_property_notification("0:1", "units", "degrees-celsius")

        coord.hass.config_entries.async_update_entry.assert_not_called()

    def test_unknown_object_key_is_noop(self):
        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])

        coord._handle_cov_property_notification("9:9", "units", "kilowatts")

        coord.hass.config_entries.async_update_entry.assert_not_called()

    def test_unknown_bacnet_property_name_is_noop(self):
        obj = {"object_type": 0, "instance": 1}
        coord = _make_coordinator(objects=[obj])

        coord._handle_cov_property_notification("0:1", "presentValue", 42.0)

        assert "presentValue" not in obj
        coord.hass.config_entries.async_update_entry.assert_not_called()


class TestShutdownAndRestoreCleanupPropertySubs:
    def test_shutdown_unsubscribes_property_subs(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._cov_property_subscriptions = {"0:1:units": "sub-key"}
        coord.client.unsubscribe_cov = AsyncMock()
        coord.client.unsubscribe_cov_property = AsyncMock()

        asyncio.run(coord.async_shutdown())

        coord.client.unsubscribe_cov_property.assert_awaited_once_with("sub-key")
        assert coord._cov_property_subscriptions == {}

    def test_restore_subscriptions_clears_property_subs_before_resetup(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._cov_property_subscriptions = {"0:1:units": "stale-sub"}
        coord._setup_subscriptions = AsyncMock()

        asyncio.run(coord._restore_subscriptions())

        assert coord._cov_property_subscriptions == {}
        coord._setup_subscriptions.assert_awaited_once()


# ---------------------------------------------------------------------------
# Regression: metadata change must be a REAL entry.data change — issue #26
# ---------------------------------------------------------------------------


class TestMetadataChangeTriggersRealReload:
    """Home Assistant's async_update_entry only fires update listeners (and
    therefore only reloads the integration) when `entry.data != data`
    (homeassistant/config_entries.py). In production, coordinator.objects
    IS entry.data[CONF_SELECTED_OBJECTS] — the same list, same dicts,
    assigned once in __init__.py's async_setup_entry(). Mutating those
    dicts in place before calling async_update_entry made old and new data
    compare equal, so the real reload silently never fired: units/
    description looked updated via extra_state_attributes (a live read of
    the mutated dict) but unit_of_measurement never refreshed because the
    sensor entity was never recreated. Confirmed live on the v1.0.42-beta
    pre-release via issue #26."""

    def test_async_refresh_metadata_persists_genuinely_new_data(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {"object_type": 0, "instance": 1, "object_name": "Old", "units": None}
        coord = _make_coordinator(objects=[obj])
        # Mirror __init__.py exactly: entry.data[CONF_SELECTED_OBJECTS] is
        # the SAME list object as coordinator.objects.
        coord.entry.data[CONF_SELECTED_OBJECTS] = coord.objects
        pre_change_entry_data = dict(coord.entry.data)

        _batch_metadata(
            coord,
            AsyncMock(return_value={"object_name": "Old", "units": "degrees-celsius"}),
        )

        asyncio.run(coord.async_refresh_metadata())

        persisted_data = coord.hass.config_entries.async_update_entry.call_args.kwargs[
            "data"
        ]
        assert persisted_data != pre_change_entry_data, (
            "async_update_entry was called with data equal to entry.data "
            "before the change — real HA's `entry.data != data` check "
            "would treat this as a no-op and never fire the reload."
        )

    def test_handle_cov_property_notification_persists_genuinely_new_data(self):
        obj = {"object_type": 0, "instance": 1, "units": None}
        coord = _make_coordinator(objects=[obj])
        coord.entry.data[CONF_SELECTED_OBJECTS] = coord.objects
        pre_change_entry_data = dict(coord.entry.data)

        coord._handle_cov_property_notification("0:1", "units", "degrees-celsius")

        persisted_data = coord.hass.config_entries.async_update_entry.call_args.kwargs[
            "data"
        ]
        assert persisted_data != pre_change_entry_data


# ---------------------------------------------------------------------------
# covIncrement is only written when it differs (avoids NV-memory writes on
# every setup/reload)
# ---------------------------------------------------------------------------


class TestCovIncrementWriteSkipping:
    def _run(self, device_value):
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord.cov_increment = 0.1
        coord.client.read_property = AsyncMock(return_value=device_value)
        coord.client.write_property = AsyncMock(return_value=True)
        coord.client.subscribe_cov = AsyncMock(return_value="sub")
        asyncio.run(coord._setup_subscriptions())
        return coord.client.write_property

    def test_equal_value_is_not_rewritten(self):
        # Device stores covIncrement as a float32 REAL.
        self._run(0.10000000149011612).assert_not_awaited()

    def test_different_value_is_written(self):
        self._run(0.5).assert_awaited_once()

    def test_unreadable_value_is_written(self):
        self._run(None).assert_awaited_once()

    def test_default_leaves_device_value_alone(self):
        # Writing covIncrement by default changed the installer's setting on
        # a live site without the user asking for it.
        import asyncio
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord.client.read_property = AsyncMock(return_value=0.5)
        coord.client.write_property = AsyncMock(return_value=True)
        coord.client.subscribe_cov = AsyncMock(return_value="sub")
        asyncio.run(coord._setup_subscriptions())
        coord.client.write_property.assert_not_awaited()


# ---------------------------------------------------------------------------
# COV setup runs in parallel and stops probing a device that rejects COV
# ---------------------------------------------------------------------------


class TestParallelCovSetup:
    def _coord(self, n, subscribe):
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[{"object_type": 3, "instance": i} for i in range(n)]
        )
        coord.client.subscribe_cov = AsyncMock(side_effect=subscribe)
        return coord

    def test_subscriptions_run_concurrently_within_limit(self):
        import asyncio

        from custom_components.bacnet.const import MAX_CONCURRENT_REQUESTS

        state = {"in_flight": 0, "peak": 0}

        async def subscribe(**kwargs):
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
            await asyncio.sleep(0.001)
            state["in_flight"] -= 1
            return f"sub-{kwargs['instance']}"

        coord = self._coord(12, subscribe)
        asyncio.run(coord._setup_subscriptions())
        assert len(coord._cov_subscriptions) == 12
        assert 1 < state["peak"] <= MAX_CONCURRENT_REQUESTS

    def test_device_rejecting_first_batch_is_not_probed_further(self):
        import asyncio

        from custom_components.bacnet.const import MAX_CONCURRENT_REQUESTS

        async def subscribe(**kwargs):
            return None

        coord = self._coord(20, subscribe)
        asyncio.run(coord._setup_subscriptions())
        assert coord.client.subscribe_cov.await_count == MAX_CONCURRENT_REQUESTS
        assert len(coord._polled_objects) == 20

    def test_partial_cov_support_keeps_trying_all_objects(self):
        import asyncio

        async def subscribe(**kwargs):
            return "sub" if kwargs["instance"] == 0 else None

        coord = self._coord(20, subscribe)
        asyncio.run(coord._setup_subscriptions())
        assert coord.client.subscribe_cov.await_count == 20
        assert len(coord._polled_objects) == 19


# ---------------------------------------------------------------------------
# COV notifications only refresh the entity of the object that changed
# ---------------------------------------------------------------------------


class TestPerObjectCovListeners:
    def _coord(self):
        from unittest.mock import MagicMock

        coord = _make_coordinator()
        coord.data = {"0:1": {"presentValue": 1.0}, "0:2": {"presentValue": 2.0}}
        coord.async_update_listeners = MagicMock()
        return coord

    def test_only_listener_for_changed_object_fires(self):
        from unittest.mock import MagicMock

        coord = self._coord()
        a, b = MagicMock(), MagicMock()
        coord.async_add_object_listener("0:1", a)
        coord.async_add_object_listener("0:2", b)

        coord._handle_cov_notification("0:1", {"presentValue": 5.0})

        a.assert_called_once()
        b.assert_not_called()
        coord.async_update_listeners.assert_not_called()
        assert coord.data["0:1"]["presentValue"] == 5.0

    def test_removed_listener_is_not_called(self):
        from unittest.mock import MagicMock

        coord = self._coord()
        a = MagicMock()
        remove = coord.async_add_object_listener("0:1", a)
        remove()
        coord._handle_cov_notification("0:1", {"presentValue": 5.0})
        a.assert_not_called()

    def test_previous_data_snapshot_is_not_mutated(self):
        coord = self._coord()
        before = coord.data
        coord._handle_cov_notification("0:1", {"presentValue": 5.0})
        assert before["0:1"]["presentValue"] == 1.0


# ---------------------------------------------------------------------------
# Metadata sweep: background, never overlapping, parallel, cancelled on unload
# ---------------------------------------------------------------------------


class TestMetadataSweepBackground:
    def _polling_coord(self):
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._setup_subscriptions = AsyncMock()
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 1.0, "statusFlags": [False] * 4}}
        )
        coord._last_metadata_refresh = datetime.now(UTC) - timedelta(hours=2)
        coord.hass.async_create_background_task = MagicMock(
            side_effect=lambda coro, name: coro.close() or MagicMock(done=lambda: False)
        )
        return coord

    def test_running_sweep_is_not_started_twice(self):
        import asyncio
        from datetime import datetime, timedelta

        coord = self._polling_coord()
        asyncio.run(coord._async_update_data())
        coord._last_metadata_refresh = datetime.now(UTC) - timedelta(hours=2)
        asyncio.run(coord._async_update_data())
        assert coord.hass.async_create_background_task.call_count == 1

    def test_shutdown_cancels_running_sweep(self):
        import asyncio
        from unittest.mock import MagicMock

        coord = _make_coordinator()
        task = MagicMock()
        task.done.return_value = False
        coord._metadata_task = task
        asyncio.run(coord.async_shutdown())
        task.cancel.assert_called_once()

    def test_first_sweep_runs_soon_when_names_are_missing(self):
        """Names missing after discovery (#62) were fixed by the first COV
        notification; now the sweep does it, so it must not wait an hour."""
        import asyncio
        from datetime import timedelta

        from custom_components.bacnet.const import FIRST_METADATA_SWEEP_DELAY

        later = timedelta(seconds=FIRST_METADATA_SWEEP_DELAY + 1)
        for name, sweeps in (("Supply temp", 0), (None, 1), ("Object 1", 1)):
            coord = self._polling_coord()
            fresh = _make_coordinator(
                objects=[{"object_type": 0, "instance": 1, "object_name": name}]
            )
            coord.objects = fresh.objects
            coord._last_metadata_refresh = fresh._last_metadata_refresh - later
            asyncio.run(coord._async_update_data())
            assert coord.hass.async_create_background_task.call_count == sweeps

    def test_shutdown_cancels_running_resubscribe(self):
        """And waits for it, so the client can clean up the subscribe."""
        import asyncio

        coord = _make_coordinator()

        async def run():
            coord._resubscribe_task = asyncio.create_task(asyncio.Event().wait())
            await asyncio.sleep(0)
            await coord.async_shutdown()
            assert coord._resubscribe_task.done()

        asyncio.run(run())

    def test_sweep_reads_all_objects_in_one_batch_call(self):
        import asyncio
        from unittest.mock import AsyncMock

        objects = [
            {"object_type": 0, "instance": i, "object_name": f"o{i}"} for i in range(12)
        ]
        coord = _make_coordinator(objects=objects)
        coord.entry.data = {**coord.entry.data, CONF_SELECTED_OBJECTS: objects}
        coord.client.read_objects_metadata = AsyncMock(
            return_value={
                f"0:{i}": {**objects[i], "object_name": f"new{i}"} for i in range(12)
            }
        )
        assert asyncio.run(coord.async_refresh_metadata()) is True
        coord.client.read_objects_metadata.assert_awaited_once()
        assert [o["object_name"] for o in coord.objects] == [
            f"new{i}" for i in range(12)
        ]

    def test_new_metadata_fields_are_diffed(self):
        import asyncio
        from unittest.mock import AsyncMock

        obj = {"object_type": 19, "instance": 1, "object_name": "Mode"}
        coord = _make_coordinator(objects=[obj])
        coord.client.read_objects_metadata = AsyncMock(
            return_value={"19:1": {**obj, "state_text": ["Off", "On"]}}
        )
        assert asyncio.run(coord.async_refresh_metadata()) is True
        assert coord.objects[0]["state_text"] == ["Off", "On"]


# ---------------------------------------------------------------------------
# COV-triggered metadata changes are coalesced into one reload
# ---------------------------------------------------------------------------


class TestMetadataPersistDebounce:
    def _coord(self):
        from unittest.mock import MagicMock

        objects = [
            {"object_type": 0, "instance": 1, "units": "a"},
            {"object_type": 0, "instance": 2, "units": "a"},
        ]
        coord = _make_coordinator(objects=objects)
        coord.entry.data = {**coord.entry.data, CONF_SELECTED_OBJECTS: objects}
        self.scheduled = []
        coord.hass.loop.call_later = MagicMock(
            side_effect=lambda delay, cb: self.scheduled.append(cb) or MagicMock()
        )
        return coord

    def test_changes_within_window_cause_one_reload(self):
        coord = self._coord()
        coord._handle_cov_property_notification("0:1", "units", "b")
        coord._handle_cov_property_notification("0:2", "units", "c")
        coord.hass.config_entries.async_update_entry.assert_not_called()
        assert len(self.scheduled) == 1

        self.scheduled[0]()

        coord.hass.config_entries.async_update_entry.assert_called_once()
        persisted = coord.hass.config_entries.async_update_entry.call_args.kwargs[
            "data"
        ][CONF_SELECTED_OBJECTS]
        assert [o["units"] for o in persisted] == ["b", "c"]

    def test_immediate_persist_absorbs_pending_one(self):
        coord = self._coord()
        coord._handle_cov_property_notification("0:1", "units", "b")
        handle = coord._persist_handle
        coord._persist_metadata_change()
        handle.cancel.assert_called_once()
        coord.hass.config_entries.async_update_entry.assert_called_once()

    def test_shutdown_cancels_pending_persist(self):
        import asyncio

        coord = self._coord()
        coord._handle_cov_property_notification("0:1", "units", "b")
        handle = coord._persist_handle
        asyncio.run(coord.async_shutdown())
        handle.cancel.assert_called_once()


# ---------------------------------------------------------------------------
# After a write only the written object is re-read
# ---------------------------------------------------------------------------


class TestRefreshSingleObject:
    def _coord(self, polled):
        from unittest.mock import AsyncMock, MagicMock

        coord = _make_coordinator()
        coord.data = {"0:1": {"presentValue": 1.0}, "0:2": {"presentValue": 2.0}}
        coord.client.poll_objects = AsyncMock(return_value=polled)
        coord.async_request_refresh = AsyncMock()
        self.listener = MagicMock()
        coord.async_add_object_listener("0:1", self.listener)
        return coord

    def test_reads_only_that_object_and_notifies_it(self):
        import asyncio

        coord = self._coord({"0:1": {"presentValue": 9.0, "statusFlags": None}})
        asyncio.run(coord.async_refresh_object({"object_type": 0, "instance": 1}))

        objects = coord.client.poll_objects.call_args.kwargs["objects"]
        assert objects == [{"object_type": 0, "instance": 1}]
        assert coord.data["0:1"]["presentValue"] == 9.0
        assert coord.data["0:2"]["presentValue"] == 2.0
        self.listener.assert_called_once()
        coord.async_request_refresh.assert_not_awaited()

    def test_falls_back_to_full_refresh_when_read_fails(self):
        import asyncio

        coord = self._coord({"0:1": {"presentValue": None, "statusFlags": None}})
        asyncio.run(coord.async_refresh_object({"object_type": 0, "instance": 1}))
        coord.async_request_refresh.assert_awaited_once()
        assert coord.data["0:1"]["presentValue"] == 1.0


class TestRefreshProperties:
    """The read-back after writing another property. A timeout surfaces as
    None rather than an error, and None here never means "the value is gone"."""

    def _coord(self, polled, raises=False):
        from unittest.mock import AsyncMock

        coord = _make_coordinator()
        coord.data = {"0:1": {"presentValue": 20.0, "covIncrement": 0.5}}
        coord.client.poll_objects = AsyncMock(
            side_effect=TimeoutError("no answer") if raises else None,
            return_value=polled,
        )
        coord.async_request_refresh = AsyncMock()
        return coord

    def _run(self, coord, properties):
        import asyncio

        asyncio.run(
            coord.async_refresh_properties(
                {"object_type": 0, "instance": 1}, properties
            )
        )

    def test_values_that_came_back_are_stored(self):
        coord = self._coord({"0:1": {"covIncrement": 1.0, "presentValue": 24.0}})
        self._run(coord, ["covIncrement", "presentValue"])
        assert coord.data["0:1"]["covIncrement"] == 1.0
        assert coord.data["0:1"]["presentValue"] == 24.0
        coord.async_request_refresh.assert_not_awaited()

    def test_a_property_that_did_not_come_back_keeps_its_value(self):
        """Half an answer: what was read is stored, the rest is left alone —
        storing None would show the entity as unknown until the next poll."""
        coord = self._coord({"0:1": {"covIncrement": 1.0, "presentValue": None}})
        self._run(coord, ["covIncrement", "presentValue"])
        assert coord.data["0:1"]["covIncrement"] == 1.0
        assert coord.data["0:1"]["presentValue"] == 20.0
        coord.async_request_refresh.assert_not_awaited()

    def test_an_empty_answer_falls_back_to_a_full_refresh(self):
        coord = self._coord({"0:1": {"covIncrement": None, "presentValue": None}})
        self._run(coord, ["covIncrement", "presentValue"])
        assert coord.data["0:1"] == {"presentValue": 20.0, "covIncrement": 0.5}
        coord.async_request_refresh.assert_awaited_once()

    def test_a_failed_read_falls_back_to_a_full_refresh(self):
        coord = self._coord(None, raises=True)
        self._run(coord, ["covIncrement"])
        assert coord.data["0:1"]["covIncrement"] == 0.5
        coord.async_request_refresh.assert_awaited_once()


def test_metadata_sweep_keeps_values_the_device_did_not_return():
    """Issue #62 (second log): when stateText or minPresValue didn't come
    back, they became None — a "change" that reloaded the entry — and the
    next read restored them: another reload, forever."""
    import asyncio

    from custom_components.bacnet.bacnet_client import BACnetClient

    msv = {
        "object_type": 19,
        "instance": 22,
        "object_name": "Mode",
        "description": "",
        "commandable": False,
        "state_text": ["Comfort", "Standby", "Economy", "Protection"],
        "number_of_states": 4,
    }
    coord = _make_coordinator(objects=[msv])
    coord.entry.data[CONF_SELECTED_OBJECTS] = coord.objects

    class _App:  # answers the name only, like a device that is busy
        async def read_property(self, addr, oid, prop, array_index=None):
            return "Mode" if prop == "objectName" else None

        async def read_property_multiple(self, addr, params):
            raise TimeoutError  # falls back to individual reads

    client = BACnetClient(local_ip="127.0.0.1", local_port=47860)
    client._app = _App()
    coord.client = client

    asyncio.run(coord.async_refresh_metadata())

    assert coord.objects[0]["state_text"] == msv["state_text"]
    assert coord.objects[0]["number_of_states"] == 4
    coord.hass.config_entries.async_update_entry.assert_not_called()


def test_cov_active_reflects_subscriptions():
    # The usage report says whether COV works on a device.
    from unittest.mock import MagicMock

    coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
    assert coord.cov_active is False
    coord._cov_subscriptions["0:1"] = "sub"
    assert coord.cov_active is True

    # Stays True while an ended subscription awaits resubscribe, so telemetry
    # still reports that the device supports COV.
    coord.client.cov_subscription_active = MagicMock(return_value=False)
    assert coord.cov_active is True
    assert coord.cov_subscription_count == 0


def test_cov_lifetimes_are_spread_so_renewals_do_not_all_come_due_at_once():
    """Issue #12: subscriptions made in one setup renewed together every
    5 minutes; with 640 objects per controller that burst of renewals (and
    the notification each one triggers) pinned the CPU."""
    import asyncio
    from unittest.mock import AsyncMock

    from custom_components.bacnet.coordinator import COV_LIFETIME_SECONDS

    objects = [{"object_type": 0, "instance": n} for n in range(50)]
    coord = _make_coordinator(objects=objects)
    coord.client.subscribe_cov = AsyncMock(return_value="sub")

    asyncio.run(coord._setup_subscriptions())

    lifetimes = [
        c.kwargs["lifetime"] for c in coord.client.subscribe_cov.await_args_list
    ]
    assert len(lifetimes) == 50
    assert all(COV_LIFETIME_SECONDS <= t < 2 * COV_LIFETIME_SECONDS for t in lifetimes)
    assert len(set(lifetimes)) > 10


# ---------------------------------------------------------------------------
# A poll must not throw away values it did not read
# ---------------------------------------------------------------------------


class TestPollKeepsValuesItDidNotRead:
    """poll_objects() answers {"presentValue": None} per object on a timeout
    instead of raising, and the result of a poll replaces self.data wholesale.
    Both can bury a value the poll never read."""

    def _coord(self):
        from unittest.mock import AsyncMock

        coord = _make_coordinator(
            objects=[
                {"object_type": 0, "instance": 1},
                {"object_type": 4, "instance": 2, "commandable": True},
            ]
        )
        coord._setup_subscriptions = AsyncMock()
        coord._refresh_alarms = AsyncMock()
        coord._poll_extra_properties = AsyncMock()
        coord._start_resubscribe = lambda: None
        coord.data = {
            "0:1": {"presentValue": 20.0, "statusFlags": [False] * 4},
            "4:2": {"presentValue": 1, "statusFlags": [False] * 4},
        }
        return coord

    def test_a_timed_out_poll_keeps_the_last_values(self):
        """One lost answer used to show every sensor as unknown for a cycle —
        and a climate restored as "off" stayed off (climate.py)."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()
        coord.client.poll_objects = AsyncMock(
            return_value={
                "0:1": {"presentValue": None, "statusFlags": None},
                "4:2": {"presentValue": None, "statusFlags": None},
            }
        )

        data = asyncio.run(coord._async_update_data())

        assert data["0:1"]["presentValue"] == 20.0
        assert data["4:2"]["presentValue"] == 1
        assert coord._consecutive_failures == 1

    def test_a_partial_answer_is_still_merged(self):
        """A device that answers for one object and not the other is not an
        outage; the object without an answer goes unavailable as before."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()
        coord.client.poll_objects = AsyncMock(
            return_value={
                "0:1": {"presentValue": 21.5, "statusFlags": [False] * 4},
                "4:2": {"presentValue": None, "statusFlags": None},
            }
        )

        data = asyncio.run(coord._async_update_data())

        assert data["0:1"]["presentValue"] == 21.5
        assert data["4:2"]["presentValue"] is None
        assert coord._consecutive_failures == 0

    def test_a_cov_push_during_the_poll_survives_it(self):
        """The poll copies self.data at the start and returns that copy; a
        notification that arrives meanwhile went into self.data, not the copy,
        so a switch turned on mid-poll snapped back to off."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()

        async def _poll(**kwargs):
            # arrives while the read is in flight
            coord._handle_cov_notification("4:2", {"presentValue": 1})
            return {
                "0:1": {"presentValue": 21.5, "statusFlags": [False] * 4},
                "4:2": {"presentValue": 0, "statusFlags": [False] * 4},
            }

        coord.data = {"4:2": {"presentValue": 0, "statusFlags": [False] * 4}}
        coord.client.poll_objects = AsyncMock(side_effect=_poll)

        data = asyncio.run(coord._async_update_data())

        assert data["4:2"]["presentValue"] == 1
        assert data["0:1"]["presentValue"] == 21.5

    def test_a_write_read_back_during_the_poll_survives_it(self):
        """async_refresh_object() after a write goes through the same path."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()

        async def _poll(**kwargs):
            coord._merge_object_data("0:1", {"presentValue": 24.0})
            return {"0:1": {"presentValue": 20.0, "statusFlags": [False] * 4}}

        coord.client.poll_objects = AsyncMock(side_effect=_poll)

        data = asyncio.run(coord._async_update_data())

        assert data["0:1"]["presentValue"] == 24.0
        # statusFlags, which no one pushed, still comes from the poll
        assert data["0:1"]["statusFlags"] == [False] * 4

    def test_an_update_between_polls_does_not_come_back(self):
        """Only updates during a poll are replayed; a value from before it
        must not overwrite what the poll just read."""
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()
        coord._handle_cov_notification("0:1", {"presentValue": 22.0})
        coord.client.poll_objects = AsyncMock(
            return_value={"0:1": {"presentValue": 23.0, "statusFlags": [False] * 4}}
        )

        data = asyncio.run(coord._async_update_data())

        assert data["0:1"]["presentValue"] == 23.0

    def test_bookkeeping_is_cleared_even_when_the_poll_raises(self):
        import asyncio
        from unittest.mock import AsyncMock

        coord = self._coord()
        coord._consecutive_failures = 2
        coord.client.poll_objects = AsyncMock(return_value={})

        UpdateFailed = _update_failed_type()
        with pytest.raises(UpdateFailed):
            asyncio.run(coord._async_update_data())
        assert coord._updates_during_poll is None


class TestShutdownCancelsSubscriptionsTogether:
    """A graceful COV cancel waits for a device that may be gone, so cancelling
    one after another made unloading a controller with many COV objects take
    that wait times the number of subscriptions (about 17 minutes for 100)."""

    def _silent(self, count):
        """A coordinator with *count* subscriptions on a device that only
        lets each cancel run into its wait; returns it and the peak in flight."""
        import asyncio

        coord = _make_coordinator(
            objects=[{"object_type": 0, "instance": n} for n in range(count)]
        )
        coord._cov_subscriptions = {f"0:{n}": f"sub-{n}" for n in range(count)}
        coord._cov_property_subscriptions = {"0:1:units": "prop-sub"}
        state = {"in_flight": 0, "peak": 0}

        async def _silent_device(_sub_key):
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
            try:
                await asyncio.sleep(0.01)  # stands in for the 10 s wait
            finally:
                state["in_flight"] -= 1

        coord.client.unsubscribe_cov = _silent_device
        coord.client.unsubscribe_cov_property = _silent_device
        asyncio.run(coord.async_shutdown())
        return coord, state["peak"]

    def test_cancels_run_concurrently(self):
        coord, peak = self._silent(9)

        assert peak == 10  # all of them: fewer than the throttle lets out
        assert coord._cov_subscriptions == {}
        assert coord._cov_property_subscriptions == {}

    def test_no_more_cancels_in_flight_than_the_throttle_lets_out(self):
        """A cancel's wait starts when it is called. Starting hundreds at once
        left those queued behind the request throttle to time out unsent, so
        the subscription stayed on a slow device until it expired."""
        from custom_components.bacnet.const import MAX_OUTSTANDING_REQUESTS

        coord, peak = self._silent(MAX_OUTSTANDING_REQUESTS * 3)

        assert peak == MAX_OUTSTANDING_REQUESTS
        assert coord._cov_subscriptions == {}

    def test_one_failing_cancel_does_not_keep_the_others_subscribed(self, caplog):
        import asyncio
        import logging
        from unittest.mock import AsyncMock

        coord = _make_coordinator(objects=[{"object_type": 0, "instance": 1}])
        coord._cov_subscriptions = {"0:1": "sub-1", "0:2": "sub-2"}
        coord.client.unsubscribe_cov = AsyncMock(side_effect=RuntimeError("gone"))
        coord.client.unsubscribe_cov_property = AsyncMock()

        with caplog.at_level(logging.DEBUG, logger="custom_components.bacnet"):
            asyncio.run(coord.async_shutdown())

        assert coord.client.unsubscribe_cov.await_count == 2
        assert coord._cov_subscriptions == {}
        # ...and the failures are not swallowed without a trace
        assert caplog.text.count("COV cancel failed") == 2
