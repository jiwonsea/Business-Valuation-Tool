"""Tests for scheduler/earnings_calendar.py: the round, the store, the command (K-1C-3).

No network and no real clock: the three sources are fakes, except where a test
says otherwise. Every database is under tmp_path, never the repository's runs/.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from pipeline.earnings_sources import (
    CallBudget,
    DartSource,
    Filing,
    SecFiling,
    SourceError,
    YahooCalendar,
)
from scheduler import earnings_calendar as module
from scheduler.earnings_calendar import (
    Check,
    EarningsEvent,
    EarningsStore,
    EarningsStoreError,
    Sources,
    load_events,
    load_revisions,
    run_round,
)
from scheduler.trading_calendar import OutsideCalendarError, load_trading_calendar
from scheduler.universe import parse_universe
from tests.test_earnings_rules import corrected, ir_text, results_text

REPO_ROOT = Path(__file__).resolve().parent.parent
CALENDAR = load_trading_calendar()
NY = module.ZONES["US"]
ROWS = {
    "000660": '{ticker: "000660", market: KR, dart_corp_code: "00164779", ',
    "005930": '{ticker: "005930", market: KR, dart_corp_code: "00126380", ',
    "JPM": "{ticker: JPM, market: US, ",
    "TSLA": "{ticker: TSLA, market: US, ",
}
EMPTY = YahooCalendar((), (), None)


def universe_text(*tickers: str) -> str:
    rows = "".join(
        f"  - {ROWS[t]}name: x, sector: industrials, is_financial: false}}\n"
        for t in tickers
    )
    return (
        "schema_version: 1\nas_of: 2026-12-16\ncoverage: pilot\n"
        f"sources: [made up]\nentries:\n{rows}"
    )


def failed(source="DART", code="HTTP_STATUS", status=500):
    return SourceError(source, code, status)


def given(answer):
    if isinstance(answer, Exception):
        raise answer
    return answer


class Dart:
    def __init__(self):
        self.special, self.periodic, self.texts, self.asked = [], [], {}, []

    def filings(self, corp_code, kind, first, last):
        self.asked.append(kind)
        rows = given({"I": self.special, "A": self.periodic}[kind])
        if corp_code != "00164779":  # every filing here is of one company
            return ()
        return tuple(row for row in rows if first <= row.day <= last)

    def document_text(self, rcept_no):
        self.asked.append(rcept_no)
        return given(self.texts[rcept_no])

    @property
    def bodies(self):
        return [asked for asked in self.asked if len(asked) == 14]


class Sec:
    def __init__(self):
        self.asked = []
        self.rows = [
            us_filing("10-Q", 5, 1, report=date(2026, 3, 31)),
            us_filing("8-K", 4, 14, items=("2.02",)),
        ]

    def filings(self, ticker):
        self.asked.append(ticker)
        return tuple(given(self.rows))


class Yahoo:
    def __init__(self):
        self.answer, self.asked = EMPTY, []

    def calendar(self, ticker):
        self.asked.append(ticker)
        return given(self.answer)


def us_filing(form, month, day, *, items=(), report=None, hour=16, year=2026):
    accepted = datetime(year, month, day, hour, 5, tzinfo=NY).astimezone(timezone.utc)
    number = f"0000019617-{year % 100:02d}-{month:02d}{day:02d}{hour:02d}"
    return SecFiling(number, form, items, accepted, report)


def says(month, day, hour=16, minute=0, *, estimate=False, call=None, year=2026):
    """What Yahoo answers: a New York day and time, and an optional call day."""
    when = datetime(year, month, day, hour, minute, tzinfo=NY)
    calls = () if call is None else (datetime(year, month, call, 9, 0, tzinfo=NY),)
    return YahooCalendar((when,), calls, estimate)


class World:
    """One universe, three sources and one store; rounds at chosen times."""

    def __init__(self, tmp_path, *tickers):
        self.path = tmp_path / "runs" / "earnings.db"
        self.universe = parse_universe(universe_text(*tickers))
        self.zone = module.ZONES["KR" if tickers[0][0] == "0" else "US"]
        self.dart, self.sec, self.yahoo = Dart(), Sec(), Yahoo()

    def round(self, month, day, hour=12, *, year=2026):
        moment = datetime(year, month, day, hour, tzinfo=self.zone)
        sources = Sources(self.dart, self.sec, self.yahoo, CallBudget())
        return run_round(
            self.path, self.universe, CALENDAR, sources, now=lambda: moment
        )

    def notice(self, month, day, text, n=1, title="기업설명회(IR)개최(안내공시)"):
        filing = self.filing(title, month, day, n)
        self.dart.texts[filing.rcept_no] = text
        return filing

    def filing(self, title, month, day, n=1, *, periodic=False, year=2026):
        when = date(year, month, day)
        filing = Filing(f"{when:%Y%m%d}8{n:05d}", when, title)
        (self.dart.periodic if periodic else self.dart.special).append(filing)
        return filing

    def history(self, period, ticker=None):
        lines = []
        for r in load_revisions(self.path):
            if r.period == period and ticker in (None, r.ticker):
                when = r.day or r.reference_day
                line = r.state + (f" {when:%m-%d}" if when else "")
                lines.append(line + ("" if r.timing == "unknown" else f" {r.timing}"))
                assert r.revision == len(lines)
        return lines

    def event(self, period, ticker=None):
        rows = [
            event
            for event in load_events(self.path)
            if event.period == period and ticker in (None, event.ticker)
        ]
        assert len(rows) <= 1
        return rows[0] if rows else None

    def release(self, period):
        event = self.event(period)
        if event is None or event.release is None:
            return None
        return f"{event.release} {event.release_day:%m-%d}"

    def checks(self):
        """(schedule, release) of the last round, for a world of one company."""
        rows = self.rows(
            "SELECT kind, period, result FROM checks WHERE run_id = "
            "(SELECT max(run_id) FROM checks)"
        )
        schedule = [(period, result) for kind, period, result in rows if kind[0] == "s"]
        release = {result for kind, _period, result in rows if kind == "release"}
        assert len(schedule) == len(release) == 1 and schedule[0][0] == ""
        return schedule[0][1], release.pop()

    def rows(self, sql):
        con = sqlite3.connect(self.path)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()


@pytest.fixture
def kr(tmp_path):
    return World(tmp_path, "000660")


@pytest.fixture
def us(tmp_path):
    return World(tmp_path, "JPM")


RESULTS = "연결재무제표기준영업(잠정)실적(공정공시)"


# ── KR rounds ────────────────────────────────────────────────────────────────


def test_a_kr_notice_becomes_a_schedule(kr):
    filing = kr.notice(7, 1, ir_text(day="2026-07-22", clock="16:00"))
    assert kr.round(7, 8) == 0
    event = kr.event("2026-06")
    noon = datetime(2026, 7, 8, 3, 0, tzinfo=timezone.utc)
    assert event == EarningsEvent(
        market="KR",
        ticker="000660",
        period="2026-06",
        state="scheduled",
        day=date(2026, 7, 22),
        timing="unknown",
        revision=1,
        source_ref=filing.rcept_no,
        source_day=date(2026, 7, 1),
        first_seen=noon,
        release=None,
        release_day=None,
        release_ref=None,
        release_first_seen=None,
        schedule_check=Check(noon, 0),
        release_check=Check(noon, 0),
    )


def test_the_same_answers_again_change_nothing(kr):
    kr.notice(7, 1, ir_text())
    kr.round(7, 8)
    before = load_revisions(kr.path)
    assert len(kr.dart.bodies) == 1
    assert kr.round(7, 9) == 0
    assert load_revisions(kr.path) == before
    assert len(kr.dart.bodies) == 1
    seen = kr.event("2026-06").schedule_check.last_ok
    assert seen == datetime(2026, 7, 9, 3, 0, tzinfo=timezone.utc)


def test_a_notice_of_results_with_its_own_quarter(kr):
    kr.notice(7, 1, results_text(), title="결산실적공시예고(안내공시)")
    kr.round(7, 8)
    assert kr.history("2026-06") == ["scheduled 07-24"]


def test_no_notice_is_an_answer(kr):
    kr.round(7, 8)
    assert kr.history("2026-06") == ["none"]
    event = kr.event("2026-06")
    assert (event.state, event.day, event.source_ref) == ("none", None, None)


def test_a_corrected_notice_moves_the_day(kr):
    kr.notice(7, 1, ir_text(day="2026-08-01"))
    kr.round(7, 8)
    moved = kr.notice(7, 10, corrected(ir_text(day="2026-08-07")))
    kr.round(7, 10)
    assert kr.history("2026-06") == ["scheduled 08-01", "scheduled 08-07"]
    assert kr.event("2026-06").source_ref == moved.rcept_no


def test_the_earliest_of_two_notices_then_the_next(kr):
    kr.notice(7, 1, ir_text(day="2026-07-29"), n=1)
    kr.notice(7, 1, ir_text(day="2026-07-22"), n=2)
    kr.round(7, 8)
    kr.round(7, 22)
    kr.round(7, 23)
    assert kr.history("2026-06") == ["scheduled 07-22", "scheduled 07-29"]


@pytest.mark.parametrize("year, day", [(2026, "2026-11-04"), (2027, "2027-11-18")])
def test_a_kr_time_is_never_after_the_close(kr, year, day):
    # 2027-11-18 is the kind of day on which the close moves to 16:30.
    text = ir_text(day=day, clock="16:00", purpose="3분기 실적 발표")
    filing = Filing(f"{year}1015800001", date(year, 10, 15), "기업설명회(IR)개최")
    kr.dart.special = [filing]
    kr.dart.texts[filing.rcept_no] = text
    kr.round(10, 16, year=year)
    event = kr.event(f"{year}-09")
    assert (event.day, event.timing) == (date.fromisoformat(day), "unknown")
    assert {r.timing for r in load_revisions(kr.path)} == {"unknown"}


def test_kr_results_release_the_quarter_and_the_next_is_awaited(kr):
    kr.notice(7, 1, ir_text(day="2026-07-22"))
    kr.round(7, 8)
    filing = kr.filing(RESULTS, 7, 22)
    kr.round(7, 22, 18)
    event = kr.event("2026-06")
    assert (event.release, event.release_day) == ("released", date(2026, 7, 22))
    assert event.release_ref == filing.rcept_no
    assert kr.history("2026-06") == ["scheduled 07-22"]
    assert kr.history("2026-09") == ["none"]


def test_notices_of_a_released_quarter_are_not_downloaded(kr):
    kr.notice(7, 1, ir_text(day="2026-07-22"))
    kr.filing(RESULTS, 7, 22)
    after = kr.notice(10, 1, ir_text(day="2026-10-28", purpose="3분기 실적"))
    kr.round(7, 23)
    assert kr.dart.bodies == []
    assert (kr.event("2026-06").state, kr.event("2026-06").revision) == (
        "not_recorded",
        0,
    )
    kr.round(10, 2)
    assert kr.dart.bodies == [after.rcept_no]
    assert kr.history("2026-09") == ["none", "scheduled 10-28"]


def test_a_correction_means_the_same_whatever_was_read_before(tmp_path):
    """The notices of a quarter that is out are nobody's original any more."""
    about_us = {"purpose": "기업 소개", "content": "회사 소개"}

    def next_quarter(early):
        world = World(tmp_path / str(early), "000660")
        world.notice(7, 10, ir_text(**about_us))
        if early:
            world.round(7, 11)
        world.filing(RESULTS, 7, 22)
        for day, results_day in ((24, "2026-10-21"), (27, "2026-10-28")):
            text = ir_text(day=results_day, purpose="3분기 실적")
            world.notice(7, day, corrected(text, filed="2026-07-10"))
        world.round(7, 28)
        return world.history("2026-09")

    assert next_quarter(True) == next_quarter(False) == ["scheduled 10-21"]


TABLE = "<table>{}</table>"
BREAK = '<br xmlns:java="http://xml.apache.org/xalan/java">'  # as DART writes it
CELLS = "<tr><td>{}</td><td>{}</td></tr>"


@pytest.mark.parametrize(
    "cells", [CELLS, CELLS.replace("</td><td>", "</td></tr><tr><td>")]
)
def test_a_document_as_dart_sends_it_becomes_a_schedule(kr, cells):
    """From the zip to the revision, with a value beside or below its title."""
    body = TABLE.format(
        cells.format("1. 일시 및 장소", "2026-07-22 16:00 서울")
        + cells.format("2. 참가 대상자", "기관투자자")
        + cells.format("3. 개최목적", "실적 발표")
        + cells.format("4. 개최방법", "대면")
        + cells.format("5. 주요 설명회내용(요약)", "질의응답")
    )
    serve(kr, body)
    assert kr.round(7, 8) == 0
    assert kr.history("2026-06") == ["scheduled 07-22"]


def serve(kr, body, title="기업설명회(IR)개최(안내공시)"):
    """A real DartSource: one notice filed on 07-01, with this document."""
    number = "20260701800001"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr(f"{number}.xml", f"<html><body>{body}</body></html>")
    nothing = {"status": "013", "message": "x"}
    row = {
        "corp_code": "00164779",
        "report_nm": title,
        "rcept_no": number,
        "rcept_dt": "20260701",
    }
    one = {"status": "000", "total_count": 1, "total_page": 1, "list": [row]}

    def answer(url, params, headers):
        if url.endswith("document.xml"):
            return 200, archive.getvalue()
        return 200, json.dumps(one if params["pblntf_ty"] == "I" else nothing).encode()

    kr.dart = DartSource("k" * 40, CallBudget(), get=answer, sleep=lambda seconds: None)


NAME = "기업설명회(IR) 개최(안내공시)"
HEADING = f"<div><span>{NAME}</span></div>"
WHEN = "2026-07-22 16:00 서울"


def serve_correction(kr, title, old, new, heading=HEADING, between_tags="", note=""):
    """The layout of a real correction, with made-up names: the table of what
    changed has the old day, the first row of the form has four cells, and the
    last one names the corrected notice after a line break."""
    three = "<tr><td>{}</td><td>{}</td><td>{}</td></tr>"
    body = (
        "<div><span>정정신고(보고)</span>"
        + TABLE.format(
            CELLS.format("1. 정정관련 공시서류", NAME)
            + CELLS.format("2. 정정관련 공시서류제출일", "2026-06-24")
            + three.format("정정항목", "정정전", "정정후")
            + note
            + three.format(title, old, new)
        )
        + f"</div>{heading}"
        + TABLE.format(
            "<tr><td>1. 일시 및 장소</td><td>일시</td><td>2026-07-22</td>"
            "<td>16:00</td></tr>"
            + CELLS.format("장소", "서울")
            + CELLS.format("2. 참가 대상자", "기관투자자")
            + CELLS.format("3. 개최목적", "실적 발표")
            + CELLS.format("4. 개최방법", "대면")
            + CELLS.format("5. 주요 설명회내용(요약)", "질의응답")
            + CELLS.format("※ 관련공시", f"<span>2026-06-24 {BREAK}{NAME}</span>")
        )
    )
    serve(
        kr,
        body.replace("><", f">{between_tags}<"),
        "[기재정정]기업설명회(IR)개최(안내공시)",
    )


@pytest.mark.parametrize("between_tags", ["", "\n  "])
@pytest.mark.parametrize(
    "title",
    [
        "1. 일시 및 장소",
        f"1. 일시 및 장소{BREAK} - 일 시",
        f"{NAME}{BREAK}1. 일시 및 장소 : 일시",
    ],
)
@pytest.mark.parametrize("old", ["2026-07-20 10:00", "<p>2026-07-20 10:00</p>"])
@pytest.mark.parametrize("new", ["2026-07-22 16:00", ""])
def test_a_correction_as_dart_sends_it_gives_the_new_day(
    kr, between_tags, title, old, new
):
    serve_correction(kr, title, old, new, between_tags=between_tags)
    assert kr.round(7, 8) == 0
    assert kr.history("2026-06") == ["scheduled 07-22"]


@pytest.mark.parametrize("between_tags", ["", "\n  "])
@pytest.mark.parametrize(
    "heading", ["", HEADING.replace(") 개최", f") {BREAK}개최"), f"<p>{NAME} 서식</p>"]
)
@pytest.mark.parametrize(
    "title", ["1. 일시 및 장소", f"{NAME}{BREAK}1. 일시 및 장소 : 일시"]
)
@pytest.mark.parametrize(
    "note", ["", "<!-- </table> -->", "<![CDATA[</table>]]>", "<table/>"]
)
def test_a_correction_without_the_heading_of_its_form_gives_no_day(
    kr, heading, title, between_tags, note
):
    """Not even when a cell of the table of what changed has the name of the
    form on a line of its own, above the old day, and a comment before that
    row holds the end of a table."""
    old, new = "2026-07-20 10:00", "2026-07-22 16:00"
    serve_correction(kr, title, old, new, heading, between_tags, note)
    assert kr.round(7, 8) == 1
    assert kr.checks() == ("NOTICE_UNREADABLE", "ok")
    assert load_revisions(kr.path) == ()


@pytest.mark.parametrize(
    "when, target, purpose",
    [
        (WHEN, f"기관투자자 및 개{BREAK}인투자자", "실적 발표"),
        (WHEN, "기관투자자", f"실적 설명 및 컨퍼런{BREAK}스 참석"),
        (WHEN, "기관투자자", f"상반기 경영실{BREAK}적 발표"),
        # only blanks between two tags: one word or two?
        (WHEN, "기관 및 <b>개</b>\n  <b>인투자자</b>", "실적 발표"),
        (WHEN, "기관투자자", "<b>실</b> <b>적 발표</b>"),
        ("<b>2026-07-2</b>\n  <b>2</b> 16:00 서울", "기관투자자", "실적 발표"),
        (f"2026-07-2{BREAK}2 16:00 서울", "기관투자자", "실적 발표"),
    ],
)
def test_a_document_with_a_line_break_inside_a_deciding_word_gives_no_day(
    kr, when, target, purpose
):
    body = TABLE.format(
        CELLS.format("1. 일시 및 장소", when)
        + CELLS.format("2. 참가 대상자", target)
        + CELLS.format("3. 개최목적", purpose)
        + CELLS.format("4. 개최방법", "대면")
        + CELLS.format("5. 주요 설명회내용(요약)", "질의응답")
    )
    serve(kr, body)
    assert kr.round(7, 8) == 1
    assert kr.checks() == ("NOTICE_UNREADABLE", "ok")
    assert load_revisions(kr.path) == ()


def test_a_document_with_line_breaks_between_words_becomes_a_schedule(kr):
    body = TABLE.format(
        CELLS.format("1. 일시 및 장소", f"2026-07-22{BREAK}16:00{BREAK}서울")
        + CELLS.format("2. 참가 대상자", "<b>기관투자자</b>\n <b>애널리스트</b>")
        + CELLS.format("3. 개최목적", f"2026년 2분기{BREAK}실적 발표")
        + CELLS.format("4. 개최방법", f"대면{BREAK}미팅")
        + CELLS.format("5. 주요 설명회내용(요약)", f"1. 실적{BREAK}2. 질의응답")
    )
    serve(kr, body)
    assert kr.round(7, 8) == 0
    assert kr.history("2026-06") == ["scheduled 07-22"]


def test_kr_the_list_of_notices_failed(kr):
    kr.notice(7, 1, ir_text())
    kr.round(7, 8)
    kr.dart.asked.clear()
    kr.dart.special = failed(code="DART_STATUS", status=900)
    assert kr.round(7, 9) == 2
    assert kr.checks() == ("DART_STATUS", "DART_STATUS")
    assert kr.dart.asked == ["I"]
    assert kr.history("2026-06") == ["scheduled 07-22"]


def test_kr_only_the_list_of_reports_failed(kr):
    kr.dart.periodic = failed()
    assert kr.round(7, 8) == 2
    assert kr.checks() == ("PERIOD_UNKNOWN", "HTTP_STATUS")
    assert load_events(kr.path) == ()
    kr.notice(7, 9, ir_text())
    assert kr.round(7, 9) == 1
    assert kr.checks() == ("ok", "HTTP_STATUS")
    assert kr.history("2026-06") == ["scheduled 07-22"]


def test_kr_a_failed_list_never_writes_none_even_when_the_quarter_is_known(kr):
    kr.filing(RESULTS, 7, 22)
    kr.round(7, 22, 18)
    assert kr.history("2026-09") == ["none"]
    kr.notice(10, 1, ir_text(day="2026-10-28", purpose="3분기 실적"))
    kr.round(10, 1)
    kr.dart.special.pop()  # the notice is gone from the list but stays stored
    kr.filing(RESULTS, 10, 28)
    kr.round(10, 28, 18)
    kr.dart.periodic = failed()
    kr.round(10, 29)
    assert kr.checks() == ("PERIOD_UNKNOWN", "HTTP_STATUS")
    assert kr.history("2026-12") == ["none"]


def test_kr_a_body_that_could_not_be_fetched_is_asked_again(kr):
    good = kr.notice(7, 1, ir_text(day="2026-07-22"), n=1)
    bad = kr.notice(7, 2, failed(), n=2)
    assert kr.round(7, 8) == 1
    assert kr.checks() == ("HTTP_STATUS", "ok")
    assert load_revisions(kr.path) == ()
    kr.dart.texts[bad.rcept_no] = ir_text(day="2026-07-20")
    assert kr.round(7, 9) == 0
    assert kr.dart.bodies == [good.rcept_no, bad.rcept_no, bad.rcept_no]
    assert kr.history("2026-06") == ["scheduled 07-20"]


def test_kr_an_unreadable_notice_fails_every_round_until_the_results(kr):
    kr.notice(7, 10, ir_text(leave_out=("개최목적",)))
    for day in (10, 11):
        assert kr.round(7, day) == 1
        assert kr.checks() == ("NOTICE_UNREADABLE", "ok")
    assert load_revisions(kr.path) == ()
    assert len(kr.dart.bodies) == 1
    kr.filing(RESULTS, 7, 22)
    assert kr.round(7, 22, 18) == 0
    assert kr.history("2026-09") == ["none"]


def test_kr_an_unreadable_notice_replaced_by_a_readable_correction(kr):
    kr.notice(7, 1, ir_text(day="추후 공지"))
    kr.round(7, 8)
    kr.notice(7, 10, corrected(ir_text(day="2026-07-22")))
    assert kr.round(7, 10) == 0
    assert kr.history("2026-06") == ["scheduled 07-22"]


def test_kr_a_day_outside_the_calendar_is_a_failure_not_a_schedule(kr):
    kr.notice(7, 1, ir_text(day="2062-07-22"))
    assert kr.round(7, 8) == 1
    assert kr.checks() == ("OUTSIDE_CALENDAR", "ok")
    assert load_revisions(kr.path) == ()


def test_kr_the_quarter_before_is_judged_only_while_the_list_covers_it(kr):
    kr.filing("분기보고서 (2026.03)", 5, 15, periodic=True)
    kr.round(7, 9)  # 100 days back is 31 March
    assert kr.release("2026-03") == "released 05-15"
    assert kr.event("2026-03").release_check.last_ok.day == 9
    kr.round(7, 11)  # 2 April: a filing on the 1st would be missed
    assert kr.event("2026-03").release_check.last_ok.day == 9


def test_a_past_event_keeps_the_time_of_its_own_last_check(kr):
    kr.notice(7, 1, ir_text())
    kr.round(7, 8)
    kr.round(12, 16)
    past, current = kr.event("2026-06"), kr.event("2026-09")
    assert past.release_check == Check(datetime(2026, 7, 8, 3, tzinfo=timezone.utc), 0)
    assert current.release_check.last_ok.month == 12
    kr.dart.special = failed()
    kr.round(12, 17)
    assert kr.event("2026-06").release_check.failures == 0
    assert kr.event("2026-09").release_check.failures == 1


def test_a_quarter_that_no_round_has_judged_has_no_release_check(us):
    """The next quarter's date is known long before that quarter is over."""
    us.sec.rows.append(results(7, 14))
    us.yahoo.answer = says(10, 21, estimate=True)
    us.round(7, 15)
    us.sec.rows = SEC_DOWN
    us.round(7, 16)
    ended, coming = us.event("2026-06"), us.event("2026-09")
    assert (ended.release_check.last_ok.day, ended.release_check.failures) == (15, 1)
    assert coming.state == "unconfirmed"
    assert coming.release_check == Check(None, 0)
    assert coming.schedule_check.last_ok.day == 16


def test_failures_are_counted_since_the_last_success(kr):
    kr.notice(7, 1, ir_text())
    kr.round(7, 8)
    kr.dart.special = failed()
    kr.round(7, 9)
    kr.round(7, 10)
    event = kr.event("2026-06")
    good = datetime(2026, 7, 8, 3, tzinfo=timezone.utc)
    assert event.schedule_check == event.release_check == Check(good, 2)
    assert event.state == "scheduled"


def test_a_kr_company_without_a_corp_code_is_a_failure(tmp_path):
    world = World(tmp_path, "000660")
    text = universe_text("000660").replace('dart_corp_code: "00164779", ', "")
    world.universe = parse_universe(text)
    assert world.round(7, 8) == 2
    assert world.checks() == ("UNKNOWN_TICKER", "UNKNOWN_TICKER")
    assert world.dart.asked == []


# ── US rounds ────────────────────────────────────────────────────────────────


def results(month, day, hour=16):
    return us_filing("8-K", month, day, items=("2.02", "9.01"), hour=hour)


def test_a_confirmed_us_day(us):
    us.yahoo.answer = says(7, 14, 7, 0)
    assert us.round(7, 8) == 0
    event = us.event("2026-06")
    assert (event.state, event.day, event.timing) == (
        "scheduled",
        date(2026, 7, 14),
        "before_open",
    )
    assert (event.source_ref, event.source_day) == ("yahoo:calendarEvents", None)
    # The quarter before was already out: nothing was recorded about its day.
    assert us.release("2026-03") == "released 04-14"
    assert us.event("2026-03").state == "not_recorded"


@pytest.mark.parametrize(
    "answer, line",
    [
        (says(7, 22, estimate=True), "unconfirmed 07-22"),
        (says(7, 22, estimate=None), "unconfirmed 07-22"),
        (says(7, 22, call=15), "conflict 07-22"),
    ],
)
def test_an_unconfirmed_day_is_not_in_the_event(us, answer, line):
    us.yahoo.answer = answer
    us.round(7, 8)
    assert us.history("2026-06") == [line]
    event = us.event("2026-06")
    assert (event.day, event.timing) == (None, "unknown")
    assert date(2026, 7, 22) not in tuple(event)
    assert "reference_day" not in EarningsEvent._fields


def test_the_calendar_event_has_exactly_these_fields():
    assert EarningsEvent._fields == (
        "market",
        "ticker",
        "period",
        "state",
        "day",
        "timing",
        "revision",
        "source_ref",
        "source_day",
        "first_seen",
        "release",
        "release_day",
        "release_ref",
        "release_first_seen",
        "schedule_check",
        "release_check",
    )


def test_us_schedule_changes_make_revisions(us):
    for day, answer in (
        (6, says(7, 22, estimate=True)),
        (7, says(7, 21)),
        (8, says(7, 21)),
        (9, says(7, 21, 8, 0)),
        (10, EMPTY),
        (11, says(7, 21, estimate=True)),
    ):
        us.yahoo.answer = answer
        us.round(7, day)
    assert us.history("2026-06") == [
        "unconfirmed 07-22",
        "scheduled 07-21 after_close",
        "scheduled 07-21 before_open",
        "none",
        "unconfirmed 07-21",
    ]


def test_the_day_is_the_new_york_day(us):
    # 8 July 23:00 in New York is 9 July in Korea and in UTC.
    us.yahoo.answer = says(7, 8, 16, 30)
    us.round(7, 8, 23)
    us.yahoo.answer = EMPTY
    us.round(7, 8, 23)
    assert us.history("2026-06") == ["scheduled 07-08 after_close"]


SEC_DOWN, YAHOO_DOWN = failed("SEC"), failed("YAHOO", "TRANSPORT", None)


def test_us_sec_failed_and_the_company_is_new(us):
    us.sec.rows, us.yahoo.answer = SEC_DOWN, says(7, 14)
    assert us.round(7, 8) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "HTTP_STATUS")
    assert load_events(us.path) == ()


def test_us_no_report_in_the_list_and_the_company_is_new(us):
    us.sec.rows, us.yahoo.answer = [results(7, 14)], says(7, 14)
    assert us.round(7, 14, 18) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "PERIOD_UNKNOWN")


def test_us_sec_failed_and_the_quarters_are_known(us):
    us.yahoo.answer = says(7, 22)
    us.round(7, 8)
    us.sec.rows, us.yahoo.answer = SEC_DOWN, says(7, 21)
    assert us.round(7, 9) == 1
    assert us.checks() == ("ok", "HTTP_STATUS")
    us.yahoo.answer = EMPTY
    assert us.round(7, 10) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "HTTP_STATUS")
    assert us.history("2026-06") == [
        "scheduled 07-22 after_close",
        "scheduled 07-21 after_close",
    ]


def test_us_sec_failed_and_the_quarter_is_released(us):
    us.sec.rows += [results(7, 14), us_filing("10-Q", 7, 31, report=date(2026, 6, 30))]
    us.yahoo.answer = says(10, 13)
    us.round(8, 3)
    assert us.history("2026-09") == ["scheduled 10-13 after_close"]
    us.sec.rows, us.yahoo.answer = SEC_DOWN, EMPTY
    us.round(8, 4)
    assert us.checks() == ("PERIOD_UNKNOWN", "HTTP_STATUS")
    assert us.history("2026-09") == ["scheduled 10-13 after_close"]


def test_us_sec_failed_and_yahoo_shows_a_day_that_is_over(us):
    """An answer that changes nothing is an answer: there is no quarter to guess."""
    us.yahoo.answer = says(7, 14)
    us.round(7, 8)
    us.sec.rows, us.yahoo.answer = SEC_DOWN, says(4, 14)
    assert us.round(7, 9) == 1
    assert us.checks() == ("ok", "HTTP_STATUS")
    assert us.history("2026-06") == ["scheduled 07-14 after_close"]


def test_us_a_filing_of_a_day_that_has_not_come(us):
    us.yahoo.answer = says(7, 22)
    us.sec.rows.append(results(7, 22))
    assert us.round(7, 15) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "BAD_REPLY")
    assert load_events(us.path) == ()


@pytest.mark.parametrize("end", [date(2026, 6, 30), date(2026, 7, 6)])
def test_us_a_report_about_days_still_to_come(us, end):
    us.sec.rows.append(us_filing("10-Q", 6, 29, report=end))
    assert us.round(7, 15) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "BAD_REPLY")
    assert load_events(us.path) == ()


def test_us_a_report_about_no_quarter_is_not_passed_over(us):
    """13 days from the end of a month: it may be the one waited for."""
    us.sec.rows.append(us_filing("10-Q", 7, 14, report=date(2026, 6, 17)))
    assert us.round(7, 15) == 2
    assert us.checks() == ("PERIOD_UNKNOWN", "PERIOD_UNKNOWN")
    assert load_events(us.path) == ()


def test_us_yahoo_failed(us):
    us.yahoo.answer = says(7, 14)
    us.round(7, 8)
    us.yahoo.answer = YAHOO_DOWN
    us.sec.rows.append(results(7, 14))
    assert us.round(7, 14, 18) == 1
    assert us.checks() == ("TRANSPORT", "ok")
    assert us.release("2026-06") == "released 07-14"
    assert us.history("2026-06") == ["scheduled 07-14 after_close"]
    assert us.event("2026-09") is None


def test_us_a_day_outside_the_calendar_leaves_nothing_of_the_company(us, monkeypatch):
    """Also when the quarter before was judged, and is out, by then."""
    whole = CALENDAR

    class Short:
        def __getattr__(self, name):
            return getattr(whole, name)

        def nth_trading_day(self, *question):
            raise OutsideCalendarError("made up")

    monkeypatch.setitem(globals(), "CALENDAR", Short())
    us.yahoo.answer = says(7, 14)  # confirmed: asks for the trading day before it
    assert us.round(7, 8) == 2
    assert us.checks() == ("OUTSIDE_CALENDAR", "OUTSIDE_CALENDAR")
    assert load_events(us.path) == ()


@pytest.mark.parametrize("hours", [(16,), (8, 16)])
def test_us_a_day_outside_the_calendar(us, hours):
    days = tuple(datetime(2028, 1, 13, hour, tzinfo=NY) for hour in hours)
    us.yahoo.answer = YahooCalendar(days, (), False)
    assert us.round(7, 8) == 2
    assert us.checks() == ("OUTSIDE_CALENDAR", "OUTSIDE_CALENDAR")
    assert load_events(us.path) == ()


def test_us_a_day_that_is_over_is_not_looked_up_in_the_calendar(us):
    """2024-01-12 is before the calendar begins, and nobody asks about it."""
    report = us_filing("10-Q", 7, 14, report=date(2026, 6, 30))
    us.sec.rows += [results(7, 14, hour=8), report]
    us.yahoo.answer = says(1, 12, year=2024)
    assert us.round(7, 15) == 0
    assert us.checks() == ("ok", "ok")
    assert us.release("2026-06") == "released 07-14"


# The definition of the confirmed day (policy 4.4): 07-15 is stored as confirmed,
# a filing that is not the results came on 07-14, and today is the 16th.
@pytest.mark.parametrize(
    "answer, release, history",
    [
        (YAHOO_DOWN, "released 07-14", []),
        (EMPTY, "released 07-14", []),
        (says(7, 15, estimate=True), "released 07-14", []),
        (says(7, 15, call=16), "released 07-14", []),
        (says(10, 14, estimate=True), "released 07-14", []),
        (says(7, 22), "suspected 07-14", ["scheduled 07-22 after_close"]),
        (says(7, 22, estimate=True), "suspected 07-14", ["unconfirmed 07-22"]),
        (says(7, 22, call=21), "suspected 07-14", ["conflict 07-22"]),
    ],
)
@pytest.mark.parametrize("runs", [1, 2])
def test_us_a_confirmed_day_that_was_postponed(us, answer, release, history, runs):
    us.yahoo.answer = says(7, 15)
    us.round(7, 8)
    us.yahoo.answer = answer
    us.sec.rows.append(results(7, 14))
    for _ in range(runs):
        us.round(7, 16)
    assert us.release("2026-06") == release
    assert us.history("2026-06") == ["scheduled 07-15 after_close", *history]


def test_us_yahoo_moves_on_after_our_day_has_passed(us):
    us.yahoo.answer = says(7, 10, estimate=True)
    us.round(7, 8)
    us.sec.rows.append(results(7, 9))
    us.yahoo.answer = says(10, 21, estimate=True)
    us.round(7, 10)
    assert us.release("2026-06") == "suspected 07-09"
    us.round(7, 11)
    assert us.release("2026-06") == "released 07-09"
    assert us.history("2026-09") == ["unconfirmed 10-21"]


def test_us_yahoo_moves_on_while_our_day_is_ahead(us):
    # Policy reviews 2 and 3: the day last seen is 07-22, whatever came after it.
    us.yahoo.answer = says(7, 15)
    us.round(7, 8)
    us.sec.rows.append(results(7, 9))
    for day, answer in ((15, says(7, 22, estimate=True)), (16, EMPTY)):
        us.yahoo.answer = answer
        us.round(7, day)
    us.yahoo.answer = says(10, 21, estimate=True)
    us.round(7, 17)
    assert us.history("2026-06") == [
        "scheduled 07-15 after_close",
        "unconfirmed 07-22",
        "none",
    ]
    assert us.release("2026-06") == "suspected 07-09"
    us.round(7, 23)
    assert us.release("2026-06") == "released 07-09"


def test_us_estimate_confirmed_estimate_again(us):
    for day, answer in (
        (14, says(7, 16, estimate=True)),
        (15, says(7, 16)),
        (16, says(7, 16, estimate=True)),  # its own day: kept
        (17, says(7, 17, estimate=True)),  # postponed to today
    ):
        us.yahoo.answer = answer
        us.round(7, day)
    assert us.history("2026-06") == [
        "unconfirmed 07-16",
        "scheduled 07-16 after_close",
        "unconfirmed 07-17",
    ]


def test_us_the_time_is_corrected_on_the_day(us):
    us.yahoo.answer = says(7, 14)
    us.round(7, 8)
    us.yahoo.answer = says(7, 14, 6, 45)
    us.round(7, 14, 1)
    assert us.history("2026-06") == [
        "scheduled 07-14 after_close",
        "scheduled 07-14 before_open",
    ]


def test_us_a_released_quarter_is_left_alone(us):
    us.yahoo.answer = says(1, 13, year=2027)
    us.sec.rows += [
        results(10, 14),
        us_filing("10-Q", 10, 30, report=date(2026, 9, 30)),
    ]
    us.round(11, 2)
    assert us.release("2026-09") == "released 10-14"
    assert us.history("2026-12") == ["scheduled 01-13 after_close"]
    us.yahoo.answer = says(10, 14)  # Yahoo shows the past day again
    assert us.round(11, 3) == 0
    assert us.history("2026-09") == []
    assert us.history("2026-12") == ["scheduled 01-13 after_close"]
    us.yahoo.answer = EMPTY
    us.round(11, 4)
    assert us.history("2026-12") == ["scheduled 01-13 after_close", "none"]


def test_us_an_answer_that_decides_the_release_is_not_stored_itself(us):
    # Policy review 4: the release stays although its confirmed day is nowhere.
    us.yahoo.answer = says(7, 14)
    us.sec.rows.append(results(7, 14))
    for _ in range(2):
        us.round(7, 14, 18)
        assert us.release("2026-06") == "released 07-14"
        assert us.history("2026-06") == []
        assert us.rows("SELECT count(*) FROM releases WHERE period='2026-06'") == [(1,)]


def test_us_an_empty_answer_on_the_day_of_the_results_is_about_the_next_quarter(us):
    us.yahoo.answer = says(7, 14)
    us.round(7, 8)
    us.yahoo.answer = EMPTY
    us.sec.rows.append(results(7, 14))
    us.round(7, 14, 18)
    assert us.history("2026-06") == ["scheduled 07-14 after_close"]
    assert us.history("2026-09") == ["none"]


def test_us_a_suspected_release_becomes_a_release_and_stays(us):
    us.sec.rows.append(results(7, 2))
    us.round(7, 3)
    assert us.release("2026-06") == "suspected 07-02"
    us.sec.rows.append(us_filing("10-Q", 7, 23, report=date(2026, 6, 30)))
    us.round(7, 23, 18)
    assert us.release("2026-06") == "released 07-23"
    us.sec.rows = us.sec.rows[:-1]  # the source forgets it
    us.round(7, 24)
    assert us.release("2026-06") == "released 07-23"


def test_us_the_fiscal_quarter_of_the_company(us):
    us.sec.rows = [us_filing("10-Q", 11, 18, report=date(2026, 10, 25))]
    us.yahoo.answer = says(2, 24, year=2027)
    us.round(12, 16)
    assert us.history("2027-01") == ["scheduled 02-24 after_close"]


# ── The store ────────────────────────────────────────────────────────────────


def refusal(call) -> str:
    with pytest.raises(EarningsStoreError) as caught:
        call()
    return caught.value.code


def test_the_store_is_in_the_folder_kept_out_of_git():
    assert module.DEFAULT_DB_PATH == REPO_ROOT / "runs" / "earnings.db"


def test_what_a_round_records_about_itself(kr):
    kr.dart.special = failed()
    kr.round(7, 8)
    started, rules_version, universe_hash, calendar_hash = kr.rows(
        "SELECT started_at_kst, rules_version, universe_hash, calendar_hash FROM runs"
    )[0]
    assert started == "2026-07-08T12:00:00+09:00"
    assert universe_hash == kr.universe.content_hash()
    assert calendar_hash == CALENDAR.content_hash()
    assert kr.rows("SELECT run_id, failed_checks, dart_calls FROM run_ends") == [
        (1, 2, 0)
    ]


def test_nothing_can_be_changed_or_deleted(us):
    us.yahoo.answer = says(7, 14)
    us.round(7, 8)
    us_tables = [
        name
        for (name,) in us.rows("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not name.startswith("sqlite_")
    ]
    assert sorted(us_tables) == [
        "checks",
        "notices",
        "releases",
        "revisions",
        "run_ends",
        "runs",
    ]
    con = sqlite3.connect(us.path)
    con.execute(
        "INSERT INTO notices VALUES ('20260701800001', 1, '000660', 'IR', "
        "'2026-07-01', 'RETAIL', NULL, NULL, NULL, NULL, "
        "'2026-07-08T03:00:00+00:00', '2026-07-08T12:00:00+09:00')"
    )
    for table in us_tables:
        column = con.execute(f"PRAGMA table_info({table})").fetchone()[1]
        for sql in (f"DELETE FROM {table}", f"UPDATE {table} SET {column} = {column}"):
            with pytest.raises(sqlite3.IntegrityError, match="append only"):
                con.execute(sql)
    con.close()


def test_a_crash_leaves_the_companies_that_were_finished(tmp_path):
    world = World(tmp_path, "000660", "005930")
    world.notice(7, 1, ir_text())
    real = world.dart.filings

    def second_company_dies(corp_code, *rest):
        if corp_code == "00126380":
            raise RuntimeError("killed")
        return real(corp_code, *rest)

    world.dart.filings = second_company_dies
    with pytest.raises(RuntimeError):
        world.round(7, 8)
    assert [event.ticker for event in load_events(world.path)] == ["000660"]
    assert world.rows("SELECT count(*) FROM run_ends") == [(0,)]
    world.dart.filings = real
    assert world.round(7, 8) == 0
    assert {event.ticker for event in load_events(world.path)} == {"000660", "005930"}


def test_a_crash_inside_a_company_leaves_nothing_of_it(kr, monkeypatch):
    kr.notice(7, 1, ir_text())
    real, seen = module._insert, []

    def dies_at_the_schedule(con, table, **values):
        seen.append(table)
        if table == "revisions":
            raise RuntimeError("killed")
        return real(con, table, **values)

    monkeypatch.setattr(module, "_insert", dies_at_the_schedule)
    with pytest.raises(RuntimeError):
        kr.round(7, 8)
    assert "notices" in seen or "checks" in seen
    for table in ("notices", "checks", "revisions", "releases"):
        assert kr.rows(f"SELECT count(*) FROM {table}") == [(0,)]


def test_a_second_writer_is_refused(kr):
    kr.round(7, 8)
    other_name = kr.path.parent / ".." / "runs" / "earnings.db"
    with EarningsStore(kr.path):
        kr.dart.asked.clear()
        assert refusal(lambda: kr.round(7, 9)) == "STORE_BUSY"
        assert refusal(lambda: EarningsStore(other_name)) == "STORE_BUSY"
        assert load_events(kr.path)  # reading goes on
    assert kr.dart.asked == []
    assert kr.round(7, 9) == 0


def test_a_symbolic_link_leads_to_the_same_store_and_lock(kr, tmp_path):
    kr.round(7, 8)
    link = tmp_path / "link.db"
    try:
        link.symlink_to(kr.path)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    with EarningsStore(link):
        assert refusal(lambda: EarningsStore(kr.path)) == "STORE_BUSY"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link.db", "runs"]
    assert load_events(link) == load_events(kr.path)


def other_database(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE theirs (x)")
    con.commit()
    con.close()


def patched(path, at, data):
    raw = bytearray(path.read_bytes())
    raw[at : at + len(data)] = data
    path.write_bytes(raw)


@pytest.mark.parametrize(
    "spoil, code",
    [
        (lambda p: p.write_bytes(b""), "STORE_FOREIGN"),
        (lambda p: p.write_bytes(b"notes" * 40), "STORE_FOREIGN"),
        (lambda p: p.write_bytes(p.read_bytes()[:99]), "STORE_FOREIGN"),
        (lambda p: (p.unlink(), other_database(p)), "STORE_FOREIGN"),
        (lambda p: patched(p, 68, b"K0F\x01"), "STORE_FOREIGN"),
        (lambda p: patched(p, 60, b"\0\0\0\2"), "STORE_VERSION"),
        (lambda p: os.link(p, p.with_name("second.db")), "STORE_ALIASED"),
        (lambda p: patched(p, 4096, b"\xff" * 2048), "STORE_DAMAGED"),
        (lambda p: p.write_bytes(p.read_bytes()[:8192]), "STORE_DAMAGED"),
    ],
)
def test_a_file_not_to_be_trusted_is_refused_and_left_as_it_is(kr, spoil, code):
    kr.round(7, 8)
    spoil(kr.path)
    before = kr.path.read_bytes()
    kr.dart.asked.clear()
    assert refusal(lambda: kr.round(7, 9)) == code
    assert kr.dart.asked == []
    assert kr.path.read_bytes() == before
    assert not Path(str(kr.path) + "-journal").exists()
    if code in ("STORE_FOREIGN", "STORE_VERSION"):
        assert refusal(lambda: load_events(kr.path)) == code
        assert kr.path.read_bytes() == before


def test_a_store_without_its_triggers_is_refused(kr):
    kr.round(7, 8)
    con = sqlite3.connect(kr.path)
    (name,) = con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' LIMIT 1"
    ).fetchone()
    con.execute(f"DROP TRIGGER {name}")
    con.commit()
    con.close()
    assert refusal(lambda: kr.round(7, 9)) == "STORE_DAMAGED"


def test_the_place_of_the_store_is_a_folder(kr):
    kr.path.mkdir(parents=True)
    assert refusal(lambda: kr.round(7, 8)) == "STORE_UNAVAILABLE"
    assert refusal(lambda: load_events(kr.path)) == "STORE_UNAVAILABLE"


def test_a_name_taken_while_the_new_store_is_made(kr, monkeypatch):
    real = os.link

    def somebody_is_faster(source, target):
        Path(target).write_bytes(b"theirs")
        real(source, target)

    monkeypatch.setattr(os, "link", somebody_is_faster)
    assert refusal(lambda: kr.round(7, 8)) == "STORE_UNAVAILABLE"
    assert kr.path.read_bytes() == b"theirs"


@pytest.mark.parametrize("data", [None, b"somebody's file" * 20])
def test_files_beside_the_store_are_left_alone(kr, data):
    """Whether the store is made or refused: they may be anybody's."""
    kr.path.parent.mkdir(parents=True)
    beside = {
        kr.path.with_name(name): name.encode()
        for name in (
            "earnings.db.new",
            "earnings.db.new-journal",
            "earnings.db.backup.new",
            "state.db",
            "state.db.writer.lock",
        )
    }
    for path, text in beside.items():
        path.write_bytes(text)
    if data:
        kr.path.write_bytes(data)
        assert refusal(lambda: kr.round(7, 8)) == "STORE_FOREIGN"
    else:
        assert kr.round(7, 8) == 0
    assert {path: path.read_bytes() for path in beside} == beside
    ours = {"earnings.db", "earnings.db.writer.lock"}
    assert set(os.listdir(kr.path.parent)) == ours | {path.name for path in beside}


def test_a_creation_killed_before_tidying_up_is_finished(kr, monkeypatch):
    """The store then has two names, and a store with two names is refused."""

    def killed(path):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(module, "_remove", killed)
        with pytest.raises(KeyboardInterrupt):
            kr.round(7, 8)
    assert os.stat(kr.path).st_nlink == 2
    beside = kr.path.with_name("earnings.db.creating-other.new")
    beside.write_bytes(b"theirs")
    assert kr.round(7, 9) == 0
    assert sorted(os.listdir(kr.path.parent)) == [
        "earnings.db",
        "earnings.db.creating-other.new",
        "earnings.db.writer.lock",
    ]
    os.link(kr.path, kr.path.with_name("earnings.db.backup.new"))
    assert refusal(lambda: kr.round(7, 10)) == "STORE_ALIASED"


def test_a_creation_that_fails_leaves_nothing(kr, monkeypatch):
    def dies(con):
        con.execute("CREATE TABLE half (x)")
        raise sqlite3.OperationalError("made up")

    with monkeypatch.context() as patch:
        patch.setattr(module, "_build", dies)
        assert refusal(lambda: kr.round(7, 8)) == "STORE_UNAVAILABLE"
    assert os.listdir(kr.path.parent) == ["earnings.db.writer.lock"]
    assert kr.round(7, 8) == 0


def test_a_store_with_a_damaged_page_is_refused(kr):
    """The tables are all there and can be read; one page of them is wrong
    about its free space. Only a check of the whole file finds that (a broken
    row was found by the round itself, two times in three)."""
    kr.round(7, 8)
    ((page, size),) = kr.rows(
        "SELECT rootpage, (SELECT page_size FROM pragma_page_size) "
        "FROM sqlite_master WHERE name = 'checks'"
    )
    patched(kr.path, (page - 1) * size + 7, b"\x03")
    before = kr.path.read_bytes()
    assert refusal(lambda: kr.round(7, 9)) == "STORE_DAMAGED"
    assert kr.path.read_bytes() == before


def test_a_store_with_another_kind_of_journal_is_refused(kr):
    """Only to read it would leave two files beside it."""
    kr.round(7, 8)
    con = sqlite3.connect(kr.path)
    assert con.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    con.close()
    names, data = sorted(os.listdir(kr.path.parent)), kr.path.read_bytes()
    assert refusal(lambda: kr.round(7, 9)) == "STORE_DAMAGED"
    assert refusal(lambda: load_events(kr.path)) == "STORE_DAMAGED"
    assert (sorted(os.listdir(kr.path.parent)), kr.path.read_bytes()) == (names, data)


def test_a_journal_without_its_database_is_not_played_into_a_new_one(kr):
    kr.path.parent.mkdir(parents=True)
    Path(str(kr.path) + "-journal").write_bytes(b"somebody's journal")
    assert refusal(lambda: kr.round(7, 8)) == "STORE_DAMAGED"
    assert not kr.path.exists()


def test_a_write_that_was_cut_off_is_undone_by_the_next_writer(kr, tmp_path):
    kr.notice(7, 1, ir_text())
    kr.round(7, 8)
    kept = load_revisions(kr.path)
    # Copy the file and its journal in the middle of a transaction that has
    # already written into the file: what a killed process leaves behind.
    con = sqlite3.connect(kr.path, isolation_level=None)
    con.execute("PRAGMA cache_size = 1")
    con.execute("BEGIN IMMEDIATE")
    for number in range(400):
        con.execute(
            "INSERT INTO runs (started_at, started_at_kst, rules_version, "
            "universe_hash, calendar_hash) SELECT started_at, started_at_kst, ?, "
            "universe_hash, calendar_hash FROM runs WHERE run_id = 1",
            (number,),
        )
    torn = tmp_path / "torn" / "earnings.db"
    torn.parent.mkdir()
    for suffix in ("", "-journal"):
        shutil.copyfile(str(kr.path) + suffix, str(torn) + suffix)
    con.execute("ROLLBACK")
    con.close()
    before = torn.read_bytes()
    assert refusal(lambda: load_events(torn)) == "STORE_UNAVAILABLE"
    assert torn.read_bytes() == before
    kr.path = torn
    assert kr.round(7, 9) == 0
    assert load_revisions(torn) == kept
    assert kr.rows("SELECT count(*) FROM runs") == [(2,)]


def test_reading_creates_nothing(tmp_path, kr):
    assert refusal(lambda: load_events(kr.path)) == "STORE_MISSING"
    assert refusal(lambda: load_revisions(kr.path)) == "STORE_MISSING"
    assert list(tmp_path.iterdir()) == []
    kr.round(7, 8)
    names, data = sorted(os.listdir(kr.path.parent)), kr.path.read_bytes()
    assert names == ["earnings.db", "earnings.db.writer.lock"]
    load_events(kr.path)
    load_revisions(kr.path)
    assert (sorted(os.listdir(kr.path.parent)), kr.path.read_bytes()) == (names, data)


def test_text_that_is_not_a_code_a_number_or_a_day_is_refused_by_the_file(us):
    us.round(7, 8)
    con = sqlite3.connect(us.path)
    row = (
        "INSERT INTO releases (run_id, market, ticker, period, level, day, ref, "
        "first_seen, first_seen_kst) VALUES (1, 'US', 'JPM', ?, ?, ?, ?, "
        "'2026-07-08T03:00:00+00:00', '2026-07-08T12:00:00+09:00')"
    )
    good = ("2026-06", "released", "2026-07-14", "0000019617-26-000001")
    for position, bad in (
        (0, "2026-6"),
        (1, "maybe"),
        (2, "14 July"),
        (3, "https://example.com/?crtfc_key=abc"),
    ):
        values = (*good[:position], bad, *good[position + 1 :])
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(row, values)
    con.execute(row, good)
    con.close()


# ── The command ──────────────────────────────────────────────────────────────


@pytest.fixture
def command(tmp_path, monkeypatch):
    """main() over the tracked files' readers, two companies and fake sources."""
    world = World(tmp_path, "000660", "TSLA")
    world.notice(7, 1, ir_text())
    world.yahoo.answer = says(7, 22)
    monkeypatch.delenv("DART_API_KEY", raising=False)
    monkeypatch.setattr(module, "load_universe", lambda: world.universe)
    monkeypatch.setattr(module, "DartSource", lambda key, budget: world.dart)
    monkeypatch.setattr(module, "SecSource", lambda budget: world.sec)
    monkeypatch.setattr(module, "YahooSource", lambda budget: world.yahoo)
    moment = datetime(2026, 7, 8, 3, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(module, "_utc_now", lambda: moment)
    world.args = ["--db", str(world.path), "--env-file", str(tmp_path / "no.env")]
    return world


def test_the_command_collects_then_shows(command, capsys):
    assert module.main(command.args) == 0
    collected = capsys.readouterr().out
    for text in ("000660", "2026-07-22", "TSLA", "scheduled", "after_close"):
        assert text in collected
    three = (command.dart, command.sec, command.yahoo)
    asked = [list(source.asked) for source in three]
    folder, data = command.path.parent, command.path.read_bytes()
    names = sorted(os.listdir(folder))
    assert all(asked)
    assert module.main([*command.args, "--show"]) == 0
    shown = capsys.readouterr().out
    assert "2026-07-22" in shown
    assert [source.asked for source in three] == asked
    assert (sorted(os.listdir(folder)), command.path.read_bytes()) == (names, data)


def test_the_command_names_a_known_other_filing(command, capsys):
    command.sec.rows.append(results(7, 2))
    assert module.main(command.args) == 0
    out = capsys.readouterr().out
    assert "suspected 2026-07-02" in out and "알려진 비실적 공시" in out


def test_the_command_never_shows_an_estimated_day_as_the_schedule(command, capsys):
    command.yahoo.answer = says(7, 22, estimate=True)
    command.dart.special.clear()
    module.main(command.args)
    out = capsys.readouterr().out
    assert "unconfirmed" in out and "2026-07-22" not in out


def test_the_command_ends_with_4_when_a_check_failed(command, capsys):
    command.dart.special = failed()
    assert module.main(command.args) == 4
    assert "HTTP_STATUS" in capsys.readouterr().out
    assert command.history("2026-06", "TSLA") == ["scheduled 07-22 after_close"]


def test_the_command_without_a_key_does_the_us(command, monkeypatch, capsys):
    monkeypatch.setattr(module, "DartSource", DartSource)
    assert module.main(command.args) == 4
    assert "NO_KEY" in capsys.readouterr().out
    assert command.history("2026-06", "TSLA") == ["scheduled 07-22 after_close"]


def test_the_command_does_not_start(command, monkeypatch, capsys):
    def spoiled(*_):
        raise module.UniverseError([])

    with monkeypatch.context() as patch:
        patch.setattr(module, "load_universe", spoiled)
        assert module.main(command.args) == 3
    assert not command.path.exists()
    assert module.main([*command.args, "--show"]) == 3
    assert "STORE_MISSING" in capsys.readouterr().err
    command.path.parent.mkdir(parents=True, exist_ok=True)
    command.path.write_bytes(b"theirs")
    assert module.main(command.args) == 3
    assert "STORE_FOREIGN" in capsys.readouterr().err
    assert command.dart.asked == []
    with pytest.raises(SystemExit) as caught:
        module.main(["--unknown"])
    assert caught.value.code == 2


def test_the_key_is_nowhere_after_a_round(command, monkeypatch, tmp_path, capsys):
    key = "0123456789abcdef" * 2 + "SECRETKY"
    env_file = tmp_path / ".env"
    env_file.write_text(f"DART_API_KEY={key}\n", encoding="utf-8")
    sent = []

    def answer(url, params, headers):
        sent.append(f"{url} {params}")
        if len(sent) == 1:
            return 200, json.dumps({"status": "013", "message": key}).encode()
        return 500, f"error at {sent[-1]}".encode()

    def real_dart(given_key, budget):
        return DartSource(given_key, budget, get=answer, sleep=lambda seconds: None)

    monkeypatch.setattr(module, "DartSource", real_dart)
    args = ["--db", str(command.path), "--env-file", str(env_file)]
    assert module.main(args) == 4
    assert all(key in url for url in sent) and len(sent) == 3
    printed = capsys.readouterr()
    assert key not in printed.out + printed.err
    for path in command.path.parent.iterdir():
        assert key.encode() not in path.read_bytes()


def test_importing_touches_nothing(tmp_path):
    """No connection, and no file opened to write, made or removed."""
    code = (
        "import logging, os, pathlib, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "import ssl, httpx, yaml, pydantic  # dependencies load before the guard\n"
        "import socket\n"
        "def refuse(*args, **kwargs):\n"
        "    raise AssertionError('refused by the test')\n"
        "socket.socket.connect = refuse\n"
        "socket.create_connection = refuse\n"
        "writing = os.O_WRONLY | os.O_RDWR | os.O_CREAT\n"
        "touched = []\n"
        "def watch(event, args):\n"
        "    if event == 'open' and args[2] & writing or event in (\n"
        "        'os.mkdir', 'os.remove', 'os.rename', 'os.link', 'sqlite3.connect'\n"
        "    ):\n"
        "        touched.append((event, str(args[0])))\n"
        "sys.addaudithook(watch)\n"
        "import scheduler.earnings_calendar as module\n"
        "assert touched == [], touched\n"
        "banned = ('curl_cffi', 'yfinance', 'dotenv', 'engine', 'scheduler.weekly_run')\n"
        "print(sorted(name for name in banned if name in sys.modules),\n"
        "      logging.getLogger().handlers)\n"
    )
    existed = module.DEFAULT_DB_PATH.parent.exists()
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
    assert done.stdout.strip() == "[] []"
    assert list(tmp_path.iterdir()) == []
    assert module.DEFAULT_DB_PATH.parent.exists() == existed


def test_the_window_of_the_lists(kr):
    asked = []
    real = kr.dart.filings
    kr.dart.filings = lambda code, kind, first, last: (
        asked.append((code, kind, last - first, last)) or real(code, kind, first, last)
    )
    kr.round(7, 8)
    days = timedelta(days=100)
    assert asked == [
        ("00164779", "I", days, date(2026, 7, 8)),
        ("00164779", "A", days, date(2026, 7, 8)),
    ]
