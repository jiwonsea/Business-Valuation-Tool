"""Tests for scheduler/trading_calendar.py: the KR and US trading calendar (K-1C-2).

One fixture, tests/fixtures/trading_calendar_valid.yaml, is not a real
calendar. Broken files are made from it inside the tests. The tracked file is
checked for validity, for a few days taken from the exchanges' own notices and
for the session count of a finished year.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from scheduler.trading_calendar import (
    KST,
    MARKETS,
    PROBLEM_CODES,
    TIMINGS,
    TRADING_CALENDAR_PATH,
    OutsideCalendarError,
    TradingCalendar,
    TradingCalendarError,
    TradingCalendarProblem,
    load_trading_calendar,
    parse_trading_calendar,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "trading_calendar_valid.yaml"
# Worked out by hand from the fixture, without the module (tmp/k1c2/evidence/fixture_hash.py).
FIXTURE_HASH = "920605dd86cf16d65573bbfcc60731b66563d739f40ae0ae7272a6f5cd1998c4"
D = dt.date


def _text() -> str:
    """The fixture with LF line ends, whatever the checkout wrote."""
    return FIXTURE.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _doc() -> dict:
    return yaml.safe_load(_text())


class _PlainDumper(yaml.SafeDumper):
    """Writes a shared object twice instead of as an alias, which is refused."""

    def ignore_aliases(self, data):
        return True


def _dump(doc: object) -> str:
    return yaml.dump(doc, Dumper=_PlainDumper, allow_unicode=True, sort_keys=False)


def _replaced(old: str, new: str) -> str:
    """The fixture text with one exact piece replaced."""
    text = _text()
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _problems(text: str) -> tuple[TradingCalendarProblem, ...]:
    with pytest.raises(TradingCalendarError) as caught:
        parse_trading_calendar(text)
    return caught.value.problems


def _found(text: str) -> list[tuple[str, str]]:
    return [(problem.code, problem.where) for problem in _problems(text)]


@pytest.fixture(scope="module")
def calendar() -> TradingCalendar:
    return load_trading_calendar(FIXTURE)


@pytest.fixture(scope="module")
def tracked() -> TradingCalendar:
    return load_trading_calendar()


# ---------------------------------------------------------------------------
# A valid file
# ---------------------------------------------------------------------------


class TestValidFile:
    def test_fixture_loads(self, calendar):
        assert calendar.schema_version == 1
        assert calendar.as_of == D(2030, 12, 1)
        assert (calendar.first_day, calendar.last_day) == (
            D(2030, 12, 16),
            D(2032, 1, 16),
        )
        assert [block.year for block in calendar.markets.KR.years] == [2030, 2031, 2032]
        assert calendar.markets.US.sources == (
            "test fixture, hand-written",
            "a second line",
        )

    def test_every_field_of_a_year(self, calendar):
        assert calendar.markets.KR.years[0].model_dump() == {
            "year": 2030,
            "regular": {"open": "09:00", "close": "15:30"},
            "closures": (
                {
                    "date": D(2030, 12, 25),
                    "name": "성탄절",
                    "filings_accepted": False,
                },
                {
                    "date": D(2030, 12, 31),
                    "name": "연말휴장일",
                    "filings_accepted": True,
                },
            ),
            "special_hours": (),
        }
        assert calendar.markets.KR.years[1].special_hours[1].model_dump() == {
            "open": "10:00",
            "close": "16:30",
            "date": D(2031, 11, 20),
            "name": "대학수학능력시험일",
        }

    def test_the_calendar_cannot_be_changed(self, calendar):
        with pytest.raises(ValidationError):
            calendar.last_day = D(2040, 1, 1)
        with pytest.raises(ValidationError):
            calendar.markets.KR.years[0].closures[0].name = "x"

    def test_file_and_text_give_the_same(self, calendar):
        assert parse_trading_calendar(_text()) == calendar

    def test_crlf_and_bom_are_accepted(self, calendar, tmp_path):
        path = tmp_path / "calendar.yaml"
        path.write_bytes(
            b"\xef\xbb\xbf" + _text().replace("\n", "\r\n").encode("utf-8")
        )
        assert load_trading_calendar(path) == calendar


# ---------------------------------------------------------------------------
# Refused files
# ---------------------------------------------------------------------------


class TestUnreadable:
    def test_missing_file(self, tmp_path):
        with pytest.raises(TradingCalendarError) as caught:
            load_trading_calendar(tmp_path / "none.yaml")
        assert caught.value.problems == (
            TradingCalendarProblem("UNREADABLE", "none.yaml", "FileNotFoundError"),
        )

    def test_not_utf8(self, tmp_path):
        path = tmp_path / "calendar.yaml"
        path.write_bytes(_text().encode("cp949"))
        with pytest.raises(TradingCalendarError) as caught:
            load_trading_calendar(path)
        assert [p.code for p in caught.value.problems] == ["NOT_UTF8"]

    @pytest.mark.parametrize(
        ("old", "new", "code"),
        [
            ("as_of: 2030-12-01", "as_of: [", "YAML_SYNTAX"),
            ("as_of: 2030-12-01", "as_of: 2030-02-30", "YAML_SYNTAX"),
            (
                "as_of: 2030-12-01",
                "as_of: 2030-12-01\nas_of: 2030-12-02",
                "DUPLICATE_KEY",
            ),
        ],
    )
    def test_yaml_stage(self, old, new, code):
        assert [c for c, _ in _found(_replaced(old, new))] == [code]

    @pytest.mark.parametrize("text", ["", "- 1\n", "just text\n"])
    def test_top_level_is_not_a_mapping(self, text):
        assert _found(text) == [("SCHEMA", "document")]


class TestSchema:
    @pytest.mark.parametrize(
        ("old", "new", "where"),
        [
            # PyYAML reads an unquoted 15:30 as the integer 930.
            (
                '{open: "09:00", close: "15:30"}\n        closures:\n          - {date: 2030',
                '{open: "09:00", close: 15:30}\n        closures:\n          - {date: 2030',
                "markets.KR.years[0].regular.close",
            ),
            (
                '2031-11-20, open: "10:00"',
                '2031-11-20, open: "110:00"',
                "markets.KR.years[1].special_hours[1].open",
            ),
            (
                '2031-11-20, open: "10:00"',
                "2031-11-20, open: !!binary MTA6MDA=",
                "markets.KR.years[1].special_hours[1].open",
            ),
            (
                '- year: 2031\n        regular: {open: "09:00"',
                '- year: 1999\n        regular: {open: "09:00"',
                "markets.KR.years[1].year",
            ),
            (
                '- year: 2031\n        regular: {open: "09:00"',
                '- year: 3000\n        regular: {open: "09:00"',
                "markets.KR.years[1].year",
            ),
            (
                '2031-11-20, open: "10:00"',
                "2031-11-20, open: 10:00",
                "markets.KR.years[1].special_hours[1].open",
            ),
            (
                '2031-11-20, open: "10:00"',
                '2031-11-20, open: "9:00"',
                "markets.KR.years[1].special_hours[1].open",
            ),
            (
                '2031-11-20, open: "10:00", close: "16:30"',
                '2031-11-20, open: "10:00", close: "24:00"',
                "markets.KR.years[1].special_hours[1].close",
            ),
            (
                '2031-11-20, open: "10:00", close: "16:30"',
                '2031-11-20, open: "10:00", close: "16:60"',
                "markets.KR.years[1].special_hours[1].close",
            ),
            (
                '2031-11-20, open: "10:00", close: "16:30"',
                '2031-11-20, open: "10:00", close: "16:30\\n"',
                "markets.KR.years[1].special_hours[1].close",
            ),
            (
                "{date: 2031-05-05,",
                "{date: 2031-05-05 00:00:00,",
                "markets.KR.years[1].closures[4].date",
            ),
            (
                "{date: 2031-05-05,",
                '{date: "2031-05-05",',
                "markets.KR.years[1].closures[4].date",
            ),
            ("last_day: 2032-01-16", "last_day: 2032-01-16 00:00:00", "last_day"),
            ("schema_version: 1", "schema_version: 2", "schema_version"),
            ("schema_version: 1", "schema_version: true", "schema_version"),
            ("schema_version: 1", "schema_version: 1.0", "schema_version"),
            (
                '- year: 2031\n        regular: {open: "09:00"',
                '- year: 2031.0\n        regular: {open: "09:00"',
                "markets.KR.years[1].year",
            ),
            (
                '2031-11-20, open: "10:00"',
                '2031-11-20, open: "\uff11\uff10:00"',  # full-width digits
                "markets.KR.years[1].special_hours[1].open",
            ),
            (
                '2031-12-31, name: "연말휴장일", filings_accepted: true',
                '2031-12-31, name: "연말휴장일", filings_accepted: 1',
                "markets.KR.years[1].closures[6].filings_accepted",
            ),
            (
                'name: "어린이날"}',
                'name: "어린이날", note: "x"}',
                "markets.KR.years[1].closures[4].note",
            ),
            ('name: "어린이날"}', 'name: " "}', "markets.KR.years[1].closures[4].name"),
            (
                'name: "어린이날"}',
                'name: "어린이날", filings_accepted: "yes"}',
                "markets.KR.years[1].closures[4].filings_accepted",
            ),
        ],
    )
    def test_one_bad_value(self, old, new, where):
        assert _found(_replaced(old, new)) == [("SCHEMA", where)]

    def test_a_year_too_long_to_print(self):
        # Python refuses to write out an integer of more than 4300 digits.
        text = _text().replace("- year: 2031", "- year: 0x" + "f" * 5000, 1)
        assert _found(text) == [("SCHEMA", "markets.KR.years[1].year")]

    @pytest.mark.parametrize("key", ["as_of", "first_day", "last_day", "markets"])
    def test_missing_top_level_key(self, key):
        doc = _doc()
        del doc[key]
        assert _found(_dump(doc)) == [("SCHEMA", key)]

    @pytest.mark.parametrize("market", ["KR", "US"])
    def test_both_markets_are_required(self, market):
        doc = _doc()
        del doc["markets"][market]
        assert _found(_dump(doc)) == [("SCHEMA", f"markets.{market}")]

    def test_a_third_market_is_refused(self):
        doc = _doc()
        doc["markets"]["JP"] = _doc()["markets"]["KR"]
        assert _found(_dump(doc)) == [("SCHEMA", "markets.JP")]

    @pytest.mark.parametrize("value", [[], None, {"a": 1}, {"2031-01-01"}, "text"])
    @pytest.mark.parametrize("key", ["closures", "special_hours"])
    def test_a_list_must_be_a_list_with_items(self, key, value):
        doc = _doc()
        doc["markets"]["KR"]["years"][1][key] = value
        assert _found(_dump(doc)) == [("SCHEMA", f"markets.KR.years[1].{key}")]

    @pytest.mark.parametrize("key", ["sources", "years"])
    def test_sources_and_years_must_hold_something(self, key):
        doc = _doc()
        doc["markets"]["US"][key] = []
        assert _found(_dump(doc)) == [("SCHEMA", f"markets.US.{key}")]

    def test_every_schema_problem_is_reported_and_no_other_rule_runs(self):
        doc = _doc()
        doc["last_day"] = D(2030, 1, 1)  # would be PERIOD
        doc["markets"]["KR"]["years"][0]["year"] = "2030"
        doc["markets"]["US"]["years"][1]["regular"]["open"] = 570
        assert _found(_dump(doc)) == [
            ("SCHEMA", "markets.KR.years[0].year"),
            ("SCHEMA", "markets.US.years[1].regular.open"),
        ]


class TestCrossRules:
    def test_period_upside_down(self):
        # Every year and date is now outside the period: the two rules that need
        # the period stay silent, the others still speak.
        doc = _doc()
        doc["last_day"] = D(2030, 12, 15)
        doc["markets"]["KR"]["years"][1]["closures"][4]["date"] = D(2031, 1, 24)
        doc["markets"]["US"]["years"][0]["regular"] = {
            "open": "16:00",
            "close": "09:30",
        }
        assert _found(_dump(doc)) == [
            ("PERIOD", "last_day"),
            ("DATE_ORDER", "markets.KR.years[1].closures[4]"),
            ("HOURS_ORDER", "markets.US.years[0].regular"),
        ]

    def test_a_period_of_one_day_is_accepted(self):
        doc = _doc()
        doc["first_day"] = doc["last_day"] = D(2030, 12, 25)
        for market in doc["markets"].values():
            market["years"] = market["years"][:1]
            market["years"][0]["closures"] = market["years"][0]["closures"][:1]
            market["years"][0].pop("special_hours", None)
        one_day = parse_trading_calendar(_dump(doc))
        assert one_day.is_trading_day("KR", D(2030, 12, 25)) is False

    def test_the_period_grew_and_the_year_was_forgotten(self):
        assert _found(_replaced("last_day: 2032-01-16", "last_day: 2033-01-14")) == [
            ("YEAR_COVERAGE", "markets.KR.years"),
            ("YEAR_COVERAGE", "markets.US.years"),
        ]

    def test_one_market_lacks_a_year(self):
        doc = _doc()
        del doc["markets"]["US"]["years"][2]
        assert _found(_dump(doc)) == [("YEAR_COVERAGE", "markets.US.years")]

    def test_years_out_of_order(self):
        doc = _doc()
        doc["markets"]["KR"]["years"].reverse()
        assert _found(_dump(doc)) == [("YEAR_COVERAGE", "markets.KR.years")]

    def test_a_year_written_twice(self):
        doc = _doc()
        years = doc["markets"]["KR"]["years"]
        years.insert(1, years[1])
        assert _found(_dump(doc)) == [("YEAR_COVERAGE", "markets.KR.years")]

    @pytest.mark.parametrize(
        ("old", "new", "where"),
        [
            # another year's date, inside the period
            (
                '{date: 2031-01-01, name: "신정"}',
                '{date: 2030-12-26, name: "신정"}',
                "KR.years[1].closures[0]",
            ),
            # the right year, before first_day and after last_day
            (
                '{date: 2030-12-25, name: "성탄절"}',
                '{date: 2030-12-13, name: "성탄절"}',
                "KR.years[0].closures[0]",
            ),
            (
                '{date: 2032-01-01, name: "신정"}',
                '{date: 2032-01-19, name: "신정"}',
                "KR.years[2].closures[0]",
            ),
            (
                "{date: 2031-01-02, open",
                "{date: 2030-12-26, open",
                "KR.years[1].special_hours[0]",
            ),
        ],
    )
    def test_a_date_outside_its_year_or_the_period(self, old, new, where):
        assert _found(_replaced(old, new)) == [("DATE_OUTSIDE", f"markets.{where}")]

    @pytest.mark.parametrize(
        ("old", "new", "where"),
        [
            # the same day twice, and a day before the one above it
            ("{date: 2031-01-23,", "{date: 2031-01-22,", "closures[2]"),
            ("{date: 2031-05-05,", "{date: 2031-01-20,", "closures[4]"),
            ("{date: 2031-11-20,", "{date: 2031-01-02,", "special_hours[1]"),
        ],
    )
    def test_dates_must_rise(self, old, new, where):
        assert _found(_replaced(old, new)) == [
            ("DATE_ORDER", f"markets.KR.years[1].{where}")
        ]

    @pytest.mark.parametrize("day", ["2031-05-03", "2031-05-04"])
    def test_a_weekend_day(self, day):
        assert _found(_replaced("{date: 2031-05-05,", f"{{date: {day},")) == [
            ("WEEKEND_DATE", "markets.KR.years[1].closures[4]")
        ]
        assert _found(_replaced("{date: 2031-11-20,", f"{{date: {day},")) == [
            ("WEEKEND_DATE", "markets.KR.years[1].special_hours[1]")
        ]

    def test_a_day_both_closed_and_open(self):
        assert _found(_replaced("{date: 2031-11-20,", "{date: 2031-12-25,")) == [
            ("CLOSED_AND_OPEN", "markets.KR.years[1].special_hours[1]")
        ]

    @pytest.mark.parametrize("close", ["10:00", "09:59"])
    def test_open_must_come_before_close(self, close):
        text = _replaced(
            '2031-11-20, open: "10:00", close: "16:30"',
            f'2031-11-20, open: "10:00", close: "{close}"',
        )
        assert _found(text) == [("HOURS_ORDER", "markets.KR.years[1].special_hours[1]")]

    @pytest.mark.parametrize("close", ["09:30", "09:29"])
    def test_open_must_come_before_close_in_the_regular_hours(self, close):
        doc = _doc()
        doc["markets"]["US"]["years"][2]["regular"]["close"] = close
        assert _found(_dump(doc)) == [("HOURS_ORDER", "markets.US.years[2].regular")]

    def test_an_early_close_with_the_regular_hours(self):
        text = _replaced(
            '2031-11-28, open: "09:30", close: "13:00"',
            '2031-11-28, open: "09:30", close: "16:00"',
        )
        assert _found(text) == [
            ("HOURS_NOT_SPECIAL", "markets.US.years[1].special_hours[1]")
        ]

    def test_filings_accepted_is_for_the_kr_year_end(self):
        # Labor Day: a public holiday, and DART takes no filings.
        text = _replaced(
            '{date: 2031-05-05, name: "어린이날"}',
            '{date: 2031-05-01, name: "근로자의날", filings_accepted: true}',
        )
        assert _found(text) == [
            ("FILINGS_MISPLACED", "markets.KR.years[1].closures[4]")
        ]
        doc = _doc()
        doc["markets"]["US"]["years"][1]["closures"].append(
            {"date": D(2031, 12, 31), "name": "x", "filings_accepted": True}
        )
        assert _found(_dump(doc)) == [
            ("FILINGS_MISPLACED", "markets.US.years[1].closures[4]")
        ]

    @pytest.mark.parametrize(
        ("year", "good", "bad"),
        [
            (2033, D(2033, 12, 30), D(2033, 12, 29)),  # 31 December is a Saturday
            (2034, D(2034, 12, 29), D(2034, 12, 28)),  # and a Sunday
        ],
    )
    def test_the_year_end_closure_moves_off_a_weekend(self, year, good, bad):
        def found(day: dt.date) -> list[tuple[str, str]]:
            doc = _doc()
            doc["first_day"], doc["last_day"] = D(year, 1, 1), D(year, 12, 31)
            hours = {"open": "09:00", "close": "15:30"}
            for market in doc["markets"].values():
                row = {"date": day, "name": "year end"}
                market["years"] = [{"year": year, "regular": hours, "closures": [row]}]
            doc["markets"]["KR"]["years"][0]["closures"][0]["filings_accepted"] = True
            try:
                parse_trading_calendar(_dump(doc))
            except TradingCalendarError as error:
                return [(p.code, p.where) for p in error.problems]
            return []

        assert found(good) == []
        assert found(bad) == [("FILINGS_MISPLACED", "markets.KR.years[0].closures[0]")]

    def test_every_violation_is_reported_at_once_in_a_fixed_order(self):
        doc = _doc()
        doc["markets"] = {"US": doc["markets"]["US"], "KR": doc["markets"]["KR"]}
        kr = doc["markets"]["KR"]["years"][1]
        kr["closures"][4]["date"] = D(2031, 5, 4)
        kr["special_hours"][1]["close"] = "09:00"
        doc["markets"]["US"]["years"][0]["closures"][0]["filings_accepted"] = True
        problems = _problems(_dump(doc))
        assert [(p.code, p.where) for p in problems] == [
            ("WEEKEND_DATE", "markets.KR.years[1].closures[4]"),
            ("HOURS_ORDER", "markets.KR.years[1].special_hours[1]"),
            ("FILINGS_MISPLACED", "markets.US.years[0].closures[0]"),
        ]
        with pytest.raises(TradingCalendarError) as caught:
            parse_trading_calendar(_dump(doc))
        for problem in problems:
            assert f"{problem.code} at {problem.where}: {problem.detail}" in str(
                caught.value
            )

    def test_the_order_of_the_rules_on_one_row(self):
        doc = _doc()
        kr = doc["markets"]["KR"]["years"][1]
        kr["closures"][4] = {
            "date": D(2030, 12, 29),
            "name": "a Sunday of the year before",
            "filings_accepted": True,
        }
        kr["special_hours"][1].update(date=D(2031, 1, 1), open="15:30", close="09:00")
        assert _found(_dump(doc)) == [
            ("DATE_OUTSIDE", "markets.KR.years[1].closures[4]"),
            ("DATE_ORDER", "markets.KR.years[1].closures[4]"),
            ("WEEKEND_DATE", "markets.KR.years[1].closures[4]"),
            ("FILINGS_MISPLACED", "markets.KR.years[1].closures[4]"),
            ("DATE_ORDER", "markets.KR.years[1].special_hours[1]"),
            ("CLOSED_AND_OPEN", "markets.KR.years[1].special_hours[1]"),
            ("HOURS_ORDER", "markets.KR.years[1].special_hours[1]"),
        ]

    def test_the_code_list_is_complete_and_has_no_repeats(self):
        source = (REPO_ROOT / "scheduler" / "trading_calendar.py").read_text(
            encoding="utf-8"
        )
        shared = (REPO_ROOT / "scheduler" / "strict_yaml.py").read_text(
            encoding="utf-8"
        )
        assert len(PROBLEM_CODES) == len(set(PROBLEM_CODES))
        for code in PROBLEM_CODES:
            assert source.count(f'"{code}"') >= 2 or f'"{code}"' in shared, code


# ---------------------------------------------------------------------------
# Trading days and counts (expected values counted on paper)
# ---------------------------------------------------------------------------


class TestTradingDays:
    @pytest.mark.parametrize(
        ("market", "day", "expected"),
        [
            ("KR", D(2031, 1, 21), True),
            ("KR", D(2031, 1, 22), False),
            ("US", D(2031, 1, 22), True),
            ("KR", D(2031, 1, 25), False),  # Saturday
            ("KR", D(2031, 1, 26), False),  # Sunday
            ("KR", D(2031, 1, 27), True),
            ("KR", D(2031, 12, 31), False),
            ("US", D(2031, 12, 31), True),
            ("KR", D(2031, 11, 20), True),  # late opening
            ("US", D(2031, 11, 28), True),  # early close
            ("KR", D(2030, 12, 16), True),  # first day of the calendar
            ("US", D(2032, 1, 16), True),  # last day of the calendar
        ],
    )
    def test_is_trading_day(self, calendar, market, day, expected):
        assert calendar.is_trading_day(market, day) is expected

    def test_back_from_d_across_a_holiday(self, calendar):
        # Tue 28 Jan. 22 to 24 Jan are closed, 25 and 26 are the weekend.
        days = [
            calendar.nth_trading_day("KR", D(2031, 1, 28), -n) for n in range(1, 11)
        ]
        assert days == [D(2031, 1, n) for n in (27, 21, 20, 17, 16, 15, 14, 13, 10, 9)]

    def test_back_from_d_across_the_year_end(self, calendar):
        days = [calendar.nth_trading_day("KR", D(2031, 1, 6), -n) for n in range(1, 7)]
        assert days == [
            D(2031, 1, 3),
            D(2031, 1, 2),
            D(2030, 12, 30),
            D(2030, 12, 27),
            D(2030, 12, 26),
            D(2030, 12, 24),
        ]

    @pytest.mark.parametrize(
        ("day", "before", "after"),
        [
            (D(2030, 12, 31), D(2030, 12, 30), D(2031, 1, 2)),  # closed Tuesday
            (D(2031, 2, 1), D(2031, 1, 31), D(2031, 2, 3)),  # Saturday
            (D(2031, 1, 23), D(2031, 1, 21), D(2031, 1, 27)),  # inside a holiday
            (D(2031, 2, 4), D(2031, 2, 3), D(2031, 2, 5)),  # a trading day
        ],
    )
    def test_the_day_itself_is_not_counted(self, calendar, day, before, after):
        assert calendar.nth_trading_day("KR", day, -1) == before
        assert calendar.nth_trading_day("KR", day, 1) == after

    def test_days_after_d(self, calendar):
        assert [
            calendar.nth_trading_day("US", D(2031, 11, 26), n) for n in (1, 2, 3)
        ] == [D(2031, 11, 28), D(2031, 12, 1), D(2031, 12, 2)]

    @pytest.mark.parametrize(
        ("day", "until", "expected"),
        [
            (D(2031, 1, 9), D(2031, 1, 28), 10),
            (D(2031, 1, 27), D(2031, 1, 28), 1),
            (D(2031, 1, 28), D(2031, 1, 28), 0),
            (D(2031, 1, 22), D(2031, 1, 28), 1),  # closed: as on the 27th
            (D(2031, 1, 25), D(2031, 1, 27), 0),  # Saturday to Monday
            (D(2030, 12, 30), D(2030, 12, 31), 1),  # D is a closed day
            (D(2030, 12, 31), D(2031, 1, 2), 0),
        ],
    )
    def test_trading_days_left(self, calendar, day, until, expected):
        assert calendar.trading_days_left("KR", day, until) == expected

    @pytest.mark.parametrize("market", MARKETS)
    def test_the_two_counts_agree_on_every_day_of_the_tracked_file(
        self, tracked, market
    ):
        days = []
        day = tracked.first_day
        while day <= tracked.last_day:
            days.append(day)
            day += dt.timedelta(days=1)
        open_days = [d for d in days if tracked.is_trading_day(market, d)]
        assert len(open_days) > 700
        for d in days:
            back = [o for o in open_days if o < d][:-11:-1]
            for n, earlier in enumerate(back, start=1):
                assert tracked.nth_trading_day(market, d, -n) == earlier
                assert tracked.trading_days_left(market, earlier, d) == n
                after = earlier + dt.timedelta(days=1)
                assert tracked.trading_days_left(market, after, d) == n - 1
            for n in range(len(back) + 1, 11):  # the period starts after this D-n
                with pytest.raises(OutsideCalendarError):
                    tracked.nth_trading_day(market, d, -n)
                assert tracked.trading_days_left(market, days[0], d) == len(back)


# ---------------------------------------------------------------------------
# Sessions, seal deadlines, filing days
# ---------------------------------------------------------------------------


def _clock(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M %z")


class TestSession:
    @pytest.mark.parametrize(
        ("market", "day", "opens", "closes", "closes_kst"),
        [
            (
                "KR",
                D(2031, 2, 4),
                "2031-02-04 09:00 +0900",
                "2031-02-04 15:30 +0900",
                "2031-02-04 15:30 +0900",
            ),
            (
                "KR",
                D(2031, 1, 2),
                "2031-01-02 10:00 +0900",
                "2031-01-02 15:30 +0900",
                "2031-01-02 15:30 +0900",
            ),
            (
                "KR",
                D(2031, 11, 20),
                "2031-11-20 10:00 +0900",
                "2031-11-20 16:30 +0900",
                "2031-11-20 16:30 +0900",
            ),
            # Daylight saving time starts on Sunday 9 March and ends on Sunday 2 November.
            (
                "US",
                D(2031, 3, 7),
                "2031-03-07 09:30 -0500",
                "2031-03-07 16:00 -0500",
                "2031-03-08 06:00 +0900",
            ),
            (
                "US",
                D(2031, 3, 10),
                "2031-03-10 09:30 -0400",
                "2031-03-10 16:00 -0400",
                "2031-03-11 05:00 +0900",
            ),
            (
                "US",
                D(2031, 10, 31),
                "2031-10-31 09:30 -0400",
                "2031-10-31 16:00 -0400",
                "2031-11-01 05:00 +0900",
            ),
            (
                "US",
                D(2031, 11, 3),
                "2031-11-03 09:30 -0500",
                "2031-11-03 16:00 -0500",
                "2031-11-04 06:00 +0900",
            ),
            (
                "US",
                D(2031, 7, 3),
                "2031-07-03 09:30 -0400",
                "2031-07-03 13:00 -0400",
                "2031-07-04 02:00 +0900",
            ),
        ],
    )
    def test_local_and_kst_times(
        self, calendar, market, day, opens, closes, closes_kst
    ):
        session = calendar.session(market, day)
        assert session.day == day
        assert _clock(session.opens_at) == opens
        assert _clock(session.closes_at) == closes
        assert _clock(session.closes_at_kst) == closes_kst
        assert session.opens_at_kst == session.opens_at
        assert session.opens_at_kst.tzinfo is KST

    @pytest.mark.parametrize("day", [D(2031, 1, 22), D(2031, 1, 25)])
    def test_a_day_without_trading_has_no_session(self, calendar, day):
        with pytest.raises(ValueError, match="not a KR trading day"):
            calendar.session("KR", day)


class TestSealDeadline:
    @pytest.mark.parametrize(
        ("market", "day", "after_close", "otherwise"),
        [
            # an ordinary Tuesday
            ("KR", D(2031, 2, 4), "2031-02-04 15:30 +0900", "2031-02-03 15:30 +0900"),
            # D itself runs other hours: the exam day, an early close
            ("KR", D(2031, 11, 20), "2031-11-20 16:30 +0900", "2031-11-19 15:30 +0900"),
            ("US", D(2031, 11, 28), "2031-11-28 13:00 -0500", "2031-11-26 16:00 -0500"),
            # the day before D runs other hours
            ("KR", D(2031, 11, 21), "2031-11-21 15:30 +0900", "2031-11-20 16:30 +0900"),
            ("US", D(2031, 12, 1), "2031-12-01 16:00 -0500", "2031-11-28 13:00 -0500"),
            # D is a closure, a Saturday, and the first session after a closure
            ("KR", D(2031, 12, 31), "2031-12-30 15:30 +0900", "2031-12-30 15:30 +0900"),
            ("US", D(2031, 7, 5), "2031-07-03 13:00 -0400", "2031-07-03 13:00 -0400"),
            ("KR", D(2031, 1, 27), "2031-01-27 15:30 +0900", "2031-01-21 15:30 +0900"),
        ],
    )
    def test_every_timing(self, calendar, market, day, after_close, otherwise):
        closes = {
            timing: _clock(calendar.seal_deadline(market, day, timing).closes_at)
            for timing in TIMINGS
        }
        assert closes == {
            "after_close": after_close,
            "before_open": otherwise,
            "during_session": otherwise,
            "unknown": otherwise,
        }

    def test_it_is_a_whole_session_with_kst(self, calendar):
        deadline = calendar.seal_deadline("US", D(2031, 3, 10), "before_open")
        assert deadline == calendar.session("US", D(2031, 3, 7))
        assert _clock(deadline.closes_at_kst) == "2031-03-08 06:00 +0900"


class TestFilingsAccepted:
    @pytest.mark.parametrize(
        ("day", "expected"),
        [
            (D(2031, 2, 4), True),
            (D(2031, 12, 31), True),
            (D(2031, 12, 25), False),
            (D(2031, 2, 1), False),
        ],
    )
    def test_kr(self, calendar, day, expected):
        assert calendar.filings_accepted("KR", day) is expected

    def test_us_is_not_recorded(self, calendar):
        with pytest.raises(ValueError, match="not recorded for US"):
            calendar.filings_accepted("US", D(2031, 2, 4))


# ---------------------------------------------------------------------------
# Outside the period, wrong arguments
# ---------------------------------------------------------------------------


class TestOutside:
    @pytest.mark.parametrize("day", [D(2030, 12, 15), D(2032, 1, 17), D(2029, 6, 1)])
    def test_a_day_outside_is_refused_even_on_a_weekend(self, calendar, day):
        inside = D(2031, 2, 4)
        for question in (
            lambda: calendar.is_trading_day("KR", day),
            lambda: calendar.nth_trading_day("KR", day, 1),
            lambda: calendar.nth_trading_day("KR", day, -1),
            lambda: calendar.trading_days_left(
                "KR", min(day, inside), max(day, inside)
            ),
            lambda: calendar.session("KR", day),
            lambda: calendar.seal_deadline("KR", day, "after_close"),
            lambda: calendar.filings_accepted("KR", day),
        ):
            with pytest.raises(OutsideCalendarError, match="outside the calendar"):
                question()

    def test_a_start_after_the_period_is_outside_not_upside_down(self, calendar):
        with pytest.raises(OutsideCalendarError):
            calendar.trading_days_left("KR", D(2032, 1, 17), D(2031, 2, 4))

    def test_an_answer_outside_is_refused(self, calendar):
        assert calendar.nth_trading_day("KR", D(2030, 12, 18), -2) == D(2030, 12, 16)
        with pytest.raises(OutsideCalendarError):
            calendar.nth_trading_day("KR", D(2030, 12, 18), -3)
        assert calendar.nth_trading_day("US", D(2032, 1, 15), 1) == D(2032, 1, 16)
        with pytest.raises(OutsideCalendarError):
            calendar.nth_trading_day("US", D(2032, 1, 15), 2)
        with pytest.raises(OutsideCalendarError):
            calendar.seal_deadline("KR", D(2030, 12, 16), "unknown")

    def test_kst_may_fall_outside(self, tracked):
        # The period is about local dates: the last US session ends in 2028 in KST.
        session = tracked.session("US", D(2027, 12, 31))
        assert _clock(session.closes_at_kst) == "2028-01-01 06:00 +0900"
        assert tracked.seal_deadline("US", D(2027, 12, 31), "after_close") == session

    def test_it_is_a_value_error(self):
        assert issubclass(OutsideCalendarError, ValueError)


class TestArguments:
    @pytest.mark.parametrize(
        "day", [dt.datetime(2031, 1, 22), "2031-01-22", 20310122, None]
    )
    def test_only_a_plain_date(self, calendar, day):
        with pytest.raises(TypeError, match="a date is required"):
            calendar.is_trading_day("KR", day)
        with pytest.raises(TypeError, match="a date is required"):
            calendar.trading_days_left("KR", D(2031, 1, 6), day)

    @pytest.mark.parametrize("market", ["kr", "JP", "", None, "model_dump"])
    def test_an_unknown_market(self, calendar, market):
        with pytest.raises(ValueError, match="unknown market"):
            calendar.is_trading_day(market, D(2031, 2, 4))

    @pytest.mark.parametrize("n", [True, 1.0, "1", None])
    def test_n_is_an_int(self, calendar, n):
        with pytest.raises(TypeError, match="n must be an int"):
            calendar.nth_trading_day("KR", D(2031, 2, 4), n)

    def test_n_is_not_zero(self, calendar):
        with pytest.raises(ValueError, match="must not be 0"):
            calendar.nth_trading_day("KR", D(2031, 2, 4), 0)

    def test_an_upside_down_interval(self, calendar):
        with pytest.raises(ValueError, match="is after"):
            calendar.trading_days_left("KR", D(2031, 2, 5), D(2031, 2, 4))

    @pytest.mark.parametrize("timing", ["AFTER_CLOSE", "", None, "amc"])
    def test_an_unknown_timing(self, calendar, timing):
        with pytest.raises(ValueError, match="unknown timing"):
            calendar.seal_deadline("KR", D(2031, 2, 4), timing)


# ---------------------------------------------------------------------------
# Content hash
# ---------------------------------------------------------------------------


class TestContentHash:
    def test_the_fixture_hash(self, calendar):
        assert calendar.content_hash() == FIXTURE_HASH

    def test_the_hashed_json(self):
        doc = _doc()
        doc["first_day"] = doc["last_day"] = D(2030, 12, 31)
        for market in doc["markets"].values():
            market["sources"] = ["x"]
            market["years"] = market["years"][:1]
        kr, us = (doc["markets"][m]["years"][0] for m in ("KR", "US"))
        kr["closures"] = [
            {"date": D(2030, 12, 31), "name": "끝", "filings_accepted": True}
        ]
        us["closures"] = [
            {"date": D(2030, 12, 31), "name": "n", "filings_accepted": False}
        ]
        del us["special_hours"]
        text = (
            '{"as_of":"2030-12-01","first_day":"2030-12-31","last_day":"2030-12-31",'
            '"markets":{'
            '"KR":{"sources":["x"],"years":[{"closures":[{"date":"2030-12-31",'
            '"filings_accepted":true,"name":"\\ub05d"}],'
            '"regular":{"close":"15:30","open":"09:00"},"year":2030}]},'
            '"US":{"sources":["x"],"years":[{"closures":[{"date":"2030-12-31",'
            '"name":"n"}],'
            '"regular":{"close":"16:00","open":"09:30"},"year":2030}]}},'
            '"schema_version":1}'
        )
        expected = hashlib.sha256(text.encode("ascii")).hexdigest()
        assert parse_trading_calendar(_dump(doc)).content_hash() == expected

    def test_what_does_not_enter(self):
        text = _text()
        same = [
            text.replace("\n", "\r\n"),
            "# a comment\n" + text,
            yaml.safe_dump(_doc(), sort_keys=True),
            _replaced(
                '{date: 2031-05-05, name: "어린이날"}',
                '{name: "어린이날", date: 2031-05-05, filings_accepted: false}',
            ),
        ]
        for other in same:
            assert parse_trading_calendar(other).content_hash() == FIXTURE_HASH

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("as_of: 2030-12-01", "as_of: 2030-12-02"),
            ("last_day: 2032-01-16", "last_day: 2032-01-17"),
            ("{date: 2031-05-05,", "{date: 2031-05-06,"),
            ('name: "어린이날"', 'name: "어린이 날"'),
            (
                '2031-11-28, open: "09:30", close: "13:00"',
                '2031-11-28, open: "09:30", close: "13:15"',
            ),
            (
                '2031-12-31, name: "연말휴장일", filings_accepted: true',
                '2031-12-31, name: "연말휴장일"',
            ),
            ('"a second line"', '"another line"'),
        ],
    )
    def test_what_enters(self, old, new):
        other = parse_trading_calendar(_replaced(old, new))
        assert other.content_hash() != FIXTURE_HASH


# ---------------------------------------------------------------------------
# The repository's file, side effects
# ---------------------------------------------------------------------------


class TestRepositoryFile:
    def test_default_path_is_the_tracked_file(self, tracked):
        assert (
            TRADING_CALENDAR_PATH == REPO_ROOT / "references" / "trading_calendar.yaml"
        )
        assert tracked == load_trading_calendar(TRADING_CALENDAR_PATH)
        assert re.fullmatch(r"[0-9a-f]{64}", tracked.content_hash())

    def test_the_period_holds_what_the_probes_need(self, tracked):
        assert tracked.first_day <= D(2024, 12, 1)
        assert tracked.last_day >= D(2027, 12, 31)

    @pytest.mark.parametrize(
        ("market", "day", "expected"),
        [
            ("US", D(2025, 1, 9), False),  # National Day of Mourning
            ("US", D(2026, 7, 3), False),  # Independence Day, observed
            ("US", D(2027, 12, 24), False),  # Christmas Day, observed
            ("KR", D(2025, 1, 27), False),  # temporary holiday
            ("KR", D(2025, 6, 3), False),  # presidential election
            (
                "KR",
                D(2026, 7, 17),
                False,
            ),  # Constitution Day, a holiday again from 2026
            ("KR", D(2025, 7, 17), True),
            ("KR", D(2027, 7, 19), False),  # its substitute holiday
            ("KR", D(2027, 5, 3), False),  # Labor Day, substitute holiday
            ("KR", D(2026, 12, 31), False),
            ("US", D(2026, 12, 31), True),
        ],
    )
    def test_days_from_the_notices(self, tracked, market, day, expected):
        assert tracked.is_trading_day(market, day) is expected

    def test_special_hours_are_of_the_known_kinds(self, tracked):
        # A mistyped early close ("10:00" to "16:00") passes the loader. If an
        # exchange announces other hours one day, add the kind here.
        def kinds(market: str) -> set[tuple[str, str]]:
            return {
                (row.open, row.close)
                for block in getattr(tracked.markets, market).years
                for row in block.special_hours
            }

        assert kinds("US") == {("09:30", "13:00")}
        assert kinds("KR") == {("10:00", "15:30"), ("10:00", "16:30")}

    def test_session_count_of_a_finished_year(self, tracked):
        days = [D(2025, 1, 1) + dt.timedelta(days=n) for n in range(365)]
        counts = {m: sum(tracked.is_trading_day(m, d) for d in days) for m in MARKETS}
        assert counts == {"KR": 242, "US": 250}

    def test_filing_days(self, tracked):
        assert tracked.filings_accepted("KR", D(2024, 12, 31)) is True
        assert tracked.filings_accepted("KR", D(2025, 12, 31)) is True
        # DART's daily list shows no filing on Labor Day.
        assert tracked.filings_accepted("KR", D(2025, 5, 1)) is False

    @pytest.mark.parametrize(
        ("market", "day", "closes_kst"),
        [
            ("KR", D(2025, 11, 13), "2025-11-13 16:30 +0900"),
            ("KR", D(2026, 11, 19), "2026-11-19 16:30 +0900"),
            ("US", D(2026, 11, 27), "2026-11-28 03:00 +0900"),
            ("US", D(2025, 7, 3), "2025-07-04 02:00 +0900"),
        ],
    )
    def test_closing_times_from_the_notices(self, tracked, market, day, closes_kst):
        assert _clock(tracked.session(market, day).closes_at_kst) == closes_kst


class TestNoSideEffects:
    def test_import_reads_no_repository_file_and_load_needs_no_network(self, tmp_path):
        # The same fence as tests/test_universe.py: a fresh interpreter, sockets
        # refused throughout, references/ closed while the module is imported.
        code = (
            "import builtins, io, os, pathlib, socket, sys\n"
            "import ssl, yaml, pydantic  # dependencies load before the guards:\n"
            "# ssl subclasses socket.socket, which is a plain function below\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            f"root = os.path.normcase({str(REPO_ROOT / 'references')!r}) + os.sep\n"
            "def refuse(*args, **kwargs):\n"
            "    raise AssertionError('refused by the test')\n"
            "socket.socket = refuse\n"
            "socket.create_connection = refuse\n"
            "def guarded(original):\n"
            "    def call(*args, **kwargs):\n"
            "        target = os.path.normcase(os.path.abspath(os.fspath(args[0]))) if args else ''\n"
            "        if target.startswith(root):\n"
            "            raise AssertionError('import read a file under references/')\n"
            "        return original(*args, **kwargs)\n"
            "    return call\n"
            "kept = (builtins.open, io.open, pathlib.Path.open, pathlib.Path.read_bytes, pathlib.Path.read_text)\n"
            "builtins.open, io.open = guarded(kept[0]), guarded(kept[1])\n"
            "pathlib.Path.open, pathlib.Path.read_bytes = guarded(kept[2]), guarded(kept[3])\n"
            "pathlib.Path.read_text = guarded(kept[4])\n"
            "import scheduler.trading_calendar as module\n"
            "builtins.open, io.open, pathlib.Path.open, pathlib.Path.read_bytes, pathlib.Path.read_text = kept\n"
            "loaded = module.load_trading_calendar()\n"
            "banned = ('httpx', 'requests', 'urllib3', 'dotenv', 'yfinance', 'pandas', 'exchange_calendars', 'scheduler.weekly_run', 'engine')\n"
            "print(loaded.schema_version, sorted(name for name in banned if name in sys.modules))\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip() == "1 []"
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("name", ["trading_calendar.py", "strict_yaml.py"])
    def test_the_modules_name_no_environment_network_or_clock(self, name):
        source = (REPO_ROOT / "scheduler" / name).read_text(encoding="utf-8")
        words = (
            "os.environ",
            "getenv",
            "import os",
            "socket",
            "httpx",
            "requests",
            "urllib",
            "import time",
            "now(",
            "today(",
        )
        for word in words:
            assert word not in source, word
