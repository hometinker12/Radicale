# This file is part of Radicale - CalDAV and CardDAV server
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

"""The expansion of recurrence rules is bounded by a work budget."""

import datetime
import itertools
import logging
import os
import random
import threading
import time
import traceback
import xml.etree.ElementTree as ET

import dateutil.rrule
import pytest
import vobject

from radicale.app import report as radicale_report
from radicale.item import Item, check_and_sanitize_items
from radicale.item import filter as radicale_filter
from radicale.item.filter import visit_time_ranges
from radicale.tests import BaseTest


def _ics(body):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n"
            + body + "END:VCALENDAR\r\n")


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


def _budget(monkeypatch, work, per_occurrence=0):
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_WORK", work)
    monkeypatch.setattr(radicale_filter, "RRULE_SCAN_WORK_PER_OCCURRENCE", per_occurrence)


@pytest.fixture(autouse=True)
def scan_limit_in_place():
    # Without the limit, the scans of these tests go on to the year 9999.
    assert radicale_filter.RRULE_SCAN_LIMITED, "python-dateutil internals changed"


@pytest.fixture
def short_budget(monkeypatch):
    _budget(monkeypatch, 5000)


@pytest.fixture
def no_unlimited_scan(monkeypatch):
    """Fail a scan of dateutil that no limited expansion is charged for."""
    def scan(self, year, month, day):
        raise AssertionError("scan outside a limited expansion")

    # Outside a limited expansion, this is the class of dateutil.
    plain = type(dateutil.rrule._iterinfo(_daily()))
    for name in ("ydayset", "mdayset", "wdayset", "ddayset"):
        monkeypatch.setattr(plain, name, scan)


# A scanned day of a FREQ=DAILY rule is one unit of work: 1461 of them for
# each February 29th, of which an occurrence tops up 366.
_LEAP_DAYS = "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=2000"
# A daily set holds one day, so BYSETPOS=2 never selects one.
_SETPOS = "RRULE:FREQ=DAILY;BYSETPOS=2"


@pytest.mark.usefixtures("no_unlimited_scan")
@pytest.mark.parametrize("rrule", [_LEAP_DAYS, _SETPOS])
def test_put_of_rule_that_scans_too_much_is_rejected(rrule):
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(rrule))


@pytest.mark.usefixtures("no_unlimited_scan")
def test_put_of_second_rule_that_scans_too_much_is_rejected():
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event("RRULE:FREQ=WEEKLY;COUNT=5", _SETPOS))


# dateutil takes rules that RFC 5545 does not allow, and does more work for
# them than for the rules above.
_ALL_HOURS = "BYHOUR=" + ",".join(map(str, range(24)))
_ALL_MINUTES = "BYMINUTE=" + ",".join(map(str, range(60)))


@pytest.mark.usefixtures("no_unlimited_scan")
@pytest.mark.parametrize("work, dtstart, lines", [
    # dateutil keeps the duplicates of BYEASTER, and goes through all of
    # them for each year.
    (5000, "20250101T100000Z",
     ("RRULE:FREQ=YEARLY;COUNT=10;BYEASTER=" + ",".join(["0"] * 32000),)),
    # Each day of the first year gives 24 results that come before DTSTART.
    (5000, "20251231T230000Z",
     ("RRULE:FREQ=YEARLY;COUNT=10;BYDAY=MO,TU,WE,TH,FR,SA,SU;" + _ALL_HOURS,)),
    # Each day gives 1440 results, and the EXRULE takes all of them.
    (5000, "20250101T000000Z",
     ("RRULE:FREQ=DAILY;COUNT=10000;%s;%s" % (_ALL_HOURS, _ALL_MINUTES),
      "EXRULE:FREQ=DAILY;COUNT=10000;%s;%s" % (_ALL_HOURS, _ALL_MINUTES))),
    # Each step of 21601 seconds is checked against BYHOUR and BYMINUTE,
    # and the next one that they allow comes 360 days later: with too
    # little work for a step, the rule gets to the year 9999.
    (radicale_filter.RRULE_SCAN_WORK, "20250101T100000Z",
     ("RRULE:FREQ=SECONDLY;INTERVAL=21601;BYHOUR=0;BYMINUTE=0;BYSETPOS=2",)),
    # dateutil keeps hours that do not exist: 24 of the 100 do, so BYHOUR
    # excludes no hour, and each step goes through the list.
    (5000, "20250101T000000Z",
     ("RRULE:FREQ=MINUTELY;COUNT=3000;BYHOUR=" + ",".join(map(str, range(-76, 24))),)),
    # After the first occurrence, the steps of 40 days go on for 86400 of
    # them, which is beyond the year 9999, before BYMINUTE allows one.
    (radicale_filter.RRULE_SCAN_WORK, "20250101T000000Z",
     ("RRULE:FREQ=SECONDLY;INTERVAL=3455999;BYHOUR=0;BYMINUTE=1",) * 2),
])
def test_put_of_rule_with_much_work_per_period_is_rejected(monkeypatch, work, dtstart, lines):
    _budget(monkeypatch, work)
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(*lines, dtstart=dtstart))


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("rrule", ["RRULE:FREQ=MINUTELY;INTERVAL=0",
                                   "RRULE:FREQ=SECONDLY;INTERVAL=0"])
def test_rule_with_interval_zero_is_stopped(caplog, rrule):
    caplog.set_level(logging.WARNING, logger="radicale")
    # dateutil repeats the first period, here 100000 times. Of a rule
    # without an end, PUT looks for the first occurrence only.
    _put(_event(rrule))
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(rrule + ";COUNT=100000"), limit=0)
    caplog.clear()
    assert len(_starts(_event(rrule + ";COUNT=100000"))) == 1
    assert caplog.text.count("stopping their expansion") == 1


def test_put_of_infinite_vtodo_without_start_is_accepted():
    # vobject has no rule set for a VTODO without DTSTART or DUE, so there
    # is no first occurrence to look for.
    _put(vobject.readOne(_ics(
        "BEGIN:VTODO\r\nUID:todo@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
        "RRULE:FREQ=DAILY\r\nEND:VTODO\r\n")))


# Rules that a calendar can hold, some of them sparse or long: the default
# budget must not stop any of them.
@pytest.mark.parametrize("rrule", [
    "FREQ=DAILY;COUNT=10000",
    "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;COUNT=10000",
    "FREQ=MONTHLY;COUNT=5000",
    "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=1200",
    "FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13;COUNT=200",
    "FREQ=MONTHLY;BYDAY=2TU,-1FR;COUNT=1200",
    "FREQ=YEARLY;COUNT=2000",
    "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29;COUNT=400",
    "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29;BYDAY=MO;COUNT=50",
    "FREQ=YEARLY;INTERVAL=4;BYMONTH=11;BYDAY=TU;BYMONTHDAY=2,3,4,5,6,7,8;COUNT=200",
    "FREQ=YEARLY;BYWEEKNO=53;BYDAY=MO;COUNT=100",
    "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29;BYHOUR=9,17;COUNT=400",
    "FREQ=YEARLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9,10,11,12,13,14,15,16,17;COUNT=5000",
    "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYHOUR=9,17;COUNT=5000",
    "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;COUNT=100",
    "FREQ=DAILY;INTERVAL=1000;COUNT=1000",
    "FREQ=DAILY;BYHOUR=9,13,17;BYMINUTE=0,30;COUNT=5000",
    "FREQ=HOURLY;COUNT=8760",
    "FREQ=HOURLY;BYHOUR=9,17;BYDAY=MO;COUNT=1000",
    "FREQ=HOURLY;BYMINUTE=0,15,30,45;COUNT=5000",
    "FREQ=MINUTELY;INTERVAL=15;BYHOUR=9,10,11,12,13,14,15,16;COUNT=5000",
    "FREQ=MINUTELY;BYHOUR=9;BYMINUTE=0,5,10,15,20,25,30,35,40,45,50,55;COUNT=5000",
    "FREQ=MINUTELY;BYHOUR=9;BYMINUTE=0;BYDAY=MO;COUNT=100",
    "FREQ=SECONDLY;INTERVAL=30;BYHOUR=9;COUNT=5000",
])
def test_ordinary_rule_is_not_stopped(rrule):
    vobject_item = _event("RRULE:" + rrule)
    _put(vobject_item)
    expected = list(vobject_item.vevent.getrruleset(addRDate=True))
    assert len(expected) >= 50
    assert list(radicale_filter.scan_limited(
        lambda: vobject_item.vevent.getrruleset(addRDate=True))) == expected


# DTSTART and the first three February 29ths are within the short budget.
@pytest.mark.usefixtures("short_budget", "no_unlimited_scan")
@pytest.mark.parametrize("rrule, found", [(_LEAP_DAYS, 4), (_SETPOS, 0)])
def test_rule_that_scans_too_much_stops_expanding(caplog, rrule, found):
    caplog.set_level(logging.WARNING, logger="radicale")
    assert len(_starts(_event(rrule))) == found
    assert caplog.text.count("stopping their expansion") == 1


@pytest.mark.usefixtures("short_budget")
def test_rule_set_that_scans_too_much_is_logged_with_its_exrule(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    lines = ("RRULE:FREQ=WEEKLY;COUNT=5", "EXRULE:FREQ=DAILY;BYSETPOS=2")
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(*lines))
    _starts(_event(*lines))
    # The EXRULE is the line that scans, on PUT and on REPORT.
    assert caplog.text.count("'FREQ=DAILY;BYSETPOS=2'") == 2


@pytest.mark.usefixtures("short_budget", "no_unlimited_scan")
@pytest.mark.parametrize("rrule", [_SETPOS, _SETPOS + ";COUNT=1"])
def test_report_builds_the_rule_set_under_the_limit(caplog, rrule):
    caplog.set_level(logging.WARNING, logger="radicale")
    # vobject looks for the first occurrence while it builds the set
    # (getrruleset(addRDate=True)), which scans this rule toward the year
    # 9999, for an infinite and for a finite rule.
    assert _starts(_event(rrule)) == []
    assert caplog.text.count("stopping their expansion") == 1


def test_report_finds_what_put_accepts(monkeypatch):
    # The first occurrence, on March 1st, takes the 60 units of the budget.
    # vobject scans to it while it builds the set, and the expansion does
    # so again: PUT, which builds the set without a scan, must not accept
    # what REPORT then cannot reach.
    _budget(monkeypatch, 60, per_occurrence=1)
    vobject_item = _event("RRULE:FREQ=DAILY;BYMONTH=3")
    _put(vobject_item)
    utc = datetime.timezone.utc
    assert _starts(vobject_item)[:2] == [datetime.datetime(2025, 1, 1, 10, tzinfo=utc),
                                         datetime.datetime(2025, 3, 1, 10, tzinfo=utc)]


def _expand(vobject_item, start, end):
    utc = datetime.timezone.utc
    item = Item(collection_path="calendar", href="test.ics", vobject_item=vobject_item)
    return radicale_report._expand(
        ET.Element("calendar-data"), item, start=start.replace(tzinfo=utc),
        end=end.replace(tzinfo=utc), max_occurrence=0)[1]


def test_expand_of_rule_that_scans_too_much_keeps_found_occurrences(caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    # About 1700 February 29ths fall into the range; the EXRULE excludes
    # none of them. Each one uses up 1461 - 366 units of the budget.
    n_vevents = _expand(_event(_LEAP_DAYS, "EXRULE:FREQ=YEARLY;BYMONTH=7;COUNT=1"),
                        datetime.datetime(2025, 1, 1), datetime.datetime(9000, 1, 1))
    assert 100 < n_vevents < 150
    assert ("'FREQ=YEARLY;BYMONTH=7;COUNT=1'] in 'test.ics' used up their scan budget"
            in caplog.text)


def test_expand_stops_at_the_end_of_the_range(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="radicale")
    # January 16th, the first day after the range, is the last one that
    # the rule is asked for.
    _budget(monkeypatch, 16)
    assert _expand(_event("RRULE:FREQ=DAILY"), datetime.datetime(2025, 1, 8),
                   datetime.datetime(2025, 1, 15, 12)) == 8
    assert "scan budget" not in caplog.text


def test_expand_includes_occurrences_at_both_ends_of_the_range():
    # As rruleset.between(start, end, inc=True) did.
    assert _expand(_event("RRULE:FREQ=WEEKLY;COUNT=4"),
                   datetime.datetime(2025, 1, 8, 10),
                   datetime.datetime(2025, 1, 15, 10)) == 2


@pytest.mark.parametrize("freq", [dateutil.rrule.YEARLY, dateutil.rrule.MONTHLY,
                                  dateutil.rrule.WEEKLY, dateutil.rrule.DAILY,
                                  dateutil.rrule.HOURLY, dateutil.rrule.MINUTELY,
                                  dateutil.rrule.SECONDLY])
def test_scan_limit_stops_every_frequency(monkeypatch, freq):
    _budget(monkeypatch, 0)
    # expand() runs under the limit too: vobject scans while it builds a set.
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: list(dateutil.rrule.rrule(
            freq, count=3, dtstart=datetime.datetime(2025, 1, 1)))))


def _daily():
    return dateutil.rrule.rrule(dateutil.rrule.DAILY, count=31,
                                dtstart=datetime.datetime(2025, 1, 1))


def _january_and_march():
    # 31 occurrences, 28 days without one, then 9 more occurrences.
    return dateutil.rrule.rrule(dateutil.rrule.DAILY, bymonth=(1, 3), count=40,
                                dtstart=datetime.datetime(2025, 1, 1))


def test_scan_limited_charges_scans_and_refills_per_occurrence(monkeypatch):
    # Each occurrence pays for its own day. February takes 28 units and
    # March 1st one more.
    _budget(monkeypatch, 29, per_occurrence=1)
    assert len(list(radicale_filter.scan_limited(_january_and_march))) == 40
    _budget(monkeypatch, 28, per_occurrence=1)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(_january_and_march))
    # The occurrences of January top it up by 31 * 5, but never beyond the
    # budget, nor does the first occurrence.
    _budget(monkeypatch, 28, per_occurrence=5)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(_january_and_march))
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(lambda: dateutil.rrule.rrule(
            dateutil.rrule.DAILY, bymonth=(1, 3), count=2,
            dtstart=datetime.datetime(2025, 1, 31))))
    # Without a top-up, the second day is one too many.
    _budget(monkeypatch, 1, per_occurrence=1)
    assert len(list(radicale_filter.scan_limited(_daily))) == 31
    _budget(monkeypatch, 1)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(_daily))


def test_scan_limited_charges_the_days_that_a_minutely_rule_steps_over(monkeypatch):
    def minutely(**parts):
        return lambda: dateutil.rrule.rrule(
            dateutil.rrule.MINUTELY, dtstart=datetime.datetime(2025, 1, 1, 9), **parts)

    # A period is 4 units. BYHOUR=9 excludes 23 hours of 60 steps a day,
    # and four steps are one unit: 345 units for each day. dateutil looks
    # for one occurrence more than COUNT, the 60th one being the last of
    # the first day.
    for count, work in ((59, 345 + 60 * 4), (60, 2 * 345 + 61 * 4)):
        _budget(monkeypatch, work)
        assert len(list(radicale_filter.scan_limited(minutely(byhour=9, count=count)))) == count
        _budget(monkeypatch, work - 1)
        with pytest.raises(radicale_filter.RruleScanLimit):
            list(radicale_filter.scan_limited(minutely(byhour=9, count=count)))
    # With INTERVAL=1441, a step is a day and a minute: 23 * 60 steps in
    # 1441 days, which is no unit for one day. The times of the day repeat
    # after 1441 days, the longest that the steps of one period can go on:
    # they are charged in advance, 345 units for the steps and one unit for
    # each of 48 months. From 09:59 on March 1st, the next step that
    # BYHOUR=9 allows is 1382 days later, which is 330 units for the steps
    # and 46 for the months.
    for count, work in ((59, 345 + 48 + 60 * 4),
                        (60, 345 + 48 + 61 * 4 + 330 + 46)):
        _budget(monkeypatch, work)
        assert len(list(radicale_filter.scan_limited(
            minutely(interval=1441, byhour=9, count=count)))) == count
        _budget(monkeypatch, work - 1)
        with pytest.raises(radicale_filter.RruleScanLimit):
            list(radicale_filter.scan_limited(minutely(interval=1441, byhour=9, count=count)))
    # Backward, dateutil does not leave a day that a list excludes, and
    # walks through it again at each period: every period is charged for
    # the day.
    _budget(monkeypatch, 345 + 4)
    assert next(radicale_filter.scan_limited(minutely(interval=-1, byhour=9)))
    _budget(monkeypatch, 2 * (345 + 4) - 1)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(minutely(interval=-1, byhour=9)))


def _listed(first, end):
    return ",".join(map(str, range(first, end)))


# The units of a period, the units and the days of the day charge, and the
# days charged in advance (see _scan_work()), from 2025-01-01T10:30:15. The
# fuzz test below tells whether an estimate is high enough; these tell what
# each part of a rule adds to it.
@pytest.mark.parametrize("rrule, work", [
    # 24, and 366 days looked up in BYMONTH and BYMONTHDAY, which default
    # to those of DTSTART, at 64 lookups a unit.
    ("FREQ=YEARLY", (35, 0, 1, 1)),
    # BYYEARDAY counts twice. BYMONTHDAY leaves 6 days, which are 5 results
    # more than the one of a plain rule.
    ("FREQ=YEARLY;BYMONTH=1,2,3;BYMONTHDAY=1,-1;BYDAY=MO,TU;BYYEARDAY=" + _listed(1, 31),
     (412, 0, 1, 1)),
    # 4 units for each position, and no results beyond them.
    ("FREQ=YEARLY;BYDAY=MO,TU,WE,TH,FR,SA,SU;BYSETPOS=1,2,3", (76, 0, 1, 1)),
    # A BYDAY with a number in each of the BYMONTH months: 4 units, and 4
    # days left.
    ("FREQ=YEARLY;BYMONTH=3,10;BYDAY=-1SU,1MO", (42, 0, 1, 1)),
    # 4 units for each week of BYWEEKNO, which leaves 7 days each and 7 at
    # the ends of the year.
    ("FREQ=YEARLY;BYWEEKNO=1,53;BYDAY=MO", (57, 0, 1, 1)),
    # 32 entries of BYEASTER are a unit, and each can be a day.
    ("FREQ=YEARLY;BYEASTER=" + ",".join(["0"] * 64), (89, 0, 1, 1)),
    # 106 days at 4 times of the day.
    ("FREQ=YEARLY;BYDAY=MO,TU;BYHOUR=9,17;BYMINUTE=0,30", (458, 0, 1, 1)),
    ("FREQ=MONTHLY", (4, 0, 1, 1)),
    ("FREQ=MONTHLY;BYDAY=2TU,-1FR", (7, 0, 1, 1)),
    ("FREQ=MONTHLY;BYMONTHDAY=%s;BYYEARDAY=%s" % (_listed(1, 32), _listed(1, 18)),
     (51, 0, 1, 1)),
    # BYWEEKNO is worked out once a year: every second period here.
    ("FREQ=MONTHLY;INTERVAL=6;BYWEEKNO=1,2,3;BYDAY=MO", (14, 0, 1, 1)),
    ("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1", (8, 0, 1, 1)),
    ("FREQ=MONTHLY;BYDAY=MO,TU;BYHOUR=9,17", (23, 0, 1, 1)),
    ("FREQ=WEEKLY", (2, 0, 1, 1)),
    # 30 weeks are 7 months to walk through.
    ("FREQ=WEEKLY;INTERVAL=30;BYDAY=MO,WE,FR;BYHOUR=9,17", (14, 0, 1, 1)),
    ("FREQ=WEEKLY;BYMONTHDAY=%s;BYYEARDAY=%s" % (_listed(1, 32), _listed(1, 18)),
     (15, 0, 1, 1)),
    ("FREQ=WEEKLY;INTERVAL=26;BYWEEKNO=1,2", (18, 0, 1, 1)),
    ("FREQ=DAILY", (1, 0, 1, 1)),
    ("FREQ=DAILY;INTERVAL=90;BYHOUR=9,13,17", (6, 0, 1, 1)),
    # INTERVAL=0 counts as 1.
    ("FREQ=DAILY;INTERVAL=0;BYMONTH=%s;BYMONTHDAY=%s;BYYEARDAY=%s" % (
        _listed(1, 13), _listed(1, 32), _listed(1, 12)), (2, 0, 1, 1)),
    ("FREQ=DAILY;INTERVAL=73;BYWEEKNO=" + _listed(1, 54), (45, 0, 1, 1)),
    ("FREQ=HOURLY", (4, 0, 1, 1)),
    # The 8 times of the hour.
    ("FREQ=HOURLY;BYMINUTE=0,15,30,45;BYSECOND=0,30", (11, 0, 1, 1)),
    # The next hour of BYHOUR is 24 steps of 60 days away.
    ("FREQ=HOURLY;INTERVAL=1440;BYHOUR=10", (52, 0, 1, 1)),
    # Up to 24 steps look for the one hour that exists among 257.
    ("FREQ=HOURLY;BYHOUR=10," + _listed(24, 280), (100, 0, 1, 1)),
    # A day without an occurrence is one period: BYWEEKNO as for DAILY.
    ("FREQ=HOURLY;INTERVAL=73;BYWEEKNO=" + _listed(1, 54), (46, 0, 1, 1)),
    ("FREQ=MINUTELY", (4, 0, 4, 1)),
    # 22 excluded hours of 60 steps for each day, at 4 steps a unit.
    ("FREQ=MINUTELY;BYHOUR=9,10;BYSECOND=0,20,40", (6, 1320, 4, 1)),
    # 22 excluded hours with 2 entries of BYMINUTE, at 4 units each.
    ("FREQ=MINUTELY;BYHOUR=9,10;BYMINUTE=0,30", (8, 176, 1, 1)),
    # One hour exists, and each step goes through the 257 entries, which
    # are 4 units. The times of the day repeat after 7 days.
    ("FREQ=MINUTELY;INTERVAL=7;BYHOUR=10," + _listed(24, 280), (8, 23460, 28, 7)),
    # The next entry of BYMINUTE is up to 60 steps of 60 days away. Nothing
    # is excluded, so there is no day charge to make in advance.
    ("FREQ=MINUTELY;INTERVAL=86400;BYMINUTE=30", (128, 0, 1, 60)),
    # Up to 60 steps look for the one minute that exists among 641.
    ("FREQ=MINUTELY;BYHOUR=9;BYMINUTE=30," + _listed(60, 700), (608, 13892, 1, 1)),
    # Backward, each period pays for the day.
    ("FREQ=MINUTELY;INTERVAL=-1;BYHOUR=9", (349, 0, 1, 1)),
    ("FREQ=SECONDLY", (3, 0, 4, 1)),
    # 4 of the 1440 minutes of a day are allowed.
    ("FREQ=SECONDLY;BYHOUR=9,10;BYMINUTE=0,30", (3, 86160, 4, 1)),
    ("FREQ=SECONDLY;BYHOUR=9;BYSECOND=0,15,30", (7, 16560, 1, 1)),
    ("FREQ=SECONDLY;INTERVAL=5184000;BYSECOND=15", (127, 0, 1, 60)),
    # One minute of each hour exists among the 641 entries.
    ("FREQ=SECONDLY;INTERVAL=7;BYMINUTE=30," + _listed(60, 700), (13, 3483360, 28, 7)),
    # The times of the day repeat after 3455999 days: the days up to the
    # year 9999 are charged in advance.
    ("FREQ=SECONDLY;INTERVAL=3455999;BYHOUR=0;BYMINUTE=1",
     (4, 86340, 4 * 3455999, 7975 * 366)),
    ("FREQ=SECONDLY;BYMINUTE=30;BYSECOND=15," + _listed(60, 700), (607, 855264, 1, 1)),
])
def test_scan_work_of_a_rule(rrule, work):
    assert radicale_filter._scan_work(dateutil.rrule.rrulestr(
        rrule, dtstart=datetime.datetime(2025, 1, 1, 10, 30, 15))) == work


def test_scan_limited_gives_the_build_a_budget_of_its_own(monkeypatch):
    built = []

    def expand():
        # As vobject does: 59 days without an occurrence, then March 1st.
        rule = dateutil.rrule.rrule(dateutil.rrule.DAILY, bymonth=3, count=1,
                                    dtstart=datetime.datetime(2025, 1, 1))
        rule[0]
        built.append(rule)
        return rule

    # The expansion scans to March 1st again, and to March 2nd, where
    # COUNT=1 ends.
    _budget(monkeypatch, 61)
    assert len(list(radicale_filter.scan_limited(expand))) == 1
    assert len(built) == 1
    # The build is limited too.
    _budget(monkeypatch, 59)
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(expand))
    assert len(built) == 1


def test_scan_limited_restores_the_expansion_around_it(monkeypatch):
    _budget(monkeypatch, 32)

    def expand():
        # An expansion within another one has a budget of its own.
        assert len(list(radicale_filter.scan_limited(_daily))) == 31
        return _january_and_march()

    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(expand))


def test_changed_dateutil_is_reported_and_left_alone(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="radicale")

    class Changed:
        """An ``_iterinfo`` without the day set methods."""

    monkeypatch.setattr(dateutil.rrule, "_iterinfo", Changed)
    assert not radicale_filter._install_rrule_scan_limit()
    assert dateutil.rrule._iterinfo is Changed
    assert "recurrence rule scans are not limited" in caplog.text


def test_iteration_outside_a_limited_expansion_is_not_charged(monkeypatch):
    _budget(monkeypatch, 0)
    assert len(list(_january_and_march())) == 40


def test_scan_limit_is_per_thread(monkeypatch):
    # Radicale serves requests on several threads: a budget that runs out
    # in one thread must not stop an expansion in another.
    _budget(monkeypatch, 0)
    limited = threading.Event()
    other_done = threading.Event()
    other = []

    def expand():
        limited.set()
        assert other_done.wait(10)
        return dateutil.rrule.rrule(dateutil.rrule.DAILY, count=3,
                                    dtstart=datetime.datetime(2025, 1, 1))

    def expand_elsewhere():
        try:
            assert limited.wait(10)
            other.append(len(list(dateutil.rrule.rrule(
                dateutil.rrule.DAILY, count=3, dtstart=datetime.datetime(2025, 1, 1)))))
        finally:
            other_done.set()

    thread = threading.Thread(target=expand_elsewhere)
    thread.start()
    with pytest.raises(radicale_filter.RruleScanLimit):
        list(radicale_filter.scan_limited(expand))
    thread.join(10)
    assert not thread.is_alive()
    assert other == [3]


def test_scan_limit_skips_timezone_rules(monkeypatch):
    # dateutil.tz fills the cache of a VTIMEZONE rule under a lock, from a
    # generator that every later lookup shares, so the limit must not stop
    # it, nor charge a later lookup to this expansion.
    _budget(monkeypatch, 0)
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

    # The lookup leaves the limit in place, so the first scan already stops.
    with pytest.raises(radicale_filter.RruleScanLimit):
        next(radicale_filter.scan_limited(expand))
    assert offsets == [datetime.timedelta(hours=2)]
    assert datetime.datetime(2031, 1, 1, tzinfo=tz).utcoffset() == datetime.timedelta(hours=1)


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("lines", [
    # dateutil scans this EXRULE toward the year 9999.
    ("EXRULE:FREQ=DAILY;BYSETPOS=2",),
    # The first RDATE comes at once, but the last one only after the EXRULE
    # has been advanced through 6000 years of February 29ths.
    ("RDATE:20250201T100000Z", "RDATE:80000201T100000Z",
     "EXRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29"),
    # Each day of the EXRULE gives 1440 results up to the RDATE.
    ("RDATE:20250201T100000Z",
     "EXRULE:FREQ=DAILY;COUNT=10000;%s;%s" % (_ALL_HOURS, _ALL_MINUTES)),
])
def test_put_of_exrule_without_rrule_that_scans_too_much_is_rejected(caplog, lines):
    caplog.set_level(logging.WARNING, logger="radicale")
    with pytest.raises(ValueError, match="takes too long to expand"):
        _put(_event(*lines))
    assert "in VEVENT in object 'test@example.com' REJECTED, take too long to expand" in caplog.text


@pytest.mark.usefixtures("short_budget")
def test_put_of_exrule_without_rrule_within_the_budget_is_accepted():
    _put(_event("RDATE:20250201T100000Z", "EXRULE:FREQ=WEEKLY;COUNT=3"))


@pytest.mark.parametrize("exrule", ["EXRULE:FREQ=YEARLY;BYMONTH=x",
                                    "EXRULE:FREQ=YEARLY;BYMONTHDAY="])
def test_put_of_malformed_exrule_without_rrule_is_reported_by_vobject(exrule):
    with pytest.raises(ValueError, match="Invalid recurrence rules"):
        _put(_event(exrule))


def test_put_of_exrule_in_vtodo_without_start_is_accepted():
    # vobject has no rule set for a VTODO without DTSTART or DUE.
    _put(vobject.readOne(_ics(
        "BEGIN:VTODO\r\nUID:todo@example.com\r\nDTSTAMP:20250101T000000Z\r\n"
        "EXRULE:FREQ=DAILY;BYSETPOS=2\r\nEND:VTODO\r\n")))


_REQUEST_EVENT = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\nBEGIN:VEVENT\r\nUID:test@example.com\r\n"
    "DTSTAMP:20250101T000000Z\r\nDTSTART:20250101T100000Z\r\nDTEND:20250101T110000Z\r\n"
    "%s\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


class TestScanBudgetRequests(BaseTest):
    """The work budget in the requests that expand recurrence rules."""

    def setup_method(self) -> None:
        BaseTest.setup_method(self)
        rights_file_path = os.path.join(self.colpath, "rights")
        with open(rights_file_path, "w") as f:
            f.write("[allow all]\nuser: .*\ncollection: .*\npermissions: RrWw")
        self.configure({"rights": {"file": rights_file_path, "type": "from_file"}})

    def test_put_of_rule_that_scans_too_much_is_refused(self, caplog):
        self.mkcalendar("/calendar.ics/")
        self.put("/calendar.ics/event.ics", _REQUEST_EVENT % _SETPOS, check=400)
        assert "REJECTED, take too long to expand" in caplog.text

    @pytest.mark.parametrize("skip_broken_item, status", [(True, 207), (False, 500)])
    def test_stored_item_that_scans_too_much_is_broken(self, caplog, skip_broken_item, status):
        self.configure({"storage": {"skip_broken_item": skip_broken_item}})
        self.mkcalendar("/calendar.ics/")
        # An item that got into the storage without the check of PUT.
        with open(os.path.join(self.colpath, "collection-root", "calendar.ics", "event.ics"),
                  "w", newline="") as f:
            f.write(_REQUEST_EVENT % _SETPOS)
        self.report("/calendar.ics/", """\
<?xml version="1.0" encoding="utf-8" ?>
<C:calendar-query xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:prop xmlns:D="DAV:"><D:getetag /></D:prop>
</C:calendar-query>""", check=status)
        assert "REJECTED, take too long to expand" in caplog.text
        assert ("Skip broken item" in caplog.text) == skip_broken_item

    def test_reports_of_rule_without_end_stay_within_the_budget(self, caplog):
        caplog.set_level(logging.WARNING, logger="radicale")
        self.mkcalendar("/calendar.ics/")
        self.put("/calendar.ics/event.ics", _REQUEST_EVENT % "RRULE:FREQ=DAILY")
        status, _, answer = self.request("REPORT", "/calendar.ics/", """\
<?xml version="1.0" encoding="utf-8" ?>
<C:free-busy-query xmlns:C="urn:ietf:params:xml:ns:caldav">
  <C:time-range start="20250108T000000Z" end="20250110T000000Z" />
</C:free-busy-query>""")
        assert status == 200
        assert answer.count("FREEBUSY;FBTYPE=BUSY:") == 2
        _, responses = self.report("/calendar.ics/", """\
<?xml version="1.0" encoding="utf-8" ?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:prop>
    <C:calendar-data>
      <C:expand start="20250108T000000Z" end="20250110T000000Z" />
    </C:calendar-data>
  </D:prop>
  <C:filter>
    <C:comp-filter name="VCALENDAR">
      <C:comp-filter name="VEVENT">
        <C:time-range start="20250108T000000Z" end="20250110T000000Z" />
      </C:comp-filter>
    </C:comp-filter>
  </C:filter>
</C:calendar-query>""")
        assert len(responses) == 1
        assert "scan budget" not in caplog.text


# The work budget bounds the time of an expansion only as far as the
# estimates of _scan_work() follow what dateutil does. Random rules look for
# a rule that scans much longer than the budget charges it for. To look
# further: RADICALE_TEST_RRULE_FUZZ=<rules>:<seed>
_FUZZ = "200:1"
_FUZZ_WORK = 10000
_FUZZ_OCCURRENCES = 50
# Times as long as a plain FREQ=DAILY rule for the same work that a rule may
# take. The estimates keep 20000 random rules below 4; the rest is for a
# machine that is busy with something else.
_FUZZ_SLOWER = 6
# Units for starting a rule, whatever work it is charged for.
_FUZZ_START = 500
# Seconds that a scan may take: one that the limit does not stop goes on to
# the year 9999.
_FUZZ_SECONDS = 20
# The last second of a year makes a rule drop most results of its first
# period, which come before DTSTART.
_FUZZ_DTSTARTS = (datetime.datetime(2025, 1, 1, 10, 30, 15),
                  datetime.datetime(2024, 12, 31, 23, 59, 59),
                  datetime.datetime(2028, 2, 29, 12, 0, 30))
# dateutil also takes zero, which repeats a period, and negative numbers,
# which scan backward.
_FUZZ_INTERVALS = (0, -1, -7, 2, 3, 7, 11, 30, 59, 60, 61, 90, 1439, 1441, 3600,
                   3601, 21601, 86399, 86401, 1000003, 3455999, 31536000,
                   100000007, 1000000007)
_FUZZ_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _signed(top):
    return [sign * value for sign in (-1, 1) for value in range(1, top + 1)]


def _random_rule(rng):
    parts = ["FREQ=" + rng.choice(("YEARLY", "MONTHLY", "WEEKLY", "DAILY",
                                   "HOURLY", "MINUTELY", "SECONDLY"))]
    if rng.random() < 0.4:
        parts.append("INTERVAL=%d" % rng.choice(_FUZZ_INTERVALS))

    def some(name, values, chance=0.3, repeat=False, beyond=None):
        if rng.random() < chance:
            # Short lists and nearly full ones are both likely.
            n = rng.choice((1, 1, 2, 3, len(values) // 2, len(values) - 1, len(values)))
            picked = rng.sample(values, n)
            if repeat and rng.random() < 0.3:
                picked *= rng.choice((2, 10, 100, 1000))
            if beyond is not None and rng.random() < 0.25:
                # dateutil keeps numbers that no month, day or hour has,
                # above or below those that exist.
                first = rng.choice((beyond, -beyond - 9000))
                picked += range(first, first + rng.choice((1, 40, 1000, 8000)))
            parts.append("%s=%s" % (name, ",".join(map(str, picked))))
    some("BYMONTH", list(range(1, 13)), beyond=13)
    some("BYMONTHDAY", _signed(31), beyond=32)
    some("BYYEARDAY", _signed(366), 0.2, beyond=367)
    some("BYWEEKNO", _signed(53), 0.2, beyond=54)
    if rng.random() < 0.3:
        some("BYDAY", ["%+d%s" % (n, day) for n in _signed(53) for day in _FUZZ_DAYS], 1)
    else:
        some("BYDAY", list(_FUZZ_DAYS))
    some("BYHOUR", list(range(24)), beyond=24)
    some("BYMINUTE", list(range(60)), beyond=60)
    some("BYSECOND", list(range(60)), beyond=60)
    # dateutil keeps the duplicates of these two lists.
    some("BYEASTER", list(range(-60, 60)), 0.08, repeat=True)
    # Positions make most rules sparse: they scan and find little.
    some("BYSETPOS", _signed(366), 0.5, repeat=True)
    if rng.random() < 0.1:
        parts.append("BYMONTH=2;BYMONTHDAY=30")  # No such day
    return ";".join(parts)


def _random_rules(rng):
    """Return a description of a random rule and the rules to expand: the
    rule, or a rule set that has it ten times, or in which an EXRULE takes
    each of its occurrences.
    """
    rule = _random_rule(rng)
    dtstart = rng.choice(_FUZZ_DTSTARTS)
    # A list can have thousands of entries.
    text = "%s from %s" % (rule if len(rule) < 500 else rule[:500] + "...", dtstart)
    rules = dateutil.rrule.rrulestr(rule, dtstart=dtstart)
    kind = rng.random()
    if kind < 0.4:
        rule_set = dateutil.rrule.rruleset()
        rule_set.rrule(rules)
        if kind < 0.3:
            text += ", and as EXRULE"
            rule_set.exrule(dateutil.rrule.rrulestr(rule, dtstart=dtstart))
        else:
            text += ", ten times"
            for _ in range(9):
                rule_set.rrule(dateutil.rrule.rrulestr(rule, dtstart=dtstart))
        rules = rule_set
    return text, rules


def _raised_by_dateutil(error):
    return traceback.extract_tb(error.__traceback__)[-1].filename.startswith(
        os.path.dirname(dateutil.__file__))


def _timed_scan(rules):
    """Return the occurrences that a limited scan of ``rules`` finds, up to
    _FUZZ_OCCURRENCES of them, and how long it takes.
    """
    found = []
    start = time.perf_counter()
    try:
        for occurrence in radicale_filter.scan_limited(lambda: rules):
            found.append(occurrence)
            if len(found) == _FUZZ_OCCURRENCES:
                break
    except radicale_filter.RruleScanLimit:
        pass
    return found, time.perf_counter() - start


def test_no_random_rule_scans_much_longer_than_it_is_charged_for(monkeypatch):
    scans = []

    class Scan(radicale_filter._Scan):
        """Keeps the budget of a scan, and fails one that is not stopped."""

        def __init__(self, left):
            self.end = time.perf_counter() + _FUZZ_SECONDS
            super().__init__(left)
            scans.append(self)

        @property
        def left(self):
            return self._left

        @left.setter
        def left(self, left):
            assert time.perf_counter() < self.end, "scan is not stopped"
            self._left = left

    monkeypatch.setattr(radicale_filter, "_Scan", Scan)
    n_rules, seed = map(int, os.environ.get("RADICALE_TEST_RRULE_FUZZ", _FUZZ).split(":"))
    per_occurrence = radicale_filter.RRULE_SCAN_WORK_PER_OCCURRENCE
    # Without a top-up, what is missing of the budget is the work charged.
    _budget(monkeypatch, _FUZZ_WORK)
    plain = dateutil.rrule.rrulestr("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
                                    dtstart=_FUZZ_DTSTARTS[0])
    assert radicale_filter._scan_work(plain) == (1, 0, 1, 1)
    unit = min(_timed_scan(plain)[1] for _ in range(5)) / _FUZZ_WORK
    # Each way of charging must stop a rule that never matches: one that is
    # not charged for goes on to the year 9999, which takes long for most
    # of the random rules.
    for freq in ("YEARLY", "MONTHLY", "WEEKLY", "DAILY", "MINUTELY;BYHOUR=0"):
        _timed_scan(dateutil.rrule.rrulestr(
            "FREQ=%s;BYMONTH=2;BYMONTHDAY=30" % freq, dtstart=_FUZZ_DTSTARTS[0]))
        assert scans[-1].left < 0, freq
    rng = random.Random(seed)
    tested = 0
    too_slow = []
    while tested < n_rules:
        try:
            text, rules = _random_rules(rng)
            found, seconds = _timed_scan(rules)
        except (ValueError, TypeError, IndexError, OverflowError, ZeroDivisionError) as e:
            # dateutil does not take every rule.
            assert _raised_by_dateutil(e), "".join(traceback.format_exception(
                type(e), e, e.__traceback__))
            continue
        tested += 1
        # The limit changes nothing about what dateutil finds.
        assert found == list(itertools.islice(rules, len(found))), (tested, text)
        # The budget pays for the work charged and for each occurrence.
        paid = (_FUZZ_START + _FUZZ_WORK - max(scans[-1].left, 0) +
                len(found) * per_occurrence)
        for _ in range(5):  # Something else may have had the processor
            if seconds <= _FUZZ_SLOWER * unit * paid:
                break
            seconds = _timed_scan(rules)[1]
        else:
            too_slow.append("%.0f times: rule %d, %s" % (seconds / unit / paid, tested, text))
    assert not too_slow
