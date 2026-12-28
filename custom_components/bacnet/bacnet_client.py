"""
BACnet client module — isolates all BACpypes3 interaction.

Responsibilities:
- Network connection (local bind + optional Foreign Device Registration with BBMD)
- Device discovery via Who-Is / I-Am
- Object list and property reads (ReadProperty / ReadPropertyMultiple)
- Property writes with Priority Array support and Null/Relinquish
- COV subscription management
- Commandability/writability detection
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import errno
import hashlib
import ipaddress
import json
import logging
import math
import socket
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from bacpypes3.apdu import (
    ConfirmedRequestPDU,
    ErrorPDU,
    ErrorRejectAbortNack,
    GetEventInformationRequest,
    ReadRangeACK,
    ReadRangeRequest,
    RejectPDU,
    SubscribeCOVPropertyRequest,
    SubscribeCOVRequest,
)
from bacpypes3.basetypes import (
    CalendarEntry,
    ChannelValue,
    DailySchedule,
    DateRange,
    DateTime,
    DateTimePattern,
    ErrorType,
    PropertyIdentifier,
    Range,
    RangeByPosition,
    RangeBySequenceNumber,
    RangeByTime,
    SpecialEvent,
    SpecialEventPeriod,
    TimeValue,
    WeekNDay,
    XYColor,
)
from bacpypes3.constructeddata import AnyAtomic, ArrayOf
from bacpypes3.ipv4.app import ForeignApplication, NormalApplication
from bacpypes3.local.device import DeviceObject
from bacpypes3.pdu import Address, IPv4Address
from bacpypes3.primitivedata import (
    Boolean,
    CharacterString,
    Date,
    DatePattern,
    Double,
    Enumerated,
    Integer,
    Null,
    ObjectIdentifier,
    ObjectType,
    Real,
    Time,
    TimePattern,
    Unsigned,
)
from bacpypes3.service.cov import SubscriptionContextManager
from bacpypes3.vendor import get_vendor_info

from .const import (
    DEFAULT_WRITE_PRIORITY,
    MAX_CONCURRENT_REQUESTS,
    MAX_OUTSTANDING_REQUESTS,
    OBJECT_TYPE_ACCUMULATOR,
    OBJECT_TYPE_ANALOG_INPUT,
    OBJECT_TYPE_ANALOG_OUTPUT,
    OBJECT_TYPE_ANALOG_VALUE,
    OBJECT_TYPE_BINARY_INPUT,
    OBJECT_TYPE_BINARY_LIGHTING_OUTPUT,
    OBJECT_TYPE_BINARY_OUTPUT,
    OBJECT_TYPE_BINARY_VALUE,
    OBJECT_TYPE_CHANNEL,
    OBJECT_TYPE_COLOR,
    OBJECT_TYPE_COLOR_TEMPERATURE,
    OBJECT_TYPE_COMMAND,
    OBJECT_TYPE_INTEGER_VALUE,
    OBJECT_TYPE_LARGE_ANALOG_VALUE,
    OBJECT_TYPE_LIGHTING_OUTPUT,
    OBJECT_TYPE_LOOP,
    OBJECT_TYPE_MULTI_STATE_INPUT,
    OBJECT_TYPE_MULTI_STATE_OUTPUT,
    OBJECT_TYPE_MULTI_STATE_VALUE,
    OBJECT_TYPE_NAMES,
    OBJECT_TYPE_POSITIVE_INTEGER_VALUE,
    OBJECT_TYPE_PULSE_CONVERTER,
    OBJECT_TYPE_SCHEDULE,
    OBJECT_TYPE_STAGING,
    OBJECT_TYPE_TIMER,
    OBJECT_TYPE_TREND_LOG,
    RPM_MAX_OBJECTS,
)
from .helpers import mask_address as _mask_address

_LOGGER = logging.getLogger(__name__)


def _throttle_requests(app: Any, limit: int, reserved: int = 0) -> None:
    """Let at most *limit* confirmed requests per device be in flight on *app*.

    BACpypes3 hands out 256 invoke IDs per device and, when all are in use,
    searches for a free one forever: Home Assistant froze at 100% CPU when
    hundreds of COV renewals came due at once on a slow device (issue #12).
    Replacing app.request also covers the requests BACpypes3 sends itself.
    COV subscriptions and renewals leave *reserved* slots free: on a
    switched-off device every renewal waits out its timeout, and a poll
    waited minutes behind hundreds of them.
    Requests over the limit wait in order; cancelling one is passed on.
    Sets ``app.fail_queued_requests(error)`` for disconnect().
    """
    send = app.request
    in_flight: dict[Any, list[int]] = {}  # dest -> [all, subscriptions]
    # dest -> (other requests, subscriptions) waiting for a slot
    waiting: dict[Any, tuple[deque, deque]] = {}

    def has_room(dest: Any, subscription: bool) -> bool:
        total, subscriptions = in_flight.get(dest, (0, 0))
        return total < limit and (not subscription or subscriptions < limit - reserved)

    def forward(apdu: Any, dest: Any, subscription: bool) -> asyncio.Future:
        counts = in_flight.setdefault(dest, [0, 0])
        counts[0] += 1
        counts[1] += subscription
        future = send(apdu)
        future.add_done_callback(lambda _f: finished(dest, subscription))
        return future

    def finished(dest: Any, subscription: bool) -> None:
        counts = in_flight[dest]
        counts[0] -= 1
        counts[1] -= subscription
        queues = waiting.get(dest)
        if queues is not None:
            # Renewals are sent 2 s before the subscription expires: they go
            # first within their share, other requests keep their reserve.
            for is_subscription in (True, False):
                queue = queues[is_subscription]
                while queue and has_room(dest, is_subscription):
                    apdu, outer = queue.popleft()
                    if outer.done():  # cancelled while waiting
                        continue
                    _chain(forward(apdu, dest, is_subscription), outer)
            if not queues[0] and not queues[1]:
                del waiting[dest]
        if not counts[0]:
            del in_flight[dest]

    def request(apdu: Any) -> asyncio.Future:
        if not isinstance(apdu, ConfirmedRequestPDU):
            return send(apdu)
        dest = apdu.pduDestination
        # A cancellation has no lifetime: it must not wait behind renewals,
        # or unsubscribe gives up and abandons the subscription (#29).
        subscription = (
            isinstance(apdu, (SubscribeCOVRequest, SubscribeCOVPropertyRequest))
            and apdu.lifetime is not None
        )
        if has_room(dest, subscription):
            return forward(apdu, dest, subscription)
        outer = asyncio.get_running_loop().create_future()
        queues = waiting.setdefault(dest, (deque(), deque()))
        queues[subscription].append((apdu, outer))
        return outer

    def fail_queued_requests(error: Exception) -> None:
        for queues in waiting.values():
            for queue in queues:
                for _apdu, outer in queue:
                    if not outer.done():
                        outer.set_exception(error)
                queue.clear()

    app.request = request
    app.fail_queued_requests = fail_queued_requests


def _chain(inner: asyncio.Future, outer: asyncio.Future) -> None:
    """Copy *inner*'s outcome to *outer*; cancelling *outer* cancels *inner*."""

    def copy(_f: asyncio.Future) -> None:
        if outer.done():
            return
        if inner.cancelled():
            outer.cancel()
        elif inner.exception() is not None:
            outer.set_exception(inner.exception())
        else:
            outer.set_result(inner.result())

    inner.add_done_callback(copy)
    outer.add_done_callback(lambda _f: inner.cancel() if outer.cancelled() else None)


# BACnet object types we support importing as HA entities. Same set as
# OBJECT_TYPE_NAMES: every standard object with a point-like Present_Value.
SUPPORTED_OBJECT_TYPES: set[int] = set(OBJECT_TYPE_NAMES)

# Object types that are inherently commandable (have a Priority Array)
COMMANDABLE_TYPES: set[int] = {
    OBJECT_TYPE_ANALOG_OUTPUT,
    OBJECT_TYPE_BINARY_OUTPUT,
    OBJECT_TYPE_MULTI_STATE_OUTPUT,
    # 135-2024 §12.54.4: Lighting Output Present_Value is commandable.
    OBJECT_TYPE_LIGHTING_OUTPUT,
    # 135-2024 §12.55.4: enumerated off/on, same priority-array control
    # as Binary Output.
    OBJECT_TYPE_BINARY_LIGHTING_OUTPUT,
}

# Object types that *may* be writable (Values can optionally be commandable)
POTENTIALLY_WRITABLE_TYPES: set[int] = {
    OBJECT_TYPE_ANALOG_VALUE,
    OBJECT_TYPE_BINARY_VALUE,
    OBJECT_TYPE_MULTI_STATE_VALUE,
    OBJECT_TYPE_INTEGER_VALUE,
    OBJECT_TYPE_LARGE_ANALOG_VALUE,
    OBJECT_TYPE_POSITIVE_INTEGER_VALUE,
}

# Real/Double/integer values that publish Units and min/max, besides the
# analog objects handled above.
_NUMERIC_VALUE_TYPES: set[int] = {
    OBJECT_TYPE_INTEGER_VALUE,
    OBJECT_TYPE_LARGE_ANALOG_VALUE,
    OBJECT_TYPE_POSITIVE_INTEGER_VALUE,
    OBJECT_TYPE_STAGING,
}
_UNITS_TYPES: set[int] = _NUMERIC_VALUE_TYPES | {
    OBJECT_TYPE_ACCUMULATOR,
    OBJECT_TYPE_PULSE_CONVERTER,
}

ANALOG_TYPES: set[int] = {
    OBJECT_TYPE_ANALOG_INPUT,
    OBJECT_TYPE_ANALOG_OUTPUT,
    OBJECT_TYPE_ANALOG_VALUE,
}
MULTI_STATE_TYPES: set[int] = {
    OBJECT_TYPE_MULTI_STATE_INPUT,
    OBJECT_TYPE_MULTI_STATE_OUTPUT,
    OBJECT_TYPE_MULTI_STATE_VALUE,
}

# Metadata RPM carries up to 8 properties per object (incl. priorityArray
# and stateText lists), so it starts with far fewer objects per request.
RPM_METADATA_MAX_OBJECTS = 5

# Rejection reasons meaning "this device has no ReadPropertyMultiple at all".
# Any other rejection (segmentation-not-supported, buffer-overflow, …) is
# treated as "request too large" and answered by shrinking the chunk size.
_RPM_UNSUPPORTED_REASONS = {
    "unrecognized-service",
    "optional-functionality-not-supported",
    "service-request-denied",
}

# ---------------------------------------------------------------------------
# Schedule object <-> plain JSON data (issue #52)
# ---------------------------------------------------------------------------


class _CovRenewalFailed(Exception):
    """A COV subscription renewal failed, so the device dropped it."""


def _watch_renewals(scm: SubscriptionContextManager) -> asyncio.Event:
    """Return an event that is set when a renewal of *scm* fails.

    BACpypes3 renews a subscription in a task nobody awaits: a failed renewal
    only logged "Task exception was never retrieved" while the subscription
    expired on the device and the reader kept waiting forever (issue #12).
    Must be called before entering *scm*: the first renewal is scheduled then.
    The error is kept in the event's ``error`` attribute. Set its ``closed``
    attribute when the subscription ends: a renewal still in flight then
    schedules the next one after the unsubscribe, which would renew forever.
    """
    failed = asyncio.Event()
    failed.error = None
    failed.closed = False
    create = scm.create_refresh_task

    def check(task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is None or failed.is_set():
            return
        failed.error = task.exception()
        failed.set()

    def create_refresh_task() -> None:
        if failed.closed:
            return
        create()
        scm.refresh_subscription_task.add_done_callback(check)

    scm.create_refresh_task = create_refresh_task
    return failed


def _stop_renewals(scm: SubscriptionContextManager, failed: asyncio.Event) -> None:
    """Stop renewing *scm*; a renewal in flight would subscribe it again.

    Called before leaving ``async with scm``: __aexit__ sends the cancel, and
    a renewal still queued in the request throttle went out after it (#29).
    """
    failed.closed = True
    if scm.refresh_subscription_task is not None:
        scm.refresh_subscription_task.cancel()


class ScheduleError(Exception):
    """A Schedule object could not be read, or a write to it failed."""


class BACnetPropertyError(Exception):
    """The device returned an error for a property read, or didn't answer."""


# The choices of BACpypes3's LogRecordLogDatum that carry a logged value. The
# names must match that class (bacpypes3/basetypes.py): a name it does not have
# is never found, so those records are silently dropped. Its other choices —
# logStatus, nullValue, failure, timeChange — are bookkeeping, not data points.
# anyValue is left out on purpose: it holds an undecoded Any, whose type only
# the logged property knows, so there is no value to give without that.
_TREND_VALUE_CHOICES = (
    "realValue",
    "unsignedValue",
    "integerValue",
    "booleanValue",
    "enumeratedValue",
    "bitstringValue",
)


def _trend_record(record: Any) -> dict[str, Any] | None:
    """{"time", "value"} for a Trend Log record holding a value, else None."""
    datum = record.logDatum
    choice = next(
        (c for c in _TREND_VALUE_CHOICES if getattr(datum, c, None) is not None), None
    )
    if choice is None:
        return None
    year, month, day, _ = record.timestamp.date
    hour, minute, second, _ = record.timestamp.time
    if 255 in (year, month, day, hour, minute, second):
        return None  # wildcard timestamp: not a point in time
    # _coerce_value knows each of these types: it turns a bit string into a
    # list of booleans (int() would raise) and maps a non-finite Real to None,
    # as it does for a present value.
    value = BACnetClient._coerce_value(getattr(datum, choice))
    if isinstance(value, float):
        value = float(f"{value:.7g}")  # strip float32 noise
    return {
        "time": f"{year + 1900:04d}-{month:02d}-{day:02d}"
        f"T{hour:02d}:{minute:02d}:{second:02d}",
        "value": value,
    }


# What BACpypes3 answers instead of a value when its vendor table has no class
# for the object type, or no type for the property (service/object.py 152, 159,
# 349, 354, 1252, 1259). A write returns it before a request is even built, so
# nothing reaches the device; a read returns it after the device answered, so it
# would land in our data as if it were the value. Both are failures.
_NO_TYPE_MARKERS = frozenset({"-no object class-", "-no property type-"})


def _is_unknown_property(err: ErrorRejectAbortNack) -> bool:
    """Whether the device answered that the object lacks this property."""
    return isinstance(err, ErrorPDU) and str(err.reason) == "unknown-property"


def _library_has_no_type(result: Any) -> bool:
    """Whether *result* is BACpypes3's "I have no type for this" answer.

    The marker is a plain ``str``; a real character-string property comes back
    as ``CharacterString``, which is a ``str`` subclass but not ``str`` itself,
    so a device whose description happens to read "-no object class-" is not
    mistaken for a failure.
    """
    return type(result) is str and result in _NO_TYPE_MARKERS


def _property_to_json(value: Any) -> Any:
    """Convert any BACpypes3 property value to plain JSON data.

    Enumerations become their name ("high-limit"), object identifiers
    "analog-input,1", dates/times their text, sequences a dict of their
    fields and lists/arrays a list.
    """
    if isinstance(value, AnyAtomic):
        value = value.get_value()
    if value is None or isinstance(value, Null):
        return None
    if isinstance(value, Boolean | bool):
        return bool(value)
    if isinstance(value, Enumerated):
        return str(value)
    if isinstance(value, ObjectIdentifier):
        return str(value)
    if isinstance(value, Real | Double | float):
        return float(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, CharacterString | str | Date | Time):
        return str(value)
    if isinstance(value, list | tuple):
        return [_property_to_json(item) for item in value]
    order = getattr(value, "_order", None)
    if order:
        return {
            key: _property_to_json(getattr(value, key))
            for key in order
            if getattr(value, key, None) is not None
        }
    return str(value)


WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

# Primitive types a Schedule value may have, by BACnet name. A Schedule uses
# one of them for all its values (ASHRAE 135 Clause 12.24).
_ATOMIC_TYPES: dict[str, type] = {
    "boolean": Boolean,
    "real": Real,
    "double": Double,
    "unsigned": Unsigned,
    "integer": Integer,
    "enumerated": Enumerated,
    "character-string": CharacterString,
}
# Bounds on what one read_schedule() call may cost: the device decides how
# many calendars its exceptions refer to, so that fan-out is capped.
_SCHEDULE_MAX_CALENDARS = 32
_SCHEDULE_READ_TIMEOUT = 60.0
# A write in flight when the client reconnects is never answered (#83).
# Longer than BACpypes3's own retries (3 s x 4 sends), so a write the device
# answers late is not reported as failed.
_WRITE_TIMEOUT = 15.0
# How long a COV cancel waits for BACpypes3 to tell the device before the
# reader task is cancelled outright (#29). A device that is gone costs this
# much per subscription, so callers cancel their subscriptions together.
_COV_CANCEL_TIMEOUT = 10.0
_SCHEDULE_PROPERTIES = (
    "presentValue",
    "scheduleDefault",
    "effectivePeriod",
    "weeklySchedule",
    "exceptionSchedule",
    "listOfObjectPropertyReferences",
    "priorityForWriting",
    "outOfService",
)


def _wild(number: int) -> int | None:
    """BACnet wildcard (255, "any") -> None."""
    return None if number == 255 else int(number)


def _unwild(number: int | None) -> int:
    return 255 if number is None else int(number)


def _date_to_json(date: Date) -> dict[str, int | None]:
    """BACnet Date -> dict; None = any.

    Numbers stay raw BACnet so nothing is lost: month 13/14 = odd/even
    months, day 32 = last day of month, 33/34 = odd/even days, weekday
    1 = Monday … 7 = Sunday.
    """
    year, month, day, weekday = date
    return {
        "year": None if year == 255 else year + 1900,
        "month": _wild(month),
        "day": _wild(day),
        "weekday": _wild(weekday),
    }


def _date_from_json(data: Any) -> Date:
    """Dict as built by _date_to_json(), or an ISO "YYYY-MM-DD" date."""
    if isinstance(data, str):
        data = datetime.date.fromisoformat(data)
    if isinstance(data, datetime.date):  # YAML parses an unquoted date itself
        return Date((data.year - 1900, data.month, data.day, data.isoweekday()))
    year = data.get("year")
    return Date(
        (
            255 if year is None else int(year) - 1900,
            _unwild(data.get("month")),
            _unwild(data.get("day")),
            _unwild(data.get("weekday")),
        )
    )


def _time_to_json(time: Time) -> str:
    """BACnet Time -> "HH:MM:SS" (".hh" hundredths only if set, "*" = any)."""
    hour, minute, second, hundredths = (
        "*" if part == 255 else f"{part:02d}" for part in time
    )
    text = f"{hour}:{minute}:{second}"
    return text if hundredths == "00" else f"{text}.{hundredths}"


def _time_from_json(data: Any) -> Time:
    """ "HH:MM[:SS[.hh]]" with "*" wildcards -> BACnet Time."""
    if isinstance(data, int):
        # YAML 1.1 reads an unquoted 22:00:00 as the sexagesimal int 79200,
        # and an unquoted 22:00 as 1320. Such a value has no leading zero, so
        # HH:MM:SS is at least 3600 and HH:MM is below it.
        if data < 3600:
            return Time((*divmod(data, 60), 0, 0))
        minutes, second = divmod(data, 60)
        return Time((*divmod(minutes, 60), second, 0))
    main, _, hundredths = str(data).strip().partition(".")
    parts = [*main.split(":"), "0", "0"][:3]
    parts.append("*" if hundredths == "*" else (hundredths + "00")[:2])
    return Time(tuple(255 if part == "*" else int(part) for part in parts))


def _whole_number(value: Any) -> int:
    """Integer or Unsigned write. int(37.5) would store 37.

    An int is returned as it is. float() rounds an int past 2**53, and that
    rounded value would be written and reported as a success.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{value!r} is not a whole number") from exc
    if not math.isfinite(number) or not number.is_integer():
        raise ValueError(f"{value!r} is not a whole number")
    return int(number)


def _format_date(date: Date | DatePattern) -> str:
    """Date without the weekday that str(Date) appends.

    str(Date) is ``2026-12-13 sun``. Unspecified fields (255) stay ``*``.
    """
    year, month, day, _day_of_week = date

    def part(number: int, width: int) -> str:
        if number == 255:
            return "*"
        return f"{int(number):0{width}d}"

    year_text = "*" if year == 255 else f"{int(year) + 1900:04d}"
    return f"{year_text}-{part(month, 2)}-{part(day, 2)}"


def _format_time(time: Time | TimePattern) -> str:
    """Time as ``HH:MM:SS.hh``. Unspecified fields (255) stay ``*``."""
    hour, minute, second, hundredth = time

    def part(number: int) -> str:
        return "*" if number == 255 else f"{int(number):02d}"

    return f"{part(hour)}:{part(minute)}:{part(second)}.{part(hundredth)}"


def _log_reference(value: DateTime) -> tuple[str, str] | None:
    """A log timestamp as ReadRange reference time; None with wildcards."""
    hour, minute, second, hundredth = value.time
    if 255 in (*tuple(value.date)[:3], hour, minute, second):
        return None
    # Without hundredths: on from the next second.
    clock = f"{hour:02d}:{minute:02d}:{second:02d}.{min(hundredth, 99):02d}"
    return _format_date(value.date), clock


def _log_sequence(number: int, offset: int) -> int:
    """Log records are numbered from 1 to 2^32 - 1, then from 1 again."""
    return (number - 1 + offset) % 0xFFFFFFFF + 1


def _format_datetime(value: DateTime | DateTimePattern) -> str:
    """Date and time without the weekday that str(Date) appends.

    DateTimePattern is not a DateTime subclass, so both are handled here.
    """
    return f"{_format_date(value.date)}T{_format_time(value.time)}"


def _atomic_unwrap(value: Any) -> Any:
    """Unwrap AnyAtomic; Null and missing both become None."""
    if isinstance(value, AnyAtomic):
        value = value.get_value()
    return None if isinstance(value, Null) else value


def _atomic_to_json(value: Any) -> Any:
    value = _atomic_unwrap(value)
    if value is None:
        return None
    if isinstance(value, Boolean):
        return bool(value)
    if isinstance(value, Real) and not isinstance(value, Double):
        # float32: drop the float64 conversion noise (21.100000381…). Double is
        # a Real subclass in BACpypes3, but holds all the digits it shows.
        return float(f"{float(value):.7g}")
    if isinstance(value, float):
        return float(value)
    if isinstance(value, int):
        return int(value)
    return str(value)


def _atomic_from_json(value: Any, value_class: type | None) -> Any:
    """Plain value -> BACnet primitive of *value_class* (None -> Null).

    Without a known class (a schedule holding only Nulls) the type is
    guessed from the Python type.
    """
    if value is None:
        return Null(())
    if value_class is None:
        if isinstance(value, bool):
            value_class = Boolean
        elif isinstance(value, float):
            value_class = Real
        elif isinstance(value, int):
            value_class = Unsigned if value >= 0 else Integer
        else:
            value_class = CharacterString
    if value_class in (Unsigned, Integer, Enumerated):
        if float(value) != int(value):
            raise ValueError(f"{value!r} is not a whole number")
        value = int(value)
    return value_class(value)


def _time_values_to_json(time_values: Any) -> list[dict[str, Any]]:
    return [
        {"time": _time_to_json(tv.time), "value": _atomic_to_json(tv.value)}
        for tv in time_values or []
    ]


def _time_values_from_json(items: Any, value_class: type | None) -> list[TimeValue]:
    return [
        TimeValue(
            time=_time_from_json(item["time"]),
            value=_atomic_from_json(item.get("value"), value_class),
        )
        for item in items or []
    ]


def _date_range_to_json(date_range: DateRange) -> dict[str, Any]:
    return {
        "start": _date_to_json(date_range.startDate),
        "end": _date_to_json(date_range.endDate),
    }


def _date_range_from_json(data: Any) -> DateRange:
    return DateRange(
        startDate=_date_from_json(data["start"]), endDate=_date_from_json(data["end"])
    )


def _calendar_entry_to_json(entry: CalendarEntry) -> dict[str, Any]:
    if entry.date is not None:
        return {"date": _date_to_json(entry.date)}
    if entry.dateRange is not None:
        return {"date_range": _date_range_to_json(entry.dateRange)}
    # BACpypes3 spells this choice "weeknday" (CalendarEntry._elements);
    # entry.weekNDay raises AttributeError, which crashed the whole read.
    month, week, weekday = bytes(entry.weeknday)
    return {
        "week_n_day": {
            "month": _wild(month),
            "week_of_month": _wild(week),
            "weekday": _wild(weekday),
        }
    }


def _calendar_entry_from_json(data: Any) -> CalendarEntry:
    if "date" in data:
        return CalendarEntry(date=_date_from_json(data["date"]))
    if "date_range" in data:
        return CalendarEntry(dateRange=_date_range_from_json(data["date_range"]))
    wnd = data["week_n_day"]
    return CalendarEntry(
        weeknday=WeekNDay(
            bytes(
                _unwild(wnd.get(key)) for key in ("month", "week_of_month", "weekday")
            )
        )
    )


def _special_event_to_json(event: SpecialEvent) -> dict[str, Any]:
    period = event.period
    return {
        "period": (
            {"calendar_reference": int(period.calendarReference[1])}
            if period.calendarReference is not None
            else _calendar_entry_to_json(period.calendarEntry)
        ),
        "priority": int(event.eventPriority),
        "time_values": _time_values_to_json(event.listOfTimeValues),
    }


def _special_event_from_json(data: Any, value_class: type | None) -> SpecialEvent:
    period = data["period"]
    return SpecialEvent(
        period=(
            SpecialEventPeriod(
                calendarReference=ObjectIdentifier(
                    ("calendar", int(period["calendar_reference"]))
                )
            )
            if "calendar_reference" in period
            else SpecialEventPeriod(calendarEntry=_calendar_entry_from_json(period))
        ),
        listOfTimeValues=_time_values_from_json(data.get("time_values"), value_class),
        eventPriority=int(data.get("priority", 16)),
    )


def _schedule_value_class(*sources: Any) -> type | None:
    """First non-Null value's BACnet type among defaults / time values."""
    for source in sources:
        value = _atomic_unwrap(source)
        if value is not None:
            return type(value)
    return None


# Type alias for the application — either Normal or Foreign
_AppType = NormalApplication | ForeignApplication


class _PropertyCOVSubscriptionContextManager(SubscriptionContextManager):
    """SubscriptionContextManager variant that sends SubscribeCOVProperty.

    BACpypes3's own change_of_value() helper (used by subscribe_cov() below)
    hardcodes plain SubscribeCOVRequest, which per ASHRAE 135 only reports
    presentValue/statusFlags. SubscribeCOVProperty (135-2012 Addendum ar)
    lets a subscriber ask for live notifications on any single property —
    e.g. units or description — instead of relying on a periodic re-read
    (issue #26). BACpypes3 defines the SubscribeCOVPropertyRequest APDU but
    never builds or sends one; this subclass overrides only
    refresh_subscription() and __aexit__() (the two methods that build the
    wire request) so it reuses the base class's renewal timer, queue, and
    _cov_contexts bookkeeping unchanged. Notification routing
    (do_ConfirmedCOVNotificationRequest / do_UnconfirmedCOVNotificationRequest
    in bacpypes3.service.cov) is generic — keyed by
    (address, subscriber_process_identifier) — so it works for this
    subscription type without any further changes there.

    monitoredPropertyIdentifier must be passed as a raw string (e.g.
    "units"), NOT wrapped in a PropertyReference instance — bacpypes3's
    Sequence field machinery constructs the PropertyReference itself and
    raises TypeError if handed an already-built one.

    Not all devices implement this addendum; a rejected request raises
    ErrorRejectAbortNack like any other, so the caller
    (BACnetClient.subscribe_cov_property below) can fall back to the
    existing poll-cycle/COV-triggered ReadProperty check.
    """

    def __init__(self, *args, monitored_property_identifier: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.monitored_property_identifier = monitored_property_identifier

    async def refresh_subscription(self) -> None:
        request = SubscribeCOVPropertyRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            issueConfirmedNotifications=self.issue_confirmed_notifications,
            lifetime=self.lifetime,
            monitoredPropertyIdentifier=self.monitored_property_identifier,
            destination=self.address,
        )

        response = await self.app.request(request)
        if isinstance(response, ErrorRejectAbortNack):
            raise response

        if self.lifetime == 0:
            return

        loop = asyncio.get_event_loop()
        self.refresh_subscription_handle = loop.call_later(
            max(1.0, self.lifetime - 2.0), self.create_refresh_task
        )

    async def __aexit__(self, *exc_details) -> None:
        if self.refresh_subscription_handle:
            self.refresh_subscription_handle.cancel()
        del self.app._cov_contexts[(self.address, self.subscriber_process_identifier)]

        if exc_details != (None, None, None):
            return

        cancel_request = SubscribeCOVPropertyRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            monitoredPropertyIdentifier=self.monitored_property_identifier,
            destination=self.address,
        )
        response = await self.app.request(cancel_request)
        if isinstance(response, ErrorRejectAbortNack):
            _LOGGER.debug(
                "COV-Property cancel rejected for %s (device may have already "
                "expired the subscription): %s",
                self.monitored_object_identifier,
                response,
            )


class BACnetClient:
    """Wrapper around BACpypes3 providing a clean async API for HA.

    Usage:
        client = BACnetClient(local_ip="192.168.1.100", local_port=47808)
        await client.connect()                       # NormalApplication
        await client.connect(bbmd_address="x.x.x.x") # ForeignApplication
        devices = await client.discover_devices(timeout=5)
        objects = await client.read_object_list(device_address, device_id)
        value = await client.read_property(address, obj_type, instance, prop_id)
        await client.write_property(address, obj_type, instance, prop_id, value, priority=8, commandable=True)
        await client.disconnect()
    """

    def __init__(
        self,
        local_ip: str = "",
        local_port: int = 47808,
        device_instance: int | None = None,
        interface: str | None = None,
    ) -> None:
        self._local_ip = local_ip
        self._local_port = local_port
        # "ip/prefix" of the host interface (helpers.async_local_interface),
        # used to find the subnet broadcast when local_ip has no prefix.
        self._interface = interface
        # Use caller-supplied instance or derive one from the port.
        # Range 3900000–4194302 is the high end of the BACnet instance space —
        # unlikely to collide with real building automation devices.
        self._device_instance = (
            device_instance
            if device_instance is not None
            else self._derive_device_instance(local_ip, local_port)
        )
        self._app: _AppType | None = None
        # Bumped on every disconnect(): COV tasks die with the connection, and
        # this client is shared by every entry on the port. Coordinators compare
        # it to the value at their last subscribe to know they must resubscribe,
        # also when another entry triggered the reconnect (issue #12).
        self.connection_generation: int = 0
        self._cov_tasks: dict[str, asyncio.Task] = {}
        self._cov_property_tasks: dict[str, asyncio.Task] = {}
        # Signals a reader task to exit its `async with scm:` block normally
        # (rather than via task.cancel()) so BACpypes3's __aexit__() actually
        # sends the remote COV-cancellation request (issue #29).
        self._cov_stop_events: dict[str, asyncio.Event] = {}
        self._cov_property_stop_events: dict[str, asyncio.Event] = {}
        # Per-device RPM support cache: True = supported (or untested), False = rejected
        self._rpm_supported: dict[str, bool] = {}
        # Per-device GetEventInformation support, same convention, and the
        # timeouts in a row (a device that silently drops it is given up).
        self._event_info_supported: dict[str, bool] = {}
        self._event_info_timeouts: dict[str, int] = {}
        # Per-device RPM chunk size (objects per request), shrunk on
        # size-related aborts.
        self._rpm_chunk_size: dict[str, int] = {}
        self._rpm_metadata_chunk_size: dict[str, int] = {}
        # Last successful connect() parameters — used by reconnect() to
        # re-register with the BBMD after a network outage (issue #18).
        # BBMD foreign device registration has a TTL (default 900s); once it
        # expires during an outage, the BBMD stops forwarding packets to us
        # until we re-register with the same parameters.
        self._last_bbmd_address: str | None = None
        self._last_bbmd_ttl: int = 900

    @property
    def local_port(self) -> int:
        """The local UDP port this client binds to."""
        return self._local_port

    @staticmethod
    def _derive_device_instance(local_ip: str, local_port: int) -> int:
        """Derive a stable, unique device instance from the local address.

        Uses SHA-256 (not Python's hash()) so the result is identical across
        every process restart — Python's built-in hash() is randomised by
        PYTHONHASHSEED and changes every time HA restarts.

        Maps into 3900000–4194302, the high end of the BACnet instance space
        that is unlikely to be used by real building automation devices.
        """
        seed = f"{local_ip}:{local_port}".encode()
        digest = hashlib.sha256(seed).digest()
        raw = int.from_bytes(digest[:4], "big")
        return 3900000 + (raw % 294303)  # 3900000–4194302

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def _build_app_args(self) -> tuple[DeviceObject, IPv4Address]:
        """Prepare IPv4Address and device object for app construction."""
        local_ip = self._local_ip
        if (
            local_ip
            and "/" not in local_ip
            and self._interface
            and self._interface.split("/")[0] == local_ip
        ):
            # Without a prefix BACpypes3 assumes /32 and has no broadcast.
            local_ip = self._interface
        if local_ip:
            local_addr = IPv4Address(f"{local_ip}:{self._local_port}")
        else:
            local_addr = IPv4Address(f"0.0.0.0:{self._local_port}")

        device_object = DeviceObject(
            objectIdentifier=("device", self._device_instance),
            objectName="HomeAssistant-BACnet",
            vendorIdentifier=0,
            maxApduLengthAccepted=1476,
            maxSegmentsAccepted=64,
            segmentationSupported="segmented-both",
        )
        return device_object, local_addr

    async def connect(
        self,
        bbmd_address: str | None = None,
        bbmd_ttl: int = 900,
    ) -> None:
        """Create the BACpypes3 application and bind to the network.

        BACpypes3 uses asyncio UDP transport internally, so the application
        constructor MUST be called from an async context with a running
        event loop.

        If bbmd_address is provided, a ForeignApplication is created and
        registered with the BBMD automatically.  Otherwise a
        NormalApplication is created for local-subnet communication.

        Args:
            bbmd_address: IP:port of the BBMD for cross-subnet communication.
                          If None, no BBMD registration is performed.
            bbmd_ttl: Time-to-live for foreign device registration (seconds).
        """
        device_object, local_addr = self._build_app_args()

        # Persist connect parameters so reconnect() can re-register with the
        # BBMD using identical settings after an outage (issue #18).
        self._last_bbmd_address = bbmd_address
        self._last_bbmd_ttl = bbmd_ttl

        await self._wait_for_free_port(local_addr.addrTuple)

        if bbmd_address:
            _LOGGER.debug(
                "Creating Foreign BACnet application on %s (BBMD=%s)",
                local_addr,
                _mask_address(bbmd_address),
            )
            self._app = ForeignApplication(device_object, local_addr)
            try:
                bbmd_addr = IPv4Address(bbmd_address)
                self._app.register(bbmd_addr, bbmd_ttl)
            except Exception:
                # The application already holds the UDP port; without this the
                # port stays bound until Home Assistant restarts, so even a
                # corrected address or TTL can't connect ("could not be bound").
                self._close_app_quietly()
                raise
            _LOGGER.info(
                "BACnet Foreign Device registered with BBMD at %s "
                "(TTL=%ds, device instance %d)",
                _mask_address(bbmd_address),
                bbmd_ttl,
                self._device_instance,
            )
        else:
            _LOGGER.debug("Creating Normal BACnet application on %s", local_addr)
            self._app = NormalApplication(device_object, local_addr)
            self._set_broadcast_address()
            _LOGGER.info(
                "BACnet client connected on %s (type=%s, device instance %d)",
                local_addr,
                type(self._app).__name__,
                self._device_instance,
            )

        _throttle_requests(
            self._app, MAX_OUTSTANDING_REQUESTS, reserved=MAX_CONCURRENT_REQUESTS
        )

        # Wait for the UDP transport to be ready.  The NormalApplication
        # constructor schedules UDP endpoint creation as background tasks.
        # If we don't await them here, the first who_is / read_property may
        # silently fail because the socket is not yet bound.
        try:
            await self._wait_for_transport()
        except Exception:
            # Transport failed — clean up the app so the port is released.
            self._close_app_quietly()
            raise

    def _close_app_quietly(self) -> None:
        """Drop a half-built application and release its UDP port."""
        try:
            if self._app is not None:
                self._app.close()
        except Exception:
            _LOGGER.debug("Error closing app during connect cleanup", exc_info=True)
        self._app = None

    def _set_broadcast_address(self) -> None:
        """Give an app bound to 0.0.0.0 the subnet broadcast of the interface.

        BACpypes3 derives the broadcast from the bind address, so 0.0.0.0
        has none and every Who-Is failed with "no broadcast". The socket
        already allows broadcast and, bound to any address, also receives
        the broadcast I-Am replies; only the destination was missing.
        """
        # NormalApplication keeps its datagram server on its link layer.
        server = getattr(getattr(self._app, "normal", None), "server", None)
        if server is None or server.broadcast_address or not self._interface:
            return
        network = ipaddress.ip_interface(self._interface).network
        server.broadcast_address = (str(network.broadcast_address), self._local_port)
        _LOGGER.debug(
            "Who-Is broadcast address: %s",
            _mask_address(f"{network.broadcast_address}:{self._local_port}"),
        )

    def _bind_error(self) -> RuntimeError:
        """Log and build the error for a UDP port that could not be bound."""
        _LOGGER.error(
            "UDP socket failed to bind — port %d may already be in use, or "
            "local IP %s is not available (yet).",
            self._local_port,
            _mask_address(self._local_ip),
        )
        return RuntimeError(
            f"UDP port {self._local_port} could not be bound "
            f"(port in use, or local address not available yet)"
        )

    async def _wait_for_free_port(
        self, addr_tuple: tuple[str, int], timeout: float = 5.0
    ) -> None:
        """Fail if another socket already holds our UDP port.

        BACpypes3 >= 0.0.105 binds with SO_REUSEPORT on non-Windows, so a
        second bind on a port in use *succeeds* and the kernel then splits
        incoming replies between both sockets (random timeouts instead of a
        clear error). A plain probe socket without SO_REUSEPORT still gets
        EADDRINUSE, which restores the conflict detection.

        Retries for *timeout* seconds: right after disconnect() the old
        socket is only closed on the next event-loop iteration. Any other
        bind error (e.g. EADDRNOTAVAIL early at boot) is left to BACpypes3's
        own retry loop and _wait_for_transport().
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(addr_tuple)
                return
            except OSError as err:
                if err.errno != errno.EADDRINUSE:
                    return
                if loop.time() >= deadline:
                    raise self._bind_error() from None
            await asyncio.sleep(0.25)

    def _get_datagram_server(self):
        """Return the IPv4DatagramServer from the application stack.

        NormalApplication stores it at ``app.normal.server``;
        ForeignApplication stores it at ``app.server``.
        """
        if self._app is None:
            return None
        # NormalApplication wraps it inside NormalLinkLayer
        if hasattr(self._app, "normal"):
            return getattr(self._app.normal, "server", None)
        # ForeignApplication exposes it directly
        return getattr(self._app, "server", None)

    async def _wait_for_transport(self, timeout: float = 5.0) -> None:
        """Await the UDP transport tasks so the socket is actually bound.

        BACpypes3 schedules ``create_datagram_endpoint`` as background tasks
        in the ``IPv4DatagramServer`` constructor.  If the requested port is
        already in use or the local address is not available yet (EADDRNOTAVAIL
        early at boot), ``retrying_create_datagram_endpoint`` keeps retrying
        forever — our timeout detects that and raises early.
        """
        server = self._get_datagram_server()
        if server is None:
            _LOGGER.warning(
                "Cannot locate IPv4DatagramServer — skipping transport check"
            )
            return

        tasks = getattr(server, "_transport_tasks", [])
        if tasks:
            _LOGGER.debug("Waiting up to %.0fs for UDP transport …", timeout)
            try:
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
                server._transport_tasks = []
            except TimeoutError:
                raise self._bind_error() from None

        # Log the actual bound address
        transport = getattr(server, "local_transport", None)
        if transport is not None:
            sock = transport.get_extra_info("socket")
            if sock is not None:
                bound = sock.getsockname()
                _LOGGER.info(
                    "UDP transport ready — actually bound to %s:%s", bound[0], bound[1]
                )
            else:
                _LOGGER.debug("UDP transport ready (socket details unavailable)")
        else:
            _LOGGER.warning(
                "UDP transport is None after awaiting tasks — "
                "network communication will likely fail"
            )

    async def reconnect(self) -> None:
        """Tear down and re-establish the network connection.

        Reuses the parameters from the last successful ``connect()`` call so
        the BBMD foreign-device registration is re-issued with the same
        address and TTL.  This is required after a network outage longer
        than the BBMD TTL (default 900 s), because the BBMD drops the
        registration once it expires and stops forwarding packets until we
        re-register (issue #18).

        Safe to call even when already disconnected — ``disconnect()``
        tolerates a missing ``_app``.
        """
        bbmd_address = self._last_bbmd_address
        bbmd_ttl = self._last_bbmd_ttl
        _LOGGER.info(
            "Reconnecting BACnet client (bbmd=%s, ttl=%s)",
            _mask_address(bbmd_address) if bbmd_address else "none",
            bbmd_ttl,
        )
        # graceful=False: the network is presumably unreliable here (that's
        # why we're reconnecting), so waiting up to ~10s per subscription
        # for a device that may be unreachable would make reconnection
        # unacceptably slow. New subscriptions made after reconnecting
        # naturally replace any left stale on the device, which otherwise
        # expire on their own once their COV lifetime elapses.
        await self.disconnect(graceful=False)
        await self.connect(bbmd_address=bbmd_address, bbmd_ttl=bbmd_ttl)

    async def disconnect(self, *, graceful: bool = True) -> None:
        """Shut down the BACpypes3 application and release the UDP socket.

        *graceful* (default True) cancels COV subscriptions via
        unsubscribe_all_cov()/unsubscribe_all_cov_property() so BACpypes3
        actually notifies the device (issue #29) instead of just
        cancelling the reader tasks, which abandons the subscriptions on
        the device until their lifetime expires. Pass graceful=False when
        the network can't be trusted to respond (see reconnect()).
        """
        self.connection_generation += 1
        if graceful:
            await self.unsubscribe_all_cov()
            await self.unsubscribe_all_cov_property()
        else:
            for task in self._cov_tasks.values():
                task.cancel()
            self._cov_tasks.clear()
            self._cov_stop_events.clear()

            for task in self._cov_property_tasks.values():
                task.cancel()
            self._cov_property_tasks.clear()
            self._cov_property_stop_events.clear()

        app, self._app = self._app, None
        if app is not None:
            # Detached first, so code woken by the failures below cannot send
            # on the app being closed. Requests still in flight would retry on the closed socket every
            # few seconds, forever: BACpypes3 resets the retry count before
            # the send that then fails, so the limit is never reached (#83).
            # Their futures are failed too, or whatever awaits them (renewals,
            # writes, requests queued by the throttle) waits forever.
            fail_queued = getattr(app, "fail_queued_requests", None)
            if fail_queued is not None:
                fail_queued(ConnectionError("BACnet client disconnected"))
            asap = getattr(app, "asap", None)
            for ssm in [
                *getattr(asap, "clientTransactions", ()),
                *getattr(asap, "serverTransactions", ()),
            ]:
                ssm.stop_timer()
            for requests in list(getattr(app, "_requests", {}).values()):
                for _apdu, future in list(requests):
                    if not future.done():
                        future.set_exception(
                            ConnectionError("BACnet client disconnected")
                        )
            try:
                # ForeignApplication.close() only closes the socket: the BBMD
                # re-registration timer keeps firing and sends on the closed
                # transport forever (issue #54). unregister() stops it and
                # queues a deregistration; yield once so that is sent first.
                unregister = getattr(app, "unregister", None)
                if unregister is not None:
                    unregister()
                    await asyncio.sleep(0)
                # close() is synchronous in BACpypes3
                app.close()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Exception during app close (ignored)")
            _LOGGER.info("BACnet client disconnected")

    # ------------------------------------------------------------------
    # Device discovery - Who-Is / I-Am
    # ------------------------------------------------------------------

    async def discover_devices(
        self,
        timeout: float = 5.0,
        target_device_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Send a Who-Is and collect I-Am responses.

        If *target_device_id* is provided, a targeted Who-Is is sent with
        low_limit == high_limit == target_device_id so the BACnet network
        only returns that specific device.  Otherwise a global broadcast
        is sent.

        Returns a list of dicts with keys: device_id, device_name, address.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        devices: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        if target_device_id:
            _LOGGER.debug(
                "Sending targeted Who-Is for device %d (timeout=%.1fs)",
                target_device_id,
                timeout,
            )
        else:
            _LOGGER.debug("Sending global Who-Is broadcast (timeout=%.1fs)", timeout)

        try:
            # who_is() returns a Future that resolves to a list of I-Am APDUs
            who_is_kwargs: dict[str, Any] = {"timeout": timeout}
            if target_device_id:
                who_is_kwargs["low_limit"] = target_device_id
                who_is_kwargs["high_limit"] = target_device_id
            i_am_list = await self._app.who_is(**who_is_kwargs)

            for i_am in i_am_list:
                device_id = i_am.iAmDeviceIdentifier[1]
                # The broadcast also reaches our own node, which answers it.
                if device_id in seen_ids or device_id == self._device_instance:
                    continue
                seen_ids.add(device_id)

                # Try to read the device name. _safe_read() because a device
                # that answers Who-Is (e.g. forwarded by a BBMD) may still not
                # answer unicast reads, and BACpypes3 reports that as an
                # AbortPDU — a BaseException that would escape this method
                # and crash the config flow (issue #54).
                addr = Address(str(i_am.pduSource))
                device_name = f"Device {device_id}"
                name = await self._safe_read(
                    addr, ObjectIdentifier(("device", device_id)), "objectName"
                )
                extras: dict[str, str] = {}
                if name:
                    device_name = str(name)
                    # Read vendor, model, firmware, software version
                    extras = await self._read_device_extras(addr, device_id)
                else:
                    # Not answering reads — don't spend four more timeouts.
                    _LOGGER.warning(
                        "Device %s at %s answered Who-Is but not a unicast "
                        "read — check routing between Home Assistant and "
                        "the device",
                        device_id,
                        _mask_address(i_am.pduSource),
                    )

                devices.append(
                    {
                        "device_id": device_id,
                        "device_name": device_name,
                        "address": str(i_am.pduSource),
                        **extras,
                    }
                )
                _LOGGER.debug(
                    "Discovered device: %s (%d) at %s",
                    device_name,
                    device_id,
                    _mask_address(i_am.pduSource),
                )
        except TimeoutError:
            pass  # normal - discovery just timed out
        except (Exception, ErrorRejectAbortNack) as exc:  # noqa: BLE001
            _LOGGER.error("Error during Who-Is discovery: %r", exc)

        _LOGGER.info("Discovery complete: found %d device(s)", len(devices))
        return devices

    # ------------------------------------------------------------------
    # Manual device identification (unicast)
    # ------------------------------------------------------------------

    async def _read_device_extras(
        self, addr: Address, device_id: int
    ) -> dict[str, str]:
        """Read optional device identity properties (vendor, model, versions).

        Returns a dict with keys: vendor_name, model_name, firmware_version,
        software_version.  Values default to empty string if unreadable.
        """
        oid = ObjectIdentifier(("device", device_id))
        extras: dict[str, str] = {
            "vendor_name": "",
            "model_name": "",
            "firmware_version": "",
            "software_version": "",
        }
        prop_map = {
            "vendorName": "vendor_name",
            "modelName": "model_name",
            "firmwareRevision": "firmware_version",
            "applicationSoftwareVersion": "software_version",
        }
        for bacnet_prop, key in prop_map.items():
            val = await self._safe_read(addr, oid, bacnet_prop)
            if val is not None:
                extras[key] = str(val)
        _LOGGER.debug(
            "Device %d extras: vendor=%s, model=%s, fw=%s, sw=%s",
            device_id,
            extras["vendor_name"],
            extras["model_name"],
            extras["firmware_version"],
            extras["software_version"],
        )
        return extras

    async def read_device_info(
        self,
        device_address: str,
        device_id: int | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        """Read device identity from a known IP address (unicast).

        Sends a directed Who-Is to a specific address, or falls back to
        reading the Device object directly.  When *device_id* is provided
        the Who-Is uses low/high limits and the fallback reads that
        specific Device object instead of guessing common IDs.

        Returns a dict compatible with the discovery result format:
            {"device_id": int, "device_name": str, "address": str}

        Returns None if the device is not identified within *timeout*
        seconds. *timeout* only covers identification: the name and the
        optional metadata are read afterwards, each read with its own
        timeout, so a slow device that did answer is not reported as
        unreachable (issue #52).
        """
        try:
            found_id = await asyncio.wait_for(
                self._identify_device(device_address, device_id),
                timeout=timeout,
            )
        except TimeoutError:
            _LOGGER.warning(
                "Timeout (%.0fs) reaching device at %s",
                timeout,
                _mask_address(device_address),
            )
            return None
        if found_id is None:
            return None

        addr = Address(device_address)
        name = await self._safe_read(
            addr, ObjectIdentifier(("device", found_id)), "objectName"
        )
        extras = await self._read_device_extras(addr, found_id)
        return {
            "device_id": found_id,
            "device_name": str(name) if name else f"Device {found_id}",
            "address": device_address,
            **extras,
        }

    async def _identify_device(
        self, device_address: str, known_device_id: int | None = None
    ) -> int | None:
        """Find the device instance at an address (no outer timeout)."""
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        _LOGGER.debug(
            "read_device_info: address=%s (parsed=%s), known_id=%s, app=%s",
            _mask_address(device_address),
            _mask_address(repr(addr)),
            known_device_id,
            type(self._app).__name__,
        )

        # Verify transport is live
        server = self._get_datagram_server()
        if server is not None:
            transport = getattr(server, "local_transport", None)
            if transport is None:
                _LOGGER.error(
                    "UDP transport is not ready — cannot send BACnet packets. "
                    "Port %d may already be in use on this host.",
                    self._local_port,
                )
                return None
            sock = transport.get_extra_info("socket")
            if sock is not None:
                _LOGGER.debug("UDP socket bound to %s", sock.getsockname())
        else:
            _LOGGER.warning("Cannot locate IPv4DatagramServer for transport check")

        # Strategy 1: directed Who-Is → I-Am
        try:
            who_is_kwargs: dict[str, Any] = {"address": addr, "timeout": 5}
            if known_device_id is not None:
                who_is_kwargs["low_limit"] = known_device_id
                who_is_kwargs["high_limit"] = known_device_id
            _LOGGER.debug("Strategy 1: Sending directed Who-Is %s", who_is_kwargs)
            i_am_list = await self._app.who_is(**who_is_kwargs)
            _LOGGER.debug(
                "Who-Is returned %d I-Am(s)", len(i_am_list) if i_am_list else 0
            )
            if i_am_list:
                return i_am_list[0].iAmDeviceIdentifier[1]
        except (ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Strategy 1 (Who-Is) failed for %s: %s (%s)",
                _mask_address(device_address),
                exc,
                type(exc).__name__,
            )

        # Strategy 2: read the Device object directly via ReadProperty (unicast)
        ids_to_try: list[int]
        if known_device_id is not None:
            ids_to_try = [known_device_id]
        else:
            ids_to_try = [1, 0, 2, 100, 1000]

        _LOGGER.debug("Strategy 2: Trying ReadProperty for device IDs %s", ids_to_try)
        for test_id in ids_to_try:
            try:
                oid = ObjectIdentifier(("device", test_id))
                _LOGGER.debug(
                    "  Trying ReadProperty %s objectIdentifier from %s ...",
                    oid,
                    _mask_address(device_address),
                )
                obj_id = await asyncio.wait_for(
                    self._app.read_property(addr, oid, "objectIdentifier"),
                    timeout=3,
                )
                _LOGGER.debug("  ReadProperty returned: %s", obj_id)
                if obj_id is not None and not isinstance(obj_id, ErrorRejectAbortNack):
                    return obj_id[1]
            except TimeoutError:
                _LOGGER.debug("  ReadProperty timeout for device,%d", test_id)
                continue
            except ErrorRejectAbortNack as exc:
                _LOGGER.debug("  BACnet error for device,%d: %s", test_id, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "  ReadProperty error for device,%d: %s (%s)",
                    test_id,
                    exc,
                    type(exc).__name__,
                )
                continue

        _LOGGER.warning(
            "Could not identify device at %s. "
            "Verify: (1) the device is on the same subnet or reachable via BBMD, "
            "(2) UDP port 47808 is not blocked by a firewall, "
            "(3) if Home Assistant runs in Docker, use --network=host, "
            "(4) try a different 'Local port' (e.g. 47809) in case port %d is "
            "already in use on this host.",
            _mask_address(device_address),
            self._local_port,
        )
        return None

    # ------------------------------------------------------------------
    # Object list and property reads
    # ------------------------------------------------------------------

    async def _read_object_list_property(
        self, addr: Address, device_oid: ObjectIdentifier, device_address: str
    ) -> tuple[list | None, bool]:
        """Read the objectList property, with automatic fallback.

        Strategy:
        1. Attempt a bulk read of the entire objectList property.
        2. If that fails (segmentation-not-supported, timeout, or other
           BACnet error), fall back to BACnet standard array indexing
           (Clause 12.19): read objectList[0] for the array length, then
           read each element individually via objectList[1]…objectList[N].

        Returns the list of object identifiers (None on failure) and whether
        it is complete: the element-by-element fallback skips an element it
        cannot read, so its list can be shorter than the device's.
        """
        assert self._app is not None

        # --- Strategy 1: bulk read ------------------------------------------
        try:
            result = await asyncio.wait_for(
                self._app.read_property(addr, device_oid, "objectList"),
                timeout=15,
            )
            if isinstance(result, ErrorRejectAbortNack):
                raise result  # handled below
            if result is not None and hasattr(result, "__iter__"):
                _LOGGER.debug(
                    "Bulk objectList read succeeded for %s",
                    _mask_address(device_address),
                )
                return list(result), True
        except asyncio.CancelledError:
            raise
        except (TimeoutError, ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            _LOGGER.info(
                "Bulk objectList read failed for %s: %s (%s) — "
                "falling back to element-by-element array indexing",
                _mask_address(device_address),
                exc,
                type(exc).__name__,
            )

        # --- Strategy 2: array indexing (BACnet Clause 12.19) ----------------
        try:
            count_raw = await asyncio.wait_for(
                self._app.read_property(addr, device_oid, "objectList", array_index=0),
                timeout=10,
            )
            if isinstance(count_raw, ErrorRejectAbortNack):
                _LOGGER.error(
                    "Cannot read objectList[0] from %s: %s",
                    _mask_address(device_address),
                    count_raw,
                )
                return None, False
            count = int(count_raw)
            _LOGGER.debug(
                "objectList[0] = %d for %s",
                count,
                _mask_address(device_address),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error(
                "Failed to read objectList[0] from %s: %s (%s)",
                _mask_address(device_address),
                exc,
                type(exc).__name__,
            )
            return None, False

        object_list: list = []
        for idx in range(1, count + 1):
            try:
                oid = await asyncio.wait_for(
                    self._app.read_property(
                        addr, device_oid, "objectList", array_index=idx
                    ),
                    timeout=5,
                )
                if isinstance(oid, ErrorRejectAbortNack):
                    _LOGGER.warning(
                        "Error reading objectList[%d] from %s: %s",
                        idx,
                        _mask_address(device_address),
                        oid,
                    )
                    continue
                object_list.append(oid)
            except asyncio.CancelledError:
                _LOGGER.warning(
                    "objectList read cancelled at index %d for %s",
                    idx,
                    _mask_address(device_address),
                )
                break
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to read objectList[%d] from %s: %s (%s)",
                    idx,
                    _mask_address(device_address),
                    exc,
                    type(exc).__name__,
                )
                continue

        _LOGGER.info(
            "Array-indexed objectList read got %d/%d entries from %s",
            len(object_list),
            count,
            _mask_address(device_address),
        )
        return object_list, len(object_list) == count

    async def read_object_list(
        self, device_address: str, device_id: int
    ) -> list[dict[str, Any]]:
        """Read the Object List from a device and fetch metadata for each supported object.

        For each object we read: objectName, description, presentValue, units,
        statusFlags, outOfService. We also detect if the object is commandable.

        Returns a list of object dicts ready for storage in the config entry.
        """
        objects, _ = await self.read_object_list_checked(device_address, device_id)
        return objects

    async def read_object_list_checked(
        self, device_address: str, device_id: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """read_object_list(), plus whether the list is complete.

        Not complete means the device has objects that are not in the result:
        an objectList element or an object's metadata could not be read. An
        object missing from such a list is not gone from the device.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        device_oid = ObjectIdentifier(("device", device_id))
        objects: list[dict[str, Any]] = []

        # 1. Read the Object List property from the Device object.
        #    First attempt a bulk read; if that fails (e.g. segmentation-not-
        #    supported), fall back to BACnet standard array indexing
        #    (Clause 12.19): read objectList[0] for the count, then each
        #    element individually via objectList[1] … objectList[N].
        _LOGGER.debug(
            "Reading objectList from %s device,%d",
            _mask_address(device_address),
            device_id,
        )
        object_list, complete = await self._read_object_list_property(
            addr, device_oid, device_address
        )

        if object_list is None:
            _LOGGER.warning("objectList is None for device %s", device_id)
            return objects, False

        try:
            list_len = len(object_list) if hasattr(object_list, "__len__") else -1
        except Exception:  # noqa: BLE001
            list_len = -1
        _LOGGER.debug(
            "objectList returned %d entries (type: %s)",
            list_len,
            type(object_list).__name__,
        )

        # 2. Collect the supported objects, then read their metadata in batch
        wanted: list[dict[str, Any]] = []
        for oid in object_list:
            try:
                obj_type_str, instance = oid
            except (TypeError, ValueError) as exc:
                _LOGGER.warning(
                    "Skipping unparseable objectList entry %r: %s", oid, exc
                )
                complete = False
                continue

            # Convert to plain int — ObjectType is an int subclass with
            # a custom __str__ that returns hyphenated names, which would
            # create inconsistent keys after JSON round-tripping.
            obj_type_int = (
                int(obj_type_str)
                if isinstance(obj_type_str, int)
                else self._object_type_str_to_int(obj_type_str)
            )
            if obj_type_int is None or obj_type_int not in SUPPORTED_OBJECT_TYPES:
                _LOGGER.debug(
                    "Skipping unsupported object type: %s (int=%s)", oid, obj_type_int
                )
                continue
            wanted.append({"object_type": obj_type_int, "instance": int(instance)})

        metadata = await self.read_objects_metadata(device_address, wanted)
        objects = [
            metadata[key]
            for key in (f"{o['object_type']}:{o['instance']}" for o in wanted)
            if metadata.get(key) is not None
        ]
        if len(objects) < len(wanted):
            complete = False

        _LOGGER.info(
            "Read %d supported objects from device %s (%d)%s",
            len(objects),
            _mask_address(device_address),
            device_id,
            "" if complete else " — the list is incomplete",
        )
        return objects, complete

    async def read_objects_metadata(
        self, device_address: str, objects: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any] | None]:
        """Read metadata for many objects with as few round-trips as possible.

        *objects* are object dicts (at least object_type/instance); any
        already-known metadata in them is kept when a read comes back empty.
        Uses ReadPropertyMultiple in chunks (RPM_METADATA_MAX_OBJECTS, shrunk
        on size-related rejections); a failed chunk falls back to individual
        reads, up to MAX_CONCURRENT_REQUESTS objects in parallel.

        Returns {"type:instance": metadata dict, or None if unreadable}.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")
        addr = Address(device_address)
        result: dict[str, dict[str, Any] | None] = {}

        raw, failed = await self._rpm_in_chunks(
            device_address,
            objects,
            self._rpm_metadata_chunk_size,
            RPM_METADATA_MAX_OBJECTS,
            lambda chunk: self._try_rpm_metadata(addr, device_address, chunk),
        )
        failed_keys = {f"{o['object_type']}:{o['instance']}" for o in failed}
        for obj in objects:
            key = f"{obj['object_type']}:{obj['instance']}"
            if key not in failed_keys:
                result[key] = self._build_metadata(obj, raw.get(key, {}))

        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def _individual(obj: dict[str, Any]) -> None:
            async with semaphore:
                key = f"{obj['object_type']}:{obj['instance']}"
                result[key] = await self._read_metadata_individually(addr, obj)

        await asyncio.gather(*(_individual(o) for o in failed))
        return result

    @staticmethod
    def _metadata_properties(obj_type: int) -> list[str]:
        """BACnet properties worth reading as metadata for *obj_type*."""
        props = ["objectName", "description", "presentValue"]
        if obj_type in ANALOG_TYPES:
            props += ["units", "minPresValue", "maxPresValue", "resolution"]
        elif obj_type == OBJECT_TYPE_COLOR_TEMPERATURE:
            # Optional limits, Kelvin (135-2024 §12.66.4). No Units property.
            props += ["minPresValue", "maxPresValue"]
        elif obj_type in _NUMERIC_VALUE_TYPES:
            props += ["units", "minPresValue", "maxPresValue"]
        elif obj_type in _UNITS_TYPES:
            props.append("units")
        if obj_type in POTENTIALLY_WRITABLE_TYPES:
            props.append("priorityArray")
        if obj_type in MULTI_STATE_TYPES:
            props += ["numberOfStates", "stateText"]
        return props

    async def _try_rpm_metadata(
        self, addr: Address, device_address: str, objects: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]] | None:
        """One RPM for a chunk's metadata; None if the request failed.

        Per-property errors (e.g. an optional property the object lacks)
        come back as None values rather than failing the chunk.
        """
        param_list: list = []
        for obj in objects:
            type_str = self._INT_TO_TYPE_STR.get(obj["object_type"])
            if type_str is None:
                continue
            param_list.append(f"{type_str},{obj['instance']}")
            param_list.append(
                [
                    self._CAMEL_TO_HYPHEN.get(p, p)
                    for p in self._metadata_properties(obj["object_type"])
                ]
            )
        if not param_list:
            return {}
        try:
            results = await asyncio.wait_for(
                self._app.read_property_multiple(addr, param_list), timeout=30.0
            )
        except TimeoutError:
            return None
        except ErrorRejectAbortNack as exc:
            self._handle_rpm_rejection(
                device_address, len(objects), exc, self._rpm_metadata_chunk_size
            )
            return None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Metadata RPM error for %s: %s", _mask_address(device_address), exc
            )
            return None

        raw: dict[str, dict[str, Any]] = {}
        for obj_id, prop_id, _arr_idx, value in results:
            obj_type_int = self._object_type_str_to_int(str(obj_id[0]))
            if obj_type_int is None:
                continue
            prop = self._HYPHEN_TO_CAMEL.get(str(prop_id), str(prop_id))
            raw.setdefault(f"{obj_type_int}:{int(obj_id[1])}", {})[prop] = (
                None if isinstance(value, (BaseException, ErrorType)) else value
            )
        return raw

    async def _read_metadata_individually(
        self, addr: Address, obj: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Read one object's metadata with one ReadProperty per property."""
        oid = ObjectIdentifier(
            (self._int_to_object_type_str(obj["object_type"]), obj["instance"])
        )
        try:
            raw = {
                prop: await self._safe_read(addr, oid, prop)
                for prop in self._metadata_properties(obj["object_type"])
            }
        except asyncio.CancelledError:
            raise
        except (ErrorRejectAbortNack, Exception) as exc:
            _LOGGER.warning(
                "Failed to read metadata for %s - %s (%s)",
                oid,
                exc,
                type(exc).__name__,
                exc_info=True,
            )
            return None
        return self._build_metadata(obj, raw)

    def _build_metadata(
        self, known: dict[str, Any], raw: dict[str, Any]
    ) -> dict[str, Any]:
        """Turn raw property values into the stored object dict.

        A missing property (None) is indistinguishable from a transient read
        failure, so the previously-known value in *known* is kept instead of
        a placeholder. Falling back on every None used to make a flaky read
        look like a device-side change and reload the entry (issue #27).
        """
        obj_type = known["object_type"]
        instance = known["instance"]

        def _pick(prop: str, key: str, convert, default=None):
            value = raw.get(prop)
            return convert(value) if value is not None else known.get(key, default)

        # Output types always have a Priority Array; Value types only if the
        # probe finds one. A failed probe keeps the known state (issue #27).
        # Channel has no priority array, but a priority on Present_Value is
        # forwarded to every member (135-2024 §12.53.5).
        commandable = (
            obj_type in COMMANDABLE_TYPES
            or obj_type == OBJECT_TYPE_CHANNEL
            or (
                obj_type in POTENTIALLY_WRITABLE_TYPES
                and (
                    raw.get("priorityArray") is not None
                    or known.get("commandable", False)
                )
            )
        )
        metadata: dict[str, Any] = {
            "object_type": int(obj_type),
            "instance": int(instance),
            "object_name": _pick("objectName", "object_name", str)
            or f"Object {instance}",
            "description": _pick("description", "description", str) or "",
            "units": _pick("units", "units", str),
            "present_value": self._coerce_value(raw.get("presentValue")),
            "commandable": bool(commandable),
        }
        if (
            obj_type in ANALOG_TYPES
            or obj_type == OBJECT_TYPE_COLOR_TEMPERATURE
            or obj_type in _NUMERIC_VALUE_TYPES
        ):
            # NaN/inf ("no limit") would never compare equal to itself and
            # isn't valid JSON, so every metadata check reloaded the entry
            # in a loop (issue #62).
            def _finite(value):
                number = float(value)
                return number if math.isfinite(number) else None

            metadata["min_value"] = _pick("minPresValue", "min_value", _finite)
            metadata["max_value"] = _pick("maxPresValue", "max_value", _finite)
            if obj_type in ANALOG_TYPES:
                metadata["resolution"] = _pick("resolution", "resolution", _finite)
        if obj_type in MULTI_STATE_TYPES:
            metadata["number_of_states"] = _pick(
                "numberOfStates", "number_of_states", int
            )
            metadata["state_text"] = _pick(
                "stateText", "state_text", lambda v: [str(x) for x in v]
            )
        return metadata

    async def _safe_read(
        self,
        addr: Address,
        oid: ObjectIdentifier,
        prop_name: str,
        array_index: int | None = None,
        *,
        missing: Any = None,
    ) -> Any | None:
        """Read a single property, returning None on any error or timeout.

        *missing* is returned instead when the device answers that it does
        not have the property, for callers that must tell that from silence.

        BACpypes3 quirk: when a device responds with a BACnet Error
        (e.g. ``unknown-property``), the library raises
        ``ErrorRejectAbortNack`` which extends ``BaseException`` — NOT
        ``Exception``.  A bare ``except Exception`` will miss it, so we
        catch it explicitly.
        """
        try:
            args = (addr, oid, prop_name)
            if array_index is not None:
                args += (array_index,)
            result = await asyncio.wait_for(
                self._app.read_property(*args),
                timeout=5,
            )
            # read_property may also RETURN an error object instead of raising
            if isinstance(result, ErrorRejectAbortNack):
                return missing if _is_unknown_property(result) else None
            # ...or a marker string when it cannot decode what the device sent
            if _library_has_no_type(result):
                _LOGGER.debug(
                    "No value for %s of %s: BACpypes3 answered %s",
                    prop_name,
                    oid,
                    result,
                )
                return None
            return result
        except TimeoutError:
            return None
        except asyncio.CancelledError:
            raise
        except ErrorRejectAbortNack as err:
            # BACnet error response (e.g. property does not exist on device)
            return missing if _is_unknown_property(err) else None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # Single property read (for coordinator polling)
    # ------------------------------------------------------------------

    async def read_property(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        property_name: str = "presentValue",
    ) -> Any | None:
        """Read a single property from a BACnet object.

        Args:
            device_address: Target device IP address string.
            object_type: BACnet object type integer.
            instance: Object instance number.
            property_name: Property to read (default: presentValue).

        Returns:
            The property value, or None on error.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        oid = ObjectIdentifier((self._int_to_object_type_str(object_type), instance))
        return await self._safe_read(addr, oid, property_name)

    @staticmethod
    def normalize_property(prop: str | int) -> str:
        """Return the camelCase name of a property given by name or number.

        Accepts "minimumOnTime", "minimum-on-time", "67" or 67. A number
        without a standard name (proprietary) is returned as its digits.
        Raises ValueError for an unknown name.
        """
        text = str(prop).strip()
        identifier = PropertyIdentifier(int(text) if text.isdigit() else text)
        # Only standard properties have a camelCase name; for a proprietary
        # number bacpypes3 has no documented name, so use its digits.
        number = int(identifier)
        if text.isdigit() and str(identifier) == str(number):
            return str(number)
        return str(getattr(identifier, "attr", None) or number)

    async def read_any_property(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        property_name: str,
        array_index: int | None = None,
    ) -> Any:
        """Read one property of any object and return it as JSON data.

        Unlike _safe_read, a failure raises BACnetPropertyError carrying the
        device's error, so the user sees why (e.g. unknown-property).
        """
        if self._app is None:
            raise RuntimeError("Client not connected")
        addr = Address(device_address)
        oid = ObjectIdentifier((self._int_to_object_type_str(object_type), instance))
        args = (addr, oid, property_name)
        if array_index is not None:
            args += (array_index,)
        try:
            result = await asyncio.wait_for(self._app.read_property(*args), 10)
        except TimeoutError as exc:
            raise BACnetPropertyError("no answer from the device") from exc
        except (ErrorRejectAbortNack, Exception) as exc:
            raise BACnetPropertyError(str(exc)) from exc
        if isinstance(result, ErrorRejectAbortNack):
            raise BACnetPropertyError(str(result))
        if _library_has_no_type(result):
            raise BACnetPropertyError(
                f"BACpypes3 cannot decode {property_name} of this object type "
                f"({result}); the device answered, but the value is unreadable"
            )
        return _property_to_json(result)

    async def read_trend_log(
        self,
        device_address: str,
        instance: int,
        *,
        start: datetime.datetime | None,
        count: int,
    ) -> list[dict[str, Any]]:
        """Read Trend Log records with ReadRange, oldest first.

        With *start*: up to *count* records from that time on. Without: the
        last *count* records. Only records holding a time and a value are
        returned — log-status, time-change, failure and null records aren't
        data points. Times are the device's local time, without a time zone.

        A device answers with as many records as fit in one APDU, so this asks
        on until it has them all.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")
        addr = Address(device_address)
        oid = ObjectIdentifier(("trend-log", instance))
        if start is not None:
            result = await self._read_log_from(addr, oid, start, count)
        else:

            async def held() -> int:
                value = await self.read_any_property(
                    device_address, 20, instance, "recordCount"
                )
                return int(value or 0)

            result = await self._read_last_log_records(addr, oid, held, count)
        records = [r for r in map(_trend_record, result) if r is not None]
        return sorted(records, key=lambda r: r["time"])

    async def _read_last_log_records(
        self,
        addr: Address,
        oid: ObjectIdentifier,
        held: Callable[[], Awaitable[int]],
        count: int,
    ) -> list[Any]:
        """The last *count* records of a log buffer that holds *held()*.

        By sequence number: a full buffer moves on while it is read, so
        positions shift and records would be skipped. The newest record's
        number is the total record count.
        """
        # A second try: asking for the whole buffer, its oldest record can be
        # gone before the request arrives.
        for _attempt in range(2):
            wanted = min(count, await held())
            if not wanted:
                return []
            newest = await self._safe_read(addr, oid, "totalRecordCount")
            if not newest:
                break
            first = _log_sequence(int(newest), 1 - wanted)
            records, unanswered = await self._read_log_by_sequence(
                addr, oid, first, wanted
            )
            if len(records) == wanted:
                return records
            if unanswered:
                break  # asking again only means waiting again

        # A device without (working) sequence numbers: by position. Counts up
        # from the first one wanted: with a negative count it is not clear
        # which end of the range a device leaves out when it doesn't fit.
        total = await held()
        wanted = min(count, total)
        first = total - wanted + 1
        records = []
        while len(records) < wanted:
            batch, _ = await self._read_log_range(
                addr,
                oid,
                ("p", first + len(records), None, None, wanted - len(records)),
            )
            if not batch:
                break
            records.extend(batch)
        return records

    async def _read_log_by_sequence(
        self, addr: Address, oid: ObjectIdentifier, first: int, count: int
    ) -> tuple[list[Any], bool]:
        """Up to *count* records from sequence number *first* on.

        Returns fewer when the device can't go on this way: the caller then
        asks another way. The flag says the device did not answer at all.
        That is an error once it has answered by sequence number; before,
        it may be a device that can't handle such a request.
        """
        records: list[Any] = []
        unanswered = False
        while len(records) < count:
            number = _log_sequence(first, len(records))
            try:
                batch, got = await self._read_log_range(
                    addr, oid, ("s", number, None, None, count - len(records))
                )
            except BACnetPropertyError as err:
                unanswered = not isinstance(err.__cause__, (ErrorPDU, RejectPDU))
                if records and unanswered:
                    raise
                _LOGGER.debug("No records by sequence number in %s: %s", oid, err)
                break
            # Without the number asked for there is no telling what this is
            if not batch or got != number:
                break
            records.extend(batch)
        return records, unanswered

    async def _read_log_from(
        self,
        addr: Address,
        oid: ObjectIdentifier,
        start: datetime.datetime,
        count: int,
    ) -> list[Any]:
        """Up to *count* records of a log buffer, from *start* on."""
        # The device answers with records newer than the reference time
        # (Clause 15.8), so a record logged at exactly *start* needs a
        # reference just before it.
        before = start - datetime.timedelta(milliseconds=10)
        reference = (
            before.strftime("%Y-%m-%d"),
            f"{before:%H:%M:%S}.{before.microsecond // 10000:02d}",
        )
        records, first = await self._read_log_range(
            addr, oid, ("t", None, *reference, count)
        )
        if not records:
            return []
        # Go on by sequence number: a clock that went back can't hide records.
        if first is not None and len(records) < count:
            more, _ = await self._read_log_by_sequence(
                addr,
                oid,
                _log_sequence(first, len(records)),
                count - len(records),
            )
            records += more

        # What is left, or everything after the first answer of a device
        # without sequence numbers, is asked for by time.
        while len(records) < count and _log_reference(records[-1].timestamp):
            # The newest, not the last: they differ when the clock went back.
            # What was logged again before it cannot be asked for by time.
            reference = max(
                filter(None, (_log_reference(r.timestamp) for r in records))
            )
            try:
                batch, _ = await self._read_log_range(
                    addr, oid, ("t", None, *reference, count - len(records))
                )
            except BACnetPropertyError as err:
                # Some devices answer "nothing newer" with an error. Anything
                # else is different: records may be missing then. BACpypes3
                # reports a silent device as an abort, not as a timeout.
                if not isinstance(err.__cause__, (ErrorPDU, RejectPDU)):
                    raise
                _LOGGER.debug("No more records in %s: %s", oid, err)
                break
            if not batch:
                break
            times = filter(None, (_log_reference(r.timestamp) for r in batch))
            newest = max(times, default=None)
            if newest is not None and newest <= reference:
                break  # a device repeating its answer
            records.extend(batch)
        return records

    async def _read_log_range(
        self, addr: Address, oid: ObjectIdentifier, range_params: tuple
    ) -> tuple[list[Any], int | None]:
        """One ReadRange of a log buffer: the records and the sequence number
        of the first one (None by position, or if the device leaves it out).

        BACnetPropertyError if it fails.
        """
        try:
            result, first = await asyncio.wait_for(
                self._request_log_range(addr, oid, range_params), 30
            )
        except TimeoutError as exc:
            raise BACnetPropertyError("no answer from the device") from exc
        except (ErrorRejectAbortNack, Exception) as exc:
            raise BACnetPropertyError(str(exc)) from exc
        if isinstance(result, ErrorRejectAbortNack):
            raise BACnetPropertyError(str(result)) from result
        if _library_has_no_type(result):
            raise BACnetPropertyError(
                f"BACpypes3 cannot decode the log buffer of this device ({result})"
            )
        if not isinstance(result, list):
            raise BACnetPropertyError(f"unexpected answer: {result!r}")
        return result, first

    async def _request_log_range(
        self, addr: Address, oid: ObjectIdentifier, range_params: tuple
    ) -> tuple[Any, int | None]:
        """BACpypes3's read_range(), keeping the first sequence number it drops."""
        kind, number, day, clock, count = range_params
        if kind == "p":
            spec = Range(byPosition=RangeByPosition(referenceIndex=number, count=count))
        elif kind == "s":
            spec = Range(
                bySequenceNumber=RangeBySequenceNumber(
                    referenceSequenceNumber=number, count=count
                )
            )
        else:
            when = DateTime(date=Date(day), time=Time(clock))
            spec = Range(byTime=RangeByTime(referenceTime=when, count=count))
        request = ReadRangeRequest(
            objectIdentifier=oid,
            propertyIdentifier="logBuffer",
            range=spec,
            destination=addr,
        )
        response = await self._app.request(request)
        if not isinstance(response, ReadRangeACK):
            return response, None

        info = await self._app.device_info_cache.get_device_info(addr)
        vendor = get_vendor_info(info.vendor_identifier if info else 0)
        object_class = vendor.get_object_class(response.objectIdentifier[0])
        if not object_class:
            return "-no object class-", None
        property_type = object_class.get_property_type(response.propertyIdentifier)
        if not property_type:
            return "-no property type-", None
        return (
            response.itemData.cast_out(property_type),
            response.firstSequenceNumber,
        )

    async def get_event_information(
        self, device_address: str
    ) -> list[dict[str, Any]] | None:
        """Active alarms/events of a device (GetEventInformation).

        Follows moreEvents until the device has sent everything. Returns
        None when the device doesn't support the service; it's then not
        asked again. Other failures raise BACnetPropertyError so the caller
        keeps the last known list.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")
        if not self._event_info_supported.get(device_address, True):
            return None
        alarms: list[dict[str, Any]] = []
        seen: set[tuple[int, int]] = set()
        last: ObjectIdentifier | None = None
        # A device that keeps answering moreEvents without moving on must not
        # hold up the poll: stop at a page with nothing new, or after 50 pages.
        for _page in range(50):
            request = GetEventInformationRequest(destination=Address(device_address))
            if last is not None:
                request.lastReceivedObjectIdentifier = last
            try:
                response = await asyncio.wait_for(self._app.request(request), 10)
            except TimeoutError as exc:
                timeouts = self._event_info_timeouts.get(device_address, 0) + 1
                self._event_info_timeouts[device_address] = timeouts
                if timeouts >= 3:
                    self._event_info_supported[device_address] = False
                raise BACnetPropertyError("no answer from the device") from exc
            except ErrorRejectAbortNack as exc:
                response = exc
            self._event_info_timeouts[device_address] = 0
            if isinstance(response, ErrorRejectAbortNack):
                if self._is_unsupported_service(response):
                    self._event_info_supported[device_address] = False
                    return None
                raise BACnetPropertyError(str(response))
            new_on_page = False
            for summary in response.listOfEventSummaries or []:
                acked = list(summary.acknowledgedTransitions or [])
                acked += [True] * (3 - len(acked))
                last = summary.objectIdentifier
                key = (int(last[0]), int(last[1]))
                if key in seen:
                    continue
                seen.add(key)
                new_on_page = True
                alarms.append(
                    {
                        "object_type": int(last[0]),
                        "instance": int(last[1]),
                        "event_state": str(summary.eventState),
                        "acknowledged": {
                            "to_offnormal": bool(acked[0]),
                            "to_fault": bool(acked[1]),
                            "to_normal": bool(acked[2]),
                        },
                    }
                )
            if not response.moreEvents or not new_on_page:
                return alarms
        return alarms

    @staticmethod
    def _is_unsupported_service(response: ErrorRejectAbortNack) -> bool:
        """Reject/error meaning "this device doesn't implement the service"."""
        text = str(response).lower()
        return any(
            reason in text
            for reason in ("unrecognized-service", "service-request-denied")
        )

    def rpm_supported(self, device_address: str) -> bool:
        """Return False once the device rejected ReadPropertyMultiple."""
        return self._rpm_supported.get(device_address, True)

    async def poll_objects(
        self,
        device_address: str,
        objects: list[dict[str, Any]],
        property_names: list[str] | None = None,
        device_id: int | None = None,
        extra_properties: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Read properties for a batch of objects with as few round-trips as possible.

        *extra_properties*: a poll of optional properties an object may not
        have. Its errors then never change the device's RPM chunk size or
        support, which the main poll depends on.

        Uses ReadPropertyMultiple (RPM) in chunks of at most RPM_MAX_OBJECTS
        objects. A chunk that fails is read individually for this poll. The
        chunk size shrinks on size-related rejections; RPM is only disabled
        for the device when it doesn't support the service at all.

        *device_id* (the device object instance) lets the individual-read
        fallback tell an offline device from objects without a value.

        Returns dict keyed by "object_type:instance" → {property: value}.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        if property_names is None:
            property_names = ["presentValue", "statusFlags"]

        if not self._rpm_supported.get(device_address, True):
            return await self._fallback_poll(
                device_address, objects, property_names, device_id
            )

        # One RPM per chunk; a chunk that fails is read individually this
        # poll instead of failing (or slowing down) the whole batch.
        data, failed = await self._rpm_in_chunks(
            device_address,
            objects,
            self._rpm_chunk_size,
            RPM_MAX_OBJECTS,
            lambda chunk: self._try_rpm_poll(
                device_address, chunk, property_names, learn=not extra_properties
            ),
        )

        if failed:
            data.update(
                await self._fallback_poll(
                    device_address, failed, property_names, device_id
                )
            )
        return data

    async def _rpm_in_chunks(
        self,
        device_address: str,
        objects: list[dict[str, Any]],
        chunk_sizes: dict[str, int],
        default_size: int,
        read_chunk: Callable[
            [list[dict[str, Any]]], Awaitable[dict[str, dict[str, Any]] | None]
        ],
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Run *read_chunk* over *objects* in RPM-sized chunks.

        When the device rejects a chunk as too big, _handle_rpm_rejection()
        lowers the size in *chunk_sizes* and the same chunk is retried at the
        new size right away, so the first read converges (25 → 12 → 6 → 3)
        instead of sending every remaining object to individual reads
        (issue #58). Returns the merged results and the objects whose chunk
        failed otherwise (timeout, error, RPM unsupported).
        """
        data: dict[str, dict[str, Any]] = {}
        failed: list[dict[str, Any]] = []
        start = 0
        while start < len(objects):
            if not self._rpm_supported.get(device_address, True):
                failed.extend(objects[start:])
                break
            chunk = objects[
                start : start + chunk_sizes.get(device_address, default_size)
            ]
            result = await read_chunk(chunk)
            if result is None and chunk_sizes.get(device_address, default_size) < len(
                chunk
            ):
                continue  # rejected as too big: retry this chunk smaller
            if result is None:
                failed.extend(chunk)
            else:
                data.update(result)
            start += len(chunk)
        return data, failed

    async def _try_rpm_poll(
        self,
        device_address: str,
        objects: list[dict[str, Any]],
        property_names: list[str],
        *,
        learn: bool = True,
    ) -> dict[str, dict[str, Any]] | None:
        """Attempt one ReadPropertyMultiple request for *objects* (one chunk).

        *learn* = False leaves a device rejection without consequences for
        the device's RPM state (extra-property polls).

        Returns the parsed result dict on success, or None if RPM failed so
        the caller can fall back to individual reads.

        A device rejection goes through _handle_rpm_rejection() (shrink the
        chunk size or disable RPM). Transient failures (timeout, unexpected
        exceptions) return None without changing anything, so the next poll
        retries RPM.
        """
        rpm_props = [self._CAMEL_TO_HYPHEN.get(p, p) for p in property_names]

        # Build flat alternating list: [oid_str, [props], oid_str, [props], ...]
        param_list: list = []
        for obj in objects:
            type_str = self._INT_TO_TYPE_STR.get(obj["object_type"])
            if type_str is None:
                continue
            param_list.append(f"{type_str},{obj['instance']}")
            param_list.append(rpm_props)

        if not param_list:
            return {}

        addr = Address(device_address)
        try:
            results = await asyncio.wait_for(
                self._app.read_property_multiple(addr, param_list),
                timeout=30.0,
            )

            data: dict[str, dict[str, Any]] = {}
            for obj_id, prop_id, _arr_idx, value in results:
                obj_type_int = self._object_type_str_to_int(str(obj_id[0]))
                instance = int(obj_id[1])
                if obj_type_int is None:
                    continue
                obj_key = f"{obj_type_int}:{instance}"
                prop_camel = self._prop_camel(prop_id)
                # Per-property errors arrive as ErrorType values in the tuple
                coerced = (
                    None
                    if isinstance(value, (BaseException, ErrorType))
                    else self._poll_value(prop_camel, value)
                )
                data.setdefault(obj_key, {})[prop_camel] = coerced

            _LOGGER.debug(
                "RPM poll: %d objects from %s", len(data), _mask_address(device_address)
            )
            return data

        except TimeoutError:
            _LOGGER.debug("RPM poll timed out for %s", _mask_address(device_address))
            return None
        except ErrorRejectAbortNack as exc:
            if learn:
                self._handle_rpm_rejection(device_address, len(objects), exc)
            return None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "RPM poll error for %s: %s", _mask_address(device_address), exc
            )
            return None

    async def _device_answers(self, device_address: str, device_id: int | None) -> bool:
        """Return True if the device object answers a ReadProperty."""
        if device_id is None:
            return False
        name = await self._safe_read(
            Address(device_address),
            ObjectIdentifier(("device", device_id)),
            "objectName",
        )
        return name is not None

    def _handle_rpm_rejection(
        self,
        device_address: str,
        chunk_len: int,
        exc: ErrorRejectAbortNack,
        chunk_sizes: dict[str, int] | None = None,
    ) -> None:
        """Shrink the RPM chunk size, or disable RPM when it can't work at all."""
        reason = str(getattr(exc, "reason", exc))
        if reason not in _RPM_UNSUPPORTED_REASONS and chunk_len > 1:
            new_size = max(1, chunk_len // 2)
            sizes = self._rpm_chunk_size if chunk_sizes is None else chunk_sizes
            sizes[device_address] = new_size
            _LOGGER.info(
                "Device %s rejected a %d-object ReadPropertyMultiple (%s) — "
                "retrying with %d objects per request",
                _mask_address(device_address),
                chunk_len,
                reason,
                new_size,
            )
            return
        _LOGGER.info(
            "Device %s rejected ReadPropertyMultiple (%s) — "
            "switching to individual reads for all future polls",
            _mask_address(device_address),
            reason,
        )
        self._rpm_supported[device_address] = False

    async def _fallback_poll(
        self,
        device_address: str,
        objects: list[dict[str, Any]],
        property_names: list[str],
        device_id: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Read each object's properties individually (fallback when RPM is unavailable).

        Up to MAX_CONCURRENT_REQUESTS objects are read in parallel. If the
        whole first batch returns no presentValue, the device object itself
        is asked for its name: no answer means the device is offline and the
        remaining objects are skipped (reported as None) — otherwise every
        read would wait out its own timeout.
        """
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def _read_object(obj: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            async with semaphore:
                obj_data: dict[str, Any] = {}
                for prop in property_names:
                    value = await self.read_property(
                        device_address, obj["object_type"], obj["instance"], prop
                    )
                    obj_data[prop] = self._poll_value(prop, value)
            return f"{obj['object_type']}:{obj['instance']}", obj_data

        probe = objects[:MAX_CONCURRENT_REQUESTS]
        data = dict(await asyncio.gather(*(_read_object(o) for o in probe)))

        rest = objects[MAX_CONCURRENT_REQUESTS:]
        # Only a presentValue read says anything about the device being
        # offline; optional extra properties may simply not exist.
        if (
            rest
            and "presentValue" in property_names
            and not any(d.get("presentValue") is not None for d in data.values())
            and not await self._device_answers(device_address, device_id)
        ):
            empty = dict.fromkeys(property_names)
            for obj in rest:
                data[f"{obj['object_type']}:{obj['instance']}"] = dict(empty)
            return data

        data.update(await asyncio.gather(*(_read_object(o) for o in rest)))
        return data

    # ------------------------------------------------------------------
    # Property write with Priority Array support
    # ------------------------------------------------------------------

    async def write_property(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        property_name: str,
        value: Any,
        priority: int = DEFAULT_WRITE_PRIORITY,
        commandable: bool = False,
    ) -> bool:
        """Write a value to a BACnet property with proper Priority Array handling.

        BACnet Standard compliance:
        - For commandable objects, writes to presentValue go through the
          Priority Array at the specified priority level (default 16 = lowest).
        - To relinquish a commanded value (release the override), write Null
          at the previously written priority level.
        - For non-commandable objects, and for any property other than
          presentValue (e.g. covIncrement), priority is never sent — many
          devices reject a priority parameter on a property that doesn't
          support prioritization.

        Args:
            device_address: Target device address.
            object_type: BACnet object type integer.
            instance: Object instance number.
            property_name: Property to write (usually "presentValue").
            value: The value to write. Use None to send Null (relinquish).
            priority: BACnet priority level (1-16). Only used when commandable
                is True and property_name is "presentValue".
            commandable: Whether this specific object instance is commandable
                (has a Priority Array) — the value discovered per-object via
                the priorityArray probe, not a guess from the object's type.
                Output types (AO/BO/MSO) are always commandable; Value types
                (AV/BV/MSV) may or may not be, depending on the device.

        Returns:
            True on success, False on failure.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        type_str = self._int_to_object_type_str(object_type)
        oid = ObjectIdentifier((type_str, instance))

        send_priority = commandable and property_name == "presentValue"

        # Convert None -> Null for relinquish
        if value is None:
            bacnet_value = Null(())  # Null() returns the class, not a value
        else:
            try:
                if property_name == "presentValue":
                    bacnet_value = self._python_to_bacnet_value(value, object_type)
                else:
                    bacnet_value = self._value_for_property(
                        type_str, property_name, value
                    )
            except (TypeError, ValueError) as exc:
                raise BACnetPropertyError(
                    f"{value!r} is not a valid value for {property_name}"
                ) from exc

        try:
            _LOGGER.debug(
                "Writing %s to %s:%d.%s (priority=%s, commandable=%s)",
                value,
                type_str,
                instance,
                property_name,
                priority if send_priority else "N/A",
                commandable,
            )

            kwargs = {"priority": priority} if send_priority else {}
            result = await asyncio.wait_for(
                self._app.write_property(
                    addr, oid, property_name, bacnet_value, **kwargs
                ),
                _WRITE_TIMEOUT,
            )

            # BACpypes3 returns ErrorRejectAbortNack on failure instead of
            # raising it.  We must check the return value explicitly.
            if isinstance(result, ErrorRejectAbortNack):
                _LOGGER.error(
                    "Write rejected by device for %s:%d.%s = %s: %s",
                    type_str,
                    instance,
                    property_name,
                    value,
                    result,
                )
                return False

            # BACpypes3 gives up before building a request when its vendor table
            # has no type for the property, and says so with a marker string.
            if _library_has_no_type(result):
                _LOGGER.error(
                    "Write for %s:%d.%s = %s was not sent: BACpypes3 has no type "
                    "for that property (%s). A proprietary property needs a "
                    "vendor definition BACpypes3 does not ship.",
                    type_str,
                    instance,
                    property_name,
                    value,
                    result,
                )
                return False

            _LOGGER.debug("Write successful")
            return True

        except (ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            _LOGGER.error(
                "Write failed for %s:%d.%s = %s: %s",
                type_str,
                instance,
                property_name,
                value,
                str(exc) or type(exc).__name__,  # a timeout has no message
            )
            return False

    async def relinquish(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        priority: int = DEFAULT_WRITE_PRIORITY,
        commandable: bool = True,
    ) -> bool:
        """Send a Null write (relinquish) to release a previously commanded value.

        This clears the specified priority level in the Priority Array, allowing
        lower-priority values (or the Relinquish Default) to take effect. Only
        meaningful for commandable objects — there is no priority level to
        release on a non-commandable object.
        """
        return await self.write_property(
            device_address=device_address,
            object_type=object_type,
            instance=instance,
            property_name="presentValue",
            value=None,  # Null = relinquish
            priority=priority,
            commandable=commandable,
        )

    # ------------------------------------------------------------------
    # Schedule objects (issue #52)
    # ------------------------------------------------------------------

    async def read_schedule(self, device_address: str, instance: int) -> dict[str, Any]:
        """Read a Schedule object as plain JSON-serialisable data.

        Optional properties the device does not have come back as None.
        Calendars referenced by the exception schedule are read too, so the
        caller gets the actual holiday dates.

        Raises ScheduleError when the device does not answer at all, or the
        whole read takes longer than _SCHEDULE_READ_TIMEOUT.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")
        try:
            async with asyncio.timeout(_SCHEDULE_READ_TIMEOUT):
                return await self._read_schedule(device_address, instance)
        except TimeoutError:
            raise ScheduleError(f"timeout reading schedule {instance}") from None

    async def _read_schedule(
        self, device_address: str, instance: int
    ) -> dict[str, Any]:
        addr = Address(device_address)
        oid = ObjectIdentifier(("schedule", instance))
        raw = {
            prop: await self._safe_read(addr, oid, prop)
            for prop in _SCHEDULE_PROPERTIES
        }
        if all(value is None for value in raw.values()):
            raise ScheduleError(f"no answer from schedule {instance}")

        weekly = raw["weeklySchedule"]
        if weekly is None:
            weekly = await self._read_days(addr, oid)

        exceptions = raw["exceptionSchedule"]
        calendars = []
        for cal_instance in sorted(
            {
                int(event.period.calendarReference[1])
                for event in exceptions or []
                if event.period.calendarReference is not None
            }
        )[:_SCHEDULE_MAX_CALENDARS]:
            date_list = await self._safe_read(
                addr, ObjectIdentifier(("calendar", cal_instance)), "dateList"
            )
            calendars.append(
                {
                    "instance": cal_instance,
                    "date_list": None
                    if date_list is None
                    else [_calendar_entry_to_json(entry) for entry in date_list],
                }
            )

        value_class = _schedule_value_class(
            raw["scheduleDefault"],
            *(tv.value for day in weekly or [] for tv in day.daySchedule or []),
        )
        period = raw["effectivePeriod"]
        return {
            "present_value": _atomic_to_json(raw["presentValue"]),
            "schedule_default": _atomic_to_json(raw["scheduleDefault"]),
            "value_type": next(
                (name for name, cls in _ATOMIC_TYPES.items() if cls is value_class),
                None,
            ),
            "effective_period": None if period is None else _date_range_to_json(period),
            "weekly_schedule": None
            if weekly is None
            else {
                day: _time_values_to_json(daily.daySchedule)
                for day, daily in zip(WEEKDAYS, weekly, strict=False)
            },
            "exception_schedule": None
            if exceptions is None
            else [_special_event_to_json(event) for event in exceptions],
            "calendars": calendars,
            "controlled_objects": [
                {
                    "device_id": None
                    if ref.deviceIdentifier is None
                    else int(ref.deviceIdentifier[1]),
                    "object_type": int(ref.objectIdentifier[0]),
                    "object_type_name": str(ref.objectIdentifier[0]),
                    "instance": int(ref.objectIdentifier[1]),
                    "property": str(ref.propertyIdentifier),
                    "array_index": None
                    if ref.propertyArrayIndex is None
                    else int(ref.propertyArrayIndex),
                }
                for ref in raw["listOfObjectPropertyReferences"] or []
            ],
            "priority_for_writing": self._coerce_value(raw["priorityForWriting"]),
            "out_of_service": None
            if raw["outOfService"] is None
            else bool(raw["outOfService"]),
        }

    async def _read_days(self, addr: Address, oid: ObjectIdentifier) -> list | None:
        """Weekly schedule read day by day; None unless all 7 days answered.

        A device without segmentation cannot return the whole array
        (Clause 12.19 array indexing).
        """
        days = []
        for index in range(1, 8):
            day = await self._safe_read(addr, oid, "weeklySchedule", index)
            if day is None:
                return None
            days.append(day)
        return days

    async def _schedule_datatype(
        self, addr: Address, oid: ObjectIdentifier
    ) -> type | None:
        """BACnet type of a schedule's values; None if it only holds Nulls.

        Raises ScheduleError when no type was found and part of the schedule
        could not be read. The type would then be guessed from the Python
        value, and 21 written as an Unsigned into a schedule of Reals. A
        property the device does not have holds no values, so that is fine.
        """
        default = await self._safe_read(addr, oid, "scheduleDefault", missing=Null(()))
        if value_class := _schedule_value_class(default):
            return value_class
        weekly = await self._safe_read(addr, oid, "weeklySchedule", missing=[])
        if weekly is None:
            weekly = await self._read_days(addr, oid)
        if value_class := _schedule_value_class(
            *(tv.value for day in weekly or [] for tv in day.daySchedule or [])
        ):
            return value_class
        exceptions = await self._safe_read(addr, oid, "exceptionSchedule", missing=[])
        if value_class := _schedule_value_class(
            *(tv.value for ev in exceptions or [] for tv in ev.listOfTimeValues or [])
        ):
            return value_class
        if default is None or weekly is None or exceptions is None:
            raise ScheduleError(
                f"could not read the datatype of schedule {oid[1]}; nothing written"
            )
        return None

    async def write_schedule(
        self,
        device_address: str,
        instance: int,
        changes: dict[str, Any],
        *,
        allow_removal: bool = False,
    ) -> dict[str, Any]:
        """Write parts of a Schedule object, then read it back and verify.

        *changes* may hold ``weekly_schedule``, ``exception_schedule``,
        ``schedule_default`` and ``effective_period``, in the same shape
        read_schedule() returns them; anything left out is not touched.
        Values are written in the schedule's own datatype.

        ``exception_schedule`` replaces the device's whole list. Unless
        *allow_removal* is set, a write that would drop exceptions the
        device currently has is refused before anything is written.

        Returns the schedule as read back. Raises ScheduleError when the
        data is invalid, the device rejects a write, or the read-back
        differs from what was written.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        oid = ObjectIdentifier(("schedule", instance))

        # An effective period holds no values, so it needs no datatype.
        value_class = None
        if set(changes) - {"effective_period"}:
            value_class = await self._schedule_datatype(addr, oid)

        writes: list[tuple[str, Any, int | None]] = []
        expected: dict[str, Any] = {}
        try:
            if "schedule_default" in changes:
                default = _atomic_from_json(changes["schedule_default"], value_class)
                writes.append(("scheduleDefault", default, None))
                expected["schedule_default"] = _atomic_to_json(default)
            if "effective_period" in changes:
                period = _date_range_from_json(changes["effective_period"])
                writes.append(("effectivePeriod", period, None))
                expected["effective_period"] = _date_range_to_json(period)
            if "weekly_schedule" in changes:
                days = {
                    day: DailySchedule(
                        daySchedule=_time_values_from_json(time_values, value_class)
                    )
                    for day, time_values in changes["weekly_schedule"].items()
                }
                if unknown := set(days) - set(WEEKDAYS):
                    raise ValueError(f"unknown weekday(s): {sorted(unknown)}")
                # ponytail: all 7 days go as one array write, fewer as indexed
                # writes of just those days. A device refusing indexed writes
                # needs all 7 days passed; no automatic fallback.
                if len(days) == len(WEEKDAYS):
                    writes.append(
                        (
                            "weeklySchedule",
                            ArrayOf(DailySchedule)([days[day] for day in WEEKDAYS]),
                            None,
                        )
                    )
                else:
                    writes.extend(
                        ("weeklySchedule", daily, WEEKDAYS.index(day) + 1)
                        for day, daily in days.items()
                    )
                expected["weekly_schedule"] = {
                    day: _time_values_to_json(daily.daySchedule)
                    for day, daily in days.items()
                }
            if "exception_schedule" in changes:
                events = [
                    _special_event_from_json(event, value_class)
                    for event in changes["exception_schedule"]
                ]
                writes.append(
                    ("exceptionSchedule", ArrayOf(SpecialEvent)(events), None)
                )
                expected["exception_schedule"] = [
                    _special_event_to_json(event) for event in events
                ]
                if not allow_removal:
                    await self._refuse_exception_removal(
                        addr, oid, expected["exception_schedule"]
                    )
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise ScheduleError(f"invalid schedule data: {err!r}") from err
        if not writes:
            raise ScheduleError("nothing to write")

        for prop, value, index in writes:
            try:
                result = await asyncio.wait_for(
                    self._app.write_property(addr, oid, prop, value, index),
                    timeout=_WRITE_TIMEOUT,
                )
            except TimeoutError:
                raise ScheduleError(f"timeout writing {prop}") from None
            except ErrorRejectAbortNack as err:
                result = err
            # BACpypes3 may return the error instead of raising it.
            if isinstance(result, ErrorRejectAbortNack):
                raise ScheduleError(f"device rejected {prop}: {result}")

        readback = await self.read_schedule(device_address, instance)
        for key, want in expected.items():
            got = readback[key]
            # Not for the default: None is also how a Null default reads.
            if got is None and key != "schedule_default":
                raise ScheduleError(
                    f"device accepted the write but {key} could not be read back"
                )
            if key == "weekly_schedule":
                got = {day: got.get(day) for day in want}
            if got != want:
                raise ScheduleError(
                    f"device accepted the write but {key} reads back differently"
                )
        return readback

    async def _refuse_exception_removal(
        self, addr: Address, oid: ObjectIdentifier, new: list[dict[str, Any]]
    ) -> None:
        """Raise ScheduleError if writing *new* would drop existing exceptions.

        The read-back check cannot catch this: the device stores exactly
        what it was sent, the other holidays are simply gone.
        """
        current = await self._safe_read(addr, oid, "exceptionSchedule")
        if current is None:
            raise ScheduleError(
                "could not read the current exception schedule to check what "
                "would be removed; set allow_removal to write anyway"
            )
        removed = [
            entry for entry in map(_special_event_to_json, current) if entry not in new
        ]
        if removed:
            periods = "; ".join(json.dumps(entry["period"]) for entry in removed[:5])
            raise ScheduleError(
                f"this would remove {len(removed)} exception(s) the device "
                f"currently has ({periods}{' …' if len(removed) > 5 else ''}). "
                "Include the ones to keep, or set allow_removal to remove them"
            )

    # ------------------------------------------------------------------
    # COV (Change of Value) subscriptions
    # ------------------------------------------------------------------

    async def subscribe_cov(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        callback: Callable[[str, dict[str, Any]], None],
        lifetime: int = 300,
    ) -> str | None:
        """Subscribe to Change of Value notifications for one object.

        BACpypes3 COV uses an async context manager (change_of_value)
        that keeps a queue of incoming property-value notifications.  We
        start a long-running task that reads from the queue and invokes
        callback for each notification.

        If the device does not support COV or the subscription fails,
        returns None so the caller can fall back to polling.

        Args:
            device_address: Target device address.
            object_type: Object type integer.
            instance: Object instance number.
            callback: callback(obj_key, {"presentValue": v, ...})
                      invoked on each COV notification.
            lifetime: COV subscription lifetime in seconds.  BACpypes3
                      automatically renews the subscription before it
                      expires when using the context manager.

        Returns:
            A subscription key string on success, or None on failure.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        type_str = self._int_to_object_type_str(object_type)
        oid = ObjectIdentifier((type_str, instance))
        sub_key = f"{device_address}:{object_type}:{instance}"
        obj_key = f"{object_type}:{instance}"
        if self.cov_subscription_active(sub_key):
            # A second reader would replace this one without stopping it: two
            # subscriptions on the device, one never cancelled.
            return sub_key

        # Event set by _cov_reader_task once the subscription context manager
        # has entered (i.e. the device acknowledged the SubscribeCOV request).
        # Also set on failure so subscribe_cov() is never left waiting forever.
        ready_event: asyncio.Event = asyncio.Event()
        stop_event: asyncio.Event = asyncio.Event()

        try:
            _LOGGER.debug(
                "Subscribing to COV for %s:%d at %s",
                type_str,
                instance,
                _mask_address(device_address),
            )

            task = asyncio.create_task(
                self._cov_reader_task(
                    addr,
                    oid,
                    lifetime,
                    sub_key,
                    obj_key,
                    callback,
                    ready_event,
                    stop_event,
                    self._stable_cov_process_id(addr, object_type, instance),
                )
            )
            self._cov_tasks[sub_key] = task
            self._cov_stop_events[sub_key] = stop_event

            # Wait for the subscription to be confirmed (or to fail) rather
            # than sleeping a fixed 0.5 s.  BACpypes3 enters the async-with
            # block only after the SubscribeCOV is acknowledged by the device,
            # so ready_event being set means the subscription is truly active.
            try:
                await asyncio.wait_for(ready_event.wait(), timeout=10.0)
            except asyncio.CancelledError:
                # Cancelled (unload, reconnect): the reader would otherwise
                # complete the subscription without anyone tracking it.
                task.cancel()
                self._cov_tasks.pop(sub_key, None)
                self._cov_stop_events.pop(sub_key, None)
                raise
            except TimeoutError:
                _LOGGER.warning(
                    "COV subscription timed out for %s:%d at %s. Falling back to polling.",
                    type_str,
                    instance,
                    _mask_address(device_address),
                )
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        _LOGGER.debug(
                            "Error awaiting cancelled COV task for %s",
                            _mask_address(sub_key),
                            exc_info=True,
                        )
                self._cov_tasks.pop(sub_key, None)
                self._cov_stop_events.pop(sub_key, None)
                return None

            if task.done():
                # Task exited before or immediately after setting the event — failure
                _LOGGER.warning(
                    "COV subscription rejected for %s:%d at %s. Falling back to polling.",
                    type_str,
                    instance,
                    _mask_address(device_address),
                )
                self._cov_tasks.pop(sub_key, None)
                self._cov_stop_events.pop(sub_key, None)
                return None

            _LOGGER.info("COV subscription active for %s:%d", type_str, instance)
            return sub_key

        except (ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            _LOGGER.warning(
                "COV subscription failed for %s:%d at %s: %s. Falling back to polling.",
                type_str,
                instance,
                _mask_address(device_address),
                exc,
            )
            self._cov_tasks.pop(sub_key, None)
            self._cov_stop_events.pop(sub_key, None)
            return None

    async def _cov_reader_task(
        self,
        addr: IPv4Address,
        oid: ObjectIdentifier,
        lifetime: int,
        sub_key: str,
        obj_key: str,
        callback: Callable[[str, dict[str, Any]], None],
        ready_event: asyncio.Event,
        stop_event: asyncio.Event,
        subscriber_process_identifier: int | None = None,
    ) -> None:
        """Long-running task that reads from a COV subscription queue.

        Uses the BACpypes3 change_of_value() async context manager.
        The context manager handles subscription, renewal, and
        unsubscription automatically.

        Sets *ready_event* as soon as the subscription context is entered
        (device acknowledged) so subscribe_cov() can stop waiting.
        Also sets it on failure so the caller is never left blocked.

        Batches all property changes queued from a single notification
        into one callback call by yielding briefly after the first value
        and draining any immediately-available follow-up properties.

        *stop_event* lets unsubscribe_cov() end the loop by breaking out
        (context exits normally) instead of via task.cancel(): BACpypes3's
        SubscriptionContextManager.__aexit__() only sends the remote
        unsubscribe request when the context exits without an exception,
        so a CancelledError raised inside `async with scm:` would abandon
        the subscription on the device until its lifetime expires (#29).
        """
        renewal_failed = None
        try:
            scm = self._app.change_of_value(
                addr,
                oid,
                subscriber_process_identifier=subscriber_process_identifier,
                lifetime=lifetime,
            )
            renewal_failed = _watch_renewals(scm)
            async with scm:
                ready_event.set()  # Subscription confirmed — unblock subscribe_cov()
                while True:
                    # Wait for the first property change from this notification,
                    # or for a graceful-stop signal from unsubscribe_cov().
                    result = await self._get_value_or_stop(
                        scm, stop_event, renewal_failed
                    )
                    if result is None:
                        _stop_renewals(scm, renewal_failed)
                        break
                    prop_id, value = result
                    prop_key = self._HYPHEN_TO_CAMEL.get(str(prop_id), str(prop_id))
                    changes: dict[str, Any] = {prop_key: self._coerce_value(value)}
                    # Yield so the event loop can deliver any other properties
                    # queued from the same ConfirmedCOVNotification, then drain
                    # them — this produces one callback call per notification
                    # instead of one per property.
                    await asyncio.sleep(0)
                    try:
                        while True:
                            extra_id, extra_val = await asyncio.wait_for(
                                scm.get_value(), timeout=0.05
                            )
                            extra_key = self._HYPHEN_TO_CAMEL.get(
                                str(extra_id), str(extra_id)
                            )
                            changes[extra_key] = self._coerce_value(extra_val)
                    except TimeoutError:
                        pass
                    _LOGGER.debug(
                        "COV notification %s: %s", _mask_address(sub_key), changes
                    )
                    try:
                        callback(obj_key, changes)
                    except Exception:
                        _LOGGER.exception(
                            "Error in COV callback for %s", _mask_address(sub_key)
                        )
        except asyncio.CancelledError:
            _LOGGER.debug("COV task cancelled for %s", _mask_address(sub_key))
        except _CovRenewalFailed as exc:
            self._cov_tasks.pop(sub_key, None)
            self._cov_stop_events.pop(sub_key, None)
            _LOGGER.info(
                "COV renewal failed for %s (%s); it is subscribed again after "
                "the next successful poll",
                _mask_address(sub_key),
                exc,
            )
        except (ErrorRejectAbortNack, Exception) as exc:
            if not ready_event.is_set():
                ready_event.set()  # Unblock subscribe_cov() on failure
            # Clean up stale task reference (handles mid-run / renewal failures)
            self._cov_tasks.pop(sub_key, None)
            self._cov_stop_events.pop(sub_key, None)
            # Known device-capability rejections are expected — log quietly.
            # Full tracebacks are only useful for unexpected errors.
            _KNOWN_COV_REJECTIONS = (
                "optional-functionality-not-supported",
                "object-unknown",
                "no-space-to-add-list-element",
                "inconsistent-parameters",
            )
            exc_str = str(exc).lower()
            if any(r in exc_str for r in _KNOWN_COV_REJECTIONS):
                _LOGGER.debug(
                    "COV not supported by device for %s (falling back to polling): %s",
                    _mask_address(sub_key),
                    exc,
                )
            else:
                _LOGGER.warning(
                    "COV task ended unexpectedly for %s",
                    _mask_address(sub_key),
                    exc_info=True,
                )
        finally:
            if renewal_failed is not None:
                _stop_renewals(scm, renewal_failed)

    async def unsubscribe_cov(self, sub_key: str) -> None:
        """Cancel a COV subscription, notifying the device before teardown.

        Signals the reader task's stop_event so it exits its `async with
        scm:` block normally, letting BACpypes3 send the remote
        unsubscribe request — task.cancel() alone raises CancelledError
        inside that block, which makes BACpypes3 abandon the context
        without notifying the device (issue #29). Only falls back to
        cancel() if the graceful exit doesn't finish in time.
        """
        task = self._cov_tasks.pop(sub_key, None)
        stop_event = self._cov_stop_events.pop(sub_key, None)
        if task is None or task.done():
            return

        if stop_event is not None:
            stop_event.set()
            try:
                await asyncio.wait_for(asyncio.shield(task), _COV_CANCEL_TIMEOUT)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                pass

        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        _LOGGER.debug("COV unsubscribed: %s", _mask_address(sub_key))

    @staticmethod
    async def _get_value_or_stop(
        scm: SubscriptionContextManager,
        stop_event: asyncio.Event,
        renewal_failed: asyncio.Event | None = None,
    ) -> tuple[Any, Any] | None:
        """Await scm.get_value(), or return None if *stop_event* fires first.

        Lets a reader task's while-loop end via a normal `break` — exiting
        its `async with scm:` block without an exception — so
        unsubscribe_cov()/unsubscribe_cov_property() can request a clean
        shutdown that BACpypes3 will actually forward to the device.
        Raises _CovRenewalFailed when *renewal_failed* fires first.
        """
        get_task = asyncio.ensure_future(scm.get_value())
        stop_task = asyncio.ensure_future(stop_event.wait())
        tasks = [get_task, stop_task]
        if renewal_failed is not None:
            tasks.append(asyncio.ensure_future(renewal_failed.wait()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if stop_task in done:
                return None
            if get_task not in done:
                raise _CovRenewalFailed(renewal_failed.error)
            return get_task.result()
        finally:
            for pending_task in tasks:
                if not pending_task.done():
                    pending_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pending_task

    def cov_subscription_active(self, sub_key: str) -> bool:
        """True while the reader task of (property) subscription *sub_key* runs."""
        task = self._cov_tasks.get(sub_key) or self._cov_property_tasks.get(sub_key)
        return task is not None and not task.done()

    async def unsubscribe_all_cov(self) -> None:
        """Cancel all COV subscriptions."""
        for sub_key in list(self._cov_tasks):
            await self.unsubscribe_cov(sub_key)

    # ------------------------------------------------------------------
    # SubscribeCOVProperty — live metadata push (issue #26)
    # ------------------------------------------------------------------

    def _stable_cov_process_id(
        self,
        address: Address,
        object_type: int,
        instance: int,
        property_name: str | None = None,
    ) -> int:
        """Subscriber process id that is the same for an object on every run.

        A fresh id after each Home Assistant restart left the previous
        subscriptions occupying the device's COV slots until their lifetime
        ran out (#52). With the same subscriber address, process id and
        object, the device replaces the old subscription instead. An id
        already in use in this run (a hash collision) moves to the next.
        """
        digest = hashlib.sha256(
            f"{object_type}:{instance}:{property_name or ''}".encode()
        ).digest()
        pid = int.from_bytes(digest[:4], "big") % ((1 << 22) - 1) + 1
        while (address, pid) in self._app._cov_contexts:
            pid = pid % ((1 << 22) - 1) + 1
        return pid

    @staticmethod
    def _coerce_cov_property_value(property_name: str, value: Any) -> Any:
        """Coerce a COV-Property notification value for storage.

        Mirrors how _build_metadata() coerces the same properties.
        "units" must stay the hyphenated string form (e.g.
        "degrees-celsius") — EngineeringUnits is an int subclass, so the
        generic _coerce_value() path would silently return a bare integer
        instead.
        """
        if value is None:
            return None
        if property_name == "units":
            return str(value)
        return BACnetClient._coerce_value(value)

    async def subscribe_cov_property(
        self,
        device_address: str,
        object_type: int,
        instance: int,
        property_name: str,
        callback: Callable[[str, str, Any], None],
        lifetime: int = 300,
    ) -> str | None:
        """Subscribe to live COV-Property notifications for one property.

        Uses SubscribeCOVProperty (ASHRAE 135-2012 Addendum ar) to get
        pushed updates when a specific non-presentValue property changes —
        e.g. units or description — instead of periodically re-reading it.
        Not every device implements this addendum; on rejection this
        returns None so the caller falls back to the existing
        ReadProperty-based refresh (issue #26).

        Args:
            device_address: Target device address.
            object_type: BACnet object type integer.
            instance: Object instance number.
            property_name: BACnet camelCase property name (e.g. "units").
            callback: callback(obj_key, property_name, value) invoked on
                      each notification.
            lifetime: Subscription lifetime in seconds.

        Returns:
            A subscription key string on success, or None on failure.
        """
        if self._app is None:
            raise RuntimeError("Client not connected")

        addr = Address(device_address)
        type_str = self._int_to_object_type_str(object_type)
        oid = ObjectIdentifier((type_str, instance))
        sub_key = f"{device_address}:{object_type}:{instance}:{property_name}"
        obj_key = f"{object_type}:{instance}"
        if self.cov_subscription_active(sub_key):
            return sub_key  # see subscribe_cov()

        ready_event: asyncio.Event = asyncio.Event()
        stop_event: asyncio.Event = asyncio.Event()

        try:
            subscriber_process_identifier = self._stable_cov_process_id(
                addr, object_type, instance, property_name
            )
            scm = _PropertyCOVSubscriptionContextManager(
                self._app,
                addr,
                oid,
                subscriber_process_identifier,
                True,
                lifetime,
                monitored_property_identifier=property_name,
            )

            task = asyncio.create_task(
                self._cov_property_reader_task(
                    scm,
                    sub_key,
                    obj_key,
                    property_name,
                    callback,
                    ready_event,
                    stop_event,
                )
            )
            self._cov_property_tasks[sub_key] = task
            self._cov_property_stop_events[sub_key] = stop_event

            try:
                await asyncio.wait_for(ready_event.wait(), timeout=10.0)
            except asyncio.CancelledError:
                task.cancel()
                self._cov_property_tasks.pop(sub_key, None)
                self._cov_property_stop_events.pop(sub_key, None)
                raise
            except TimeoutError:
                _LOGGER.warning(
                    "COV-Property subscription (%s) timed out for %s:%d at %s.",
                    property_name,
                    type_str,
                    instance,
                    _mask_address(device_address),
                )
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        _LOGGER.debug(
                            "Error awaiting cancelled COV task for %s",
                            _mask_address(sub_key),
                            exc_info=True,
                        )
                self._cov_property_tasks.pop(sub_key, None)
                self._cov_property_stop_events.pop(sub_key, None)
                return None

            if task.done():
                _LOGGER.info(
                    "COV-Property subscription (%s) rejected for %s:%d at %s "
                    "— device likely does not support Addendum ar.",
                    property_name,
                    type_str,
                    instance,
                    _mask_address(device_address),
                )
                self._cov_property_tasks.pop(sub_key, None)
                self._cov_property_stop_events.pop(sub_key, None)
                return None

            _LOGGER.info(
                "COV-Property subscription active: %s for %s:%d",
                property_name,
                type_str,
                instance,
            )
            return sub_key

        except (ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            _LOGGER.info(
                "COV-Property subscription (%s) failed for %s:%d at %s: %s.",
                property_name,
                type_str,
                instance,
                _mask_address(device_address),
                exc,
            )
            self._cov_property_tasks.pop(sub_key, None)
            self._cov_property_stop_events.pop(sub_key, None)
            return None

    async def _cov_property_reader_task(
        self,
        scm: _PropertyCOVSubscriptionContextManager,
        sub_key: str,
        obj_key: str,
        property_name: str,
        callback: Callable[[str, str, Any], None],
        ready_event: asyncio.Event,
        stop_event: asyncio.Event,
    ) -> None:
        """Long-running task that reads from a COV-Property subscription queue.

        Mirrors _cov_reader_task above but for a single monitored property
        instead of presentValue/statusFlags (issue #26). See _cov_reader_task
        for why *stop_event* (rather than task.cancel()) is used to end the
        loop (issue #29).
        """
        renewal_failed = _watch_renewals(scm)
        try:
            async with scm:
                ready_event.set()
                while True:
                    result = await self._get_value_or_stop(
                        scm, stop_event, renewal_failed
                    )
                    if result is None:
                        _stop_renewals(scm, renewal_failed)
                        break
                    prop_id, value = result
                    coerced = self._coerce_cov_property_value(property_name, value)
                    _LOGGER.debug(
                        "COV-Property notification %s: %s=%r",
                        _mask_address(sub_key),
                        prop_id,
                        coerced,
                    )
                    try:
                        callback(obj_key, property_name, coerced)
                    except Exception:
                        _LOGGER.exception(
                            "Error in COV-Property callback for %s",
                            _mask_address(sub_key),
                        )
        except asyncio.CancelledError:
            _LOGGER.debug("COV-Property task cancelled for %s", _mask_address(sub_key))
        except _CovRenewalFailed as exc:
            self._cov_property_tasks.pop(sub_key, None)
            self._cov_property_stop_events.pop(sub_key, None)
            _LOGGER.info(
                "COV-Property renewal failed for %s (%s); it is subscribed "
                "again after the next successful poll",
                _mask_address(sub_key),
                exc,
            )
        except (ErrorRejectAbortNack, Exception) as exc:  # noqa: BLE001
            if not ready_event.is_set():
                ready_event.set()
            self._cov_property_tasks.pop(sub_key, None)
            self._cov_property_stop_events.pop(sub_key, None)
            _LOGGER.debug(
                "COV-Property not supported by device for %s (falling back to "
                "ReadProperty refresh): %s",
                _mask_address(sub_key),
                exc,
            )
        finally:
            _stop_renewals(scm, renewal_failed)

    async def unsubscribe_cov_property(self, sub_key: str) -> None:
        """Cancel a COV-Property subscription, notifying the device first.

        See unsubscribe_cov() — the same task.cancel()-abandons-the-context
        issue (#29) applies to COV-Property subscriptions.
        """
        task = self._cov_property_tasks.pop(sub_key, None)
        stop_event = self._cov_property_stop_events.pop(sub_key, None)
        if task is None or task.done():
            return

        if stop_event is not None:
            stop_event.set()
            try:
                await asyncio.wait_for(asyncio.shield(task), _COV_CANCEL_TIMEOUT)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                pass

        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        _LOGGER.debug("COV-Property unsubscribed: %s", _mask_address(sub_key))

    async def unsubscribe_all_cov_property(self) -> None:
        """Cancel all COV-Property subscriptions."""
        for sub_key in list(self._cov_property_tasks):
            await self.unsubscribe_cov_property(sub_key)

    # ------------------------------------------------------------------
    # Value conversion helpers
    # ------------------------------------------------------------------

    @classmethod
    def _prop_camel(cls, prop_id: Any) -> str:
        """camelCase name of a property identifier from a response."""
        name = cls._HYPHEN_TO_CAMEL.get(str(prop_id))
        if name is not None:
            return name
        try:
            return cls.normalize_property(str(prop_id))
        except ValueError:
            return str(prop_id)

    @classmethod
    def _poll_value(cls, prop: str, value: Any) -> Any:
        """presentValue/statusFlags as before; extra properties as JSON data."""
        if prop in ("presentValue", "statusFlags"):
            return cls._coerce_value(value)
        return _property_to_json(value)

    @staticmethod
    def _coerce_value(value: Any) -> Any:
        """Convert a BACpypes3 value to a plain Python type for JSON storage.

        Order matters: check specific BACpypes3 types before falling back to
        Python builtins, because some BACpypes3 types subclass list or int.
        """
        # Schedule presentValue arrives wrapped in AnyAtomic (any primitive).
        if isinstance(value, AnyAtomic):
            value = value.get_value()
        # BACpypes3 >= 0.0.105 returns Null for a Null-valued atomic property
        # instead of raising; str(Null) would be the bogus state "()".
        if value is None or isinstance(value, Null):
            return None
        if isinstance(value, Real | float):
            # NaN/inf (e.g. an unconnected input) is no value: Home Assistant
            # rejects it for numeric entities and it isn't valid JSON.
            number = float(value)
            return number if math.isfinite(number) else None
        if isinstance(value, Unsigned):
            return int(value)
        if isinstance(value, CharacterString):
            return str(value)
        # BitString subclasses (e.g. StatusFlags) are list subclasses.
        # str(StatusFlags([False,False,False,False])) returns '' — useless.
        # Convert to a plain list of booleans so callers get [False,False,False,False].
        if isinstance(value, list):
            return [bool(x) for x in value]
        # BACpypes3 Enumerated (used for binary PV) is an int subclass — convert to
        # a plain Python int so coordinator data stays JSON-serializable and
        # never leaks BACpypes3 objects into HA state.
        if isinstance(value, bool):
            return bool(value)
        # BinaryPV and BinaryLightingPV stay 0/1 for switch control.
        # Other enumerations keep their name (life-safety "alarm", door "lock").
        if isinstance(value, Enumerated):
            if type(value).__name__ in {"Enumerated", "BinaryPV", "BinaryLightingPV"}:
                return int(value)
            return str(value)
        if isinstance(value, int):
            return int(value)
        if isinstance(value, DateTime | DateTimePattern):
            return _format_datetime(value)
        if isinstance(value, Date | DatePattern):
            return _format_date(value)
        if isinstance(value, Time | TimePattern):
            return _format_time(value)
        if isinstance(value, bytes):
            return value.hex()
        if isinstance(value, str):
            return str(value)
        # BACnetxyColor (135-2024 §12.65.4). str() is the object repr, which
        # changes every read and is not JSON-stable.
        if isinstance(value, XYColor):
            return f"{float(value.xCoordinate):.7g},{float(value.yCoordinate):.7g}"
        # BACnetChannelValue (135-2024 §12.53.5): one chosen alternative.
        # lightingCommand and colorCommand are sequences; str() is an object repr.
        if isinstance(value, ChannelValue):
            choice = value._choice
            if not choice:
                return None
            if choice in {"lightingCommand", "colorCommand"}:
                return choice
            return BACnetClient._coerce_value(getattr(value, choice))
        # Generic fallback
        return str(value)

    @staticmethod
    def _value_for_property(type_str: str, property_name: str, value: Any) -> Any:
        """Cast *value* to the standard datatype of *property_name*.

        Proprietary or constructed properties have no simple datatype; the
        value is then sent as the matching primitive and the device decides.
        """
        object_class = get_vendor_info(0).get_object_class(ObjectType(type_str))
        datatype = (
            object_class.get_property_type(property_name) if object_class else None
        )
        if isinstance(datatype, type) and issubclass(
            datatype, Boolean | Enumerated | Real | Double | Unsigned | Integer
        ):
            if issubclass(datatype, Real | Double):
                return datatype(float(value))
            if issubclass(datatype, Boolean):
                if isinstance(value, str):
                    value = value.strip().lower() in ("true", "1", "on", "active")
                return datatype(bool(value))
            if issubclass(datatype, Enumerated) and isinstance(value, str):
                return datatype(value)
            number = float(value)
            if not number.is_integer():
                raise ValueError(f"{value!r} is not a whole number")
            return datatype(int(number))
        if isinstance(datatype, type) and issubclass(datatype, CharacterString):
            return datatype(str(value))
        if isinstance(value, bool):
            return Boolean(value)
        if isinstance(value, int):
            return Unsigned(value)
        if isinstance(value, float):
            return Real(value)
        return CharacterString(str(value))

    @staticmethod
    def _python_to_bacnet_value(value: Any, object_type: int) -> Any:
        """Convert a Python value to the appropriate BACpypes3 type.

        The correct BACnet type depends on the object type:
        - Analog types -> Real (float)
        - Binary types -> Unsigned or enumeration
        - Multi-state types -> Unsigned
        """
        if value is None:
            return Null(())

        if object_type in {
            OBJECT_TYPE_ANALOG_INPUT,
            OBJECT_TYPE_ANALOG_OUTPUT,
            OBJECT_TYPE_ANALOG_VALUE,
            # Percent, 0.0–100.0 (135-2024 §12.54.4).
            OBJECT_TYPE_LIGHTING_OUTPUT,
            OBJECT_TYPE_LOOP,
            OBJECT_TYPE_PULSE_CONVERTER,
            OBJECT_TYPE_STAGING,
        }:
            return Real(float(value))

        # BACnetChannelValue real alternative (135-2024 §12.53.5).
        # A bare Real fails the property cast: ChannelValue expects a choice.
        if object_type == OBJECT_TYPE_CHANNEL:
            return ChannelValue(real=Real(float(value)))

        if object_type == OBJECT_TYPE_LARGE_ANALOG_VALUE:
            return Double(float(value))

        if object_type == OBJECT_TYPE_INTEGER_VALUE:
            return Integer(_whole_number(value))

        if object_type in {
            OBJECT_TYPE_BINARY_INPUT,
            OBJECT_TYPE_BINARY_OUTPUT,
            OBJECT_TYPE_BINARY_VALUE,
            OBJECT_TYPE_BINARY_LIGHTING_OUTPUT,
        }:
            # BACnet binary PV is an Enumerated type: 0=inactive, 1=active
            # Using Enumerated (not Unsigned) per ASHRAE 135 - strict devices
            # will reject Unsigned for BinaryPV properties.
            return Enumerated(int(bool(value)))

        if object_type in {
            OBJECT_TYPE_MULTI_STATE_INPUT,
            OBJECT_TYPE_MULTI_STATE_OUTPUT,
            OBJECT_TYPE_MULTI_STATE_VALUE,
            # Kelvin (135-2024 §12.66.4) and remaining milliseconds (§12.57.5).
            OBJECT_TYPE_COLOR_TEMPERATURE,
            OBJECT_TYPE_TIMER,
            OBJECT_TYPE_COMMAND,
            OBJECT_TYPE_ACCUMULATOR,
            OBJECT_TYPE_POSITIVE_INTEGER_VALUE,
        }:
            return Unsigned(_whole_number(value))

        # Generic fallback
        return Real(float(value))

    # ------------------------------------------------------------------
    # Object type string - integer mapping
    # ------------------------------------------------------------------

    _TYPE_STR_TO_INT: ClassVar[dict[str, int]] = {
        # camelCase (BACpypes3 internal)
        "analogInput": OBJECT_TYPE_ANALOG_INPUT,
        "analogOutput": OBJECT_TYPE_ANALOG_OUTPUT,
        "analogValue": OBJECT_TYPE_ANALOG_VALUE,
        "binaryInput": OBJECT_TYPE_BINARY_INPUT,
        "binaryOutput": OBJECT_TYPE_BINARY_OUTPUT,
        "binaryValue": OBJECT_TYPE_BINARY_VALUE,
        "multiStateInput": OBJECT_TYPE_MULTI_STATE_INPUT,
        "multiStateOutput": OBJECT_TYPE_MULTI_STATE_OUTPUT,
        "multiStateValue": OBJECT_TYPE_MULTI_STATE_VALUE,
        "schedule": OBJECT_TYPE_SCHEDULE,
        "trendLog": OBJECT_TYPE_TREND_LOG,
        "timer": OBJECT_TYPE_TIMER,
        "channel": OBJECT_TYPE_CHANNEL,
        "lightingOutput": OBJECT_TYPE_LIGHTING_OUTPUT,
        "color": OBJECT_TYPE_COLOR,
        "colorTemperature": OBJECT_TYPE_COLOR_TEMPERATURE,
        # hyphenated (ASHRAE 135 / BACpypes3 str() output)
        "analog-input": OBJECT_TYPE_ANALOG_INPUT,
        "analog-output": OBJECT_TYPE_ANALOG_OUTPUT,
        "analog-value": OBJECT_TYPE_ANALOG_VALUE,
        "binary-input": OBJECT_TYPE_BINARY_INPUT,
        "binary-output": OBJECT_TYPE_BINARY_OUTPUT,
        "binary-value": OBJECT_TYPE_BINARY_VALUE,
        "multi-state-input": OBJECT_TYPE_MULTI_STATE_INPUT,
        "multi-state-output": OBJECT_TYPE_MULTI_STATE_OUTPUT,
        "multi-state-value": OBJECT_TYPE_MULTI_STATE_VALUE,
        "lighting-output": OBJECT_TYPE_LIGHTING_OUTPUT,
        "color-temperature": OBJECT_TYPE_COLOR_TEMPERATURE,
    }

    # Property name conversions for ReadPropertyMultiple (RPM uses hyphenated names)
    _CAMEL_TO_HYPHEN: ClassVar[dict[str, str]] = {
        "presentValue": "present-value",
        "statusFlags": "status-flags",
        "outOfService": "out-of-service",
        "priorityArray": "priority-array",
        "covIncrement": "cov-increment",
        "objectName": "object-name",
        "stateText": "state-text",
        "numberOfStates": "number-of-states",
        "minPresValue": "min-pres-value",
        "maxPresValue": "max-pres-value",
    }
    _HYPHEN_TO_CAMEL: ClassVar[dict[str, str]] = {
        v: k for k, v in _CAMEL_TO_HYPHEN.items()
    }

    # Use hyphenated names for BACpypes3 ObjectIdentifier construction
    # (matching ASHRAE 135 and BACpypes3's native convention)
    _INT_TO_TYPE_STR: ClassVar[dict[int, str]] = {
        OBJECT_TYPE_ANALOG_INPUT: "analog-input",
        OBJECT_TYPE_ANALOG_OUTPUT: "analog-output",
        OBJECT_TYPE_ANALOG_VALUE: "analog-value",
        OBJECT_TYPE_BINARY_INPUT: "binary-input",
        OBJECT_TYPE_BINARY_OUTPUT: "binary-output",
        OBJECT_TYPE_BINARY_VALUE: "binary-value",
        OBJECT_TYPE_MULTI_STATE_INPUT: "multi-state-input",
        OBJECT_TYPE_MULTI_STATE_OUTPUT: "multi-state-output",
        OBJECT_TYPE_MULTI_STATE_VALUE: "multi-state-value",
        OBJECT_TYPE_SCHEDULE: "schedule",
        OBJECT_TYPE_TREND_LOG: "trend-log",
        OBJECT_TYPE_TIMER: "timer",
        OBJECT_TYPE_CHANNEL: "channel",
        OBJECT_TYPE_LIGHTING_OUTPUT: "lighting-output",
        OBJECT_TYPE_COLOR: "color",
        OBJECT_TYPE_COLOR_TEMPERATURE: "color-temperature",
    }

    @classmethod
    def _object_type_str_to_int(cls, type_str: str | int) -> int | None:
        """Convert BACpypes3 object type string to integer ID.

        BACpypes3 ObjectType is an int subclass with a custom __str__
        that returns hyphenated names (e.g. 'analog-input').  We always
        return a plain int to avoid surprises after JSON round-tripping.

        Accepts both camelCase ('analogInput') and hyphenated ('analog-input')
        formats, case-insensitively.
        """
        if isinstance(type_str, int):
            return int(type_str)  # strip ObjectType wrapper → plain int
        s = str(type_str)
        # Direct lookup (handles both camelCase and hyphenated)
        result = cls._TYPE_STR_TO_INT.get(s)
        if result is not None:
            return result
        # Case-insensitive fallback
        s_lower = s.lower()
        for key, val in cls._TYPE_STR_TO_INT.items():
            if key.lower() == s_lower:
                return val
        # Any other standard type (e.g. "trend-log") by its BACnet name.
        try:
            return int(ObjectType(s))
        except (ValueError, TypeError):
            return None

    @classmethod
    def _int_to_object_type_str(cls, type_int: int) -> str:
        """Convert integer object type to BACpypes3 type string."""
        return cls._INT_TO_TYPE_STR.get(type_int) or str(ObjectType(type_int))


def _register_standard_object_names() -> None:
    """Fill Clause 21 hyphenated names for every imported object type.

    ReadPropertyMultiple skips a type that has no entry in _INT_TO_TYPE_STR,
    which drops the object from polls even after it was imported.
    """
    for type_id in SUPPORTED_OBJECT_TYPES:
        hyphen = str(ObjectType(type_id))
        BACnetClient._INT_TO_TYPE_STR.setdefault(type_id, hyphen)
        BACnetClient._TYPE_STR_TO_INT.setdefault(hyphen, type_id)


_register_standard_object_names()
