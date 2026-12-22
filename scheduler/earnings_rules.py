"""What the sources said, judged: quarters, notices, schedules, releases.

Pure functions of the earnings calendar (policy K-1C-3, section 4). No
network, file or clock: the caller passes the filings, the trading calendar
and today's date in the market.

A quarter is named by the month it ends in, ``"2026-09"``, so that names sort
in time. ``cycle`` is that month modulo 3: 0 for KR, per company for US.

Two things this module never does: it gives no KR announcement a time (a
notice states the time of the call, not of the filing), and it calls no
quarter released on an 8-K item 2.02 alone.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from scheduler.trading_calendar import Timing, TradingCalendar

# Raise it when read_notice() or notice_kind() changes: stored notices are then
# fetched and read again.
RULES_VERSION = 1

NEW_YORK = ZoneInfo("America/New_York")
# No company has its results out this soon after the quarter; what is filed
# then under item 2.02 is something else (deliveries, an outlook).
RESULTS_MIN_DAYS = 5


# ── Quarters ─────────────────────────────────────────────────────────────────


def month_end(period: str) -> date:
    """The last day of the month that names the quarter."""
    year, month = map(int, period.split("-"))
    return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def shift(period: str, quarters: int) -> str:
    """The name ``quarters`` later, or earlier when negative."""
    year, month = map(int, period.split("-"))
    months = year * 12 + month - 1 + 3 * quarters
    return f"{months // 12:04d}-{months % 12 + 1:02d}"


def period_of(day: date, cycle: int, min_days: int) -> str:
    """The latest quarter that ended at least ``min_days`` before ``day``."""
    end = day.replace(day=1) - timedelta(days=1)
    while end.month % 3 != cycle or (day - end).days < min_days:
        end = end.replace(day=1) - timedelta(days=1)
    return f"{end:%Y-%m}"


def nearest_period(period_end: date) -> str | None:
    """The month whose last day is nearest; None when that is over 6 days off.

    Years of 52 or 53 weeks miss the end of the month by up to six days.
    """
    before = period_end.replace(day=1) - timedelta(days=1)
    after = month_end(f"{period_end:%Y-%m}")
    nearest = before if period_end - before < after - period_end else after
    return f"{nearest:%Y-%m}" if abs(nearest - period_end).days <= 6 else None


# ── KR notices ───────────────────────────────────────────────────────────────

# Inside a cell, a line break or only blanks between two tags, as
# pipeline.earnings_sources writes it: one word on its two sides, or two.
BREAK = "\t"
_PREFIX = re.compile(r"\s*((?:\[[^\]]*\]\s*)*)(.*)", re.DOTALL)
_SECTION = re.compile(r"([0-9]{1,2})\.([^|]+)(.*)")  # number, title, rest of the row
_DAY = re.compile(
    r"(20[0-9]{2})(?:[-./]|\s*년\s*)([0-9]{1,2})(?:[-./]|\s*월\s*)([0-9]{1,2})(?![0-9])"
)
_DIGIT_ON_THE_NEXT_LINE = re.compile(BREAK + "[0-9]")
_CLOCK = re.compile(r"(?<![0-9])([0-9]{1,2}):([0-9]{2})(?![0-9])")
_CONFERENCE = re.compile(
    r"(?i)참가|Conference|컨퍼런스|NDR|Corporate\s*Day|Investor[s']*\s*Day|Tour|로드쇼"
    r"|Forum|포럼"
)
_EARNINGS = re.compile(r"(?i)실적|결산|분기|earnings")
_CALL = re.compile(r"(?i)컨퍼런스\s*콜|Conference\s*Call|웹\s*캐스트|웹캐스팅|Webcast")
_COUNTED = frozenset({"RESULTS_NOTICE", "PURPOSE", "CALL"})
VERDICTS = _COUNTED | {"RETAIL", "CONFERENCE", "NO_EARNINGS_WORD", "UNREADABLE"}


class Notice(NamedTuple):
    """One DART notice as read. ``verdict`` says whether it is about results."""

    rcept_no: str
    filed: date
    kind: str  # IR | RESULTS
    verdict: str
    period: str | None
    day: date | None
    call_time: str | None  # of the call, never of the filing
    corrects: date | None  # the day the corrected notice was filed

    @property
    def counts(self) -> bool:
        return self.verdict in _COUNTED


# The names of the two forms, without blanks: in a filing's title and above the form.
_FORM_NAMES = {"RESULTS": "결산실적공시예고", "IR": "기업설명회(IR)개최"}


def _split_title(title: str) -> tuple[str, str]:
    """(prefix tags, bare title), both without blanks."""
    tags, bare = _PREFIX.fullmatch(title).groups()
    return "".join(tags.split()), "".join(bare.split())


def notice_kind(title: str) -> str | None:
    """RESULTS, IR, or None for a title that is not a notice of the company."""
    tags, bare = _split_title(title)
    if "자회사" in tags + bare:
        return None
    for kind, name in _FORM_NAMES.items():
        if name in bare:
            return kind
    return None


def _sections(text: str) -> dict[str, str]:
    """The numbered sections of a form: title without blanks -> its text.

    A number already seen is a list inside a section, not a new section.
    """
    found: dict[str, list[str]] = {}
    numbers, lines = set(), None
    for line in text.split("\n"):
        heading = _SECTION.fullmatch(line)
        if line.startswith("※"):
            lines = None
        elif (
            heading and heading[1] not in numbers and 0 < len(heading[2].strip()) <= 40
        ):
            numbers.add(heading[1])
            lines = found.setdefault("".join(heading[2].split()), [])
            lines.append(heading[3].strip(" |"))
        elif lines is not None:
            lines.append(line.strip(" |"))
    return {title: " ".join(body).strip() for title, body in found.items()}


def _section(sections: dict[str, str], title: str) -> str:
    """The first section whose title holds ``title``; ValueError without a text."""
    for name, body in sections.items():
        if title in name and body:
            return body
    raise ValueError(title)


def _days(text: str) -> list[date]:
    """Every date written in the text; ValueError for one that does not exist."""
    return [date(*map(int, parts)) for parts in _DAY.findall(text)]


def _first_day(text: str) -> date:
    """The first date in the text.

    ValueError without one, and for a day of one digit that only a line break
    parts from another digit: the break may stand inside the number.
    """
    days = _days(text)
    if not days:
        raise ValueError("no date")
    first = _DAY.search(text)
    if len(first[3]) == 1 and _DIGIT_ON_THE_NEXT_LINE.match(text, first.end()):
        raise ValueError("a line break may have cut the day short")
    return days[0]


def _split_correction(text: str, kind: str) -> tuple[str, date | None]:
    """(the form to read, the filing day of the corrected notice).

    A correction has a table of what changed, then the whole form again under
    its own heading: a line that is the name of the form and nothing else.
    Only what stands under the last such line is read as the form, because the
    table has the same section titles with the day that no longer holds. The
    name in a cell of a table is no such line: there every line has a bar.
    """
    if "정정신고(보고)" not in text[:400]:
        return text, None
    lines = text.split("\n")
    heading = _FORM_NAMES[kind] + "(안내공시)"
    headings = [n for n, line in enumerate(lines) if "".join(line.split()) == heading]
    if not headings:
        raise ValueError("the corrected form is missing")
    head, form = lines[: headings[-1]], lines[headings[-1] :]
    filed = _days(_sections("\n".join(head)).get("정정관련공시서류제출일", ""))
    return "\n".join(form), filed[0] if filed else None


def _read_results(form: dict[str, str]) -> tuple[str, str, date, None]:
    start_and_end = _days(_section(form, "결산대상기간"))
    end, day = start_and_end[1], _first_day(_section(form, "공시예정일"))
    period = f"{end:%Y-%m}"
    if end != month_end(period) or end.month % 3 or end > day:
        raise ValueError("not the end of a quarter before the planned day")
    return "RESULTS_NOTICE", period, day, None


def _ir_verdict(target: str, purpose: str, method: str, content: str) -> str:
    if "개인" in target:
        return "RETAIL"
    if _CONFERENCE.search(purpose):
        return "CONFERENCE"
    if _EARNINGS.search(purpose):
        return "PURPOSE"
    if _EARNINGS.search(content) and _CALL.search(method):
        return "CALL"
    return "NO_EARNINGS_WORD"


def _read_ir(form: dict[str, str]) -> tuple[str, str, date, str | None]:
    when = _section(form, "일시및장소")
    titles = ("참가대상자", "개최목적", "개최방법", "주요설명회내용")
    fields = [_section(form, title) for title in titles]
    day, clock = _first_day(when), _CLOCK.search(when)
    # A BREAK in a cell stands between two words or inside one. A word that
    # only one of the two readings has is not guessed at.
    verdict = _ir_verdict(*(field.replace(BREAK, " ") for field in fields))
    if verdict != _ir_verdict(*(field.replace(BREAK, "") for field in fields)):
        raise ValueError("a line break decides the verdict")
    call_time = f"{int(clock[1]):02d}:{clock[2]}" if clock else None
    return verdict, period_of(day, 0, RESULTS_MIN_DAYS), day, call_time


def read_notice(rcept_no: str, filed: date, kind: str, text: str) -> Notice:
    """Read the text of a notice. What cannot be read is UNREADABLE, not "no"."""
    corrects = None
    try:
        form, corrects = _split_correction(text, kind)
        read = _read_results if kind == "RESULTS" else _read_ir
        verdict, period, day, call_time = read(_sections(form))
    except (ValueError, IndexError):
        verdict, period, day, call_time = "UNREADABLE", None, None, None
    return Notice(rcept_no, filed, kind, verdict, period, day, call_time, corrects)


def live_notices(notices: Iterable[Notice]) -> list[Notice]:
    """The notices that still stand, oldest first.

    A correction names only the day the corrected notice was filed. It
    replaces a notice when exactly one of its kind fits: filed on that day, or
    itself a correction that goes back to a notice of that day. With none or
    several, all stay, and choose_notice() takes the earliest day. Nothing
    else may narrow the choice: purpose and quarter can be what was corrected.
    """
    alive: list[tuple[Notice, date]] = []  # with the day the first one was filed
    for notice in sorted(notices, key=lambda n: n.rcept_no):
        fits = [
            (other, root)
            for other, root in (alive if notice.corrects else ())
            if other.kind == notice.kind and notice.corrects in (other.filed, root)
        ]
        if len(fits) == 1:
            alive.remove(fits[0])
            alive.append((notice, fits[0][1]))
        else:
            alive.append((notice, notice.filed))
    return [notice for notice, _root in alive]


def choose_notice(notices: Iterable[Notice], period: str, today: date) -> Notice | None:
    """The notice that dates the quarter's results, among those that stand.

    The earliest day still ahead, else the latest day passed; of the notices
    that state that day, the first one filed.
    """
    dated = [n for n in notices if n.counts and n.period == period]
    if not dated:
        return None
    ahead = [n.day for n in dated if n.day >= today]
    day = min(ahead) if ahead else max(n.day for n in dated)
    return min((n for n in dated if n.day == day), key=lambda n: n.rcept_no)


# ── Schedules ────────────────────────────────────────────────────────────────


class Schedule(NamedTuple):
    """What is known about the day of a quarter's results."""

    state: str  # scheduled | unconfirmed | conflict | none
    day: date | None  # scheduled only
    timing: Timing
    reference_day: date | None  # unconfirmed and conflict: not a schedule
    call_day: date | None  # conflict only


NO_DATE = Schedule("none", None, "unknown", None, None)


def new_york_day(moment: datetime) -> date:
    return moment.astimezone(NEW_YORK).date()


def timing_of(when: datetime, calendar: TradingCalendar) -> Timing:
    """Where a US announcement time falls. At the close means after it."""
    local = when.astimezone(NEW_YORK)
    if not calendar.is_trading_day("US", local.date()):
        return "unknown"
    session = calendar.session("US", local.date())
    if local < session.opens_at:
        return "before_open"
    return "after_close" if local >= session.closes_at else "during_session"


def read_reply(
    days: Iterable[datetime],
    call_days: Iterable[datetime],
    is_estimate: bool | None,
    today: date,
    calendar: TradingCalendar,
) -> Schedule:
    """What a Yahoo reply says. Only a flag that is exactly False confirms."""
    times = set(days)
    dates = {new_york_day(time) for time in times}
    if not dates:
        return NO_DATE
    day = min(dates)
    if is_estimate is not False or len(dates) > 1:
        return Schedule("unconfirmed", None, "unknown", day, None)
    calls = {new_york_day(time) for time in call_days}
    others = sorted(call for call in calls if call >= today and call != day)
    if day >= today and others:
        return Schedule("conflict", None, "unknown", day, others[0])
    timing = timing_of(min(times), calendar)  # refuses a day outside the calendar
    if len(times) > 1:
        timing = "unknown"
    return Schedule("scheduled", day, timing, None, None)


def applied(
    stored: Schedule | None, reply: Schedule | None, today: date
) -> Schedule | None:
    """The quarter's schedule after a reply about it (None: no reply about it).

    Once the confirmed day has come, an empty or repeated answer no longer
    removes it; only another confirmed day or a later estimate does.
    """
    if reply is None:
        return stored
    if stored and stored.state == "scheduled" and stored.day <= today:
        later = reply.reference_day
        if reply.state != "scheduled" and (
            later is None or later < today or later == stored.day
        ):
            return stored
    return reply


# ── Released or not ──────────────────────────────────────────────────────────


class Release(NamedTuple):
    """The day a quarter's results came out, and the filing that shows it."""

    level: str  # released | suspected
    day: date
    ref: str


_PERIODIC = re.compile(r"(?:분기|반기|사업)보고서\(([0-9]{4})\.([0-9]{2})\)")


def _first_filings(filings: Iterable) -> Iterator[tuple[str, date, str]]:
    """(title, day, number) of the company's own filings, corrections left out."""
    for filing in filings:
        tags, title = _split_title(filing.title)
        if "정정" not in tags and "자회사" not in tags + title:
            yield title, filing.day, filing.rcept_no


def kr_release(special: Iterable, periodic: Iterable, period: str) -> Release | None:
    """From the exchange filings and the periodic reports of a KR company.

    A title tagged as a correction is a later filing and a subsidiary's
    results are not the company's: both are left out. Results on a separate
    basis alone are only a suspicion (Hyundai Motor files them every month).
    """
    results, separate = [], []
    for title, *filed in _first_filings(special):
        if period_of(filed[0], 0, 1) != period:
            continue
        if "연결재무제표기준영업(잠정)실적" in title or "매출액또는손익구조" in title:
            results.append(filed)
        elif "영업(잠정)실적" in title:
            separate.append(filed)
    for title, *filed in _first_filings(periodic):
        month = _PERIODIC.match(title)
        if month and "-".join(month.groups()) == period:
            results.append(filed)
    if results:
        return Release("released", *min(results))
    return Release("suspected", *max(separate)) if separate else None


def _new_york_days(filings: Iterable) -> list[tuple[date, str]]:
    return sorted((new_york_day(f.accepted), f.accession) for f in filings)


def us_filings_fit(filings: Iterable, today: date) -> bool:
    """Nothing is filed tomorrow, and no report is about days still to come."""
    for filing in filings:
        filed = new_york_day(filing.accepted)
        if filed > today or (filing.report_day and filing.report_day > filed):
            return False
    return True


def us_cycle(filings: Iterable) -> int | None:
    """The month cycle of the company's quarters, from its latest report.

    ValueError when that report names no quarter: it may be the one waited for.
    """
    ends = [f.report_day for f in filings if f.form in ("10-Q", "10-K")]
    if not ends:
        return None
    period = nearest_period(max(ends))
    if period is None:
        raise ValueError("the latest report does not end with a month")
    return int(period[5:]) % 3


def us_release(
    filings: Iterable,
    period: str,
    cycle: int,
    confirmed: date | None,
    moved_on: bool,
    calendar: TradingCalendar,
) -> Release | None:
    """From SEC filings, with one more fact beside an 8-K item 2.02.

    ``confirmed`` is the day Yahoo confirmed for the quarter. ``moved_on``:
    Yahoo shows a later quarter and the last day we knew for this one has
    passed. The earliest of the three answers below is the release.
    """
    filings = list(filings)
    results = [
        (day, ref)
        for day, ref in _new_york_days(
            f for f in filings if f.form == "8-K" and "2.02" in f.items
        )
        if period_of(day, cycle, 1) == period
    ]
    late = [r for r in results if period_of(r[0], cycle, RESULTS_MIN_DAYS) == period]
    reports = _new_york_days(
        f
        for f in filings
        if f.form in ("10-Q", "10-K") and nearest_period(f.report_day) == period
    )
    found = []
    if confirmed:
        first = calendar.nth_trading_day("US", confirmed, -1)
        found += [r for r in late if r[0] >= first][:1]
    if reports:
        found += [r for r in late if r[0] <= reports[0][0]][-1:] or reports[:1]
    if moved_on:
        found += late[-1:]
    if found:
        return Release("released", *min(found))
    return Release("suspected", *results[-1]) if results else None


def release_to_add(stored: Release | None, found: Release | None) -> Release | None:
    """``found`` when it says something new. A release is never taken back."""
    if found is None or stored is None:
        return found
    if stored.level == "released":
        earlier = found.level == "released" and found.day < stored.day
        return found if earlier else None
    return found if (found.level, found.day) != (stored.level, stored.day) else None
