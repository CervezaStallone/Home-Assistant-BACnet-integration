"""bacnet.read_trend_log: Trend Log records via ReadRange (Reddit feedback).

Only records with a time and a value are returned; log-status, time-change,
failure and other bookkeeping records are left out at this layer.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bacpypes3.apdu import AbortPDU, Error, ReadRangeACK, RejectPDU
from bacpypes3.basetypes import (
    DateTime,
    LogRecord,
    LogRecordLogDatum,
    LogStatus,
    ResultFlags,
)
from bacpypes3.constructeddata import SequenceOf
from bacpypes3.primitivedata import Date, Time

from custom_components.bacnet import bacnet_client as bc
from custom_components.bacnet.bacnet_client import BACnetClient, BACnetPropertyError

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

    device_info_cache = SimpleNamespace(get_device_info=AsyncMock(return_value=None))

    def __init__(self, records, per_answer=1000, first_sequence=1):
        self.records = records
        self.per_answer = per_answer
        self.first_sequence = first_sequence  # number of records[0]
        self.ranges = []

    async def read_property(self, addr, oid, prop, array_index=None):
        if prop == "recordCount":
            return len(self.records)
        assert prop == "totalRecordCount"
        return self._number(len(self.records) - 1)

    def _number(self, index):
        return (self.first_sequence - 1 + index) % 0xFFFFFFFF + 1

    async def request(self, apdu):
        spec = apdu.range
        if by_position := spec.byPosition:
            params = ("p", by_position.referenceIndex, None, None, by_position.count)
        elif by_sequence := spec.bySequenceNumber:
            number = by_sequence.referenceSequenceNumber
            params = ("s", number, None, None, by_sequence.count)
        else:
            when = spec.byTime.referenceTime
            day = bc._format_date(when.date)
            hour, minute, second, hundredth = when.time
            clock = f"{hour:02d}:{minute:02d}:{second:02d}.{hundredth:02d}"
            params = ("t", None, day, clock, spec.byTime.count)
        answer = await self.answer(params)
        if not isinstance(answer, tuple):
            return answer  # an error, abort or reject
        found, first = answer
        data = SequenceOf(LogRecord)(found)
        return ReadRangeACK(
            objectIdentifier=apdu.objectIdentifier,
            propertyIdentifier=apdu.propertyIdentifier,
            resultFlags=ResultFlags([]),
            itemCount=len(found),
            itemData=data,
            firstSequenceNumber=first,
        )

    async def answer(self, params):
        """(records, first sequence number) for one range."""
        self.ranges.append(params)
        kind, first, day, clock, count = params
        assert count > 0
        if kind == "p":
            start = first - 1
        elif kind == "s":
            start = (first - self.first_sequence) % 0xFFFFFFFF
        else:
            after = (*Date(day)[:3], *Time(clock))
            # from the first newer record on, in the order they were logged
            newer = [
                (*r.timestamp.date[:3], *r.timestamp.time) > after for r in self.records
            ]
            start = newer.index(True) if any(newer) else len(self.records)
        found = self.records[start:][: min(count, self.per_answer)]
        numbered = found and kind != "p"
        return found, self._number(start) if numbered else None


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
    assert app.ranges == [("s", 1, None, None, 5)]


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
    assert [r[:2] for r in app.ranges] == [("s", 31), ("s", 39), ("s", 47)]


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

    app = _App(_five_minute_log(50), per_answer=8)
    answer = app.answer

    async def silent_after_one(params):
        if app.ranges:
            if returned and isinstance(failure, AbortPDU):
                return failure
            raise failure
        return await answer(params)

    app.answer = silent_after_one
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
    answer = app.answer

    async def refuses_empty(params):
        if not (found := await answer(params))[0]:
            if returned:
                return refusal
            raise refusal
        return found

    app.answer = refuses_empty
    start = datetime.datetime(2026, 10, 19)
    records = asyncio.run(_client(app).read_trend_log(_ADDR, 4, start=start, count=20))
    assert len(records) == 3


def test_a_device_repeating_its_answer_does_not_loop():
    import datetime

    app = _App(_five_minute_log(3))

    async def always_the_same(params):
        app.ranges.append(params)
        return app.records, None

    app.answer = always_the_same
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


def _values(app, start=None, count=20):
    records = asyncio.run(
        _client(app).read_trend_log(_ADDR, 4, start=start, count=count)
    )
    return [r["value"] for r in records]


def _refusing_sequence_numbers(app, refusal):
    answer = app.answer

    async def no_sequence(params):
        if params[0] == "s":
            app.ranges.append(params)
            return refusal
        return await answer(params)

    app.answer = no_sequence


def test_a_full_buffer_that_moves_on_while_it_is_read_loses_nothing():
    """Positions shift when a new record pushes out the oldest; numbers don't."""
    log = _five_minute_log(60)
    app = _App(log[:50], per_answer=8)
    answer, newer = app.answer, iter(log[50:])

    async def logging_meanwhile(params):
        found = await answer(params)
        app.records = [*app.records[1:], next(newer)]
        app.first_sequence += 1
        return found

    app.answer = logging_meanwhile
    assert _values(app) == [float(m) for m in range(150, 250, 5)]


def test_oldest_record_gone_before_the_first_answer():
    """Asking for the whole buffer: it can move on right after the counts."""
    log = _five_minute_log(11)
    app = _App(log[:10])
    read = app.read_property

    async def moves_on_once(addr, oid, prop, array_index=None):
        result = await read(addr, oid, prop, array_index)
        if prop == "totalRecordCount" and app.first_sequence == 1:
            app.records, app.first_sequence = log[1:], 2
        return result

    app.read_property = moves_on_once
    assert _values(app, count=10) == [float(m) for m in range(5, 55, 5)]


def test_sequence_numbers_wrap():
    app = _App(_five_minute_log(10), per_answer=3, first_sequence=0xFFFFFFFF - 3)
    assert _values(app, count=8) == [float(m) for m in range(10, 50, 5)]
    assert [r[1] for r in app.ranges] == [0xFFFFFFFF - 1, 2, 5]


@pytest.mark.parametrize(
    "refusal",
    [
        Error(
            service_choice=26, errorClass="services", errorCode="datatype-not-supported"
        ),
        RejectPDU(reason="parameter-out-of-range"),
        ([], None),  # an empty answer
    ],
    ids=["error", "reject", "empty"],
)
def test_without_sequence_numbers_the_old_way_is_used(refusal):
    import datetime

    for start in (None, datetime.datetime(2026, 10, 19)):
        app = _App(_five_minute_log(30), per_answer=8)
        _refusing_sequence_numbers(app, refusal)
        first = 50 if start is None else 0
        expected = [float(m) for m in range(first, first + 100, 5)]
        assert _values(app, start=start) == expected


@pytest.mark.parametrize("broken", ["missing", "ignored"])
def test_an_answer_with_the_wrong_sequence_number_is_not_trusted(broken):
    app = _App(_five_minute_log(30), per_answer=8)
    answer = app.answer

    async def wrong(params):
        if params[0] != "s":
            return await answer(params)
        app.ranges.append(params)
        return app.records[:8], None if broken == "missing" else 1

    app.answer = wrong
    assert _values(app) == [float(m) for m in range(50, 150, 5)]


@pytest.mark.parametrize("total", [None, 0])
def test_without_a_total_record_count_positions_are_used(total):
    app = _App(_five_minute_log(30), per_answer=8)

    async def read(addr, oid, prop, array_index=None):
        return len(app.records) if prop == "recordCount" else total

    app.read_property = read
    assert _values(app) == [float(m) for m in range(50, 150, 5)]
    assert {r[0] for r in app.ranges} == {"p"}


def test_a_repeated_hour_that_does_not_fit_in_one_answer():
    """By time it can't be asked for; by sequence number it can."""
    import datetime

    clocks = ["02:30", "02:45", "02:50", "02:00", "02:15", "02:55", "03:00"]
    log = [
        _record(f"2026-10-25 {clock}:00", realValue=float(i))
        for i, clock in enumerate(clocks)
    ]
    app = _App(log, per_answer=3)
    start = datetime.datetime(2026, 10, 25, 2, 30)
    assert sorted(_values(app, start=start)) == [float(i) for i in range(7)]


@pytest.mark.parametrize(
    "failure",
    [AbortPDU(reason="no-response"), RejectPDU(reason="other")],
    ids=["abort", "reject"],
)
def test_a_device_that_fails_on_sequence_numbers_still_returns_the_log(failure):
    import datetime

    for start in (None, datetime.datetime(2026, 10, 19)):
        app = _App(_five_minute_log(30), per_answer=8)
        _refusing_sequence_numbers(app, failure)
        assert len(_values(app, start=start)) == 20


def test_an_unanswered_sequence_read_is_not_tried_twice():
    app = _App(_five_minute_log(30), per_answer=8)
    _refusing_sequence_numbers(app, AbortPDU(reason="no-response"))
    _values(app)
    assert [r[0] for r in app.ranges].count("s") == 1


def test_going_silent_after_a_sequence_answer_is_an_error():
    app = _App(_five_minute_log(30), per_answer=8)
    answer = app.answer

    async def silent_after_one(params):
        if app.ranges:
            return AbortPDU(reason="no-response")
        return await answer(params)

    app.answer = silent_after_one
    with pytest.raises(BACnetPropertyError, match="no-response"):
        _values(app)
