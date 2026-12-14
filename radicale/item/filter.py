# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2008 Nicolas Kandel
# Copyright © 2008 Pascal Halter
# Copyright © 2008-2015 Guillaume Ayoub
# Copyright © 2017-2021 Unrud <unrud@outlook.com>
# Copyright © 2023-2024 Ray <ray@react0r.com>
# Copyright © 2024-2025 Peter Bieringer <pb@bieringer.de>
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.


import calendar
import logging
import math
import sys
import threading
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from typing import (Any, Callable, Iterable, Iterator, List, Optional,
                    Sequence, Tuple, Union)

import dateutil.rrule
import vobject

from radicale import item, xmlutils
from radicale.log import logger
from radicale.utils import format_ut

DAY: timedelta = timedelta(days=1)
SECOND: timedelta = timedelta(seconds=1)
DATETIME_MIN: datetime = datetime.min.replace(tzinfo=timezone.utc)
DATETIME_MAX: datetime = datetime.max.replace(tzinfo=timezone.utc)
TIMESTAMP_MIN: int = math.floor(DATETIME_MIN.timestamp())
TIMESTAMP_MAX: int = math.ceil(DATETIME_MAX.timestamp())

if sys.version_info < (3, 10):
    TRIGGER = Union[datetime, None]
else:
    TRIGGER = datetime | None


def date_to_datetime(d: date, tzinfo=vobject.icalendar.utc) -> datetime:
    """Transform any date to a UTC datetime.

    If ``d`` is a datetime without timezone, return as UTC datetime. If ``d``
    is already a datetime with timezone, return as is.

    """
    if not isinstance(d, datetime):
        d = datetime.combine(d, datetime.min.time())
    if not d.tzinfo:
        # NOTE: using vobject's UTC as it wasn't playing well with datetime's.
        d = d.replace(tzinfo=tzinfo)
    return d


def parse_time_range(time_filter: ET.Element) -> Tuple[datetime, datetime]:
    start_text = time_filter.get("start")
    end_text = time_filter.get("end")
    if start_text:
        start = datetime.strptime(
            start_text, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc)
    else:
        start = DATETIME_MIN
    if end_text:
        end = datetime.strptime(
            end_text, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc)
    else:
        end = DATETIME_MAX
    return start, end


def time_range_timestamps(time_filter: ET.Element) -> Tuple[int, int]:
    start, end = parse_time_range(time_filter)
    return (math.floor(start.timestamp()), math.ceil(end.timestamp()))


def _capped_iter(iterable: Iterable[date], limit: int) -> Iterator[date]:
    """Yield at most ``limit`` items from ``iterable``.

    This bounds the work spent enumerating occurrences of a recurrence
    rule: an infinite rule with a fine frequency (e.g. SECONDLY) and a
    DTSTART far before the queried time range would otherwise force the
    server to enumerate every occurrence from DTSTART on. ``limit`` <= 0
    means no cap.
    """
    if limit <= 0:
        yield from iterable
        return
    count = 0
    for value in iterable:
        count += 1
        if count > limit:
            logger.warning(
                "item/filter: occurrence limit of %d hit, stopping "
                "enumeration of recurrence rule", limit)
            return
        yield value


# Work budget for expanding a set of recurrence rules: dateutil checks COUNT
# and UNTIL only on a match, so a rule that rarely or never matches is
# otherwise scanned up to the year 9999. Scanning uses the budget up, and
# each occurrence found tops it up by RRULE_SCAN_WORK_PER_OCCURRENCE (up to
# the full budget). One unit is about one scanned day of a FREQ=DAILY rule,
# see _scan_work(). Work is counted, not timed, so that the result does not
# depend on the speed of the machine.
RRULE_SCAN_WORK: int = 400 * 366
RRULE_SCAN_WORK_PER_OCCURRENCE: int = 366

_NO_OCCURRENCE: Any = object()


class RruleScanLimit(ValueError):

    def __init__(self) -> None:
        super().__init__("Recurrence rule takes too much work to expand")


class _Scan:
    """The work that one limited expansion has left."""

    left: int

    def __init__(self, left: int) -> None:
        self.left = left


class _ScanThread(threading.local):
    """The limited expansion whose rule iterators this thread is creating."""

    scan: Optional[_Scan] = None


_rrule_scan = _ScanThread()


def _most_days(rule: Any) -> int:
    """Return the most days of a period that the BYxxx lists of ``rule``, a
    ``dateutil.rrule.rrule`` of FREQ=DAILY or coarser, can leave.
    """
    days = (366, 31, 7, 1)[rule._freq]
    # Only a year has more than one month to look at.
    named = 1
    if rule._freq == dateutil.rrule.YEARLY:
        named = len(rule._bymonth or ())
    months = named or 12
    most = [days, 31 * months]
    monthdays = len(rule._bymonthday or ()) + len(rule._bynmonthday or ())
    if monthdays:
        most.append(monthdays * months)
    if rule._byweekday:
        most.append(len(rule._byweekday) * min(5 * months, (days + 6) // 7))
    if rule._bynweekday:
        # dateutil looks for them in each BYMONTH month, or else in the year.
        most.append(len(rule._bynweekday) * (named or 1))
    if rule._byyearday:
        most.append(len(rule._byyearday))
    if rule._byweekno:
        most.append(7 * len(rule._byweekno) + 7)
    if rule._byeaster:
        most.append(len(rule._byeaster))
    return min(most)


def _existing(values: Iterable[int], top: int) -> int:
    """Return how many of ``values`` are hours, minutes or seconds that
    exist, which are those below ``top``.
    """
    return sum(1 for value in values if 0 <= value < top)


def _scan_work(rule: Any) -> Tuple[int, int, int, int]:
    """Estimate the work of dateutil for ``rule``, a ``dateutil.rrule.rrule``.

    Return the units of one scanned period and, for FREQ=MINUTELY and
    SECONDLY only, what the days that the scan moves on cost on top of
    them: a number of units, the number of days that they are for, and
    the days to charge before the first period.

    The estimates follow what ``rrule._iter`` does per period. They are meant
    to be too high where dateutil does much work per period, so that no rule
    scans much longer per unit than a plain FREQ=DAILY rule;
    test_rrule_scan_budget.py checks that with random rules.
    """
    freq = rule._freq
    # dateutil takes any integer: zero repeats the period, and a negative
    # one scans backward (see below).
    interval = max(rule._interval, 1)
    # Each scanned day is looked up in every BYxxx list of days: 64 lookups
    # are about one unit.
    lookups = (len(rule._bymonth or ()) + len(rule._bymonthday or ()) +
               len(rule._bynmonthday or ()) + len(rule._byweekday or ()) +
               2 * len(rule._byyearday or ()))
    # BYWEEKNO is worked out for each year that the scan enters, which can
    # be every period of a year, or every day for a finer frequency. BYDAY
    # with a number, which dateutil keeps for YEARLY and MONTHLY only, is
    # worked out for each month.
    periods = (1, 12, 52, 365, 365, 365, 365)[freq]
    weeks = 4 * len(rule._byweekno or ()) * min(interval, periods) // periods
    numbered = len(rule._bynweekday or ())
    # Each BYSETPOS position goes through the days of the period, and
    # through the results of the positions before it.
    positions = len(rule._bysetpos or ())
    # BYEASTER, which dateutil keeps with its duplicates, is marked again
    # for each month that the scan enters: a period at most.
    work = weeks + 2 * positions + len(rule._byeaster or ()) // 32
    # Without BYSETPOS, a day that the lists leave gives a result at each
    # time of the day (BYHOUR, BYMINUTE and BYSECOND), also where no
    # occurrence tops the budget up for it: before DTSTART, and where an
    # EXRULE takes it. The first result is part of the period.
    if freq < dateutil.rrule.HOURLY and not positions:
        work += _most_days(rule) * len(rule._timeset) - 1
    if freq == dateutil.rrule.YEARLY:
        return (work + 24 + 366 * lookups // 64 + 2 * positions +
                numbered * (len(rule._bymonth or ()) or 1)), 0, 1, 1
    if freq == dateutil.rrule.MONTHLY:
        return work + 4 + 31 * lookups // 64 + numbered, 0, 1, 1
    # From WEEKLY on, a period in another month is reached month by month,
    # and a jump to the next entry of a list can take that many periods.
    if freq == dateutil.rrule.WEEKLY:
        return work + 2 + 7 * lookups // 64 + interval * 7 // 30, 0, 1, 1
    work += 1 + lookups // 64
    if freq == dateutil.rrule.DAILY:
        return work + interval // 30, 0, 1, 1
    # For the finer frequencies, dateutil keeps hours, minutes and seconds
    # that do not exist. They are never reached, but every search of a list
    # goes through them.
    hours = rule._byhour or ()
    minutes = rule._byminute or ()
    seconds = rule._bysecond or ()
    if freq == dateutil.rrule.HOURLY:
        # The times of the hour are built at every period, and the next
        # hour of BYHOUR is looked for in steps of INTERVAL.
        return (work + 2 + len(minutes) * len(seconds) +
                24 * len(hours) // (max(_existing(hours, 24), 1) * 64) +
                interval * (24 if hours else 1) // (30 * 24)), 0, 1, 1
    # MINUTELY and SECONDLY step through the times that BYHOUR and BYMINUTE
    # exclude, at most a day of them for each day, within one period or
    # spread over the periods of the day. With a list for their own unit
    # (``own``) they jump to its next entry instead, which walks up to 60
    # steps.
    if freq == dateutil.rrule.MINUTELY:
        day, own = 24 * 60, minutes
        work += len(seconds)
        excluded = 24 - _existing(hours, 24) if hours else 0
        searched = len(hours)
    else:
        day, own = 24 * 60 * 60, seconds
        excluded = 24 * 60 - ((_existing(hours, 24) if hours else 24) *
                              (_existing(minutes, 60) if minutes else 60))
        searched = len(hours) + len(minutes)
    work += interval * (60 if own else 1) // (30 * day)
    # Each step searches the lists that are given: four plain steps are
    # about one unit, and so are 64 entries.
    step = searched // 64
    if own:
        entries = _existing(own, 60)
        step += 60 * len(own) // (max(entries, 1) * 64)
        work, day_work, days = work + step + 6, excluded * entries * (step + 4), 1
    else:
        work += step + 2
        day_work, days = excluded * 60 * (4 * step + 1), interval * 4
    if rule._interval < 0:
        # Backward, the scan does not leave a day that the lists exclude:
        # every period takes the steps of a day.
        return work + day_work // days, 0, 1, 1
    # The steps of a period go on until they reach an allowed time, at the
    # latest when the times of the day repeat, or leave the calendar: the
    # days of that jump are charged in advance, as nothing may come after
    # it.
    jump = min(interval // math.gcd(interval, day),
               (date.max.year - rule._dtstart.year + 1) * 366)
    return work, day_work, days, jump


def _install_rrule_scan_limit() -> bool:
    """Make dateutil charge the scans of a limited expansion to its budget.

    dateutil has no hook for a limit. Its ``rrule._iter`` creates one
    ``_iterinfo`` per iteration of a rule and calls one of the day set
    methods of it per scanned period, so an ``_iterinfo`` that is created
    during a limited expansion charges that expansion at each call. Any
    other one is the unchanged class of dateutil.

    Return whether dateutil is as expected, and the limit in place.
    """
    plain: Any = getattr(dateutil.rrule, "_iterinfo", None)
    base: Any = getattr(dateutil.rrule, "rrulebase", None)
    try:
        for name in ("ydayset", "mdayset", "wdayset", "ddayset"):
            getattr(plain, name)
        getattr(base, "_invalidate_cache")
        for freq in ("YEARLY", "SECONDLY"):
            _scan_work(dateutil.rrule.rrulestr("FREQ=%s;COUNT=1" % freq))
    except Exception as e:
        logger.warning("item/filter: python-dateutil internals changed, "
                       "recurrence rule scans are not limited: %s", e)
        return False

    def charged(name: str) -> Callable[..., Any]:
        original = getattr(plain, name)

        def dayset(self: Any, year: int, month: int, day: int) -> Any:
            scan = self._scan
            scan.left = left = scan.left - self._work
            if left < 0:
                raise RruleScanLimit()
            return original(self, year, month, day)
        return dayset

    ddayset = plain.ddayset

    def charged_by_day(self: Any, year: int, month: int, day: int) -> Any:
        scan = self._scan
        left = scan.left - self._work
        if self._date != (year, month, day):
            # With a large INTERVAL, a period can be days after the last
            # one, and is reached month by month.
            ordinal = date(year, month, day).toordinal()
            days = ordinal - (self._ordinal or ordinal - self._jump)
            left -= self._day_work * days // self._days + days // 30
            self._date = (year, month, day)
            self._ordinal = ordinal
        scan.left = left
        if left < 0:
            raise RruleScanLimit()
        return ddayset(self, year, month, day)

    class LimitedIterinfo(plain):

        def __init__(self, rule: Any, scan: _Scan, work: int) -> None:
            super().__init__(rule)
            self._scan = scan
            self._work = work

        ydayset = charged("ydayset")
        mdayset = charged("mdayset")
        wdayset = charged("wdayset")
        ddayset = charged("ddayset")

    class LimitedByDayIterinfo(LimitedIterinfo):

        def __init__(self, rule: Any, scan: _Scan, work: int,
                     day_work: int, days: int, jump: int) -> None:
            super().__init__(rule, scan, work)
            self._day_work = day_work
            self._days = days
            self._jump = jump
            self._date: Optional[Tuple[int, int, int]] = None
            self._ordinal: Optional[int] = None

        ddayset = charged_by_day

    def iterinfo(rule: Any) -> Any:
        scan = _rrule_scan.scan
        if scan is None:
            return plain(rule)
        work, day_work, days, jump = _scan_work(rule)
        if day_work:
            return LimitedByDayIterinfo(rule, scan, work, day_work, days,
                                        jump)
        return LimitedIterinfo(rule, scan, work)

    original_invalidate_cache = base._invalidate_cache

    # dateutil.tz fills the cache of a VTIMEZONE rule under a lock from one
    # generator, which every later lookup of that TZID shares: an expansion
    # that happens to start it must not be charged for it, nor stop it.
    def invalidate_cache(self: Any) -> None:
        original_invalidate_cache(self)
        if getattr(self, "_cache_gen", None) is not None:
            self._cache_gen = _without_scan_limit(self._cache_gen)

    setattr(dateutil.rrule, "_iterinfo", iterinfo)
    setattr(base, "_invalidate_cache", invalidate_cache)
    return True


def _without_scan_limit(iterator: Iterator[date]) -> Iterator[date]:
    """Yield from ``iterator``, which no limited expansion is charged for."""
    while True:
        outer = _rrule_scan.scan
        _rrule_scan.scan = None
        try:
            value = next(iterator)
        except StopIteration:
            return
        finally:
            _rrule_scan.scan = outer
        yield value


RRULE_SCAN_LIMITED: bool = _install_rrule_scan_limit()


def scan_limited(expand: Callable[[], Iterable[date]]) -> Iterator[date]:
    """Yield the occurrences of ``expand()`` within the work budget.

    Raise ``RruleScanLimit`` when dateutil runs out of the budget (see
    ``RRULE_SCAN_WORK``). ``expand()`` runs under the limit too, with a
    budget of its own: vobject scans to the first occurrence of each RRULE
    while it builds a rule set (``getrruleset(addRDate=True)``), which the
    expansion then scans again.

    The limit holds for the rule iterators that dateutil creates in
    ``expand()`` and up to the first occurrence, which are those of every
    rule of a rule set: ``expand()`` must return rules or a rule set, not an
    iterator that has already started.
    """
    work = RRULE_SCAN_WORK
    per_occurrence = RRULE_SCAN_WORK_PER_OCCURRENCE
    scan = _Scan(work)
    outer = _rrule_scan.scan
    _rrule_scan.scan = scan
    try:
        iterable = expand()
        scan.left = work
        iterator = iter(iterable)
        value = next(iterator, _NO_OCCURRENCE)
    finally:
        _rrule_scan.scan = outer
    if value is _NO_OCCURRENCE:
        return
    scan.left = min(work, scan.left + per_occurrence)
    yield value
    for value in iterator:
        left = scan.left + per_occurrence
        scan.left = work if left > work else left
        yield value


def recurrence_rule_lines(component: vobject.base.Component) -> List[str]:
    """Return the values of the RRULE and EXRULE lines of ``component``.

    vobject merges them into one rule set.
    """
    return [line.value for line in (component.contents.get("rrule", []) +
                                    component.contents.get("exrule", []))]


def _scan_limited(expand: Callable[[], Iterable[date]], rules: Sequence[str]
                  ) -> Iterator[date]:
    """Like ``scan_limited``, but log a warning and stop instead of raising."""
    try:
        yield from scan_limited(expand)
    except RruleScanLimit:
        logger.warning("item/filter: recurrence rules %r used up their scan "
                       "budget, stopping their expansion", rules)


RRULE_PROBE_YEARS: int = 400  # Gregorian calendar repeats every 400 years

_RRULE_WEEKDAYS: tuple = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_RRULE_DATE_PARTS: tuple = ("BYMONTH", "BYMONTHDAY", "BYYEARDAY",
                            "BYWEEKNO", "BYDAY")


def _rrule_parts(rrule_value: str) -> dict:
    parts: dict = {}
    for chunk in rrule_value.split(";"):
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        parts[key.strip().upper()] = [v for v in value.split(",") if v]
    return parts


def _rrule_ints(values: list) -> list:
    return [int(v) for v in values]


def _rrule_weekdays(byday: list) -> list:
    # Strip ordinals ("-1FR" -> "FR"): this can only cause false negatives
    # of the probe, never a false rejection.
    result = []
    for day in byday:
        day = day.strip().upper()
        for weekday in _RRULE_WEEKDAYS:
            if day.endswith(weekday):
                result.append(weekday)
                break
    return result


def _rrule_date_matches(day: date, parts: dict) -> bool:
    if "BYMONTH" in parts and day.month not in _rrule_ints(parts["BYMONTH"]):
        return False
    if "BYMONTHDAY" in parts:
        month_days = calendar.monthrange(day.year, day.month)[1]
        allowed = {d if d > 0 else month_days + 1 + d
                   for d in _rrule_ints(parts["BYMONTHDAY"])}
        if day.day not in allowed:
            return False
    if "BYYEARDAY" in parts:
        year_days = 366 if calendar.isleap(day.year) else 365
        year_day = day.timetuple().tm_yday
        allowed = {d if d > 0 else year_days + 1 + d
                   for d in _rrule_ints(parts["BYYEARDAY"])}
        if year_day not in allowed:
            return False
    if "BYWEEKNO" in parts:
        # ISO week numbers assume WKST=MO; skip the probe for other WKST
        # (the occurrence cap remains the guard there).
        if (parts.get("WKST", ["MO"])[0].upper() == "MO"
                and day.isocalendar()[1] not in _rrule_ints(parts["BYWEEKNO"])):
            return False
    if "BYDAY" in parts and _RRULE_WEEKDAYS[day.weekday()] not in _rrule_weekdays(parts["BYDAY"]):
        return False
    return True


def probe_rrule_satisfiable(rrule_value: str, dtstart: date) -> bool:
    """Check whether the date-level parts of a recurrence rule can match
    any date within 400 years of DTSTART.

    The Gregorian calendar repeats every 400 years, so scanning 400 years
    is a complete test for BYMONTH/BYMONTHDAY/BYYEARDAY/BYWEEKNO and
    non-ordinal BYDAY. Omitted INTERVAL/BYSETPOS can only cause false
    negatives of the probe, never a false rejection. Time-level parts
    (BYHOUR/BYMINUTE/BYSECOND) are irrelevant at date granularity.

    """
    parts = _rrule_parts(rrule_value)
    if not any(key in parts for key in _RRULE_DATE_PARTS):
        return True
    for offset in range(RRULE_PROBE_YEARS):
        year = dtstart.year + offset
        months = (_rrule_ints(parts["BYMONTH"]) if "BYMONTH" in parts
                  else range(1, 13))
        for month in months:
            _, month_days = calendar.monthrange(year, month)
            for day_of_month in range(1, month_days + 1):
                if _rrule_date_matches(date(year, month, day_of_month), parts):
                    return True
    return False


def comp_match(item: "item.Item", filter_: ET.Element, level: int = 0,
               max_occurrences: int = 0) -> bool:
    """Check whether the ``item`` matches the comp ``filter_``.

    If ``level`` is ``0``, the filter is applied on the
    item's collection. Otherwise, it's applied on the item.

    See rfc4791-9.7.1.

    """

    # TODO: Filtering VFREEBUSY is not implemented
    # HACK: the filters are tested separately against all components

    name = filter_.get("name", "").upper()
    if logger.isEnabledFor(logging.DEBUG):
        logger.trace("ITEM/FILTER/comp_match: name=%s level=%d", name, level)

    if level == 0:
        tag = item.name
    elif level == 1:
        tag = item.component_name
    elif level == 2:
        tag = item.component_name
    else:
        logger.warning(
            "Filters with %d levels of comp-filter are not supported", level)
        return True
    if not tag:
        return False
    if len(filter_) == 0:
        # Point #1 of rfc4791-9.7.1
        return name == tag
    if len(filter_) == 1:
        if filter_[0].tag == xmlutils.make_clark("C:is-not-defined"):
            # Point #2 of rfc4791-9.7.1
            return name != tag
    if (level < 2) and (name != tag):
        return False
    if ((level == 0 and name != "VCALENDAR") or
            (level == 1 and name not in ("VTODO", "VEVENT", "VJOURNAL")) or
            (level == 2 and name not in ("VALARM"))):
        logger.warning("Filtering %s is not supported", name)
        return True
    # Point #3 and #4 of rfc4791-9.7.1
    trigger = None
    if level == 0:
        components = [item.vobject_item]
    elif level == 1:
        components = list(getattr(item.vobject_item, "%s_list" % tag.lower()))
    elif level == 2:
        components = list(getattr(item.vobject_item, "%s_list" % tag.lower()))
        for comp in components:
            subcomp = getattr(comp, name.lower(), None)
            if not subcomp:
                return False
            if hasattr(subcomp, "trigger"):
                # rfc4791-7.8.5:
                trigger = subcomp.trigger.value
    for child in filter_:
        if child.tag == xmlutils.make_clark("C:prop-filter"):
            if logger.isEnabledFor(logging.DEBUG):
                logger.trace("ITEM/FILTER/comp_match: prop-filter level=%d", level)
            if not any(prop_match(comp, child, "C")
                       for comp in components):
                return False
        elif child.tag == xmlutils.make_clark("C:time-range"):
            if logger.isEnabledFor(logging.DEBUG):
                logger.trace("ITEM/FILTER/comp_match: time-range level=%d tag=%s", level, tag)
            if (level == 0) and (name == "VCALENDAR"):
                for name_try in ("VTODO", "VEVENT", "VJOURNAL"):
                    try:
                        if time_range_match(item.vobject_item, filter_[0], name_try, trigger, max_occurrences):
                            return True
                    except Exception:
                        continue
                return False
            if not time_range_match(item.vobject_item, filter_[0], tag, trigger, max_occurrences):
                return False
        elif child.tag == xmlutils.make_clark("C:comp-filter"):
            if logger.isEnabledFor(logging.DEBUG):
                logger.trace("ITEM/FILTER/comp_match: comp-filter level=%d", level)
            if not comp_match(item, child, level=level + 1, max_occurrences=max_occurrences):
                return False
        else:
            raise ValueError("Unexpected %r in comp-filter" % child.tag)
    return True


def prop_match(vobject_item: vobject.base.Component,
               filter_: ET.Element, ns: str) -> bool:
    """Check whether the ``item`` matches the prop ``filter_``.

    See rfc4791-9.7.2 and rfc6352-10.5.1.

    """
    name = filter_.get("name", "").lower()
    if len(filter_) == 0:
        # Point #1 of rfc4791-9.7.2
        return name in vobject_item.contents
    if len(filter_) == 1:
        if filter_[0].tag == xmlutils.make_clark("%s:is-not-defined" % ns):
            # Point #2 of rfc4791-9.7.2
            return name not in vobject_item.contents
    if name not in vobject_item.contents:
        return False

    # Point #3 and #4 of rfc4791-9.7.2
    def match(child: ET.Element) -> bool:
        if ns == "C" and child.tag == xmlutils.make_clark("C:time-range"):
            return time_range_match(vobject_item, child, name, None)
        if child.tag == xmlutils.make_clark("%s:text-match" % ns):
            return text_match(vobject_item, child, name, ns)
        if child.tag == xmlutils.make_clark("%s:param-filter" % ns):
            return param_filter_match(vobject_item, child, name, ns)
        raise ValueError("Unexpected %r in prop-filter" % child.tag)

    matches = (match(child) for child in filter_)
    if ns == "CR" and filter_.get("test", "anyof") == "anyof":
        # rfc6352-10.5.1
        return any(matches)
    return all(matches)


def time_range_match(vobject_item: vobject.base.Component,
                     filter_: ET.Element, child_name: str, trigger: TRIGGER,
                     max_occurrences: int = 0) -> bool:
    """Check whether the component/property ``child_name`` of
       ``vobject_item`` matches the time-range ``filter_``."""
    # supporting since 3.5.4 now optional trigger (either absolute or relative offset)

    if not filter_.get("start") and not filter_.get("end"):
        return False

    start, end = parse_time_range(filter_)
    matched = False

    def range_fn(range_start: datetime, range_end: datetime,
                 is_recurrence: bool) -> bool:
        nonlocal matched
        if trigger is not None:
            # if trigger is given, only check range_start
            if isinstance(trigger, timedelta):
                # trigger is a offset, apply to range_start
                if start < range_start + trigger and range_start + trigger < end:
                    matched = True
                    return True
                else:
                    return False
            elif isinstance(trigger, datetime):
                # trigger is absolute, use instead of range_start
                if start < trigger and trigger < end:
                    matched = True
                    return True
                else:
                    return False
            else:
                logger.warning("item/filter/time_range_match/range_fn: unsupported data format of provided trigger=%r", trigger)
                return True
        if start < range_end and range_start < end:
            matched = True
            return True
        if end < range_start and not is_recurrence:
            return True
        return False

    def infinity_fn(start: datetime) -> bool:
        return False

    if logger.isEnabledFor(logging.DEBUG):
        logger.trace("ITEM/FILTER/time_range_match: start=(%s) end=(%s) child_name=%s", start, end, child_name)
    visit_time_ranges(vobject_item, child_name, range_fn, infinity_fn,
                      max_occurrences=max_occurrences)
    return matched


def visit_time_ranges(vobject_item: vobject.base.Component, child_name: str,
                      range_fn: Callable[[datetime, datetime, bool], bool],
                      infinity_fn: Callable[[datetime], bool],
                      component_fn: Optional[Callable[[vobject.base.Component], Optional[bool]]] = None,
                      max_occurrences: int = 0) -> None:
    """Visit all time ranges in the component/property ``child_name`` of
    `vobject_item`` with visitors ``range_fn`` and ``infinity_fn``.

    ``range_fn`` gets called for every time_range with ``start`` and ``end``
    datetimes and ``is_recurrence`` as arguments. If the function returns True,
    the operation is cancelled.

    ``infinity_fn`` gets called when an infinite recurrence rule is detected
    with ``start`` datetime as argument. If the function returns True, the
    operation is cancelled.

    ``component_fn``, if given, is called for each VEVENT before its
    occurrences are visited. If it returns False, that VEVENT is skipped.

    ``max_occurrences`` bounds how many occurrences of a single recurrence
    rule are enumerated (``0`` means no bound). This keeps one query from
    doing unbounded work on an infinite rule whose DTSTART is far before
    the queried range.

    See rfc4791-9.9.

    """

    # HACK: According to rfc5545-3.8.4.4 a recurrence that is rescheduled
    # with Recurrence ID affects the recurrence itself and all following
    # recurrences too. This is not respected and client don't seem to bother
    # either.

    if logger.isEnabledFor(logging.DEBUG):
        logger.trace("ITEM/FILTER/visit_time_ranges: child_name=%s", child_name)

    def getrruleset(child: vobject.base.Component, ignore: Sequence[date]
                    ) -> Tuple[Iterable[date], bool]:
        # Skip expansion entirely for rules whose date-level parts can
        # never match (see probe_rrule_satisfiable): the generator yields
        # nothing, so the occurrence cap in _capped_iter never trips,
        # while dateutil internally scans toward the far future.
        for rrule in child.contents.get("rrule", []):
            dtstart_comp = getattr(child, "dtstart", None)
            if dtstart_comp is None:
                continue
            dtstart_value = dtstart_comp.value
            dtstart_probe = (dtstart_value.date() if isinstance(dtstart_value, datetime)
                             else dtstart_value)
            if not probe_rrule_satisfiable(rrule.value, dtstart_probe):
                logger.warning("item/filter: unsatisfiable recurrence rule %r (no occurrence within %d years of DTSTART), skipping expansion",
                               rrule.value, RRULE_PROBE_YEARS)
                return (), False
        infinite = False
        for rrule in child.contents.get("rrule", []):
            if (";UNTIL=" not in rrule.value.upper() and
                    ";COUNT=" not in rrule.value.upper()):
                infinite = True
                break
        rules = recurrence_rule_lines(child)
        if infinite:
            for dtstart in _scan_limited(lambda: child.getrruleset(addRDate=True), rules):
                if dtstart in ignore:
                    continue
                if infinity_fn(date_to_datetime(dtstart)):
                    return (), True
                break
            else:
                return (), False  # No occurrence, or out of scan budget
        return _capped_iter(filter(lambda dtstart: dtstart not in ignore,
                                   _scan_limited(lambda: child.getrruleset(addRDate=True), rules)),
                            max_occurrences), False

    def get_children(components: Iterable[vobject.base.Component]) -> Iterator[
                         Tuple[vobject.base.Component, bool, List[date]]]:
        main = None
        rec_main = None
        recurrences = []
        recurrence_components = []
        for comp in components:
            if hasattr(comp, "recurrence_id") and comp.recurrence_id.value:
                recurrences.append(comp.recurrence_id.value)
                if comp.rruleset:
                    if comp.rruleset._len is None:
                        logger.warning("Ignore empty RRULESET in item at RECURRENCE-ID with value '%s' and UID '%s'", comp.recurrence_id.value, comp.uid.value)
                    else:
                        # Prevent possible infinite loop
                        raise ValueError("Overwritten recurrence with RRULESET")
                rec_main = comp
                recurrence_components.append(comp)
            else:
                if main is not None:
                    raise ValueError("Multiple main components. Got comp: {}".format(comp))
                main = comp
        if main is None and len(recurrences) == 1:
            # A lone override is the event. Do not also visit it as a
            # recurrence of a master that is not in the item.
            main = rec_main
            recurrence_components = []
        if main is None:
            raise ValueError("Main component missing")
        for comp in recurrence_components:
            yield comp, True, []
        yield main, False, recurrences

    # Comments give the lines in the tables of the specification
    if child_name == "VEVENT":
        for child, is_recurrence, recurrences in get_children(
                vobject_item.vevent_list):
            if component_fn is not None and component_fn(child) is False:
                continue

            # TODO: check if there's a timezone
            try:
                dtstart = child.dtstart.value
            except AttributeError:
                raise AttributeError("missing DTSTART")

            if child.rruleset:
                dtstarts, infinity = getrruleset(child, recurrences)
                if infinity:
                    return
            else:
                dtstarts = (dtstart,)

            dtend = getattr(child, "dtend", None)
            if dtend is not None:
                dtend = dtend.value

                # Ensure that both datetime.datetime objects have a timezone or
                # both do not have one before doing calculations. This is required
                # as the library does not support performing mathematical operations
                # on timezone-aware and timezone-naive objects. See #1847
                if hasattr(dtstart, 'tzinfo') and hasattr(dtend, 'tzinfo'):
                    if dtstart.tzinfo is None and dtend.tzinfo is not None:
                        dtstart_orig = dtstart
                        dtstart = date_to_datetime(dtstart, dtend.astimezone().tzinfo)
                        if logger.isEnabledFor(logging.DEBUG):
                            logger.trace("ITEM/FILTER/get_children: overtake missing tzinfo on dtstart from dtend: '%s' -> '%s'", dtstart_orig, dtstart)
                    elif dtstart.tzinfo is not None and dtend.tzinfo is None:
                        dtend_orig = dtend
                        dtend = date_to_datetime(dtend, dtstart.astimezone().tzinfo)
                        if logger.isEnabledFor(logging.DEBUG):
                            logger.trace("ITEM/FILTER/get_children: overtake missing tzinfo on dtend from dtstart: '%s' -> '%s'", dtend_orig, dtend)

                original_duration = (dtend - dtstart).total_seconds()
                dtend = date_to_datetime(dtend)

            duration = getattr(child, "duration", None)
            if duration is not None:
                original_duration = duration = duration.value

            for dtstart in dtstarts:
                dtstart_is_datetime = isinstance(dtstart, datetime)
                dtstart = date_to_datetime(dtstart)

                if dtend is not None:
                    # Line 1
                    dtend = dtstart + timedelta(seconds=original_duration)
                    if range_fn(dtstart, dtend, is_recurrence):
                        return
                elif duration is not None:
                    if original_duration is None:
                        original_duration = duration.total_seconds()
                    if duration.total_seconds() > 0:
                        # Line 2
                        if range_fn(dtstart, dtstart + duration, is_recurrence):
                            return
                    else:
                        # Line 3
                        if range_fn(dtstart, dtstart + SECOND, is_recurrence):
                            return
                elif dtstart_is_datetime:
                    # Line 4
                    if range_fn(dtstart, dtstart + SECOND, is_recurrence):
                        return
                else:
                    # Line 5
                    if range_fn(dtstart, dtstart + DAY, is_recurrence):
                        return

    elif child_name == "VTODO":
        for child, is_recurrence, recurrences in get_children(
                vobject_item.vtodo_list):
            dtstart = getattr(child, "dtstart", None)
            duration = getattr(child, "duration", None)
            due = getattr(child, "due", None)
            completed = getattr(child, "completed", None)
            created = getattr(child, "created", None)

            if dtstart is not None:
                dtstart = date_to_datetime(dtstart.value)
            if duration is not None:
                duration = duration.value
            if due is not None:
                due = date_to_datetime(due.value)
                if dtstart is not None:
                    original_duration = (due - dtstart).total_seconds()
            if completed is not None:
                completed = date_to_datetime(completed.value)
            if created is not None:
                created = date_to_datetime(created.value)

            if child.rruleset:
                reference_dates, infinity = getrruleset(child, recurrences)
                if infinity:
                    return
            else:
                if dtstart is not None:
                    reference_dates = (dtstart,)
                elif due is not None:
                    reference_dates = (due,)
                elif completed is not None:
                    reference_dates = (completed,)
                elif created is not None:
                    reference_dates = (created,)
                else:
                    # Line 8
                    if range_fn(DATETIME_MIN, DATETIME_MAX, is_recurrence):
                        return
                    reference_dates = ()

            for reference_date in reference_dates:
                reference_date = date_to_datetime(reference_date)

                if dtstart is not None and duration is not None:
                    # Line 1
                    if range_fn(reference_date,
                                reference_date + duration + SECOND,
                                is_recurrence):
                        return
                    if range_fn(reference_date + duration - SECOND,
                                reference_date + duration + SECOND,
                                is_recurrence):
                        return
                elif dtstart is not None and due is not None:
                    # Line 2
                    due = reference_date + timedelta(seconds=original_duration)
                    if (range_fn(reference_date, due, is_recurrence) or
                            range_fn(reference_date,
                                     reference_date + SECOND, is_recurrence) or
                            range_fn(due - SECOND, due, is_recurrence) or
                            range_fn(due - SECOND, reference_date + SECOND,
                                     is_recurrence)):
                        return
                elif dtstart is not None:
                    if range_fn(reference_date, reference_date + SECOND,
                                is_recurrence):
                        return
                elif due is not None:
                    # Line 4
                    if range_fn(reference_date - SECOND, reference_date,
                                is_recurrence):
                        return
                elif completed is not None and created is not None:
                    # Line 5
                    # The condition is satisfied by every time range which
                    # intersects the closed interval between CREATED and
                    # COMPLETED (in either order).
                    if range_fn(min(created, completed) - SECOND,
                                max(created, completed) + SECOND,
                                is_recurrence):
                        return
                elif completed is not None:
                    # Line 6
                    if range_fn(reference_date - SECOND,
                                reference_date + SECOND, is_recurrence):
                        return
                elif created is not None:
                    # Line 7
                    if range_fn(reference_date, DATETIME_MAX, is_recurrence):
                        return

    elif child_name == "VJOURNAL":
        for child, is_recurrence, recurrences in get_children(
                vobject_item.vjournal_list):
            dtstart = getattr(child, "dtstart", None)

            if dtstart is not None:
                dtstart = dtstart.value
                if child.rruleset:
                    dtstarts, infinity = getrruleset(child, recurrences)
                    if infinity:
                        return
                else:
                    dtstarts = (dtstart,)

                for dtstart in dtstarts:
                    dtstart_is_datetime = isinstance(dtstart, datetime)
                    dtstart = date_to_datetime(dtstart)

                    if dtstart_is_datetime:
                        # Line 1
                        if range_fn(dtstart, dtstart + SECOND, is_recurrence):
                            return
                    else:
                        # Line 2
                        if range_fn(dtstart, dtstart + DAY, is_recurrence):
                            return

    else:
        # Match a property
        if logger.isEnabledFor(logging.DEBUG):
            logger.trace("ITEM/FILTER/get_children: child_name=%s property match", child_name)
        child = getattr(vobject_item, child_name.lower())
        if isinstance(child.value, date):
            child_is_datetime = isinstance(child.value, datetime)
            child = date_to_datetime(child.value)
            if child_is_datetime:
                range_fn(child, child + SECOND, False)
            else:
                range_fn(child, child + DAY, False)


def text_match(vobject_item: vobject.base.Component,
               filter_: ET.Element, child_name: str, ns: str,
               attrib_name: Optional[str] = None) -> bool:
    """Check whether the ``item`` matches the text-match ``filter_``.

    See rfc4791-9.7.5.

    """
    # "i;octet" compares the texts exactly (rfc4790-9.3), it is REQUIRED
    # for CalDAV servers (rfc4791-7.5). Other collations are not supported,
    # but the default ones needed for DAV servers are actually pretty
    # useless. Texts are lowered to be case-insensitive, almost as the
    # "i;ascii-casemap" and "i;unicode-casemap" values.
    case_sensitive = filter_.get("collation") == "i;octet"
    text = next(filter_.itertext(), "")
    if not case_sensitive:
        text = text.lower()
    match_type = "contains"
    if ns == "CR":
        match_type = filter_.get("match-type", match_type)

    def match(value: str) -> bool:
        if not isinstance(value, str):
            # Some properties (e.g. N and ADR in vCard) are parsed by vobject
            # into structured objects instead of plain strings. Use their text
            # representation so text-match doesn't crash with AttributeError.
            value = str(value)
        if not case_sensitive:
            value = value.lower()
        if match_type == "equals":
            return value == text
        if match_type == "contains":
            return text in value
        if match_type == "starts-with":
            return value.startswith(text)
        if match_type == "ends-with":
            return value.endswith(text)
        raise ValueError("Unexpected text-match match-type: %r" % match_type)

    children = getattr(vobject_item, "%s_list" % child_name, [])
    if attrib_name is not None:
        condition = any(
            match(attrib) for child in children
            for attrib in child.params.get(attrib_name, []))
    else:
        res = []
        for child in children:
            # Some filters such as CATEGORIES provide a list in child.value
            if type(child.value) is list:
                for value in child.value:
                    res.append(match(value))
            else:
                res.append(match(child.value))
        condition = any(res)
    if filter_.get("negate-condition") == "yes":
        return not condition
    return condition


def param_filter_match(vobject_item: vobject.base.Component,
                       filter_: ET.Element, parent_name: str, ns: str) -> bool:
    """Check whether the ``item`` matches the param-filter ``filter_``.

    See rfc4791-9.7.3.

    """
    name = filter_.get("name", "").upper()
    children = getattr(vobject_item, "%s_list" % parent_name, [])
    condition = any(name in child.params for child in children)
    if len(filter_) > 0:
        if filter_[0].tag == xmlutils.make_clark("%s:text-match" % ns):
            return condition and text_match(
                vobject_item, filter_[0], parent_name, ns, name)
        if filter_[0].tag == xmlutils.make_clark("%s:is-not-defined" % ns):
            return not condition
    return condition


def simplify_prefilters(filters: Iterable[ET.Element], collection_tag: str
                        ) -> Tuple[Optional[str], int, int, bool]:
    """Creates a simplified condition from ``filters``.

    Returns a tuple (``tag``, ``start``, ``end``, ``simple``) where ``tag`` is
    a string or None (match all) and ``start`` and ``end`` are POSIX
    timestamps (as int). ``simple`` is a bool that indicates that ``filters``
    and the simplified condition are identical.

    """
    flat_filters = list(chain.from_iterable(filters))
    simple = len(flat_filters) <= 1
    if logger.isEnabledFor(logging.DEBUG):
        logger.trace("ITEM/FILTER/simplify_prefilters: collection_tag=%s", collection_tag)
    for col_filter in flat_filters:
        if collection_tag != "VCALENDAR":
            simple = False
            break
        if (col_filter.tag != xmlutils.make_clark("C:comp-filter") or
                col_filter.get("name", "").upper() != "VCALENDAR"):
            simple = False
            continue
        simple &= len(col_filter) <= 1
        for comp_filter in col_filter:
            if logger.isEnabledFor(logging.DEBUG):
                logger.trace("ITEM/FILTER/simplify_prefilters: filter.tag=%s simple=%s", comp_filter.tag, simple)
            if comp_filter.tag == xmlutils.make_clark("C:time-range") and simple is True:
                # time-filter found on level 0
                start, end = time_range_timestamps(comp_filter)
                if logger.isEnabledFor(logging.DEBUG):
                    logger.trace("ITEM/FILTER/simplify_prefilters: found time-filter on level 0 start=%r(%d) end=%r(%d) simple=%s", format_ut(start), start, format_ut(end), end, simple)
                return None, start, end, simple
            if comp_filter.tag != xmlutils.make_clark("C:comp-filter"):
                if logger.isEnabledFor(logging.DEBUG):
                    logger.trace("ITEM/FILTER/simplify_prefilters: no comp-filter on level 0")
                simple = False
                continue
            tag = comp_filter.get("name", "").upper()
            if comp_filter.find(
                    xmlutils.make_clark("C:is-not-defined")) is not None:
                simple = False
                continue
            simple &= len(comp_filter) <= 1
            for time_filter in comp_filter:
                if tag not in ("VTODO", "VEVENT", "VJOURNAL"):
                    simple = False
                    break
                if time_filter.tag != xmlutils.make_clark("C:time-range"):
                    simple = False
                    continue
                start, end = time_range_timestamps(time_filter)
                if logger.isEnabledFor(logging.DEBUG):
                    logger.trace("ITEM/FILTER/simplify_prefilters: found time-filter on level 1 tag=%s start=%d end=%d simple=%s", tag, start, end, simple)
                return tag, start, end, simple
            return tag, TIMESTAMP_MIN, TIMESTAMP_MAX, simple
    return None, TIMESTAMP_MIN, TIMESTAMP_MAX, simple
