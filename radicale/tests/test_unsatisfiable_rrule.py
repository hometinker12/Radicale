# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026 Peter Bieringer <pb@bieringer.de>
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

"""Unsatisfiable recurrence rules are rejected and never expanded."""

import datetime
import logging
import xml.etree.ElementTree as ET

import dateutil.rrule
import pytest
import vobject

from radicale.app import report as radicale_report
from radicale.item import Item, check_and_sanitize_items
from radicale.item import filter as radicale_filter
from radicale.item.filter import probe_rrule_satisfiable, visit_time_ranges


def _ics(event_body: str) -> str:
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n"
            + event_body + "END:VCALENDAR\r\n")


def _visit(body, range_fn, infinity_fn):
    item = Item(collection_path="calendar",
                vobject_item=vobject.readOne(_ics(body)))
    visit_time_ranges(
        item.vobject_item, "VEVENT", range_fn, infinity_fn,
        max_occurrences=5)


# --- probe_rrule_satisfiable ------------------------------------------------

@pytest.mark.parametrize("rrule,dtstart", [
    # The reported DoS repro: February 31st never exists.
    ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1", datetime.date(2025, 1, 1)),
    # 30-day months with month-day 31.
    ("FREQ=MONTHLY;BYMONTHDAY=31;BYMONTH=4,6,9,11;COUNT=1", datetime.date(2025, 1, 1)),
    # RFC 5545 limits BYMONTHDAY to 1..31 / -31..-1, so within the
    # legal negative range no single value is unsatisfiable (-31 is day 1
    # of a 31-day month). Use a valid combination instead: February 30
    # never exists.
    ("FREQ=MONTHLY;BYMONTHDAY=30;BYMONTH=2;COUNT=1", datetime.date(2025, 1, 1)),
    # Time-level frequency with unsatisfiable date parts.
    ("FREQ=MINUTELY;BYMONTHDAY=31;BYMONTH=2;COUNT=1", datetime.date(2025, 1, 1)),
    # The last ISO week of a year never falls in June.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=6", datetime.date(2025, 1, 1)),
    # dateutil accepts a month outside 1..12 and never matches it.
    ("FREQ=YEARLY;BYMONTH=0,13", datetime.date(2025, 1, 1)),
])
def test_probe_rejects_unsatisfiable_rules(rrule, dtstart):
    assert not probe_rrule_satisfiable(rrule, dtstart)


@pytest.mark.parametrize("rrule,dtstart", [
    # Feb 29 does not exist from 2100 to 2103 but does exist within the
    # 400-year window: must NOT be rejected.
    ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29", datetime.date(2100, 1, 1)),
    # No date-level parts at all.
    ("FREQ=DAILY;COUNT=10", datetime.date(2025, 1, 1)),
    # Ordinal BYDAY: probe strips ordinals (safe false-negative direction).
    ("FREQ=MONTHLY;BYDAY=5MO;COUNT=1", datetime.date(2025, 1, 1)),
    # INTERVAL may skip the matching month for a long time.
    ("FREQ=DAILY;INTERVAL=30;BYMONTH=2;COUNT=1", datetime.date(2025, 1, 1)),
    # WKST other than MO with BYWEEKNO: probe skips the week check.
    ("FREQ=YEARLY;BYWEEKNO=53;WKST=SU;COUNT=1", datetime.date(2025, 1, 1)),
    # December 28 is always in the last ISO week (2029-12-28 is a Friday).
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=12;BYMONTHDAY=28;BYDAY=FR", datetime.date(2025, 1, 1)),
    # A January 3 that is a Sunday is in the last ISO week of the year before.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=1;BYMONTHDAY=3", datetime.date(2025, 1, 1)),
    # dateutil matches the months within 1..12, whatever their order.
    ("FREQ=YEARLY;BYMONTH=13,1", datetime.date(2025, 1, 1)),
])
def test_probe_accepts_satisfiable_rules(rrule, dtstart):
    assert probe_rrule_satisfiable(rrule, dtstart)


# --- visit_time_ranges skips the expansion ----------------------------------

def test_unsatisfiable_rrule_is_not_expanded():
    body = ("BEGIN:VEVENT\r\nUID:never@example.com\r\n"
            "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
            "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1\r\n"
            "SUMMARY:never\r\nEND:VEVENT\r\n")
    seen = []

    def range_fn(start, end, is_recurrence):
        seen.append((start, end, is_recurrence))
        return False

    _visit(body, range_fn, lambda _start: False)
    assert seen == []


def test_satisfiable_rrule_is_still_expanded():
    body = ("BEGIN:VEVENT\r\nUID:daily@example.com\r\n"
            "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
            "DURATION:PT1H\r\nRRULE:FREQ=DAILY;COUNT=3\r\n"
            "END:VEVENT\r\n")
    seen = []
    _visit(body, lambda s, e, r: seen.append(s) or False,
           lambda _start: False)
    assert len(seen) == 3


# --- PUT-time rejection ------------------------------------------------------

def test_put_of_unsatisfiable_rrule_is_rejected():
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:never@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="has no occurrences"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


def test_put_of_satisfiable_rrule_still_passes():
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:daily@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=1\r\n"
        "END:VEVENT\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


# --- rules the probe cannot rule out are bounded by CPU time ----------------

def _event(*lines, dtstart="20250101T100000Z"):
    return vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:test@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
        "DTSTART:" + dtstart + "\r\n" + "".join(line + "\r\n" for line in lines) +
        "END:VEVENT\r\n"))


def _put(vobject_item, limit=10000):
    check_and_sanitize_items([vobject_item], max_vevent_rrule_occurrence=limit, tag="VCALENDAR")


def _starts(vobject_item, child_name="VEVENT"):
    seen = []
    visit_time_ranges(vobject_item, child_name, lambda s, e, r: seen.append(s) or False,
                      lambda _start: False)
    return seen


@pytest.fixture
def short_budget(monkeypatch):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    # Charge every scanned period, also where finding an occurrence takes
    # less than RRULE_SCAN_PER_OCCURRENCE.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)


# Fewer than 2000 February 29ths are left before the year 9999.
_LEAP_DAYS = "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000"
# A daily set holds one day, so BYSETPOS=2 never selects one.
_SETPOS = "RRULE:FREQ=DAILY;BYSETPOS=2"


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("rrule", [_LEAP_DAYS, _SETPOS])
def test_put_of_rule_that_scans_too_long_is_rejected(rrule):
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(rrule))


def test_put_count_stops_one_past_the_limit():
    # The UNTIL estimate sees 10000 days, but BYHOUR and BYMINUTE make 14.4
    # million occurrences.
    with pytest.raises(ValueError, match=r": 10001 \(limit: 10000\)"):
        _put(_event("RRULE:FREQ=DAILY;BYHOUR=" + ",".join(map(str, range(24))) +
                    ";BYMINUTE=" + ",".join(map(str, range(60))) + ";UNTIL=20520519T000000Z",
                    dtstart="20250101T000000Z"))


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("rrule", [_LEAP_DAYS, _SETPOS])
def test_rule_that_scans_too_long_stops_expanding(caplog, rrule):
    caplog.set_level(logging.WARNING, logger="radicale")
    assert len(_starts(_event(rrule))) < 1900
    assert caplog.text.count("stopping its expansion") == 1


def _expand(vobject_item, start, end):
    utc = datetime.timezone.utc
    item = Item(collection_path="calendar", href="test.ics", vobject_item=vobject_item)
    return radicale_report._expand(
        ET.Element("calendar-data"), item, start=start.replace(tzinfo=utc),
        end=end.replace(tzinfo=utc), max_occurrence=0)[1]


@pytest.mark.usefixtures("short_budget")
def test_expand_of_rule_that_scans_too_long_keeps_found_occurrences(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    # About 1700 February 29ths fall into the range.
    n_vevents = _expand(_event(_LEAP_DAYS), datetime.datetime(2025, 1, 1),
                        datetime.datetime(9000, 1, 1))
    assert 0 < n_vevents < 1600
    assert "'test.ics' used up its scan budget" in caplog.text


def test_expand_includes_occurrences_at_both_ends_of_the_range():
    # As rruleset.between(start, end, inc=True) did.
    assert _expand(_event("RRULE:FREQ=WEEKLY;COUNT=4"),
                   datetime.datetime(2025, 1, 8, 10),
                   datetime.datetime(2025, 1, 15, 10)) == 2


@pytest.mark.parametrize("freq", [dateutil.rrule.YEARLY, dateutil.rrule.MONTHLY,
                                  dateutil.rrule.WEEKLY, dateutil.rrule.DAILY])
def test_scan_limit_stops_every_frequency(monkeypatch, freq):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", -1)
    # expand() runs under the limit too: vobject scans while it builds a set.
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: list(dateutil.rrule.rrule(
            freq, count=3, dtstart=datetime.datetime(2025, 1, 1)))))


@pytest.fixture
def fake_clock(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(radicale_filter, "_thread_time", lambda: clock[0])
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 2.0)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0.001)
    return clock


def _scan(clock, costs):
    """Scan one occurrence per cost, advancing the clock by it first."""
    def steps():
        probe = dateutil.rrule.rrule(dateutil.rrule.DAILY, count=1,
                                     dtstart=datetime.datetime(2025, 1, 1))
        for cost in costs:
            clock[0] += cost
            list(probe)  # dateutil checks the deadline once per scanned period
            yield cost
    return len(list(radicale_filter.scan_limited(steps)))


def test_scan_limited_charges_scans_and_refills_per_occurrence(fake_clock):
    # The first occurrence leaves 0.1 s of the budget and tops it up by 1 ms.
    assert _scan(fake_clock, [1.9, 0.1005]) == 2
    with pytest.raises(radicale_filter.RruleScanLimit):
        _scan(fake_clock, [1.9, 0.1015])
    # 5000 free occurrences top it up by 5 s, but never beyond the 2 s budget.
    assert _scan(fake_clock, [0.0] * 5000 + [1.9]) == 5001
    with pytest.raises(radicale_filter.RruleScanLimit):
        _scan(fake_clock, [0.0] * 5000 + [2.1])


def test_scan_limit_skips_timezone_rules(monkeypatch):
    # dateutil.tz fills the cache of a VTIMEZONE rule under a lock, from a
    # generator that every later lookup shares, so the limit must not stop it.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", -1)
    tz = vobject.readOne(_ics(
        "BEGIN:VTIMEZONE\r\nTZID:Test/ScanLimit\r\n"
        "BEGIN:STANDARD\r\nDTSTART:19701025T030000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
        "TZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nEND:STANDARD\r\n"
        "BEGIN:DAYLIGHT\r\nDTSTART:19700329T020000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
        "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nEND:DAYLIGHT\r\n"
        "END:VTIMEZONE\r\n")).vtimezone.gettzinfo()
    offsets = []

    def expand():
        offsets.append(datetime.datetime(2030, 6, 1, tzinfo=tz).utcoffset())
        return dateutil.rrule.rrule(dateutil.rrule.DAILY, count=3,
                                    dtstart=datetime.datetime(2025, 1, 1))

    # The lookup restores the deadline, so the first scan already stops.
    with pytest.raises(radicale_filter.RruleScanLimit):
        next(radicale_filter.scan_limited(expand))
    assert offsets == [datetime.timedelta(hours=2)]
    assert datetime.datetime(2031, 1, 1, tzinfo=tz).utcoffset() == datetime.timedelta(hours=1)


# --- every RRULE and EXRULE line is probed ----------------------------------

@pytest.mark.parametrize("line", [
    "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1",
    # An EXRULE that never matches excludes nothing, but dateutil scans it.
    "EXRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
])
def test_put_of_unsatisfiable_later_line_is_rejected(line):
    with pytest.raises(ValueError, match="never matches"):
        _put(_event("RRULE:FREQ=WEEKLY;COUNT=3", line))


@pytest.mark.parametrize("line", [
    "RRULE:FREQ=YEARLY;BYMONTH=x",
    "RRULE:FREQ=YEARLY;BYWEEKNO=1;WKST=",
])
def test_put_of_malformed_later_line_is_left_to_vobject(line):
    with pytest.raises(ValueError, match="Invalid recurrence rules"):
        _put(_event("RRULE:FREQ=WEEKLY;COUNT=3", line))


@pytest.fixture
def probed(fake_clock, monkeypatch):
    """Each probe takes 1.5 s and is recorded; "never" never matches."""
    probed = []

    def probe(rule, dtstart):
        probed.append(rule)
        fake_clock[0] += 1.5
        return rule != "never"
    monkeypatch.setattr(radicale_filter, "probe_rrule_satisfiable", probe)
    return probed


def test_unsatisfiable_rules_stops_probing_after_the_budget(probed):
    rules = ["a", "never", "b"]
    assert list(radicale_filter.unsatisfiable_rules(rules, datetime.date(2025, 1, 1))) == ["never"]
    # The second probe used up the 2 s budget.
    assert probed == ["a", "never"]


# --- a VTODO without DTSTART starts at DUE ----------------------------------

_VTODO_DUE_ONLY = _ics("BEGIN:VTODO\r\nUID:todo@example.com\r\n"
                       "DTSTAMP:20250101T000000Z\r\nDUE:20250101T100000Z\r\n"
                       "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1\r\n"
                       "END:VTODO\r\n")


def test_put_of_vtodo_without_dtstart_is_probed_from_due():
    with pytest.raises(ValueError, match="has no occurrences"):
        _put(vobject.readOne(_VTODO_DUE_ONLY))


def test_report_of_vtodo_without_dtstart_is_probed_from_due(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    assert _starts(vobject.readOne(_VTODO_DUE_ONLY), "VTODO") == []
    assert "unsatisfiable recurrence rule" in caplog.text


# --- the EXRULE lines of a component without RRULE are probed --------------

@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("exrule,message", [
    ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31", "never matches"),
    # A part the probe cannot check: dateutil runs out of time.
    ("FREQ=DAILY;BYSETPOS=2", "takes too long to expand"),
    ("FREQ=YEARLY;BYMONTH=x", "Invalid recurrence rules"),
    ("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=28", None),
])
def test_put_of_exrule_without_rrule(exrule, message):
    vobject_item = _event("RDATE:20250201T100000Z", "EXRULE:" + exrule)
    if message is None:
        _put(vobject_item)
    else:
        with pytest.raises(ValueError, match=message):
            _put(vobject_item)


def test_report_probes_stop_after_the_budget(probed):
    seen = _starts(_event("RRULE:FREQ=WEEKLY;COUNT=3", "RRULE:FREQ=WEEKLY;COUNT=2",
                          "RRULE:FREQ=WEEKLY;COUNT=1"))
    # The second probe used up the 2 s budget; the scan budget bounds the third line.
    assert len(probed) == 2
    assert len(seen) == 3


def test_report_leaves_a_line_the_probe_raises_on_to_dateutil():
    # From DTSTART in 9700 the probe runs past the year 9999.
    assert len(_starts(_event("RRULE:FREQ=WEEKLY;COUNT=3",
                              "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
                              dtstart="97000101T100000Z"))) == 3


# --- the rule set is infinite if any RRULE line is --------------------------

def test_put_of_infinite_later_line_is_not_counted():
    _put(_event("RRULE:FREQ=WEEKLY;COUNT=1", "RRULE:FREQ=SECONDLY"))


def test_put_of_finite_later_line_is_counted():
    # dateutil reads the parts in any case and order, so this set is finite.
    with pytest.raises(ValueError, match=r": 10001 \(limit: 10000\)"):
        _put(_event("RRULE:FREQ=WEEKLY;COUNT=1", "RRULE:count=20000;FREQ=MINUTELY"))
