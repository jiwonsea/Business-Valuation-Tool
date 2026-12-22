"""Tests for scheduler/earnings_practice.py and references/earnings_practice.yaml (K-1C-3)."""

from __future__ import annotations

from datetime import date

import pytest

from scheduler.earnings_practice import (
    PROBLEM_CODES,
    EarningsPracticeError,
    load_practice,
    parse_practice,
)
from scheduler.universe import load_universe

TEXT = """\
schema_version: 1
as_of: 2026-12-16
sources:
  - "made up for the tests"
entries:
  - ticker: "000660"
    market: KR
    first_release: notice_in_time
    quarters_observed: 8
    quarters_in_time: 7
  - ticker: TSLA
    market: US
    first_release: not_measured
    quarters_observed: 8
    other_filings:
      within_days_of_quarter_end: 5
      note: "quarterly deliveries"
"""


def replaced(old: str, new: str) -> str:
    assert TEXT.count(old) == 1, old
    return TEXT.replace(old, new)


def found(text: str) -> list[tuple[str, str]]:
    with pytest.raises(EarningsPracticeError) as caught:
        parse_practice(text)
    return [(problem.code, problem.where) for problem in caught.value.problems]


def test_a_valid_file():
    practice = parse_practice(TEXT)
    hynix = practice.entry("KR", "000660")
    assert (hynix.first_release, hynix.quarters_in_time) == ("notice_in_time", 7)
    assert practice.entry("US", "TSLA").quarters_in_time is None
    assert practice.entry("US", "000660") is None


SECOND = "entries[1] (US:TSLA)"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("entries: [", ("YAML_SYNTAX", "line 1")),
        (TEXT + "as_of: 2026-12-17\n", ("DUPLICATE_KEY", "line 18")),
        (replaced("schema_version: 1", "schema_version: 2"), ("SCHEMA", None)),
        (replaced('"000660"', "000660"), ("SCHEMA", None)),
        (replaced("notice_in_time\n", "usually\n"), ("SCHEMA", None)),
        (replaced("quarter_end: 5", "quarter_end: 16"), ("SCHEMA", None)),
        (replaced("quarter_end: 5", "quarter_end: 0"), ("SCHEMA", None)),
        (replaced("ticker: TSLA", "ticker: tsla"), ("TICKER_FORMAT", None)),
        (
            replaced(
                "ticker: TSLA\n    market: US", 'ticker: "000660"\n    market: KR'
            ),
            ("DUPLICATE_TICKER", None),
        ),
        (
            replaced("quarters_in_time: 7", "quarters_in_time: 9"),
            ("COUNT_MISMATCH", None),
        ),
        (replaced("    quarters_in_time: 7\n", ""), ("COUNT_MISMATCH", None)),
        (
            replaced("not_measured\n", "not_measured\n    quarters_in_time: 0\n"),
            ("COUNT_MISMATCH", SECOND),
        ),
        # The name does not follow from the counts.
        (
            replaced("quarters_in_time: 7", "quarters_in_time: 6"),
            ("COUNT_MISMATCH", None),
        ),
        (replaced("notice_in_time\n", "notice_late\n"), ("COUNT_MISMATCH", None)),
    ],
)
def test_a_refused_file(text, expected):
    problems = found(text)
    assert expected[0] in [code for code, _ in problems]
    assert {code for code, _ in problems} <= set(PROBLEM_CODES)
    if expected[1]:
        assert expected in problems


def test_files_that_cannot_be_read(tmp_path):
    with pytest.raises(EarningsPracticeError) as caught:
        load_practice(tmp_path / "missing.yaml")
    assert caught.value.problems[0].code == "UNREADABLE"
    path = tmp_path / "latin.yaml"
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(EarningsPracticeError) as caught:
        load_practice(path)
    assert caught.value.problems[0].code == "NOT_UTF8"


@pytest.mark.parametrize(
    "market, ticker, day, expected",
    [
        ("US", "TSLA", date(2026, 7, 1), True),
        ("US", "TSLA", date(2026, 7, 5), True),
        ("US", "TSLA", date(2026, 7, 6), False),
        ("US", "TSLA", date(2026, 6, 30), False),
        ("KR", "000660", date(2026, 7, 1), False),
        ("US", "JPM", date(2026, 7, 1), False),
    ],
)
def test_known_other_filings(market, ticker, day, expected):
    practice = parse_practice(TEXT)
    assert practice.is_known_other_filing(market, ticker, "2026-06", day) is expected


def test_the_tracked_file_covers_exactly_the_universe():
    practice = load_practice()
    rows = [(entry.market, entry.ticker) for entry in practice.entries]
    assert sorted(rows) == sorted(
        (entry.market, entry.ticker) for entry in load_universe().entries
    )
    for entry in practice.entries:
        assert (entry.first_release == "not_measured") == (entry.market == "US")
    assert practice.is_known_other_filing("US", "CVX", "2026-03", date(2026, 4, 9))
    assert practice.is_known_other_filing("US", "TSLA", "2026-06", date(2026, 7, 2))
    assert not practice.is_known_other_filing("US", "CVX", "2026-03", date(2026, 5, 1))
