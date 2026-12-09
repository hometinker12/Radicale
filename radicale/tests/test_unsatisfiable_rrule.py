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
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=6;COUNT=1", datetime.date(2025, 1, 1)),
    # The last ISO week starts on December 22 at the earliest.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=12;BYMONTHDAY=21;COUNT=1", datetime.date(2025, 1, 1)),
    # -53 is week 1 of a 53-week year, which never contains January 7.
    ("FREQ=YEARLY;BYWEEKNO=-53;BYMONTH=1;BYMONTHDAY=7;COUNT=1", datetime.date(2025, 1, 1)),
    # January 1 is never in the second-to-last ISO week.
    ("FREQ=YEARLY;BYWEEKNO=-2;BYMONTH=1;BYMONTHDAY=1;COUNT=1", datetime.date(2025, 1, 1)),
    # dateutil accepts a month outside 1..12 and never matches it.
    ("FREQ=YEARLY;BYMONTH=13", datetime.date(2025, 1, 1)),
    ("FREQ=YEARLY;BYMONTH=0", datetime.date(2025, 1, 1)),
    ("FREQ=YEARLY;BYMONTH=-1", datetime.date(2025, 1, 1)),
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
    # The Monday of the last ISO week exists in every year.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYDAY=MO", datetime.date(2025, 1, 1)),
    # The earliest day a last ISO week can start on.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=12;BYMONTHDAY=22", datetime.date(2025, 1, 1)),
    # January 3 can belong to the last ISO week of the previous year.
    ("FREQ=YEARLY;BYWEEKNO=-1;BYMONTH=1;BYMONTHDAY=3", datetime.date(2025, 1, 1)),
    # -53 exists only in 53-week years, as their week 1.
    ("FREQ=YEARLY;BYWEEKNO=-53;BYMONTH=1;BYMONTHDAY=4", datetime.date(2025, 1, 1)),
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


def test_negative_byweekno_rrule_is_expanded():
    body = ("BEGIN:VEVENT\r\nUID:lastweek@example.com\r\n"
            "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
            "DURATION:PT1H\r\nRRULE:FREQ=YEARLY;BYWEEKNO=-1;BYDAY=MO;COUNT=2\r\n"
            "END:VEVENT\r\n")
    seen = []
    _visit(body, lambda s, e, r: seen.append(s) or False,
           lambda _start: False)
    assert len(seen) == 2


# --- PUT-time rejection ------------------------------------------------------

def test_put_of_unsatisfiable_rrule_is_rejected():
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:never@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="has no occurrences"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


@pytest.mark.parametrize("lines", [
    # A second RRULE line that never matches, which dateutil scans to the
    # year 9999 within the scan budget.
    "RRULE:FREQ=WEEKLY;COUNT=3\r\nRRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1\r\n",
    # An EXRULE that never matches excludes nothing, but dateutil scans it.
    "RRULE:FREQ=WEEKLY;COUNT=3\r\nEXRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31\r\n",
])
def test_put_of_unsatisfiable_later_line_is_rejected(lines, caplog):
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:lines@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\n" + lines +
        "END:VEVENT\r\n"))
    caplog.set_level(logging.ERROR, logger="radicale")
    with pytest.raises(ValueError, match="'lines@example.com' never matches"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")
    # The log names the line that never matches.
    assert repr(lines.split("\r\n")[1].split(":", 1)[1]) in caplog.text


_VTODO_DUE_ONLY = ("BEGIN:VTODO\r\nUID:todo@example.com\r\n"
                   "DTSTAMP:20250101T000000Z\r\nDUE:20250101T100000Z\r\n"
                   "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31;COUNT=1\r\n"
                   "END:VTODO\r\n")


def test_put_of_vtodo_without_dtstart_is_probed_from_due():
    # vobject starts the rules of a VTODO without DTSTART at DUE.
    text = vobject.readOne(_ics(_VTODO_DUE_ONLY))
    with pytest.raises(ValueError, match="'todo@example.com' has no occurrences"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


@pytest.mark.parametrize("body,message", [
    # vobject scans the EXRULE for the RDATE without an RRULE too.
    ("BEGIN:VEVENT\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DTSTART:20250101T100000Z\r\nDURATION:PT1H\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31\r\nEND:VEVENT\r\n",
     "never matches"),
    # A VTODO without DTSTART starts at DUE.
    ("BEGIN:VTODO\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DUE:20250101T100000Z\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31\r\nEND:VTODO\r\n",
     "never matches"),
    # An EXRULE that matches is accepted.
    ("BEGIN:VEVENT\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DTSTART:20250101T100000Z\r\nDURATION:PT1H\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=28\r\nEND:VEVENT\r\n",
     None),
    # Only a VTODO starts at DUE: vobject builds no rule set for this one.
    ("BEGIN:VJOURNAL\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DUE:20250101T100000Z\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31\r\nEND:VJOURNAL\r\n",
     None),
    # A part the probe cannot check: dateutil runs out of time.
    ("BEGIN:VEVENT\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DTSTART:20250101T100000Z\r\nDURATION:PT1H\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=DAILY;BYSETPOS=2\r\nEND:VEVENT\r\n",
     "takes too long to expand"),
    # A line vobject cannot parse.
    ("BEGIN:VEVENT\r\nUID:exonly@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
     "DTSTART:20250101T100000Z\r\nDURATION:PT1H\r\nRDATE:20250201T100000Z\r\n"
     "EXRULE:FREQ=YEARLY;BYMONTH=x\r\nEND:VEVENT\r\n",
     "Invalid recurrence rules"),
])
def test_put_of_exrule_without_rrule_is_probed(body, message, monkeypatch):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    text = vobject.readOne(_ics(body))
    if message is None:
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")
        return
    with pytest.raises(ValueError, match=message):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


def test_put_of_other_component_with_due_is_not_probed():
    # Only a VTODO takes DUE as the start of its rules: vobject builds no
    # rule set for another component without DTSTART, and DUE is not a
    # date there.
    text = vobject.readOne(_ics(
        "BEGIN:VJOURNAL\r\nUID:journal@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDUE:20250101T100000Z\r\n"
        "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=31\r\n"
        "END:VJOURNAL\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


def test_report_of_vtodo_without_dtstart_is_probed_from_due(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    item = Item(collection_path="calendar", vobject_item=vobject.readOne(_ics(_VTODO_DUE_ONLY)))
    seen = []
    visit_time_ranges(item.vobject_item, "VTODO",
                      lambda s, e, r: seen.append(s) or False,
                      lambda _start: False)
    assert seen == []
    assert "unsatisfiable recurrence rule" in caplog.text


def test_put_of_out_of_range_bymonth_is_rejected():
    # An EXRULE line, which PUT used to accept.
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:month@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\nEXRULE:FREQ=YEARLY;BYMONTH=13\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="'month@example.com' never matches"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


@pytest.mark.parametrize("line", [
    "RRULE:FREQ=YEARLY;BYWEEKNO=1;WKST=",
    "EXRULE:FREQ=YEARLY;BYMONTH=x",
])
def test_put_of_malformed_later_line_is_left_to_vobject(line):
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:malformed@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\n" + line + "\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="Invalid recurrence rules"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


def test_put_of_satisfiable_rrule_still_passes():
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:daily@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=1\r\n"
        "END:VEVENT\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")


# --- rules the probe cannot rule out are bounded by CPU time ----------------

@pytest.mark.parametrize("rrule", [
    # Fewer than 2000 February 29ths are left before the year 9999, so
    # dateutil scans every day up to it while counting.
    "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000",
    # A daily set holds one day, so BYSETPOS=2 never selects one; an
    # infinite rule is not counted, but must reach its first occurrence.
    "FREQ=DAILY;BYSETPOS=2",
])
def test_put_of_rule_that_scans_too_long_is_rejected(monkeypatch, rrule):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    # Count every scanned period, also on hosts that find a February 29th
    # in less than RRULE_SCAN_PER_OCCURRENCE.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:slow@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:" + rrule + "\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="slow@example.com.* takes too long to expand"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=10000, tag="VCALENDAR")


def test_put_count_stops_one_past_the_limit():
    # The UNTIL estimate sees 10000 days, but BYHOUR and BYMINUTE make 14.4
    # million occurrences; the count stops at the limit + 1 instead of
    # enumerating all of them (tens of seconds).
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:minutely@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T000000Z\r\n"
        "DURATION:PT1M\r\nRRULE:FREQ=DAILY;BYHOUR=" + ",".join(map(str, range(24))) +
        ";BYMINUTE=" + ",".join(map(str, range(60))) + ";UNTIL=20520519T000000Z\r\n"
        "END:VEVENT\r\n"))
    start = radicale_filter._thread_time()
    with pytest.raises(ValueError, match=r": 10001 \(limit: 10000\)"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=10000, tag="VCALENDAR")
    # Counting all of them takes about 20 s.
    assert radicale_filter._thread_time() - start < 5


def test_put_count_runs_to_the_end_without_a_limit(monkeypatch):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    # With max_vevent_rrule_occurrence = 0 nothing stops the count early, so
    # the scan behind the first February 29ths still runs out of budget.
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:leapday@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20280229T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="takes too long to expand"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=0, tag="VCALENDAR")


@pytest.mark.parametrize("limit", [10000, 0])
def test_put_of_infinite_later_line_is_not_counted(monkeypatch, limit):
    # Without a refill, counting the infinite set would run out of time
    # with the limit 0 (and never end with it).
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.5)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:mixed@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=WEEKLY;COUNT=1\r\nRRULE:FREQ=SECONDLY\r\n"
        "END:VEVENT\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=limit, tag="VCALENDAR")


@pytest.mark.parametrize("lines", [
    # dateutil reads the parts in any case and order, so these sets are finite.
    "RRULE:FREQ=WEEKLY;COUNT=1\r\nRRULE:FREQ=MINUTELY;count=20000\r\n",
    "RRULE:FREQ=WEEKLY;COUNT=1\r\nRRULE:COUNT=20000;FREQ=MINUTELY\r\n",
    "RRULE:FREQ=WEEKLY;COUNT=1\r\nRRULE:UNTIL=20290101T000000Z;FREQ=MINUTELY\r\n",
    # The first line too (its UNTIL estimate is 31 days, its count 44641).
    "RRULE:FREQ=DAILY;until=20250201T000000Z;BYHOUR=%s;BYMINUTE=%s\r\n"
    % (",".join(str(h) for h in range(24)), ",".join(str(m) for m in range(60))),
])
def test_put_of_finite_line_is_counted(lines):
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:lower@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\n" + lines +
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="'lower@example.com': 10001 \\(limit: 10000\\)"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=10000, tag="VCALENDAR")


def test_put_of_infinite_rule_without_start_passes():
    # vobject builds no rule set without DTSTART (or DUE): nothing to expand.
    text = vobject.readOne(_ics(
        "BEGIN:VJOURNAL\r\nUID:journal@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nRRULE:FREQ=DAILY\r\n"
        "END:VJOURNAL\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=10000, tag="VCALENDAR")


def test_put_of_infinite_rule_without_occurrences_is_rejected(monkeypatch):
    # dateutil scans to the year 9999 (well under 1 s); don't run out of time.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 60)
    # The probe does not evaluate BYEASTER, and Easter never falls in January.
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:easter@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=YEARLY;BYEASTER=0;BYMONTH=1\r\n"
        "END:VEVENT\r\n"))
    with pytest.raises(ValueError, match="has no occurrences"):
        check_and_sanitize_items([text], max_vevent_rrule_occurrence=10000, tag="VCALENDAR")


@pytest.mark.parametrize("rrule", [
    # A daily set holds one day, so BYSETPOS=2 never selects one.
    "FREQ=DAILY;BYSETPOS=2;COUNT=1",
    "FREQ=DAILY;BYSETPOS=2",
])
def test_rule_that_scans_too_long_stops_expanding(monkeypatch, caplog, rrule):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    caplog.set_level(logging.WARNING, logger="radicale")
    body = ("BEGIN:VEVENT\r\nUID:setpos@example.com\r\n"
            "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
            "DURATION:PT1H\r\nRRULE:" + rrule + "\r\n"
            "END:VEVENT\r\n")
    seen = []
    start = radicale_filter._thread_time()
    _visit(body, lambda s, e, r: seen.append(s) or False,
           lambda _start: False)
    # One stop at the limit, not a scan up to the year 9999 (seconds).
    assert radicale_filter._thread_time() - start < 1
    assert seen == []
    assert caplog.text.count("stopping its expansion") == 1


def test_rule_that_scans_too_long_keeps_found_occurrences(monkeypatch, caplog):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    # Count every scanned period, also on hosts that find a February 29th
    # in less than RRULE_SCAN_PER_OCCURRENCE.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    caplog.set_level(logging.WARNING, logger="radicale")
    item = Item(collection_path="calendar", vobject_item=vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:leapday@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20280229T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000\r\n"
        "END:VEVENT\r\n")))
    seen = []
    visit_time_ranges(item.vobject_item, "VEVENT",
                      lambda s, e, r: seen.append(s) or False,
                      lambda _start: False)
    assert 0 < len(seen) < 1900
    assert caplog.text.count("stopping its expansion") == 1


def test_rule_that_matches_often_is_expanded_however_far(monkeypatch):
    # Only scanning without finding occurrences counts against the limit:
    # an infinite rule that matches every minute reaches a range 44640
    # occurrences after DTSTART.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.2)
    item = Item(collection_path="calendar", vobject_item=vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:minutely@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T000000Z\r\n"
        "DURATION:PT1M\r\nRRULE:FREQ=MINUTELY\r\n"
        "END:VEVENT\r\n")))
    target = datetime.datetime(2025, 2, 1, tzinfo=datetime.timezone.utc)
    found = []

    def range_fn(start, end, is_recurrence):
        if start >= target:
            found.append(start)
            return True
        return False

    visit_time_ranges(item.vobject_item, "VEVENT", range_fn,
                      lambda _start: False)
    assert found == [target]


def test_expand_of_rule_that_scans_too_long_leaves_it_out(monkeypatch, caplog):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    caplog.set_level(logging.WARNING, logger="radicale")
    item = Item(collection_path="calendar", href="setpos.ics", vobject_item=vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:setpos@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYSETPOS=2;COUNT=1\r\n"
        "END:VEVENT\r\n")))
    utc = datetime.timezone.utc
    start = radicale_filter._thread_time()
    _, n_vevents = radicale_report._expand(
        ET.Element("calendar-data"), item,
        start=datetime.datetime(2025, 1, 1, tzinfo=utc),
        end=datetime.datetime(2026, 1, 1, tzinfo=utc), max_occurrence=10)
    # One stop at the limit, not a scan up to the year 9999 (seconds).
    assert radicale_filter._thread_time() - start < 1
    assert n_vevents == 0
    assert "'setpos.ics' used up its scan budget" in caplog.text


def test_expand_of_rule_that_scans_too_long_keeps_found_occurrences(monkeypatch, caplog):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 0.1)
    # Count every scanned period, also on hosts that find a February 29th
    # in less than RRULE_SCAN_PER_OCCURRENCE.
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0)
    caplog.set_level(logging.WARNING, logger="radicale")
    item = Item(collection_path="calendar", href="leapday.ics", vobject_item=vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:leapday@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20280229T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000\r\n"
        "END:VEVENT\r\n")))
    utc = datetime.timezone.utc
    # About 1700 February 29ths fall into the range.
    _, n_vevents = radicale_report._expand(
        ET.Element("calendar-data"), item,
        start=datetime.datetime(2028, 1, 1, tzinfo=utc),
        end=datetime.datetime(9000, 1, 1, tzinfo=utc), max_occurrence=0)
    assert 0 < n_vevents < 1600
    assert "'leapday.ics' used up its scan budget" in caplog.text


def test_expand_includes_occurrences_at_both_ends_of_the_range():
    # As rruleset.between(start, end, inc=True) did.
    item = Item(collection_path="calendar", vobject_item=vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:weekly@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250106T100000Z\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=4\r\n"
        "END:VEVENT\r\n")))
    utc = datetime.timezone.utc
    _, n_vevents = radicale_report._expand(
        ET.Element("calendar-data"), item,
        start=datetime.datetime(2025, 1, 13, 10, tzinfo=utc),
        end=datetime.datetime(2025, 1, 20, 10, tzinfo=utc), max_occurrence=10)
    assert n_vevents == 2


@pytest.mark.parametrize("freq", [dateutil.rrule.YEARLY, dateutil.rrule.MONTHLY,
                                  dateutil.rrule.WEEKLY, dateutil.rrule.DAILY])
def test_scan_limit_stops_every_frequency(freq):
    with radicale_filter.rrule_scan_limit(-1):
        with pytest.raises(radicale_filter.RruleScanLimit):
            list(dateutil.rrule.rrule(freq, count=3, dtstart=datetime.datetime(2025, 1, 1)))


def test_scan_limit_nests():
    start = datetime.datetime(2025, 1, 1)
    with radicale_filter.rrule_scan_limit(60):
        with radicale_filter.rrule_scan_limit(-1):
            pass
        # The inner limit ends with its block.
        assert len(list(dateutil.rrule.rrule(dateutil.rrule.DAILY, count=3, dtstart=start))) == 3
    with radicale_filter.rrule_scan_limit(-1):
        with radicale_filter.rrule_scan_limit(60):
            # An inner block does not extend the outer limit.
            with pytest.raises(radicale_filter.RruleScanLimit):
                list(dateutil.rrule.rrule(dateutil.rrule.DAILY, count=3, dtstart=start))


@pytest.fixture
def fake_clock(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(radicale_filter, "_thread_time", lambda: clock[0])
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_SECONDS", 2.0)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_PER_OCCURRENCE", 0.001)
    return clock


def _steps(clock, costs):
    """Yield one occurrence per cost, after advancing the clock by it."""
    probe = dateutil.rrule.rrule(dateutil.rrule.DAILY, count=1,
                                 dtstart=datetime.datetime(2025, 1, 1))
    for cost in costs:
        clock[0] += cost
        list(probe)  # dateutil checks the deadline once per scanned period
        yield cost


def test_scan_limited_refill_is_capped_at_the_full_budget(fake_clock):
    # 5000 free occurrences earn back 5 s, but never more than the 2 s budget.
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: _steps(fake_clock, [0.0] * 5000 + [3.0])))
    assert len(list(radicale_filter.scan_limited(lambda: _steps(fake_clock, [0.0] * 5000 + [1.9])))) == 5001


def test_scan_limited_charges_the_build_and_refills_per_occurrence(fake_clock):
    def expand(costs):
        fake_clock[0] += 1.5  # vobject scanning while it builds the set
        return _steps(fake_clock, costs)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: expand([1.0])))
    # 0.5 s left after the build; the first occurrence costs 0.3 s and earns
    # back 1 ms, which the second one needs.
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: expand([0.3, 0.3])))
    assert len(list(radicale_filter.scan_limited(lambda: expand([0.3, 0.2005])))) == 2


def test_unsatisfiable_rules_stops_probing_after_the_budget(fake_clock, monkeypatch):
    probed = []

    def probe(rule, dtstart):
        probed.append(rule)
        fake_clock[0] += 1.5
        return not rule.startswith("never")
    monkeypatch.setattr(radicale_filter, "probe_rrule_satisfiable", probe)
    start = datetime.date(2025, 1, 1)
    # Lazy: PUT takes only the first rule that never matches.
    assert next(radicale_filter.unsatisfiable_rules(["never1", "a", "never2"], start)) == "never1"
    assert probed == ["never1"]
    # The probes stop once they used up the 2 s budget (after the second).
    probed.clear()
    assert list(radicale_filter.unsatisfiable_rules(["a", "never1", "never2"], start)) == ["never1"]
    assert probed == ["a", "never1"]


def test_report_probes_stop_after_the_budget(fake_clock, monkeypatch):
    probed = []

    def probe(rule, dtstart):
        probed.append(rule)
        fake_clock[0] += 1.5
        return True
    monkeypatch.setattr(radicale_filter, "probe_rrule_satisfiable", probe)
    seen = []
    _visit("BEGIN:VEVENT\r\nUID:budget@example.com\r\n"
           "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
           "DURATION:PT1H\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\n"
           "RRULE:FREQ=WEEKLY;COUNT=2\r\nRRULE:FREQ=WEEKLY;COUNT=1\r\n"
           "END:VEVENT\r\n",
           lambda s, e, r: seen.append(s) or False, lambda _start: False)
    # The probes stop once they used up the 2 s budget (after the second);
    # the scan budget bounds the third line.
    assert len(probed) == 2
    assert len(seen) == 3


def test_report_warning_names_the_line_that_never_matches(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    seen = []
    _visit("BEGIN:VEVENT\r\nUID:named@example.com\r\n"
           "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
           "DURATION:PT1H\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\n"
           "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1\r\n"
           "END:VEVENT\r\n",
           lambda s, e, r: seen.append(s) or False, lambda _start: False)
    assert seen == []
    assert "unsatisfiable recurrence rule 'FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1'" in caplog.text


def test_scan_limited_keeps_an_outer_limit(fake_clock):
    # Each step fits the 2 s budget, but the second one passes the outer limit.
    with radicale_filter.rrule_scan_limit(0.5):
        with pytest.raises(radicale_filter.RruleScanLimit):
            list(radicale_filter.scan_limited(lambda: _steps(fake_clock, [0.3, 0.3])))
    assert len(list(radicale_filter.scan_limited(lambda: _steps(fake_clock, [0.3, 0.3])))) == 2


def test_scan_limit_skips_timezone_rules():
    # dateutil.tz fills the cache of a VTIMEZONE rule under a lock, from a
    # generator that every later lookup shares, so the limit must not stop it.
    tz = vobject.readOne(_ics(
        "BEGIN:VTIMEZONE\r\nTZID:Test/ScanLimit\r\n"
        "BEGIN:STANDARD\r\nDTSTART:19701025T030000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
        "TZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nEND:STANDARD\r\n"
        "BEGIN:DAYLIGHT\r\nDTSTART:19700329T020000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
        "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nEND:DAYLIGHT\r\n"
        "END:VTIMEZONE\r\n")).vtimezone.gettzinfo()
    start = datetime.datetime(2025, 1, 1)
    with radicale_filter.rrule_scan_limit(-1):
        assert datetime.datetime(2030, 6, 1, tzinfo=tz).utcoffset() == datetime.timedelta(hours=2)
        with pytest.raises(radicale_filter.RruleScanLimit):
            list(dateutil.rrule.rrule(dateutil.rrule.DAILY, count=3, dtstart=start))
    assert datetime.datetime(2031, 1, 1, tzinfo=tz).utcoffset() == datetime.timedelta(hours=1)
