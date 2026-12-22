"""Tests for scheduler/earnings_rules.py: what the sources said, judged (K-1C-3).

No network, clock or file. The notice texts below copy the layout of DART's
forms; the companies and contents are made up.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from scheduler import earnings_rules as rules
from scheduler.earnings_rules import NO_DATE, Release, Schedule
from scheduler.trading_calendar import OutsideCalendarError, load_trading_calendar

NY = ZoneInfo("America/New_York")
CALENDAR = load_trading_calendar()
D = date


def ny(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=NY)


# ── Quarter names ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "day, cycle, min_days, expected",
    [
        (D(2027, 3, 3), 1, 5, "2027-01"),  # AVGO: the quarter ended on 31 January
        (D(2027, 2, 24), 1, 5, "2027-01"),  # NVDA
        (D(2027, 1, 28), 0, 5, "2026-12"),  # AAPL: the quarter ended on 26 December
        (D(2027, 1, 14), 0, 5, "2026-12"),
        (D(2026, 10, 1), 0, 1, "2026-09"),  # the day after the quarter end
        (D(2026, 9, 30), 0, 1, "2026-06"),  # the quarter end itself is not after it
        (D(2026, 10, 4), 0, 5, "2026-06"),  # four days after
        (D(2026, 10, 5), 0, 5, "2026-09"),  # five days after
        (D(2027, 1, 1), 0, 1, "2026-12"),
        (D(2026, 12, 31), 0, 1, "2026-09"),
        (D(2028, 3, 1), 2, 1, "2028-02"),  # a leap day ends this quarter
        (D(2026, 7, 2), 0, 1, "2026-06"),
        (D(2026, 7, 2), 0, 5, "2026-03"),
    ],
)
def test_period_of(day, cycle, min_days, expected):
    assert rules.period_of(day, cycle, min_days) == expected


@pytest.mark.parametrize(
    "period_end, expected",
    [
        (D(2026, 12, 26), "2026-12"),
        (D(2027, 1, 3), "2026-12"),  # JNJ: a 52/53-week year may end in January
        (D(2026, 11, 1), "2026-10"),
        (D(2027, 1, 31), "2027-01"),
        (D(2026, 9, 27), "2026-09"),
    ],
)
def test_nearest_period(period_end, expected):
    assert rules.nearest_period(period_end) == expected


@pytest.mark.parametrize("day, near", [(6, True), (7, False), (17, False), (24, True)])
def test_a_period_ends_within_six_days_of_a_month_end(day, near):
    found = rules.nearest_period(D(2026, 6, day))
    assert found == ({6: "2026-05", 24: "2026-06"}[day] if near else None)


def test_shift_and_month_end():
    assert rules.shift("2026-12", 1) == "2027-03"
    assert rules.shift("2027-01", -1) == "2026-10"
    assert rules.month_end("2026-12") == D(2026, 12, 31)
    assert rules.month_end("2028-02") == D(2028, 2, 29)


# ── KR notices ───────────────────────────────────────────────────────────────


def ir_text(
    day="2026-07-22",
    clock="16:00",
    target="기관투자자",
    purpose="2026년 2분기 실적 발표",
    method="컨퍼런스콜",
    content="2026년 2분기 경영실적",
    leave_out=(),
) -> str:
    sections = [
        ("일시 및 장소", f"일시 |\n{day} |\n{clock} |\n장소 |\n서울 |"),
        ("참가 대상자", f"{target} |"),
        ("개최목적", f"{purpose} |"),
        ("개최방법", f"{method} |"),
        ("후원기관", "- |"),
        ("주요 설명회내용(요약)", f"{content} |"),
        ("결정일자", "2026-07-01 |"),
    ]
    lines = ["가나전자/기업설명회(IR) 개최(안내공시)/(2026.07.01)"]
    for number, (title, body) in enumerate(sections, 1):
        if title not in leave_out:
            lines += [f"{number}. {title} |", body]
    return "\n".join(lines) + "\n※ 관련공시 |\n2020-01-01 실적 |"


def results_text(end="2026-06-30", planned="2026-07-24") -> str:
    return (
        "가나금융/결산실적공시 예고(안내공시)/(2026.07.10)\n1. 회사명 |\n가나금융 |\n"
        f"2. 결산대상기간 |\n시작일 |\n2026-04-01 |\n종료일 |\n{end} |\n"
        f"3. 결산실적 공시예정일 |\n{planned} |\n4. 기타 투자판단과 관련한 중요사항 |\n- |"
    )


def corrected(text: str, filed="2026-07-01", row=None, heading=True) -> str:
    """A correction as DART lays it out.

    The title, the table of what changed, then the form again under a heading
    of its own. ``row`` is the row of the table about the changed section.
    """
    title, _, form = text.partition("\n")
    name = title.split("/")[1]
    row = row or "1. 일시 및 장소 : 일시 |\n2026-01-01 10:00 |\n2026-01-02 10:00 |\n"
    return (
        f"{title}\n정정신고(보고)\n정정일자 |\n2026-07-10 |\n1. 정정관련 공시서류 |\n"
        f"{name} |\n2. 정정관련 공시서류제출일 |\n{filed} |\n3. 정정사유 |\n"
        f"일정 변경 |\n4. 정정사항 |\n정정항목 |\n정정전 |\n정정후 |\n{row}"
        "- 일정 변경 |\n" + (f"{name}\n" if heading else "") + form
    )


def read(text: str, kind="IR", rcept_no="20260701800001", filed=D(2026, 7, 1)):
    return rules.read_notice(rcept_no, filed, kind, text)


@pytest.mark.parametrize(
    "title, expected",
    [
        ("기업설명회(IR)개최(안내공시)", "IR"),
        ("[기재정정]기업설명회(IR)개최(안내공시)", "IR"),
        ("결산실적공시예고(안내공시)", "RESULTS"),
        ("[기재정정] 결산실적공시 예고(안내공시)  ", "RESULTS"),
        ("기업설명회(IR)개최(안내공시)(자회사의 주요경영사항)", None),
        ("[자회사]기업설명회(IR)개최(안내공시)", None),
        ("연결재무제표기준영업(잠정)실적(공정공시)", None),
        ("현금ㆍ현물배당결정", None),
    ],
)
def test_notice_kind(title, expected):
    assert rules.notice_kind(title) == expected


def test_a_notice_of_results():
    notice = read(results_text(), "RESULTS")
    assert (notice.verdict, notice.period, notice.day) == (
        "RESULTS_NOTICE",
        "2026-06",
        D(2026, 7, 24),
    )
    assert notice.counts and notice.call_time is None and notice.corrects is None


@pytest.mark.parametrize(
    "changes, verdict",
    [
        ({}, "PURPOSE"),
        ({"purpose": "Earnings release for investors"}, "PURPOSE"),
        ({"purpose": "주요 경영현황 설명"}, "CALL"),
        ({"purpose": "경영현황 설명", "method": "Conference Call"}, "CALL"),
        ({"purpose": "경영현황 설명", "method": "One-on-One"}, "NO_EARNINGS_WORD"),
        ({"purpose": "경영현황 설명", "content": "신사업"}, "NO_EARNINGS_WORD"),
        ({"target": "개인투자자"}, "RETAIL"),
        ({"purpose": "2분기 실적 관련 NDR"}, "CONFERENCE"),
        ({"purpose": "Korea Investors Conference 참가"}, "CONFERENCE"),
    ],
)
def test_which_ir_notice_counts(changes, verdict):
    notice = read(ir_text(**changes))
    assert notice.verdict == verdict
    assert notice.counts == (verdict in ("PURPOSE", "CALL"))


def test_a_text_beside_its_title_is_read_like_one_below_it():
    """One row of the table is one line of text, "title | text |"."""
    below = ir_text(purpose="실적 발표", method="대면", content="질의응답")
    beside = re.sub(r"(?m)^([0-9]\. .*) \|\n", r"\1 | ", below)
    assert "개최목적 | 실적 발표 |" in beside
    assert read(beside) == read(below)
    assert read(beside).verdict == "PURPOSE"
    assert read(corrected(beside)) == read(corrected(below))
    assert read(corrected(beside)).corrects == D(2026, 7, 1)


@pytest.mark.parametrize(
    "row",
    [
        "1. 일시 및 장소 | 2026-01-01 10:00 | 2026-01-02 10:00 |\n",
        "1. 일시 및 장소 |\n2026-01-01 10:00 |\n2026-01-02 10:00 |\n",
        "1. 일시 및 장소 | 2026-01-01 10:00 | |\n",
        "1. 일시 및 장소 | 2026-01-01 10:00\n| 2026-01-02 10:00 |\n",
        "1. 일시 및 장소\n- 일 시 |\n2026-01-01 10:00 |\n2026-01-02 10:00 |\n",
    ],
)
@pytest.mark.parametrize("one_line", [False, True])
def test_the_old_day_in_the_table_of_a_correction_is_not_read(row, one_line):
    """However the table and the first row of the form fall into lines."""
    form = ir_text()
    if one_line:
        below = "1. 일시 및 장소 |\n일시 |\n2026-07-22 |\n16:00 |"
        assert below in form
        form = form.replace(below, "1. 일시 및 장소 | 일시 | 2026-07-22 | 16:00 |")
    found = read(corrected(form, row=row))
    assert (found.verdict, found.day) == ("PURPOSE", D(2026, 7, 22))
    assert (found.call_time, found.corrects) == ("16:00", D(2026, 7, 1))


@pytest.mark.parametrize("kind, text", [("IR", ir_text()), ("RESULTS", results_text())])
def test_a_correction_without_the_heading_of_its_form_is_unreadable(kind, text):
    """Without it nothing tells the form from the table, which has the old day.

    The document's title and the cell that names the corrected notice have the
    same words and are not that heading.
    """
    assert read(corrected(text), kind).verdict != "UNREADABLE"
    assert read(corrected(text, heading=False), kind).verdict == "UNREADABLE"


def test_a_correction_with_only_the_changed_row_above_a_form_without_heading():
    """Then the old day would be the first one found; it must not be read."""
    table = "정정신고(보고)\n정정항목 | 정정전 | 정정후 |\n"
    table += "1. 일시 및 장소 | 2026-01-01 10:00 | 2026-01-02 10:00 |\n"
    form = ir_text().partition("\n")[2]
    assert read(table + form).verdict == "UNREADABLE"
    assert read(table + "기업설명회(IR) 개최(안내공시)\n" + form).day == D(2026, 7, 22)


def test_the_form_of_a_correction_starts_at_its_last_heading():
    """The name of the form can stand on a line of its own above it as well."""
    whole = corrected(ir_text())
    cell = "1. 정정관련 공시서류 |\n기업설명회(IR) 개최(안내공시) |\n"
    assert cell in whole
    split = whole.replace(cell, cell.replace("(안내공시) |", "(안내공시)\n|"))
    assert read(split) == read(whole)
    assert read(whole).corrects == D(2026, 7, 1)


def test_words_of_the_heading_inside_the_form_do_not_start_it_again():
    """Only a line that is the name and nothing else. The last line is how a
    real correction ends: the notice it corrects, after its day."""
    more = (
        "\n8. 기타 투자판단과 관련한 중요사항 |\n기업설명회(IR) 개최 관련 문의는 IR팀 |"
        "\n기업설명회(IR) 개최 관련 자료는 홈페이지 참조"
        "\n※ 본 기업설명회(IR) 개최 일정은 변경될 수 있습니다\n※ 관련공시 |"
        "\n2026-07-01 기업설명회(IR) 개최(안내공시)\n※ 관련공시 |"
    )
    form = ir_text().replace("\n※ 관련공시 |", more)
    assert more in form
    assert read(corrected(form)) == read(corrected(ir_text()))
    assert read(corrected(form)).verdict == "PURPOSE"


BREAK = "\t"  # a line break inside a cell, as the source hands it over


def test_the_two_modules_mean_the_same_by_a_line_break_in_a_cell():
    from pipeline import earnings_sources

    assert rules.BREAK == earnings_sources.BREAK == BREAK


def test_a_line_break_in_a_cell_parts_two_days():
    two = read(ir_text(day=f"2026-07-22{BREAK}2026-07-23", clock=f"16:00{BREAK}17:00"))
    assert (two.day, two.call_time) == (D(2026, 7, 22), "16:00")


def test_a_day_that_a_line_break_may_have_cut_short_is_not_guessed_at():
    """A day of one digit, a line break, a digit: the 2nd or the 22nd?"""
    for cut in (f"2026-07-2{BREAK}2", f"2026-07-2{BREAK}16:00", f"2026.7.2{BREAK}2"):
        assert read(ir_text(day=cut)).verdict == "UNREADABLE"
    cut = results_text(planned=f"2026-07-2{BREAK}4")
    assert read(cut, "RESULTS").verdict == "UNREADABLE"
    for whole, day in (
        (f"2026-07-22{BREAK}16시", D(2026, 7, 22)),
        (f"2026-07-22{BREAK}2026-07-23", D(2026, 7, 22)),
        (f"2026년 7월 2일{BREAK}16:00", D(2026, 7, 2)),
        (f"2026-07-2{BREAK}오후 4시", D(2026, 7, 2)),
        ("2026-07-2 2층", D(2026, 7, 2)),
    ):
        assert read(ir_text(day=whole)).day == day


@pytest.mark.parametrize(
    "fields, as_one_word, as_two",
    [
        ({"target": "기관투자자 및 개{}인투자자"}, "RETAIL", "PURPOSE"),
        (
            {"purpose": "상반기 경영실적 설명 및 컨퍼런{}스 참석"},
            "CONFERENCE",
            "PURPOSE",
        ),
        (
            {"purpose": "상반기 경영실{}적 발표", "content": "질의응답"},
            "PURPOSE",
            "NO_EARNINGS_WORD",
        ),
        (
            {"purpose": "경영 현황", "content": "소요시간 60분{}기관투자자 질의응답"},
            "CALL",
            "NO_EARNINGS_WORD",
        ),
        (
            {"purpose": "경영 현황", "method": "컨퍼런{}스콜"},
            "CALL",
            "NO_EARNINGS_WORD",
        ),
    ],
)
def test_a_word_that_one_reading_of_a_line_break_has_is_not_guessed_at(
    fields, as_one_word, as_two
):
    """A line break in a cell can stand inside a word or between two. When
    the verdict hangs on which, the notice is unreadable: neither the word
    that the break parts nor the one it seems to make is taken."""

    def verdict(mark):
        made = {name: text.replace("{}", mark) for name, text in fields.items()}
        return read(ir_text(**made)).verdict

    assert (verdict(""), verdict(" ")) == (as_one_word, as_two)
    assert verdict(BREAK) == "UNREADABLE"


@pytest.mark.parametrize(
    "fields, verdict",
    [
        ({"purpose": "2026년 2분기{}경영실적 발표{}질의응답"}, "PURPOSE"),
        ({"purpose": "해외 Corporate{}Day"}, "CONFERENCE"),
        ({"purpose": "Investors'{}Day"}, "CONFERENCE"),
        ({"target": "기관투자자{}개인투자자"}, "RETAIL"),
        (
            {"purpose": "경영 현황", "content": "1. 2분기 실적{}2. 질의응답"},
            "CALL",
        ),
        (
            {"purpose": "경영 현황", "method": "컨퍼런스{}콜", "content": "실적"},
            "CALL",
        ),
        ({"purpose": "사업 현황{}설명", "content": "질의{}응답"}, "NO_EARNINGS_WORD"),
    ],
)
def test_line_breaks_that_part_no_deciding_word_change_nothing(fields, verdict):
    for mark in (BREAK, " "):
        made = {name: text.replace("{}", mark) for name, text in fields.items()}
        assert read(ir_text(**made)).verdict == verdict


def test_the_name_of_the_form_in_a_cell_is_not_its_heading():
    """What the source hands over for a cell that has the name, a line break
    and the title of a section: one line, with a bar."""
    cell = "기업설명회(IR) 개최(안내공시)" + BREAK + "1. 일시 및 장소 : 일시 |\n"
    row = cell + "2026-01-01 10:00 |\n2026-01-02 10:00 |\n"
    assert read(corrected(ir_text(), row=row)).day == D(2026, 7, 22)
    assert read(corrected(ir_text(), row=row, heading=False)).verdict == "UNREADABLE"


def test_a_corrected_notice_of_results_with_texts_beside_the_titles():
    below = results_text()
    beside = re.sub(r"(?m)^([0-9]\. .*) \|\n", r"\1 | ", below)
    assert "1. 회사명 | 가나금융 |" in beside
    for text in (below, beside):
        found = read(corrected(text, row="1. 회사명 | 가나 | 나가 |\n"), "RESULTS")
        assert (found.verdict, found.day) == ("RESULTS_NOTICE", D(2026, 7, 24))
        assert found.corrects == D(2026, 7, 1)


def test_an_ir_notice_gives_its_day_the_call_time_and_the_quarter():
    notice = read(ir_text(day="2026년 7월 22일", clock="09:30"))
    assert (notice.day, notice.call_time, notice.period) == (
        D(2026, 7, 22),
        "09:30",
        "2026-06",
    )


@pytest.mark.parametrize(
    "text, kind",
    [
        (ir_text(leave_out=("일시 및 장소",)), "IR"),
        (ir_text(leave_out=("참가 대상자",)), "IR"),
        (ir_text(leave_out=("개최목적",)), "IR"),
        (ir_text(leave_out=("개최방법",)), "IR"),
        (ir_text(leave_out=("주요 설명회내용(요약)",)), "IR"),
        (ir_text(purpose=""), "IR"),  # the title without a text: is it lost?
        (ir_text(content=""), "IR"),
        (ir_text(day="추후 공지"), "IR"),
        (ir_text(day="2026-02-30"), "IR"),
        ("", "IR"),
        (results_text(planned="미정"), "RESULTS"),
        (results_text(end="2026-06-29"), "RESULTS"),  # not a month end
        (results_text(end="2026-07-31"), "RESULTS"),  # ends after the planned day
        ("정정신고(보고) |\n정정일자 |\n2026-07-10 |", "IR"),  # nothing restated
    ],
)
def test_a_notice_that_cannot_be_read_is_not_a_notice_about_something_else(text, kind):
    notice = read(text, kind)
    assert notice.verdict == "UNREADABLE"
    assert (notice.period, notice.day, notice.counts) == (None, None, False)


def test_a_long_line_is_read_in_one_pass():
    """Time that grows with the square of the length would be a minute or more."""
    started = time.perf_counter()
    assert read("1. a" + " |" * 200_000 + "x").verdict == "UNREADABLE"
    assert time.perf_counter() - started < 10


def test_a_correction_is_read_from_the_restated_form():
    notice = read(corrected(ir_text(day="2026-08-07")))
    assert (notice.day, notice.corrects) == (D(2026, 8, 7), D(2026, 7, 1))


def notice(number, filed, day, *, verdict="PURPOSE", corrects=None, kind="IR"):
    """A notice as stored; number keeps the order of filing within a day."""
    filed = D(2026, 7, filed)
    return rules.Notice(
        f"{filed:%Y%m%d}{number:06d}",
        filed,
        kind,
        verdict,
        "2026-06",
        D(2026, 7, day),
        None,
        corrects and D(2026, 7, corrects),
    )


def days_alive(*notices):
    return sorted(n.day.day for n in rules.live_notices(notices))


def test_a_correction_replaces_the_notice_it_names():
    assert days_alive(notice(1, 1, 20), notice(2, 10, 24, corrects=1)) == [24]


def test_corrections_of_corrections_replace_each_other():
    chain = [
        notice(1, 1, 20),
        notice(2, 3, 21, corrects=1),
        notice(3, 5, 22, corrects=3),  # names the correction before it
        notice(4, 7, 23, corrects=1),  # names the first notice again
    ]
    assert days_alive(*chain) == [23]
    assert days_alive(*reversed(chain)) == [23]


def test_nothing_is_replaced_when_the_correction_does_not_name_exactly_one():
    # An NDR turned into an earnings call must not remove the other notice of
    # its day: that one is the earlier date (policy review 2, item 1).
    roadshow = notice(1, 1, 29, verdict="CONFERENCE")
    results = notice(2, 1, 22)
    turned = notice(3, 10, 29, corrects=1)
    assert days_alive(roadshow, results, turned) == [22, 29, 29]
    chosen = rules.choose_notice(
        rules.live_notices([roadshow, results, turned]), "2026-06", D(2026, 7, 10)
    )
    assert chosen.day == D(2026, 7, 22)
    assert days_alive(notice(1, 2, 20), notice(2, 10, 24, corrects=1)) == [20, 24]


def test_a_correction_replaces_only_its_own_kind():
    other = notice(1, 1, 20, kind="RESULTS")
    assert days_alive(other, notice(2, 10, 24, corrects=1)) == [20, 24]


@pytest.mark.parametrize(
    "today, expected", [(1, 22), (22, 22), (23, 29), (29, 29), (30, 29)]
)
def test_the_earliest_day_still_ahead_is_chosen(today, expected):
    both = [notice(1, 1, 29), notice(2, 1, 22), notice(3, 1, 20, verdict="RETAIL")]
    chosen = rules.choose_notice(both, "2026-06", D(2026, 7, today))
    assert chosen.day.day == expected
    assert rules.choose_notice(both, "2026-09", D(2026, 7, today)) is None


def test_the_first_notice_of_the_chosen_day_is_the_source():
    chosen = rules.choose_notice(
        [notice(2, 9, 22), notice(1, 3, 22)], "2026-06", D(2026, 7, 10)
    )
    assert chosen.filed == D(2026, 7, 3)


# ── Timing and the Yahoo reply ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "when, expected",
    [
        (ny(2027, 1, 28, 16, 0), "after_close"),  # exactly the close
        (ny(2027, 1, 28, 15, 59), "during_session"),
        (ny(2027, 1, 28, 9, 30), "during_session"),  # exactly the opening
        (ny(2027, 1, 28, 9, 29), "before_open"),
        (ny(2026, 11, 27, 13, 0), "after_close"),  # an early close
        (ny(2026, 11, 27, 12, 59), "during_session"),
        (ny(2026, 11, 26, 16, 0), "unknown"),  # Thanksgiving
        (ny(2027, 1, 30, 16, 0), "unknown"),  # a Saturday
        (datetime(2026, 7, 22, 20, 0, tzinfo=timezone.utc), "after_close"),
        (datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc), "during_session"),
    ],
)
def test_us_timing(when, expected):
    assert rules.timing_of(when, CALENDAR) == expected


def test_a_time_outside_the_calendar_is_refused():
    with pytest.raises(OutsideCalendarError):
        rules.timing_of(ny(2028, 1, 27, 16, 0), CALENDAR)


TODAY = D(2026, 12, 15)
JAN14, JAN21, JAN27 = (ny(2027, 1, n, 8, 30) for n in (14, 21, 27))


@pytest.mark.parametrize(
    "days, calls, estimate, expected",
    [
        ((), (), None, NO_DATE),
        ((), (), False, NO_DATE),
        ((JAN14,), (JAN14,), False, ("scheduled", JAN14, "before_open", None, None)),
        ((JAN14,), (), False, ("scheduled", JAN14, "before_open", None, None)),
        ((JAN14,), (), True, ("unconfirmed", None, "unknown", JAN14, None)),
        ((JAN14,), (), None, ("unconfirmed", None, "unknown", JAN14, None)),
        ((JAN27, JAN14), (), False, ("unconfirmed", None, "unknown", JAN14, None)),
        ((JAN27,), (JAN21,), False, ("conflict", None, "unknown", JAN27, JAN21)),
        ((JAN27,), (JAN21,), True, ("unconfirmed", None, "unknown", JAN27, None)),
        # A call that has passed says nothing about the next results.
        (
            (JAN27,),
            (ny(2026, 10, 20, 8, 30),),
            False,
            ("scheduled", JAN27, "before_open", None, None),
        ),
        # One day with two times: the day is known, the time is not.
        (
            (JAN14, ny(2027, 1, 14, 16, 0)),
            (),
            False,
            ("scheduled", JAN14, "unknown", None, None),
        ),
    ],
)
def test_what_a_yahoo_reply_says(days, calls, estimate, expected):
    expected = Schedule(*(x.date() if isinstance(x, datetime) else x for x in expected))
    assert rules.read_reply(days, calls, estimate, TODAY, CALENDAR) == expected


def test_a_past_confirmed_day_is_not_compared_with_the_call():
    reply = rules.read_reply((JAN14,), (JAN21,), False, D(2027, 1, 15), CALENDAR)
    assert (reply.state, reply.day) == ("scheduled", D(2027, 1, 14))


# ── What a reply changes ─────────────────────────────────────────────────────


def scheduled(day, timing="after_close"):
    return Schedule("scheduled", D(2026, 7, day), timing, None, None)


def unconfirmed(day):
    return Schedule("unconfirmed", None, "unknown", D(2026, 7, day), None)


def conflict(day):
    return Schedule("conflict", None, "unknown", D(2026, 7, day), D(2026, 7, 8))


@pytest.mark.parametrize("today", [14, 15, 16])
@pytest.mark.parametrize(
    "reply, kept_from_the_day_on",
    [
        (None, True),
        (NO_DATE, True),
        (unconfirmed(15), True),
        (unconfirmed(22), False),
        (conflict(15), True),
        (conflict(22), False),
        (scheduled(15, "before_open"), False),  # the time is corrected
        (scheduled(22), False),
    ],
)
def test_a_confirmed_day_that_has_come_is_not_wiped(today, reply, kept_from_the_day_on):
    stored = scheduled(15)
    after = rules.applied(stored, reply, D(2026, 7, today))
    if reply is None or (today >= 15 and kept_from_the_day_on):
        assert after == stored
    else:
        assert after == reply


def test_an_estimate_for_an_earlier_day_does_not_replace_a_confirmed_past_day():
    stored = scheduled(15)
    assert rules.applied(stored, unconfirmed(10), D(2026, 7, 16)) == stored
    # The reference day is today and differs from the confirmed day.
    reply = unconfirmed(16)
    assert rules.applied(stored, reply, D(2026, 7, 16)) == reply


def test_a_first_reply_is_taken_as_it_is():
    for reply in (NO_DATE, unconfirmed(22), scheduled(22), conflict(22)):
        assert rules.applied(None, reply, D(2026, 7, 16)) == reply
    assert rules.applied(None, None, D(2026, 7, 16)) is None


# ── Released or not: KR ──────────────────────────────────────────────────────


def filing(title, month, day, number=1):
    when = D(2026, month, day)
    return SimpleNamespace(rcept_no=f"{when:%Y%m%d}{number:06d}", day=when, title=title)


CONSOLIDATED = "연결재무제표기준영업(잠정)실적(공정공시)"
SEPARATE = "영업(잠정)실적(공정공시)"
CHANGE = "매출액또는손익구조30%(대규모법인은15%)이상변경"


@pytest.mark.parametrize(
    "special, periodic, expected",
    [
        ([], [], None),
        ([filing(CONSOLIDATED, 7, 23)], [], ("released", 23)),
        ([filing(CHANGE, 7, 20), filing(CONSOLIDATED, 7, 23)], [], ("released", 20)),
        ([filing("[첨부추가]" + CONSOLIDATED, 7, 7)], [], ("released", 7)),
        ([filing("[기재정정]" + CONSOLIDATED, 7, 7)], [], None),
        ([filing("[첨부정정]" + CONSOLIDATED, 7, 7)], [], None),
        ([filing(CONSOLIDATED + "(자회사의 주요경영사항)", 7, 7)], [], None),
        ([filing(CHANGE + "(자회사의 주요경영사항)", 7, 7)], [], None),
        ([filing("[자회사]" + CONSOLIDATED, 7, 7)], [], None),
        ([filing("[자회사]" + SEPARATE, 7, 7)], [], None),
        ([], [filing("반기보고서 (2026.06)(자회사의 주요경영사항)", 7, 7)], None),
        ([], [filing("[자회사]반기보고서 (2026.06)", 7, 7)], None),
        ([filing(CONSOLIDATED, 6, 30)], [], None),  # still the quarter before
        ([filing(SEPARATE, 7, 1)], [], ("suspected", 1)),
        ([filing(SEPARATE, 7, 1), filing(SEPARATE, 8, 3)], [], ("suspected", 34)),
        ([filing(SEPARATE, 7, 1), filing(CONSOLIDATED, 7, 23)], [], ("released", 23)),
        ([], [filing("반기보고서 (2026.06)", 8, 14)], ("released", 45)),
        ([], [filing("[기재정정]반기보고서 (2026.06)", 8, 14)], None),
        ([], [filing("[첨부추가]반기보고서 (2026.06)", 8, 14)], ("released", 45)),
        ([], [filing("분기보고서 (2026.03)", 8, 14)], None),
        (
            [filing(CONSOLIDATED, 7, 23)],
            [filing("반기보고서 (2026.06)", 8, 14)],
            ("released", 23),
        ),
    ],
)
def test_kr_release(special, periodic, expected):
    """``expected`` names the day as days after 30 June."""
    found = rules.kr_release(special, periodic, "2026-06")
    if expected is None:
        assert found is None
    else:
        assert (found.level, (found.day - D(2026, 6, 30)).days) == expected
        rows = {row.rcept_no: row.day for row in [*special, *periodic]}
        assert rows[found.ref] == found.day


def test_an_annual_report_releases_the_fourth_quarter():
    report = SimpleNamespace(
        rcept_no="20270330000001", day=D(2027, 3, 30), title="사업보고서 (2026.12)"
    )
    assert rules.kr_release([], [report], "2026-12").day == D(2027, 3, 30)
    assert rules.kr_release([], [report], "2027-03") is None


# ── Released or not: US ──────────────────────────────────────────────────────


def sec(form, day, *, items=(), report=None, hour=16):
    """A SEC filing accepted on a day of 2026, New York time."""
    month, number = day
    return SimpleNamespace(
        accession=f"{form}-{month:02d}{number:02d}",
        form=form,
        items=items,
        accepted=ny(2026, month, number, hour, 5).astimezone(timezone.utc),
        report_day=report,
    )


def results_8k(*day, **more):
    return sec("8-K", day, items=("2.02", "9.01"), **more)


def us(filings, confirmed=None, moved_on=False, period="2026-06"):
    found = rules.us_release(filings, period, 0, confirmed, moved_on, CALENDAR)
    return found and (found.level, found.day.month, found.day.day)


JUNE30 = D(2026, 6, 30)


def test_us_confirmed_day_decides_alone():
    rows = [results_8k(7, 2), results_8k(7, 22)]
    assert us(rows, D(2026, 7, 22)) == ("released", 7, 22)
    assert us(rows, D(2026, 7, 23)) == ("released", 7, 22)  # one day early
    assert us(rows, D(2026, 7, 24)) == ("suspected", 7, 22)  # two days early
    assert us(rows) == ("suspected", 7, 22)


def test_us_periodic_report_decides_alone():
    report = sec("10-Q", (7, 23), report=JUNE30)
    assert us([report]) == ("released", 7, 23)  # GEV 2025-07-23: no 2.02 at all
    assert us([results_8k(7, 2), results_8k(7, 22), report]) == ("released", 7, 22)
    assert us([results_8k(7, 2), report]) == ("released", 7, 23)
    late = [results_8k(7, 22), report, results_8k(8, 20)]
    assert us(late) == ("released", 7, 22)
    again = sec("10-Q", (8, 5), report=JUNE30)
    assert us([again, report]) == ("released", 7, 23)  # the first of two


def test_us_yahoo_moving_on_decides_alone():
    rows = [results_8k(7, 9), results_8k(7, 22)]
    assert us(rows, moved_on=True) == ("released", 7, 22)
    assert us([], moved_on=True) is None


@pytest.mark.parametrize(
    "confirmed, moved_on", [(D(2026, 7, 6), False), (None, True), (None, False)]
)
def test_us_a_filing_in_the_first_four_days_is_never_the_results(confirmed, moved_on):
    # TSLA files its deliveries under item 2.02 on the 2nd (policy review 1, item 2).
    assert us([results_8k(7, 2)], confirmed, moved_on) == ("suspected", 7, 2)
    assert us([results_8k(7, 4)], confirmed, moved_on) == ("suspected", 7, 4)


def test_us_what_is_not_looked_at():
    assert us([]) is None
    assert us([sec("8-K", (7, 22), items=("7.01",))]) is None
    assert us([sec("8-K/A", (7, 22), items=("2.02",))]) is None
    assert us([sec("10-Q/A", (7, 23), report=JUNE30)]) is None
    assert us([sec("10-Q", (7, 23), report=D(2026, 3, 31))]) is None
    assert us([results_8k(6, 30)]) is None  # the quarter has not ended
    assert us([results_8k(10, 1)]) is None  # the next quarter


def test_us_filings_that_cannot_be_true():
    today = D(2026, 7, 31)
    may = sec("10-Q", (5, 1), report=D(2026, 3, 31))
    same_day = sec("10-Q", (6, 29), report=D(2026, 6, 29))
    assert rules.us_filings_fit([], today)
    assert rules.us_filings_fit([may, same_day, results_8k(7, 31, hour=23)], today)
    assert not rules.us_filings_fit([may, results_8k(8, 1, hour=0)], today)
    before_the_end = sec("10-Q", (6, 29), report=D(2026, 6, 30))
    assert not rules.us_filings_fit([before_the_end, may], today)


def test_us_days_are_new_york_days():
    night = results_8k(7, 22, hour=22)
    assert night.accepted.date() == D(2026, 7, 23)
    assert us([night], D(2026, 7, 22)) == ("released", 7, 22)


def test_us_fiscal_quarter_by_the_nearest_month_end():
    report = sec("10-Q", (11, 18), report=D(2026, 10, 25))
    found = rules.us_release([report], "2026-10", 1, None, False, CALENDAR)
    assert (found.level, found.ref) == ("released", "10-Q-1118")
    assert rules.us_cycle([report, sec("8-K", (11, 17), items=("2.02",))]) == 1
    assert rules.us_cycle([sec("8-K", (11, 17), items=("2.02",))]) is None
    with pytest.raises(ValueError):  # the latest report is about no quarter
        rules.us_cycle([report, sec("10-Q", (12, 1), report=D(2026, 11, 17))])
    older = sec("10-Q", (5, 1), report=D(2026, 3, 28))
    assert rules.us_cycle([older, report]) == 1


def test_us_a_confirmed_day_at_the_edge_of_the_calendar_is_refused():
    with pytest.raises(OutsideCalendarError):
        us([], D(2028, 1, 27))


# ── Which release is added ───────────────────────────────────────────────────


def released(day, level="released"):
    return Release(level, D(2026, 7, day), f"ref-{day}")


@pytest.mark.parametrize(
    "stored, found, added",
    [
        (None, None, False),
        (None, released(22), True),
        (None, released(2, "suspected"), True),
        (released(22), None, False),
        (released(22), released(22), False),
        (released(22), released(23), False),
        (released(22), released(21), True),
        (released(22), released(21, "suspected"), False),
        (released(2, "suspected"), None, False),
        (released(2, "suspected"), released(2, "suspected"), False),
        (released(2, "suspected"), released(22, "suspected"), True),
        (released(22, "suspected"), released(22), True),
    ],
)
def test_a_release_is_never_taken_back(stored, found, added):
    assert rules.release_to_add(stored, found) == (found if added else None)
