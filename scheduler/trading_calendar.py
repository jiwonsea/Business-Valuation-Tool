"""Trading calendar for KR and US: reader for ``references/trading_calendar.yaml``.

Answers the date questions of the earnings pipeline: is a day a trading day,
which day is D-10, how many trading days are left, when does the session
close, and until when a seal is valid. D is the local date on which the
results are first made public.

The file is taken whole or refused whole: ``load_trading_calendar()`` returns
a frozen ``TradingCalendar`` or raises ``TradingCalendarError`` carrying the
problems it found. A day outside ``first_day`` to ``last_day`` is refused with
``OutsideCalendarError``, never guessed. Nothing here touches the network, the
clock, the environment or the disk beyond reading the one file it is given;
the caller passes the day it calls today.

File format (``schema_version: 1``)::

    schema_version: 1
    as_of: 2026-12-15         # the day the sources were read
    first_day: 2024-12-01
    last_day: 2027-12-31
    markets:
      KR:                     # KR and US, both required
        sources:
          - "where the days came from"
        years:                # one block for each year of the period, in order
          - year: 2025
            regular: {open: "09:00", close: "15:30"}   # local time, quoted
            closures:         # weekdays without trading, in order
              - {date: 2025-01-01, name: "New Year's Day"}
              - {date: 2025-12-31, name: "year end", filings_accepted: true}
            special_hours:    # optional: trading days with other hours
              - {date: 2025-01-02, open: "10:00", close: "15:30", name: "..."}

Only the regular session is described. A block for every year is required
because a year without closures would turn its holidays into trading days.
``filings_accepted`` marks the KR year-end closure, a working day on which DART
takes filings; no other row may carry it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, get_args
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
)

from scheduler.strict_yaml import (
    OneLineText,
    StrictYamlError,
    a_list_with_items,
    load_mapping,
    read_text,
)

TRADING_CALENDAR_PATH = (
    Path(__file__).resolve().parent.parent / "references" / "trading_calendar.yaml"
)

Market = Literal["KR", "US"]
Timing = Literal["after_close", "before_open", "during_session", "unknown"]

MARKETS: tuple[str, ...] = get_args(Market)
TIMINGS: tuple[str, ...] = get_args(Timing)

KST = ZoneInfo("Asia/Seoul")
_ZONES = {"KR": KST, "US": ZoneInfo("America/New_York")}

PROBLEM_CODES: tuple[str, ...] = (
    "UNREADABLE",
    "NOT_UTF8",
    "YAML_SYNTAX",
    "DUPLICATE_KEY",
    "SCHEMA",
    "PERIOD",
    "YEAR_COVERAGE",
    "DATE_OUTSIDE",
    "DATE_ORDER",
    "WEEKEND_DATE",
    "CLOSED_AND_OPEN",
    "HOURS_ORDER",
    "HOURS_NOT_SPECIAL",
    "FILINGS_MISPLACED",
)

_Day = Annotated[date, Field(strict=True)]
_Clock = Annotated[
    str, Field(strict=True, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
]


class OutsideCalendarError(ValueError):
    """The answer needs a day the calendar does not cover."""


class Session(NamedTuple):
    """The regular session of one trading day, in local time and in KST."""

    day: date
    opens_at: datetime
    closes_at: datetime
    opens_at_kst: datetime
    closes_at_kst: datetime


class _Table(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Hours(_Table):
    """Opening and closing time of the regular session, local time."""

    open: _Clock
    close: _Clock


class Closure(_Table):
    """A weekday without trading."""

    date: _Day
    name: OneLineText
    filings_accepted: StrictBool = False


class SpecialHours(Hours):
    """A trading day whose hours are not the year's regular ones."""

    date: _Day
    name: OneLineText


class YearTable(_Table):
    """One market's closures and hours in one calendar year."""

    # The bounds keep date arithmetic in range and a huge number out of messages.
    year: Annotated[int, Field(strict=True, ge=2000, le=2999)]
    regular: Hours
    closures: tuple[Closure, ...]
    special_hours: tuple[SpecialHours, ...] = ()

    _lists = field_validator("closures", "special_hours", mode="before")(
        a_list_with_items
    )


class MarketTable(_Table):
    """One market's sources and years."""

    sources: tuple[OneLineText, ...]
    years: tuple[YearTable, ...]

    _lists = field_validator("sources", "years", mode="before")(a_list_with_items)


class Markets(_Table):
    """Both markets; neither can be left out."""

    KR: MarketTable
    US: MarketTable


class TradingCalendar(_Table):
    """A validated calendar file and the date questions it answers.

    ``market`` is "KR" or "US". A day is a ``date``; a ``datetime`` is refused,
    because it never equals the ``date`` of the same day and a closure would
    pass for a trading day.
    """

    schema_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    as_of: _Day
    first_day: _Day
    last_day: _Day
    markets: Markets

    def _block(self, market: Market, day: date) -> YearTable:
        """The year table that covers the day. Every question passes here."""
        if market not in MARKETS:
            raise ValueError(f"unknown market {market!r}")
        if type(day) is not date:
            raise TypeError(f"a date is required, not {type(day).__name__}")
        if not self.first_day <= day <= self.last_day:
            raise OutsideCalendarError(
                f"{day} is outside the calendar ({self.first_day} to {self.last_day})"
            )
        return getattr(self.markets, market).years[day.year - self.first_day.year]

    def is_trading_day(self, market: Market, day: date) -> bool:
        """True on a weekday that is not a closure."""
        block = self._block(market, day)
        return day.weekday() < 5 and all(row.date != day for row in block.closures)

    def nth_trading_day(self, market: Market, day: date, n: int) -> date:
        """The n-th trading day after ``day``, or before it when n is negative.

        ``day`` itself is not counted and need not be a trading day. With D as
        ``day``, D-10 is n=-10 and the first trading day after D is n=1.
        """
        if type(n) is not int:
            raise TypeError(f"n must be an int, not {type(n).__name__}")
        if n == 0:
            raise ValueError("n must not be 0")
        self._block(market, day)
        step = timedelta(days=1 if n > 0 else -1)
        missing = abs(n)
        while missing:
            day += step
            if self.is_trading_day(market, day):
                missing -= 1
        return day

    def trading_days_left(self, market: Market, day: date, until: date) -> int:
        """Trading days t with ``day <= t < until``: n when ``day`` is D-n.

        On a day without trading the answer is that of the next trading day.
        For n >= 1, ``trading_days_left(m, day, D) >= n`` says the same as
        ``day <= nth_trading_day(m, D, -n)``.
        """
        self._block(market, day)
        self._block(market, until)
        if day > until:
            raise ValueError(f"{day} is after {until}")
        return sum(
            self.is_trading_day(market, day + timedelta(days=offset))
            for offset in range((until - day).days)
        )

    def session(self, market: Market, day: date) -> Session:
        """Opening and closing time of a trading day."""
        if not self.is_trading_day(market, day):
            raise ValueError(f"{day} is not a {market} trading day")
        block = self._block(market, day)
        hours = next(
            (row for row in block.special_hours if row.date == day), block.regular
        )
        opens_at, closes_at = (
            datetime.combine(day, time.fromisoformat(clock), tzinfo=_ZONES[market])
            for clock in (hours.open, hours.close)
        )
        return Session(
            day,
            opens_at,
            closes_at,
            opens_at.astimezone(KST),
            closes_at.astimezone(KST),
        )

    def seal_deadline(
        self, market: Market, announcement_day: date, timing: Timing
    ) -> Session:
        """The last regular session before the results are made public.

        A seal is valid until its ``closes_at``. Only results that come out
        after the close leave D's own session before them; for any other
        timing, unknown included, it is the last trading day before D.
        """
        if timing not in TIMINGS:
            raise ValueError(f"unknown timing {timing!r}")
        if timing == "after_close" and self.is_trading_day(market, announcement_day):
            return self.session(market, announcement_day)
        return self.session(market, self.nth_trading_day(market, announcement_day, -1))

    def filings_accepted(self, market: Market, day: date) -> bool:
        """Whether DART takes filings on the day. KR only: US is not recorded."""
        block = self._block(market, day)
        if market != "KR":
            raise ValueError(f"filing days are not recorded for {market}")
        if self.is_trading_day(market, day):
            return True
        return any(row.date == day and row.filings_accepted for row in block.closures)

    def content_hash(self) -> str:
        """sha256 of the validated content, the same on every platform.

        Comments, spacing, quoting, line endings and key order do not enter;
        every validated value does, names and sources included. A field left
        at its default is the same as a field left out.
        """
        payload = self.model_dump(mode="json", exclude_defaults=True)
        text = json.dumps(
            payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(text.encode("ascii")).hexdigest()


class TradingCalendarProblem(NamedTuple):
    """One reason a calendar file was refused."""

    code: str
    where: str
    detail: str


class TradingCalendarError(Exception):
    """The calendar file was refused. ``problems`` holds the reasons found."""

    def __init__(self, problems: list[TradingCalendarProblem]):
        self.problems: tuple[TradingCalendarProblem, ...] = tuple(problems)
        super().__init__(
            "; ".join(f"{p.code} at {p.where}: {p.detail}" for p in self.problems)
        )


def _place(loc: tuple) -> str:
    """``markets.KR.years[1].closures[3].date`` for a pydantic error location."""
    place = ""
    for part in loc:
        if isinstance(part, int):
            place += f"[{part}]"
        else:
            place += f".{part}" if place else str(part)
    return place or "document"


def _last_weekday_of(year: int) -> date:
    """The day KRX closes for the year end: 31 December, or the Friday before it."""
    day = date(year, 12, 31)
    return day - timedelta(days=max(0, day.weekday() - 4))


def _cross_problems(calendar: TradingCalendar) -> list[TradingCalendarProblem]:
    """Rules that span fields or rows. Every violation is reported.

    With the period itself upside down, the two rules that need it
    (YEAR_COVERAGE, DATE_OUTSIDE) are left out.
    """
    problems: list[TradingCalendarProblem] = []

    def add(code: str, where: str, detail: str) -> None:
        problems.append(TradingCalendarProblem(code, where, detail))

    first, last = calendar.first_day, calendar.last_day
    period_is_sound = first <= last
    if not period_is_sound:
        add("PERIOD", "last_day", f"{last} is before first_day {first}")

    for market in MARKETS:
        years = getattr(calendar.markets, market).years
        if period_is_sound and [block.year for block in years] != list(
            range(first.year, last.year + 1)
        ):
            add(
                "YEAR_COVERAGE",
                f"markets.{market}.years",
                f"one block for each year from {first.year} to {last.year}, in order",
            )
        for index, block in enumerate(years):
            place = f"markets.{market}.years[{index}]"
            regular = block.regular
            if regular.open >= regular.close:
                add("HOURS_ORDER", f"{place}.regular", "open is not before close")
            closed = {row.date for row in block.closures}
            for name in ("closures", "special_hours"):
                previous = None
                for position, row in enumerate(getattr(block, name)):
                    where, day = f"{place}.{name}[{position}]", row.date
                    if period_is_sound and not (
                        day.year == block.year and first <= day <= last
                    ):
                        add(
                            "DATE_OUTSIDE",
                            where,
                            f"{day} is not in {block.year} or not in the period",
                        )
                    if previous is not None and day <= previous:
                        add("DATE_ORDER", where, f"{day} is not after {previous}")
                    previous = day
                    if day.weekday() >= 5:
                        add("WEEKEND_DATE", where, f"{day} is a weekend day")

                    if isinstance(row, Closure):
                        if row.filings_accepted and (
                            market != "KR" or day != _last_weekday_of(day.year)
                        ):
                            add(
                                "FILINGS_MISPLACED",
                                where,
                                "filings_accepted is for the KR year-end closure only",
                            )
                        continue
                    if day in closed:
                        add("CLOSED_AND_OPEN", where, f"{day} is also a closure")
                    if row.open >= row.close:
                        add("HOURS_ORDER", where, "open is not before close")
                    if (row.open, row.close) == (regular.open, regular.close):
                        add("HOURS_NOT_SPECIAL", where, "the same hours as regular")
    return problems


def parse_trading_calendar(text: str) -> TradingCalendar:
    """Validate the text of a calendar file.

    Raises ``TradingCalendarError``, nothing else.
    """
    try:
        raw = load_mapping(text)
    except StrictYamlError as error:
        raise TradingCalendarError([TradingCalendarProblem(*error.problem)]) from None
    try:
        calendar = TradingCalendar.model_validate(raw)
    except ValidationError as error:
        raise TradingCalendarError(
            [
                TradingCalendarProblem(
                    "SCHEMA", _place(item["loc"]), f"{item['type']}: {item['msg']}"
                )
                for item in error.errors()
            ]
        ) from None
    problems = _cross_problems(calendar)
    if problems:
        raise TradingCalendarError(problems)
    return calendar


def load_trading_calendar(path: Path | None = None) -> TradingCalendar:
    """Read and validate a calendar file (default: the repository's).

    Raises ``TradingCalendarError``, nothing else.
    """
    try:
        text = read_text(TRADING_CALENDAR_PATH if path is None else path)
    except StrictYamlError as error:
        raise TradingCalendarError([TradingCalendarProblem(*error.problem)]) from None
    return parse_trading_calendar(text)
