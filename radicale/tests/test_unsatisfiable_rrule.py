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

import pytest
import vobject

from radicale.item import Item, check_and_sanitize_items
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


def test_put_of_satisfiable_rrule_still_passes():
    text = vobject.readOne(_ics(
        "BEGIN:VEVENT\r\nUID:daily@example.com\r\n"
        "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\n"
        "DURATION:PT1H\r\nRRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=1\r\n"
        "END:VEVENT\r\n"))
    check_and_sanitize_items([text], max_vevent_rrule_occurrence=50000, tag="VCALENDAR")
