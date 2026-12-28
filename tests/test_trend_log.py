"""bacnet.read_trend_log: Trend Log records via ReadRange (Reddit feedback).

Only records with a time and a value are returned; log-status, time-change,
failure and other bookkeeping records are left out at this layer.
"""

from __future__ import annotations

import asyncio

import pytest
from bacpypes3.apdu import AbortPDU, Error, RejectPDU
from bacpypes3.basetypes import (
    DateTime,
    LogRecord,
    LogRecordLogDatum,
    LogStatus,
)
from bacpypes3.primitivedata import Date, Time

from custom_components.bacnet.bacnet_client import BACnetClient

_ADDR = "192.168.1.80"


def _record(when, **datum):
    day, clock = when.split(" ")
    return LogRecord(
        timestamp=DateTime(date=Date(day), time=Time(clock)),
        logDatum=LogRecordLogDatum(**datum),
    )


class _App:
    """A device's log buffer: answers ReadRange like Clause 15.8 describes,
    with at most *per_answer* records at a time."""

    def __init__(self, records, per_answer=1000):
        self.records = records
        self.per_answer = per_answer
        self.ranges = []

    async def read_property(self, addr, oid, prop, array_index=None):
        assert prop == "recordCount"
        return len(self.records)

    async def read_range(self, addr, oid, prop, arr_index=None, range_params=None):
        self.ranges.append(range_params)
        kind, first, day, clock, count = range_params
        assert count > 0
        if kind == "p":
            found = self.records[first - 1 :]
        else:
            after = (*Date(day)[:3], *Time(clock))
            # from the first newer record on, in the order they were logged
            newer = [
                (*r.timestamp.date[:3], *r.timestamp.time) > after for r in self.records
            ]
            found = self.records[newer.index(True) :] if any(newer) else []
        return found[: min(count, self.per_answer)]


def _client(app):
    client = BACnetClient(local_ip="127.0.0.1", local_port=47850)
    client._app = app
    return client


def test_last_records_by_position_keep_only_values():
    app = _App(
        [
            _record("2026-10-19 10:00:00", realValue=21.5),
            _record("2026-10-19 10:05:00", logStatus=LogStatus([False, True, False])),
            _record("2026-10-19 10:10:00", booleanValue=True),
            _record("2026-10-19 10:15:00", timeChange=3.0),
            _record("2026-10-19 10:20:00", unsignedValue=3),
        ],
    )
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=None, count=100))
    assert records == [
        {"time": "2026-10-19T10:00:00", "value": 21.5},
        {"time": "2026-10-19T10:10:00", "value": True},
        {"time": "2026-10-19T10:20:00", "value": 3},
    ]
    assert app.ranges == [("p", 1, None, None, 5)]


def _five_minute_log(count):
    return [
        _record(f"2026-10-19 {m // 60:02d}:{m % 60:02d}:00", realValue=float(m))
        for m in range(0, count * 5, 5)
    ]


def test_last_records_that_do_not_fit_in_one_answer():
    """Only the first answer was returned: the others went missing unnoticed."""
    app = _App(_five_minute_log(50), per_answer=8)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=None, count=20))
    assert [r["value"] for r in records] == [float(m) for m in range(150, 250, 5)]
    assert [r[1] for r in app.ranges] == [31, 39, 47]


def test_records_from_a_start_time_that_do_not_fit_in_one_answer():
    import datetime

    app = _App(_five_minute_log(50), per_answer=8)
    start = datetime.datetime(2026, 10, 19, 1, 0)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))
    # 01:00 itself included: devices answer with records *newer* than asked
    assert [r["value"] for r in records] == [float(m) for m in range(60, 160, 5)]


@pytest.mark.parametrize("returned", [False, True])
@pytest.mark.parametrize(
    "failure",
    [AbortPDU(reason="no-response"), TimeoutError()],
    ids=["abort", "timeout"],
)
def test_no_answer_halfway_is_an_error_not_a_shorter_log(failure, returned):
    """BACpypes3 gives up on a silent device itself, with an AbortPDU."""
    import datetime

    from custom_components.bacnet.bacnet_client import BACnetPropertyError

    app = _App(_five_minute_log(50), per_answer=8)
    answer = app.read_range

    async def silent_after_one(*args, **kwargs):
        if app.ranges:
            if returned and isinstance(failure, AbortPDU):
                return failure
            raise failure
        return await answer(*args, **kwargs)

    app.read_range = silent_after_one
    for start in (None, datetime.datetime(2026, 10, 19)):
        app.ranges.clear()
        with pytest.raises(BACnetPropertyError, match="no answer|no-response"):
            asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))


@pytest.mark.parametrize("returned", [False, True])
@pytest.mark.parametrize(
    "refusal",
    [
        Error(service_choice=26, errorClass="property", errorCode="value-out-of-range"),
        RejectPDU(reason="parameter-out-of-range"),
    ],
    ids=["error", "reject"],
)
def test_an_error_for_nothing_newer_ends_the_log(refusal, returned):
    import datetime

    app = _App(_five_minute_log(3))
    answer = app.read_range

    async def refuses_empty(*args, **kwargs):
        if not (found := await answer(*args, **kwargs)):
            if returned:
                return refusal
            raise refusal
        return found

    app.read_range = refuses_empty
    start = datetime.datetime(2026, 10, 19)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))
    assert len(records) == 3


def test_a_device_repeating_its_answer_does_not_loop():
    import datetime

    app = _App(_five_minute_log(3))

    async def always_the_same(*args, range_params=None, **kwargs):
        app.ranges.append(range_params)
        return app.records

    app.read_range = always_the_same
    start = datetime.datetime(2026, 10, 19)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=100))
    assert len(app.ranges) == 2
    assert len(records) == 3


def test_records_after_the_clock_went_back_are_kept():
    """End of DST: the last record of an answer is older than the one before."""
    import datetime

    clocks = ["02:30", "02:45", "02:50", "02:00", "02:15", "02:55", "03:00"]
    log = [
        _record(f"2026-10-25 {clock}:00", realValue=float(i))
        for i, clock in enumerate(clocks)
    ]
    app = _App(log, per_answer=5)
    start = datetime.datetime(2026, 10, 25, 2, 30)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))
    assert sorted(r["value"] for r in records) == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def test_a_device_without_hundredths_is_read_on_from_the_next_second():
    import datetime

    log = _five_minute_log(20)
    for record in log:
        record.timestamp.time = Time((*record.timestamp.time[:3], 255))
    app = _App(log, per_answer=8)
    start = datetime.datetime(2026, 10, 19)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))
    assert len(records) == 20


def test_from_start_time_reads_by_time():
    import datetime

    app = _App([_record("2026-10-19 08:00:00", realValue=19.0)])
    records = asyncio.run(
        _client(app).read_trend_log(
            _ADDR, 4, start=datetime.datetime(2026, 10, 19, 7, 30), count=50
        )
    )
    assert records == [{"time": "2026-10-19T08:00:00", "value": 19.0}]
    assert app.ranges[0] == ("t", None, "2026-10-19", "07:29:59.99", 50)


def test_every_value_choice_bacpypes3_can_log_is_returned():
    """The choice names must match LogRecordLogDatum: "signedValue" and
    "enumValue" do not exist there, so a log of a binary, multi-state or
    integer object came back empty — as if the device logged nothing."""
    from bacpypes3.primitivedata import BitString

    app = _App(
        [
            _record("2026-10-19 10:00:00", enumeratedValue=1),
            _record("2026-10-19 10:05:00", integerValue=-3),
            _record("2026-10-19 10:10:00", bitstringValue=BitString([True, False])),
        ],
    )
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=None, count=100))
    assert records == [
        {"time": "2026-10-19T10:00:00", "value": 1},
        {"time": "2026-10-19T10:05:00", "value": -3},
        {"time": "2026-10-19T10:10:00", "value": [True, False]},
    ]


def test_an_unreliable_real_is_no_number():
    """NaN is how a device logs an unconnected input; it is not valid JSON and
    Home Assistant rejects it, exactly as for a present value."""
    app = _App([_record("2026-10-19 10:00:00", realValue=float("nan"))])
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=None, count=10))
    assert records == [{"time": "2026-10-19T10:00:00", "value": None}]


def test_an_any_value_record_is_skipped_not_returned_as_a_repr():
    """anyValue holds an undecoded Any; without the type of the logged
    property there is no value in it, only the object's repr."""
    from bacpypes3.constructeddata import Any
    from bacpypes3.primitivedata import Real

    app = _App(
        [
            _record("2026-10-19 10:00:00", anyValue=Any(Real(21.5))),
            _record("2026-10-19 10:05:00", realValue=22.0),
        ],
    )
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=None, count=10))
    assert records == [{"time": "2026-10-19T10:05:00", "value": 22.0}]
