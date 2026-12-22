"""How companies announce: reader for ``references/earnings_practice.yaml``.

A hand-written record of habits: whether a company gives notice of its
results early enough, and which of its filings look like results and are not.
It labels what the earnings calendar shows. It makes or changes no date, no
state and no release, and ``load_events()`` does not read it.

The file is taken whole or refused whole, like the universe: a frozen
``EarningsPractice`` or ``EarningsPracticeError`` with every problem found.
The meaning of each ``first_release`` is written at the top of the file.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from scheduler.earnings_rules import month_end
from scheduler.strict_yaml import (
    OneLineText,
    StrictYamlError,
    a_list_with_items,
    load_mapping,
    read_text,
)
from scheduler.trading_calendar import Market

EARNINGS_PRACTICE_PATH = (
    Path(__file__).resolve().parent.parent / "references" / "earnings_practice.yaml"
)

FirstRelease = Literal[
    "notice_in_time",
    "notice_late",
    "prelim_without_notice",
    "no_notice",
    "mixed",
    "not_measured",
]

PROBLEM_CODES: tuple[str, ...] = (
    "UNREADABLE",
    "NOT_UTF8",
    "YAML_SYNTAX",
    "DUPLICATE_KEY",
    "SCHEMA",
    "TICKER_FORMAT",
    "DUPLICATE_TICKER",
    "COUNT_MISMATCH",
)

_TICKER_FORMS = {
    "KR": re.compile(r"[0-9]{6}"),
    "US": re.compile(r"[A-Z]{1,5}(?:-[A-Z])?"),
}
_Quarters = Annotated[int, Field(strict=True, ge=0, le=40)]


class _Table(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OtherFilings(_Table):
    """Filings soon after the quarter that look like results and are not."""

    within_days_of_quarter_end: Annotated[int, Field(strict=True, ge=1, le=15)]
    note: OneLineText


class PracticeEntry(_Table):
    """The habit of one company."""

    ticker: Annotated[str, Field(strict=True)]
    market: Market
    first_release: FirstRelease
    quarters_observed: Annotated[int, Field(strict=True, ge=1, le=40)]
    quarters_in_time: _Quarters | None = None
    other_filings: OtherFilings | None = None


class EarningsPractice(_Table):
    """A validated practice file."""

    schema_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    as_of: Annotated[date, Field(strict=True)]
    sources: tuple[OneLineText, ...]
    entries: tuple[PracticeEntry, ...]

    _lists = field_validator("sources", "entries", mode="before")(a_list_with_items)

    def entry(self, market: str, ticker: str) -> PracticeEntry | None:
        """The row of a company, or None when the file has none."""
        for row in self.entries:
            if (row.market, row.ticker) == (market, ticker):
                return row
        return None

    def is_known_other_filing(
        self, market: str, ticker: str, period: str, day: date
    ) -> bool:
        """Whether a filing on ``day`` fits the company's habit of other filings."""
        row = self.entry(market, ticker)
        if row is None or row.other_filings is None:
            return False
        days_after = (day - month_end(period)).days
        return 1 <= days_after <= row.other_filings.within_days_of_quarter_end


class EarningsPracticeProblem(NamedTuple):
    """One reason a practice file was refused."""

    code: str
    where: str
    detail: str


class EarningsPracticeError(Exception):
    """The practice file was refused. ``problems`` holds every reason found."""

    def __init__(self, problems: list[EarningsPracticeProblem]):
        self.problems = tuple(problems)
        super().__init__(
            "; ".join(f"{p.code} at {p.where}: {p.detail}" for p in self.problems)
        )


def _count_problem(entry: PracticeEntry) -> str | None:
    """Why the counts do not go with each other or with the name given to them."""
    in_time, observed = entry.quarters_in_time, entry.quarters_observed
    if entry.first_release == "not_measured":
        return None if in_time is None else "a count for a habit not measured"
    if in_time is None:
        return "quarters_in_time is missing"
    if in_time > observed:
        return "more quarters in time than observed"
    if (8 * in_time >= 7 * observed) != (entry.first_release == "notice_in_time"):
        return "notice_in_time means 7 of 8 quarters in time"
    return None


def _cross_problems(practice: EarningsPractice) -> list[EarningsPracticeProblem]:
    problems = []
    first: dict[tuple[str, str], int] = {}
    for index, entry in enumerate(practice.entries):
        known = _TICKER_FORMS[entry.market].fullmatch(entry.ticker)
        label = f" ({entry.market}:{entry.ticker})" if known else ""
        found = []
        if not known:
            found.append(("TICKER_FORMAT", f"not a {entry.market} ticker"))
        earlier = first.setdefault((entry.market, entry.ticker), index)
        if earlier != index:
            found.append(("DUPLICATE_TICKER", f"also entries[{earlier}]"))
        mismatch = _count_problem(entry)
        if mismatch:
            found.append(("COUNT_MISMATCH", mismatch))
        problems += [
            EarningsPracticeProblem(code, f"entries[{index}]{label}", detail)
            for code, detail in found
        ]
    return problems


def parse_practice(text: str) -> EarningsPractice:
    """Validate the text of a practice file. Raises ``EarningsPracticeError`` only."""
    try:
        practice = EarningsPractice.model_validate(load_mapping(text))
    except StrictYamlError as error:
        raise EarningsPracticeError([EarningsPracticeProblem(*error.problem)]) from None
    except ValidationError as error:
        raise EarningsPracticeError(
            [
                EarningsPracticeProblem(
                    "SCHEMA",
                    ".".join(map(str, item["loc"])) or "document",
                    f"{item['type']}: {item['msg']}",
                )
                for item in error.errors()
            ]
        ) from None
    problems = _cross_problems(practice)
    if problems:
        raise EarningsPracticeError(problems)
    return practice


def load_practice(path: Path | None = None) -> EarningsPractice:
    """Read and validate a practice file (default: the repository's)."""
    try:
        text = read_text(EARNINGS_PRACTICE_PATH if path is None else path)
    except StrictYamlError as error:
        raise EarningsPracticeError([EarningsPracticeProblem(*error.problem)]) from None
    return parse_practice(text)
