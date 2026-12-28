"""Contract tests against the real, pinned BACpypes3 (no fakes).

Several fixes rely on BACpypes3 internals that have no public API: the
request throttle (#12), renewal failure detection (#12), stopping open
requests on disconnect (#83) and the graceful COV cancel (#29). The client
reads most of them with getattr() and a harmless default, so after a
BACpypes3 bump that renames one, the fix silently stops working while the
fake-based tests keep passing. These tests run the real library against a
simulated device on loopback, so such a bump fails CI instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest
from bacpypes3.app import Application
from bacpypes3.appservice import ClientSSM, ServerSSM
from bacpypes3.argparse import SimpleArgumentParser
from bacpypes3.local.analog import AnalogValueObjectCmd
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier

from custom_components.bacnet.bacnet_client import BACnetClient, BACnetPropertyError


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def _device_and_client():
    """A simulated device with analog-value,1 and a connected client."""
    port = _free_port()
    args = SimpleArgumentParser().parse_args(
        ["--address", f"127.0.0.1:{port}", "--instance", "4000", "--name", "sim"]
    )
    device = Application.from_args(args)
    point = AnalogValueObjectCmd(
        objectIdentifier=("analog-value", 1),
        objectName="AV1",
        presentValue=20.0,
        units="degrees-celsius",
        covIncrement=0.1,
        statusFlags=[False] * 4,
        eventState="normal",
        outOfService=False,
    )
    device.add_object(point)
    client = BACnetClient(local_ip="127.0.0.1", local_port=_free_port())
    await client.connect()
    try:
        yield device, point, client, f"127.0.0.1:{port}"
    finally:
        await client.disconnect(graceful=False)
        device.close()


async def _until(condition, timeout: float = 5.0) -> None:
    async def wait():
        while not condition():
            await asyncio.sleep(0.05)

    await asyncio.wait_for(wait(), timeout)


def test_internals_the_client_relies_on_still_exist():
    """One clear list of what to adapt after a BACpypes3 bump."""

    async def run():
        async with _device_and_client() as (_device, _point, client, address):
            app = client._app
            asap = getattr(app, "asap", None)
            server = client._get_datagram_server()
            scm = app.change_of_value(
                Address(address), ObjectIdentifier("analog-value,1"), lifetime=60
            )
            checks = {
                "app._requests (disconnect, #83)": isinstance(
                    getattr(app, "_requests", None), dict
                ),
                "app.asap.clientTransactions (disconnect, #83)": isinstance(
                    getattr(asap, "clientTransactions", None), list
                ),
                "app.asap.serverTransactions (disconnect, #83)": isinstance(
                    getattr(asap, "serverTransactions", None), list
                ),
                "ClientSSM/ServerSSM.stop_timer (disconnect, #83)": callable(
                    getattr(ClientSSM, "stop_timer", None)
                )
                and callable(getattr(ServerSSM, "stop_timer", None)),
                "app._cov_contexts (COV process IDs, live metadata)": isinstance(
                    getattr(app, "_cov_contexts", None), dict
                ),
                "server._transport_tasks (connect waits for the socket)": isinstance(
                    getattr(server, "_transport_tasks", None), list
                ),
                "server.local_transport (connect checks the bind)": (
                    getattr(server, "local_transport", None) is not None
                ),
                "scm.create_refresh_task (renewal failures, #12)": callable(
                    getattr(scm, "create_refresh_task", None)
                ),
                "scm.refresh_subscription (live metadata subclass)": callable(
                    getattr(scm, "refresh_subscription", None)
                ),
            }
            for name in (
                "refresh_subscription_task",
                "refresh_subscription_handle",
                "subscriber_process_identifier",
                "monitored_object_identifier",
                "issue_confirmed_notifications",
                "lifetime",
                "address",
                "app",
            ):
                checks[f"scm.{name} (renewals, live metadata subclass)"] = hasattr(
                    scm, name
                )
            return [name for name, ok in checks.items() if not ok]

    assert asyncio.run(run()) == []


def test_disconnect_ends_requests_in_flight():
    """#83: a request to a silent device kept retrying on the closed socket,
    and whatever awaited it waited forever."""

    async def run():
        client = BACnetClient(local_ip="127.0.0.1", local_port=_free_port())
        await client.connect()
        app = client._app
        read = asyncio.create_task(
            app.read_property(
                Address(f"127.0.0.1:{_free_port()}"),
                ObjectIdentifier("analog-value,1"),
                "present-value",
            )
        )
        await _until(lambda: app.asap.clientTransactions)
        await client.disconnect(graceful=False)
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(read, 1)
        # No retry timer left to send on the closed socket.
        assert all(ssm._timer_handle is None for ssm in app.asap.clientTransactions)

    asyncio.run(run())


def test_requests_bacpypes3_sends_itself_pass_the_throttle():
    """The throttle replaces app.request; BACpypes3's own reads and COV
    subscriptions must still go through it, or #12 comes back."""

    async def run():
        async with _device_and_client() as (_device, _point, client, address):
            assert "request" in vars(client._app)  # the throttle is installed
            sent = []
            throttled = client._app.request

            def request(apdu):
                sent.append(type(apdu).__name__)
                return throttled(apdu)

            client._app.request = request
            value = await client._app.read_property(
                Address(address), ObjectIdentifier("analog-value,1"), "present-value"
            )
            sub_key = await client.subscribe_cov(
                device_address=address,
                object_type=2,
                instance=1,
                callback=lambda *a: None,
            )
            await client.unsubscribe_cov(sub_key)
            return value, sent

    value, sent = asyncio.run(run())
    assert value == 20.0
    assert "ReadPropertyRequest" in sent
    assert sent.count("SubscribeCOVRequest") == 2  # subscribe and cancel


def test_unsubscribe_cancels_the_subscription_on_the_device():
    """#29: BACpypes3 only sends the cancel when the context exits cleanly."""

    async def run():
        async with _device_and_client() as (device, _point, client, address):
            sub_key = await client.subscribe_cov(
                device_address=address,
                object_type=2,
                instance=1,
                callback=lambda *a: None,
            )
            assert device._cov_detections  # subscribed on the device
            await client.unsubscribe_cov(sub_key)
            await _until(lambda: not device._cov_detections)

    asyncio.run(run())


def test_failed_renewal_ends_the_subscription():
    """#12: a renewal the device rejects must end the reader task, or COV
    dies silently while the object still counts as subscribed."""

    async def run():
        async with _device_and_client() as (device, point, client, address):
            sub_key = await client.subscribe_cov(
                device_address=address,
                object_type=2,
                instance=1,
                callback=lambda *a: None,
                lifetime=3,  # BACpypes3 renews after 1 s
            )
            assert client.cov_subscription_active(sub_key)
            device.delete_object(point)  # the renewal gets unknown-object
            await _until(lambda: not client.cov_subscription_active(sub_key))

    asyncio.run(run())


def _add_supported_objects(device) -> None:
    """One instance of every type the picker imports.

    Present values are the atomic choices the integration reads and writes.
    A channel colorCommand is left off: BACpypes3 0.1.1 cannot decode it.
    """
    import datetime

    from bacpypes3.basetypes import ChannelValue, DateTime, DateTimePattern, XYColor
    from bacpypes3.constructeddata import AnyAtomic
    from bacpypes3.object import (
        AccessDoorObject,
        AccumulatorObject,
        AnalogInputObject,
        AnalogOutputObject,
        AnalogValueObject,
        BinaryInputObject,
        BinaryLightingOutputObject,
        BinaryOutputObject,
        BinaryValueObject,
        BitStringValueObject,
        CalendarObject,
        ChannelObject,
        CharacterStringValueObject,
        ColorObject,
        ColorTemperatureObject,
        CommandObject,
        DatePatternValueObject,
        DateTimePatternValueObject,
        DateTimeValueObject,
        DateValueObject,
        IntegerValueObject,
        LargeAnalogValueObject,
        LifeSafetyPointObject,
        LifeSafetyZoneObject,
        LightingOutputObject,
        LoadControlObject,
        LoopObject,
        MultiStateInputObject,
        MultiStateOutputObject,
        MultiStateValueObject,
        OctetStringValueObject,
        PositiveIntegerValueObject,
        PulseConverterObject,
        ScheduleObject,
        StagingObject,
        TimePatternValueObject,
        TimerObject,
        TimeValueObject,
        TrendLogObject,
    )
    from bacpypes3.primitivedata import (
        BitString,
        Date,
        DatePattern,
        Double,
        OctetString,
        Real,
        Time,
        TimePattern,
    )

    flags = {
        "statusFlags": [False, False, False, False],
        "outOfService": False,
        "eventState": "normal",
    }
    date = Date(datetime.date(2026, 12, 13))
    time = Time((12, 8, 0, 0))
    when = datetime.datetime(2026, 12, 13, 12, 8, 0)
    specs = [
        (
            AnalogInputObject,
            "analog-input",
            dict(presentValue=21.5, units="degrees-celsius", **flags),
        ),
        (
            AnalogOutputObject,
            "analog-output",
            dict(presentValue=22.5, units="degrees-celsius", **flags),
        ),
        (
            AnalogValueObject,
            "analog-value",
            dict(presentValue=23.5, units="degrees-celsius", **flags),
        ),
        (
            BinaryInputObject,
            "binary-input",
            dict(presentValue="inactive", polarity="normal", **flags),
        ),
        (
            BinaryOutputObject,
            "binary-output",
            dict(presentValue="active", polarity="normal", **flags),
        ),
        (BinaryValueObject, "binary-value", dict(presentValue="inactive", **flags)),
        (CalendarObject, "calendar", {"presentValue": False, "dateList": []}),
        (CommandObject, "command", {"presentValue": 1}),
        (LoopObject, "loop", dict(presentValue=1.5, **flags)),
        (
            MultiStateInputObject,
            "multi-state-input",
            dict(presentValue=2, numberOfStates=3, **flags),
        ),
        (
            MultiStateOutputObject,
            "multi-state-output",
            dict(presentValue=2, numberOfStates=3, **flags),
        ),
        (
            MultiStateValueObject,
            "multi-state-value",
            dict(presentValue=2, numberOfStates=3, **flags),
        ),
        (ScheduleObject, "schedule", dict(presentValue=AnyAtomic(Real(1.5)), **flags)),
        (
            TrendLogObject,
            "trend-log",
            {
                "enable": False,
                "statusFlags": flags["statusFlags"],
                "eventState": "normal",
            },
        ),
        (
            LifeSafetyPointObject,
            "life-safety-point",
            dict(presentValue="alarm", **flags),
        ),
        (LifeSafetyZoneObject, "life-safety-zone", dict(presentValue="quiet", **flags)),
        (
            AccumulatorObject,
            "accumulator",
            dict(presentValue=10, units="kilowatt-hours", **flags),
        ),
        (
            PulseConverterObject,
            "pulse-converter",
            dict(presentValue=1.25, units="liters-per-hour", **flags),
        ),
        (LoadControlObject, "load-control", {"presentValue": "shed-inactive"}),
        (AccessDoorObject, "access-door", dict(presentValue="lock", **flags)),
        (
            TimerObject,
            "timer",
            {"presentValue": 15000, "statusFlags": flags["statusFlags"]},
        ),
        (
            BitStringValueObject,
            "bitstring-value",
            {
                "presentValue": BitString([True, False, True]),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            CharacterStringValueObject,
            "characterstring-value",
            {"presentValue": "hello", "statusFlags": flags["statusFlags"]},
        ),
        (
            DatePatternValueObject,
            "datepattern-value",
            {
                "presentValue": DatePattern((255, 255, 255, 255)),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            DateValueObject,
            "date-value",
            {"presentValue": date, "statusFlags": flags["statusFlags"]},
        ),
        (
            DateTimePatternValueObject,
            "datetimepattern-value",
            {
                "presentValue": DateTimePattern(when),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            DateTimeValueObject,
            "datetime-value",
            {
                "presentValue": DateTime(date=date, time=time),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            IntegerValueObject,
            "integer-value",
            dict(presentValue=37, units="no-units", **flags),
        ),
        (
            LargeAnalogValueObject,
            "large-analog-value",
            {
                "presentValue": Double(123456789.5),
                "units": "no-units",
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            OctetStringValueObject,
            "octetstring-value",
            {
                "presentValue": OctetString(b"\x0a\xff"),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            PositiveIntegerValueObject,
            "positive-integer-value",
            dict(presentValue=8, units="no-units", **flags),
        ),
        (
            TimePatternValueObject,
            "timepattern-value",
            {
                "presentValue": TimePattern((255, 255, 255, 255)),
                "statusFlags": flags["statusFlags"],
            },
        ),
        (
            TimeValueObject,
            "time-value",
            {"presentValue": time, "statusFlags": flags["statusFlags"]},
        ),
        (
            ChannelObject,
            "channel",
            {
                "presentValue": ChannelValue(real=Real(40.0)),
                "statusFlags": flags["statusFlags"],
                "outOfService": False,
            },
        ),
        (
            LightingOutputObject,
            "lighting-output",
            {
                "presentValue": 37.5,
                "statusFlags": flags["statusFlags"],
                "outOfService": False,
            },
        ),
        (
            BinaryLightingOutputObject,
            "binary-lighting-output",
            {
                "presentValue": "off",
                "statusFlags": flags["statusFlags"],
                "outOfService": False,
            },
        ),
        (StagingObject, "staging", dict(presentValue=2.5, units="watts", **flags)),
        (
            ColorObject,
            "color",
            {"presentValue": XYColor(xCoordinate=Real(0.4), yCoordinate=Real(0.5))},
        ),
        (ColorTemperatureObject, "color-temperature", {"presentValue": 2700}),
    ]
    for cls, ident, kwargs in specs:
        device.add_object(cls(objectIdentifier=(ident, 1), objectName=ident, **kwargs))


def test_supported_objects_round_trip_on_a_loopback_device():
    """The picker and the present-value codecs, with no device on the LAN.

    A bare Real written to a channel raises TypeError inside BACpypes3.
    """
    from custom_components.bacnet.const import (
        OBJECT_TYPE_BINARY_LIGHTING_OUTPUT,
        OBJECT_TYPE_BITSTRING_VALUE,
        OBJECT_TYPE_CHANNEL,
        OBJECT_TYPE_COLOR,
        OBJECT_TYPE_COLOR_TEMPERATURE,
        OBJECT_TYPE_DATETIME_VALUE,
        OBJECT_TYPE_INTEGER_VALUE,
        OBJECT_TYPE_LARGE_ANALOG_VALUE,
        OBJECT_TYPE_LIFE_SAFETY_POINT,
        OBJECT_TYPE_LIGHTING_OUTPUT,
        OBJECT_TYPE_NAMES,
        OBJECT_TYPE_OCTETSTRING_VALUE,
        OBJECT_TYPE_POSITIVE_INTEGER_VALUE,
        OBJECT_TYPE_STAGING,
        OBJECT_TYPE_TREND_LOG,
    )

    async def run():
        port = _free_port()
        args = SimpleArgumentParser().parse_args(
            [
                "--address",
                f"127.0.0.1:{port}",
                "--instance",
                "4002",
                "--name",
                "catalog",
            ]
        )
        device = Application.from_args(args)
        _add_supported_objects(device)
        client = BACnetClient(local_ip="127.0.0.1", local_port=_free_port())
        address = f"127.0.0.1:{port}"
        await client.connect()
        try:
            objects = await client.read_object_list(address, 4002)
            found = {obj["object_type"]: obj for obj in objects}
            assert set(found) == set(OBJECT_TYPE_NAMES)
            assert found[OBJECT_TYPE_CHANNEL]["present_value"] == 40.0
            assert found[OBJECT_TYPE_CHANNEL]["commandable"] is True
            assert found[OBJECT_TYPE_LARGE_ANALOG_VALUE]["present_value"] == 123456789.5
            assert (
                found[OBJECT_TYPE_DATETIME_VALUE]["present_value"]
                == "2026-12-13T12:08:00.00"
            )
            assert found[OBJECT_TYPE_COLOR]["present_value"] == "0.4,0.5"
            assert found[OBJECT_TYPE_LIFE_SAFETY_POINT]["present_value"] == "alarm"
            assert found[OBJECT_TYPE_BINARY_LIGHTING_OUTPUT]["present_value"] == 0
            assert found[OBJECT_TYPE_BITSTRING_VALUE]["present_value"] == [
                True,
                False,
                True,
            ]
            assert found[OBJECT_TYPE_OCTETSTRING_VALUE]["present_value"] == "0aff"
            assert found[OBJECT_TYPE_TREND_LOG]["present_value"] is None
            writes = [
                (OBJECT_TYPE_CHANNEL, 20, True, 20.0),
                (OBJECT_TYPE_LIGHTING_OUTPUT, 50, True, 50.0),
                (OBJECT_TYPE_BINARY_LIGHTING_OUTPUT, 1, True, 1),
                (OBJECT_TYPE_COLOR_TEMPERATURE, 3000, False, 3000),
                (OBJECT_TYPE_INTEGER_VALUE, 42, False, 42),
                (OBJECT_TYPE_LARGE_ANALOG_VALUE, 123456789.25, False, 123456789.25),
                (OBJECT_TYPE_POSITIVE_INTEGER_VALUE, 9, False, 9),
                (OBJECT_TYPE_STAGING, 3.5, False, 3.5),
            ]
            for object_type, value, commandable, expected in writes:
                ok = await client.write_property(
                    address,
                    object_type,
                    1,
                    "presentValue",
                    value,
                    commandable=commandable,
                )
                assert ok is True
                read = BACnetClient._coerce_value(
                    await client.read_property(address, object_type, 1, "presentValue")
                )
                assert read == expected
            with pytest.raises(BACnetPropertyError):
                await client.write_property(
                    address,
                    OBJECT_TYPE_INTEGER_VALUE,
                    1,
                    "presentValue",
                    37.5,
                    commandable=False,
                )
        finally:
            await client.disconnect(graceful=False)
            device.close()

    asyncio.run(run())


def test_foreign_app_can_be_unregistered():
    """disconnect() stops the BBMD re-registration timer with unregister();
    without it the timer keeps sending on the closed socket (#54)."""

    async def run():
        client = BACnetClient(local_ip="127.0.0.1", local_port=_free_port())
        await client.connect(bbmd_address=f"127.0.0.1:{_free_port()}")
        try:
            app = client._app
            return callable(getattr(app, "unregister", None)), (
                client._get_datagram_server() is not None
            )
        finally:
            await client.disconnect(graceful=False)

    assert asyncio.run(run()) == (True, True)


def test_a_refused_bbmd_registration_releases_the_port():
    """BACpypes3 refuses a TTL of zero or less ("time-to-live must be greater
    than zero") only after ForeignApplication has taken the UDP port. Without
    closing it, the port stayed bound until Home Assistant restarted, so even
    a corrected TTL failed with "port could not be bound"."""

    async def run():
        port = _free_port()
        client = BACnetClient(local_ip="127.0.0.1", local_port=port)
        with pytest.raises(ValueError):
            await client.connect(bbmd_address=f"127.0.0.1:{_free_port()}", bbmd_ttl=0)
        assert client._app is None

        # The same port must be usable again right away.
        retry = BACnetClient(local_ip="127.0.0.1", local_port=port)
        try:
            await retry.connect(bbmd_address=f"127.0.0.1:{_free_port()}", bbmd_ttl=60)
            return retry._app is not None
        finally:
            await retry.disconnect(graceful=False)

    assert asyncio.run(run()) is True


def test_write_property_returns_a_marker_string_without_sending_anything():
    """write_property() answers "-no property type-" for a property its
    vendor table doesn't know, before a request is built (service/object.py
    349, 354). The marker is a plain str, so a CharacterString value that
    happens to read the same can't be confused with it."""

    async def run():
        async with _device_and_client() as (_device, _point, client, address):
            raw = await client._app.write_property(
                Address(address), ObjectIdentifier("analog-value,1"), 5000, 1.0
            )
            ok = await client.write_property(
                device_address=address,
                object_type=2,
                instance=1,
                property_name="5000",
                value=1.0,
            )
            return raw, type(raw), ok

    raw, raw_type, ok = asyncio.run(run())
    assert raw == "-no property type-"
    assert raw_type is str
    assert ok is False, "a write that never left the host must not report success"


def test_trend_log_is_read_by_sequence_number_from_a_real_log_buffer():
    """The client builds ReadRange itself to keep firstSequenceNumber."""
    import datetime

    from bacpypes3.basetypes import DateTime, LogRecord, LogRecordLogDatum
    from bacpypes3.local.trendlog import TrendLogObject
    from bacpypes3.primitivedata import Date, Time

    day = datetime.date(2026, 10, 19)

    async def run():
        async with _device_and_client() as (device, _point, client, address):
            log = TrendLogObject(
                objectIdentifier=("trend-log", 1),
                objectName="TL1",
                enable=False,
                statusFlags=[False] * 4,
                eventState="normal",
            )
            device.add_object(log)
            # one APDU per answer, so the read has to go on asking
            device.device_object.segmentationSupported = "noSegmentation"
            for i in range(600):
                record = LogRecord(
                    timestamp=DateTime(
                        date=Date(day), time=Time((i // 60, i % 60, 0, 0))
                    ),
                    logDatum=LogRecordLogDatum(realValue=float(i)),
                )
                log._log_buffer.append(record)
            log.recordCount = 600
            log.totalRecordCount = 1000  # the oldest is number 401

            asked = []
            real_request = client._app.request

            def request(apdu):
                if spec := getattr(apdu, "range", None):
                    asked.append(spec._choice)
                return real_request(apdu)

            client._app.request = request

            async def values(start):
                records = await client.read_trend_log(
                    address, 1, start=start, count=500
                )
                return [r["value"] for r in records]

            assert await values(None) == [float(i) for i in range(100, 600)]
            assert set(asked) == {"bySequenceNumber"}
            assert len(asked) > 1  # it did not fit in one answer

            asked.clear()
            start = datetime.datetime(2026, 10, 19, 1, 0)
            assert await values(start) == [float(i) for i in range(60, 560)]
            assert asked[0] == "byTime"
            assert set(asked[1:]) == {"bySequenceNumber"}

    asyncio.run(run())
