"""The earnings calendar: one round of collecting, its store, and the command.

For every company of ``references/universe.yaml``: when are the next results,
who says so, is the day confirmed, since when do we know, and are they out.
Judging is in ``earnings_rules.py``, calling in ``pipeline/earnings_sources.py``.

Rules kept here (policy K-1C-3, sections 5 and 6):

* A failed question is a failed check, never "no schedule". Each round asks two
  questions per company, ``schedule`` and ``release``, and keeps one check row
  for the first and one per quarter judged for the second. A failed check
  changes nothing else.
* The store only grows. Revisions are numbered per company and quarter and one
  is added only when the answer changed. A release is never taken back.
* An estimated US day is not part of an event. It stands in the revisions as
  ``reference_day`` and nowhere else.
* One writer, refused instead of waited for. A file that is not ours, damaged
  or of another version is refused and left as it is.
* Only codes, numbers, days and shape-checked identifiers are stored.

``python -m scheduler.earnings_calendar`` runs one round and prints the
calendar; ``--show`` only prints. Exit codes: 0 all checks succeeded, 3 not
started (no outside call was made), 4 finished with failed checks.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from pipeline.earnings_sources import (
    CallBudget,
    DartSource,
    SecSource,
    SourceError,
    YahooSource,
    read_dart_key,
)
from scheduler import earnings_rules as rules
from scheduler.earnings_practice import (
    EarningsPractice,
    EarningsPracticeError,
    load_practice,
)
from scheduler.earnings_rules import Notice, Release, Schedule
from scheduler.trading_calendar import (
    KST,
    OutsideCalendarError,
    TradingCalendar,
    TradingCalendarError,
    load_trading_calendar,
)
from scheduler.universe import Universe, UniverseEntry, UniverseError, load_universe

_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = _ROOT / "runs" / "earnings.db"
DEFAULT_ENV_PATH = _ROOT / ".env"
APPLICATION_ID = 0x4B314333  # "K1C3" marks the file as ours
SCHEMA_VERSION = 1  # raise it with any change to _SCHEMA: old files are refused

ZONES = {"KR": KST, "US": rules.NEW_YORK}
KR_WINDOW_DAYS = 100
YAHOO_REF = "yahoo:calendarEvents"
OK = "ok"


# ── What readers get ─────────────────────────────────────────────────────────


class Check(NamedTuple):
    """The last successful check, and how many failed since."""

    last_ok: datetime | None
    failures: int


class EarningsEvent(NamedTuple):
    """One quarter of one company, as known now.

    ``state``: scheduled, unconfirmed, conflict, none (the source answered and
    has no day) or not_recorded (only a release is known). ``day`` is set for
    scheduled alone; there is no field for an estimated day.
    """

    market: str
    ticker: str
    period: str
    state: str
    day: date | None
    timing: str
    revision: int
    source_ref: str | None
    source_day: date | None
    first_seen: datetime | None
    release: str | None
    release_day: date | None
    release_ref: str | None
    release_first_seen: datetime | None
    schedule_check: Check
    release_check: Check


class Revision(NamedTuple):
    """One recorded change of a quarter's schedule."""

    market: str
    ticker: str
    period: str
    revision: int
    state: str
    day: date | None
    timing: str
    reference_day: date | None
    call_day: date | None
    source_ref: str | None
    source_day: date | None
    first_seen: datetime


class EarningsStoreError(Exception):
    """The store was refused. The text is fixed per code and names no path."""

    _TEXTS = {
        "STORE_BUSY": "another process is writing to the earnings calendar",
        "STORE_MISSING": "there is no earnings calendar yet",
        "STORE_ALIASED": "the file has a second name; left as it is",
        "STORE_FOREIGN": "the file is not an earnings calendar; left as it is",
        "STORE_VERSION": "the file has another schema version; left as it is",
        "STORE_DAMAGED": "the file is damaged; left as it is",
        "STORE_UNAVAILABLE": "the file cannot be opened, read or created",
    }

    def __init__(self, code: str):
        super().__init__(f"{code}: {self._TEXTS[code]}")
        self.code = code


# ── The file ─────────────────────────────────────────────────────────────────

_N = "[0-9]"
_DAY = "[12][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]"
_PERIOD = "[12][0-9][0-9][0-9]-[01][0-9]"
_HASH = "[0-9a-f]" * 64
_REFS = (_N * 14, "-".join((_N * 10, _N * 2, _N * 6)), YAHOO_REF)


def _text(column: str, shape: str) -> str:
    """A required text column of a fixed shape (a GLOB pattern)."""
    return f"{column} TEXT NOT NULL CHECK ({column} GLOB '{shape}')"


def _maybe(column: str, shape: str) -> str:
    return f"{column} TEXT CHECK ({column} GLOB '{shape}')"  # NULL passes a CHECK


def _stamped(column: str) -> str:
    clock = f"{_DAY}T[0-2][0-9]:[0-5][0-9]:[0-5][0-9]"
    return (
        f"{_text(column, clock + '+00:00')}, {_text(column + '_kst', clock + '+09:00')}"
    )


def _code(column: str) -> str:
    """A code from the program: capitals and underscores, or ``ok``."""
    return (
        f"{column} TEXT NOT NULL CHECK ({column} = 'ok' OR "
        f"({column} NOT GLOB '*[^A-Z_]*' AND length({column}) BETWEEN 1 AND 24))"
    )


def _ref(column: str) -> str:
    return " OR ".join(f"{column} GLOB '{shape}'" for shape in _REFS)


_RUN = "run_id INTEGER NOT NULL REFERENCES runs (run_id)"
_TICKER = (
    "ticker TEXT NOT NULL CHECK "
    "(ticker NOT GLOB '*[^0-9A-Z-]*' AND length(ticker) BETWEEN 1 AND 12)"
)
_COMPANY = f"market TEXT NOT NULL CHECK (market IN ('KR', 'US')), {_TICKER}"
_TABLES = {
    "runs": f"""
        run_id INTEGER PRIMARY KEY, {_stamped("started_at")},
        rules_version INTEGER NOT NULL,
        {_text("universe_hash", _HASH)}, {_text("calendar_hash", _HASH)}""",
    "run_ends": f"""
        run_id INTEGER PRIMARY KEY REFERENCES runs (run_id), {_stamped("ended_at")},
        dart_calls INTEGER NOT NULL, sec_calls INTEGER NOT NULL,
        yahoo_calls INTEGER NOT NULL, failed_checks INTEGER NOT NULL""",
    # Stored by question and then by run, so that the last answer is read without
    # walking through the history. ``period`` is the quarter a release check
    # judged; '' for a schedule, and when the quarters were not known.
    "checks": f"""
        {_RUN}, {_COMPANY},
        kind TEXT NOT NULL CHECK (kind IN ('schedule', 'release')),
        period TEXT NOT NULL CHECK (period = '' OR period GLOB '{_PERIOD}'),
        {_code("result")}, status INTEGER, {_stamped("checked_at")},
        PRIMARY KEY (market, ticker, kind, period, run_id)""",
    "notices": f"""
        {_text("rcept_no", _N * 14)}, rules_version INTEGER NOT NULL, {_TICKER},
        kind TEXT NOT NULL CHECK (kind IN ('IR', 'RESULTS')),
        {_text("filed", _DAY)}, {_code("verdict")}, {_maybe("period", _PERIOD)},
        {_maybe("day", _DAY)}, {_maybe("call_time", "[0-9][0-9]:[0-9][0-9]")},
        {_maybe("corrects", _DAY)}, {_stamped("first_seen")},
        PRIMARY KEY (rcept_no, rules_version)""",
    # KR has no timing: the close moves on the exam day in November, and a
    # notice gives the time of the call, not of the filing.
    "revisions": f"""
        {_RUN}, {_COMPANY}, {_text("period", _PERIOD)}, revision INTEGER NOT NULL,
        state TEXT NOT NULL CHECK
            (state IN ('scheduled', 'unconfirmed', 'conflict', 'none')),
        {_maybe("day", _DAY)},
        timing TEXT NOT NULL CHECK (timing = 'unknown' OR
            (timing IN ('before_open', 'during_session', 'after_close')
             AND market = 'US' AND state = 'scheduled')),
        {_maybe("reference_day", _DAY)}, {_maybe("call_day", _DAY)},
        source_ref TEXT CHECK ({_ref("source_ref")}), {_maybe("source_day", _DAY)},
        {_stamped("first_seen")},
        PRIMARY KEY (market, ticker, period, revision),
        CHECK ((day IS NOT NULL) = (state = 'scheduled')),
        CHECK ((reference_day IS NOT NULL) = (state IN ('unconfirmed', 'conflict'))),
        CHECK ((call_day IS NOT NULL) = (state = 'conflict'))""",
    "releases": f"""
        release_id INTEGER PRIMARY KEY, {_RUN}, {_COMPANY},
        {_text("period", _PERIOD)},
        level TEXT NOT NULL CHECK (level IN ('released', 'suspected')),
        {_text("day", _DAY)}, ref TEXT NOT NULL CHECK ({_ref("ref")}),
        {_stamped("first_seen")}""",
}
_SCHEMA = [
    f"CREATE TABLE {name} ({columns})" + (" WITHOUT ROWID" if name == "checks" else "")
    for name, columns in _TABLES.items()
] + [
    f"CREATE TRIGGER {name}_no_{action} BEFORE {action} ON {name} "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END"
    for name in _TABLES
    for action in ("UPDATE", "DELETE")
]


@contextlib.contextmanager
def _refusing() -> Iterator[None]:
    """Turns every failure to open or read the file into its code."""
    try:
        yield
        return
    except FileNotFoundError:
        code = "STORE_MISSING"
    except (OSError, sqlite3.OperationalError):
        code = "STORE_UNAVAILABLE"
    except sqlite3.DatabaseError:
        code = "STORE_DAMAGED"
    raise EarningsStoreError(code)


def _real(path: Path | None) -> Path:
    """The file itself: every name that leads to it finds the same lock."""
    return Path(os.path.realpath(DEFAULT_DB_PATH if path is None else path))


def _check_header(path: Path) -> None:
    """Whose file is it? Asked without SQLite, which may write when it opens."""
    with open(path, "rb") as file:
        head = file.read(100)
    ours = head.startswith(b"SQLite format 3\0") and len(head) == 100
    if not ours or head[68:72] != APPLICATION_ID.to_bytes(4, "big"):
        raise EarningsStoreError("STORE_FOREIGN")
    if head[60:64] != SCHEMA_VERSION.to_bytes(4, "big"):
        raise EarningsStoreError("STORE_VERSION")
    if head[18:20] != b"\x01\x01":  # not our journal: reading would leave files
        raise EarningsStoreError("STORE_DAMAGED")


def _connect(path: Path, mode: str) -> sqlite3.Connection:
    con = sqlite3.connect(
        f"{path.as_uri()}?mode={mode}", uri=True, isolation_level=None, timeout=5.0
    )
    con.row_factory = sqlite3.Row
    return con


def _build(con: sqlite3.Connection) -> None:
    con.execute("BEGIN")
    for statement in _SCHEMA:
        con.execute(statement)
    con.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    con.execute("COMMIT")


def _structure(con: sqlite3.Connection) -> list[tuple]:
    """Every table and trigger as written, without SQLite's own objects."""
    rows = con.execute("SELECT name, sql FROM sqlite_master").fetchall()
    return sorted(tuple(row) for row in rows if not row[0].startswith("sqlite_"))


def _remove(path: str | Path) -> None:
    """Windows refuses while a scanner has the file open; that passes."""
    for _ in range(20):
        with contextlib.suppress(PermissionError):
            os.unlink(path)
            return
        time.sleep(0.2)
    os.unlink(path)


def _create(path: Path) -> None:
    """Finish the file under a name of its own, then name it; never over a file."""
    if os.path.lexists(f"{path}-journal"):
        # SQLite would play somebody's leftover journal into the new file.
        raise EarningsStoreError("STORE_DAMAGED")
    handle, scratch = tempfile.mkstemp(".new", f"{path.name}.creating-", path.parent)
    os.close(handle)
    try:
        with contextlib.closing(sqlite3.connect(scratch, isolation_level=None)) as con:
            _build(con)
        os.link(scratch, path)  # fails when the name is taken
    finally:
        _remove(scratch)


def _drop_scratch_names(path: Path) -> None:
    """The second name a creation leaves when it is killed before tidying up.

    Only a name that is this very file, so nothing that is stored goes with it.
    """
    for beside in path.parent.glob(f"{glob.escape(path.name)}.creating-*.new"):
        if os.path.samestat(os.lstat(beside), os.stat(path)):
            _remove(beside)


def _insert(con: sqlite3.Connection, table: str, **values) -> None:
    cells = [v.isoformat() if isinstance(v, date) else v for v in values.values()]
    marks = ", ".join("?" * len(cells))
    con.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", cells)


def _stamps(column: str, moment: datetime) -> dict[str, str]:
    return {
        column: moment.astimezone(timezone.utc).isoformat(timespec="seconds"),
        f"{column}_kst": moment.astimezone(KST).isoformat(timespec="seconds"),
    }


def _date(text: str | None) -> date | None:
    return None if text is None else date.fromisoformat(text)


def _rows(con: sqlite3.Connection, table: str, entry=None) -> list[sqlite3.Row]:
    """The rows of a table, oldest first; of one company when given."""
    where, args = "", ()
    if entry is not None:
        where, args = " WHERE market = ? AND ticker = ?", (entry.market, entry.ticker)
    return con.execute(f"SELECT * FROM {table}{where} ORDER BY rowid", args).fetchall()


def _revision(row: sqlite3.Row) -> Revision:
    values = {name: row[name] for name in Revision._fields}
    for name in ("day", "reference_day", "call_day", "source_day"):
        values[name] = _date(row[name])
    values["first_seen"] = datetime.fromisoformat(row["first_seen"])
    return Revision(**values)


# ── The writer ───────────────────────────────────────────────────────────────


@dataclass
class _Known:
    """What the store holds about one company."""

    schedules: dict[str, Schedule] = field(default_factory=dict)
    revisions: dict[str, int] = field(default_factory=dict)
    last_days: dict[str, date] = field(default_factory=dict)  # of any state
    releases: dict[str, Release] = field(default_factory=dict)
    notices: list[Notice] = field(default_factory=list)


@dataclass
class _Found:
    """What one round learned about one company, and how its checks went."""

    known: _Known
    today: date
    schedule: tuple[str, int | None] = (OK, None)
    release: tuple[str, int | None] = (OK, None)
    judged: tuple[str, ...] = ()  # the quarters the release check is about
    notices: list[Notice] = field(default_factory=list)
    revisions: list[tuple] = field(default_factory=list)  # as record() adds them
    releases: list[tuple[str, Release]] = field(default_factory=list)

    def fail_rest(self, code: str) -> None:
        """Fail the checks that have not failed with a code of their own."""
        if self.schedule[0] == OK:
            self.schedule = (code, None)
        if self.release[0] == OK:
            self.release = (code, None)

    def add_release(self, period: str, found: Release | None) -> None:
        new = rules.release_to_add(self.known.releases.get(period), found)
        if new:
            self.releases.append((period, new))

    def release_days(self) -> dict[str, date]:
        """Quarters known to be out, this round included, with their days."""
        latest = {**self.known.releases, **dict(self.releases)}
        return {p: r.day for p, r in latest.items() if r.level == "released"}

    def record(self, period: str, reply: Schedule | None, ref=None, day=None) -> None:
        """Keep the reply as a revision when it changes the quarter's schedule."""
        stored = self.known.schedules.get(period)
        after = rules.applied(stored, reply, self.today)
        if after != stored:
            self.revisions.append((period, after, ref, day))


class EarningsStore:
    """The one writer of the earnings calendar. Close it, or use ``with``."""

    def __init__(self, path: Path | None = None):
        self._con: sqlite3.Connection | None = None
        self._lock = None
        try:
            with _refusing():
                self._open(_real(path))
        except BaseException:
            self.close()
            raise

    def _open(self, path: Path) -> None:
        import portalocker  # here: its import writes to the temp folder

        path.parent.mkdir(parents=True, exist_ok=True)
        lock = portalocker.Lock(
            f"{path}.writer.lock", mode="ab", timeout=0, fail_when_locked=True
        )
        try:
            lock.acquire()
        except portalocker.LockException:
            raise EarningsStoreError("STORE_BUSY") from None
        self._lock = lock
        if not os.path.lexists(path):
            _create(path)
        _check_header(path)
        if os.stat(path).st_nlink > 1:
            _drop_scratch_names(path)
        if os.stat(path).st_nlink > 1:
            raise EarningsStoreError("STORE_ALIASED")
        # Ours: SQLite may now undo what a killed writer left half done.
        self._con = con = _connect(path, "rw")
        sound = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        with contextlib.closing(sqlite3.connect(":memory:")) as model:
            _build(model)
            if not sound or _structure(con) != _structure(model):
                raise EarningsStoreError("STORE_DAMAGED")
        con.execute("PRAGMA synchronous = FULL")
        con.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
        if self._lock is not None:
            self._lock.release()
        self._con = self._lock = None

    def __enter__(self) -> EarningsStore:
        return self

    def __exit__(self, *_exception) -> None:
        self.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._con.execute("BEGIN IMMEDIATE")
        try:
            yield self._con
        except BaseException:
            self._con.execute("ROLLBACK")
            raise
        self._con.execute("COMMIT")

    def start_run(self, now: datetime, universe_hash: str, calendar_hash: str) -> int:
        with self._transaction() as con:
            _insert(
                con,
                "runs",
                **_stamps("started_at", now),
                rules_version=rules.RULES_VERSION,
                universe_hash=universe_hash,
                calendar_hash=calendar_hash,
            )
            return con.execute("SELECT last_insert_rowid()").fetchone()[0]

    def end_run(self, run_id: int, now: datetime, sent: dict, failed: int) -> None:
        calls = {f"{name.lower()}_calls": count for name, count in sent.items()}
        values = {"run_id": run_id, **_stamps("ended_at", now), **calls}
        with self._transaction() as con:
            _insert(con, "run_ends", **values, failed_checks=failed)

    def known(self, entry: UniverseEntry) -> _Known:
        known = _Known()
        for row in map(_revision, _rows(self._con, "revisions", entry)):
            known.schedules[row.period] = Schedule(
                *(getattr(row, name) for name in Schedule._fields)
            )
            known.revisions[row.period] = row.revision
            if row.day or row.reference_day:
                known.last_days[row.period] = row.day or row.reference_day
        for row in _rows(self._con, "releases", entry):
            release = Release(row["level"], _date(row["day"]), row["ref"])
            known.releases[row["period"]] = release
        if entry.market == "KR":
            for row in self._con.execute(
                "SELECT * FROM notices WHERE ticker = ? AND rules_version = ?",
                (entry.ticker, rules.RULES_VERSION),
            ):
                values = {name: row[name] for name in Notice._fields}
                for name in ("filed", "day", "corrects"):
                    values[name] = _date(row[name])
                known.notices.append(Notice(**values))
        return known

    def save(
        self, run_id: int, entry: UniverseEntry, found: _Found, now: datetime
    ) -> None:
        """Everything one round learned about a company, or nothing of it."""
        seen = _stamps("first_seen", now)
        company = {"run_id": run_id, "market": entry.market, "ticker": entry.ticker}
        with self._transaction() as con:
            checks = [("schedule", "", *found.schedule)]
            checks += [("release", p, *found.release) for p in found.judged or ("",)]
            for kind, period, result, status in checks:
                _insert(
                    con,
                    "checks",
                    **company,
                    kind=kind,
                    period=period,
                    result=result,
                    status=status,
                    **_stamps("checked_at", now),
                )
            for notice in found.notices:
                _insert(
                    con,
                    "notices",
                    rules_version=rules.RULES_VERSION,
                    ticker=entry.ticker,
                    **notice._asdict(),
                    **seen,
                )
            for period, release in found.releases:
                values = {"period": period, **release._asdict()}
                _insert(con, "releases", **company, **values, **seen)
            for period, schedule, ref, source_day in found.revisions:
                _insert(
                    con,
                    "revisions",
                    **company,
                    period=period,
                    revision=found.known.revisions.get(period, 0) + 1,
                    **schedule._asdict(),
                    source_ref=ref,
                    source_day=source_day,
                    **seen,
                )


# ── One round ────────────────────────────────────────────────────────────────


class Sources(NamedTuple):
    """The three sources of a round and the budget they share."""

    dart: DartSource
    sec: SecSource
    yahoo: YahooSource
    budget: CallBudget


def _failure(error: SourceError) -> tuple[str, int | None]:
    return error.code, error.status


def _judge_kr(
    entry: UniverseEntry, found: _Found, sources: Sources, calendar: TradingCalendar
) -> None:
    today, corp_code = found.today, entry.dart_corp_code
    ended = rules.period_of(today, 0, 1)
    first = today - timedelta(days=KR_WINDOW_DAYS)
    # A quarter the lists do not cover from its first day is not judged: the
    # first filing in sight could be the second one.
    found.judged = tuple(
        period
        for period in (rules.shift(ended, -1), ended)
        if first <= rules.month_end(period) + timedelta(days=1)
    )
    if corp_code is None:
        found.fail_rest("UNKNOWN_TICKER")
        return
    try:
        special = sources.dart.filings(corp_code, "I", first, today)
    except SourceError as error:
        found.schedule = found.release = _failure(error)
        return
    try:
        periodic = sources.dart.filings(corp_code, "A", first, today)
    except SourceError as error:
        found.release = _failure(error)
    else:
        for period in found.judged:
            found.add_release(period, rules.kr_release(special, periodic, period))

    released = found.release_days()
    # What was filed up to the last results is about a quarter that is out.
    cut = max(released.values(), default=date.min)
    stored = {notice.rcept_no for notice in found.known.notices}
    for rcept_no, filed, title in special:
        kind = rules.notice_kind(title)
        if kind is None or filed <= cut or rcept_no in stored:
            continue
        try:
            text = sources.dart.document_text(rcept_no)
        except SourceError as error:
            found.schedule = _failure(error)
        else:
            found.notices.append(rules.read_notice(rcept_no, filed, kind, text))
    if found.schedule[0] != OK:
        return

    # Cut first: a correction must find the same notices whether or not an
    # earlier round had read those of the quarter that is out.
    read = [*found.known.notices, *found.notices]
    alive = rules.live_notices(notice for notice in read if notice.filed > cut)
    if any(n.verdict == "UNREADABLE" and n.filed >= first for n in alive):
        found.schedule = ("NOTICE_UNREADABLE", None)
        return
    dated = {
        period: rules.choose_notice(alive, period, today)
        for period in sorted({notice.period for notice in alive if notice.counts})
        if period >= ended and period not in released
    }
    try:
        for notice in dated.values():
            calendar.is_trading_day("KR", notice.day)  # refuses a day it lacks
    except OutsideCalendarError:
        found.schedule = ("OUTSIDE_CALENDAR", None)
        return
    for period, notice in dated.items():
        schedule = Schedule("scheduled", notice.day, "unknown", None, None)
        found.record(period, schedule, notice.rcept_no, notice.filed)
    awaited = rules.shift(ended, 1) if ended in released else ended
    if found.release[0] == OK and awaited not in dated:
        found.record(awaited, rules.NO_DATE)
    elif not dated:
        found.schedule = ("PERIOD_UNKNOWN", None)


def _judge_us(
    entry: UniverseEntry, found: _Found, sources: Sources, calendar: TradingCalendar
) -> None:
    filings, cycle, answer = (), None, None
    try:
        filings = sources.sec.filings(entry.ticker)
        if not rules.us_filings_fit(filings, found.today):
            raise SourceError("SEC", "BAD_REPLY")
        cycle = rules.us_cycle(filings)
    except SourceError as error:
        found.release = _failure(error)
    except ValueError:
        found.release = ("PERIOD_UNKNOWN", None)
    try:
        answer = sources.yahoo.calendar(entry.ticker)
    except SourceError as error:
        found.schedule = _failure(error)
    if cycle is None:
        periods = {*found.known.schedules, *found.known.releases}
        if not periods:
            found.fail_rest("PERIOD_UNKNOWN")
            return
        cycle = int(max(periods)[5:]) % 3
    try:
        _judge_us_quarters(found, filings, answer, cycle, calendar)
    except OutsideCalendarError:
        found.releases.clear()
        found.fail_rest("OUTSIDE_CALENDAR")


def _judge_us_quarters(found: _Found, filings, answer, cycle: int, calendar) -> None:
    today, known = found.today, found.known
    ended = rules.period_of(today, cycle, 1)
    found.judged = (rules.shift(ended, -1), ended)
    out_already = found.release_days()
    reply = about = None  # what Yahoo says, and the quarter its day belongs to
    if answer is not None:
        if answer.days:
            day = rules.new_york_day(min(answer.days))
            about = rules.period_of(day, cycle, rules.RESULTS_MIN_DAYS)
        # A day of a quarter that is over changes nothing and is not looked up.
        if about is None or (about >= ended and about not in out_already):
            reply = rules.read_reply(*answer, today, calendar)

    if found.release[0] == OK:
        for period in found.judged:
            # The confirmed day is the one that stands once the reply is applied.
            concerned = period == ended and period not in out_already
            concerned = concerned and about in (None, period)
            stored = known.schedules.get(period)
            after = rules.applied(stored, reply if concerned else None, today)
            last_day = known.last_days.get(period)
            moved_on = (
                about is not None
                and about > period
                and (last_day is None or last_day < today)
            )
            confirmed = after.day if after else None
            found.add_release(
                period,
                rules.us_release(filings, period, cycle, confirmed, moved_on, calendar),
            )
    if answer is None:
        return
    released = found.release_days()
    awaited = rules.shift(ended, 1) if ended in released else ended
    target = about or awaited
    if about is None and found.release[0] != OK:
        found.schedule = ("PERIOD_UNKNOWN", None)
    elif target not in released:
        found.record(target, reply, YAHOO_REF)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def run_round(
    path: Path | None,
    universe: Universe,
    calendar: TradingCalendar,
    sources: Sources,
    now: Callable[[], datetime] = _utc_now,
) -> int:
    """Ask about every company once; the number of checks that failed.

    Each company is saved by itself: a round that dies keeps those it finished
    and has no ``run_ends`` row. ``EarningsStoreError`` means nothing started.
    """
    with EarningsStore(path) as store:
        hashes = universe.content_hash(), calendar.content_hash()
        run_id = store.start_run(now(), *hashes)
        failed = 0
        for entry in universe.entries:
            today = now().astimezone(ZONES[entry.market]).date()
            found = _Found(store.known(entry), today)
            judge = _judge_kr if entry.market == "KR" else _judge_us
            judge(entry, found, sources, calendar)
            store.save(run_id, entry, found, now())
            failed += (found.schedule[0] != OK) + (found.release[0] != OK)
        store.end_run(run_id, now(), sources.budget.sent, failed)
    return failed


# ── Reading ──────────────────────────────────────────────────────────────────


@contextlib.contextmanager
def _reading(path: Path | None) -> Iterator[sqlite3.Connection]:
    """One consistent view of the store. Creates and changes nothing."""
    with _refusing():
        real = _real(path)
        _check_header(real)
        with contextlib.closing(_connect(real, "ro")) as con:
            con.execute("BEGIN")
            yield con


def load_revisions(path: Path | None = None) -> tuple[Revision, ...]:
    """Every revision, oldest first. ``reference_day`` is not a schedule."""
    with _reading(path) as con:
        return tuple(map(_revision, _rows(con, "revisions")))


def _last_check(con: sqlite3.Connection, *question: str) -> Check:
    """Reads back to the last success of (market, ticker, kind, period)."""
    failures = 0
    for row in con.execute(
        "SELECT result, checked_at FROM checks WHERE market = ? AND ticker = ? "
        "AND kind = ? AND period = ? ORDER BY run_id DESC",
        question,
    ):
        if row["result"] == OK:
            return Check(datetime.fromisoformat(row["checked_at"]), failures)
        failures += 1
    return Check(None, failures)


def load_events(path: Path | None = None) -> tuple[EarningsEvent, ...]:
    """Every known quarter of every company, by market, ticker and quarter."""
    with _reading(path) as con:
        revisions = list(map(_revision, _rows(con, "revisions")))
        latest = {(r.market, r.ticker, r.period): r for r in revisions}
        rows = _rows(con, "releases")
        out = {(r["market"], r["ticker"], r["period"]): r for r in rows}
        keys = sorted({*latest, *out})
        companies = {key[:2] for key in keys}
        asked = {c: _last_check(con, *c, "schedule", "") for c in companies}
        judged = {key: _last_check(con, *key[:2], "release", key[2]) for key in keys}
    events = []
    for key in keys:
        market, ticker, period = key
        known, release = latest.get(key), out.get(key)
        events.append(
            EarningsEvent(
                market=market,
                ticker=ticker,
                period=period,
                state=known.state if known else "not_recorded",
                day=known and known.day,
                timing=known.timing if known else "unknown",
                revision=known.revision if known else 0,
                source_ref=known and known.source_ref,
                source_day=known and known.source_day,
                first_seen=known and known.first_seen,
                release=release and release["level"],
                release_day=release and _date(release["day"]),
                release_ref=release and release["ref"],
                release_first_seen=release
                and datetime.fromisoformat(release["first_seen"]),
                schedule_check=asked[market, ticker],
                release_check=judged[key],
            )
        )
    return tuple(events)


# ── The command ──────────────────────────────────────────────────────────────


def _event_line(event: EarningsEvent, practice: EarningsPractice) -> str:
    parts = [event.period, event.state]
    if event.day:
        parts += [f"{event.day}", event.timing, f"(개정 {event.revision})"]
    if event.release:
        parts.append(f"| {event.release} {event.release_day}")
        if event.release == "suspected" and practice.is_known_other_filing(
            event.market, event.ticker, event.period, event.release_day
        ):
            parts.append("(알려진 비실적 공시)")
    checks = {"일정": event.schedule_check, "발표": event.release_check}
    for label, check in checks.items():
        if check.failures:
            parts.append(f"| {label} 확인 실패 {check.failures}회째")
    return " ".join(parts)


def _print_calendar(
    path: Path | None, universe: Universe, practice: EarningsPractice
) -> None:
    events = load_events(path)
    for entry in universe.entries:
        company = entry.market, entry.ticker
        habit = practice.entry(*company)
        shown = f" [{habit.first_release}]" if habit else ""
        print(f"{entry.market} {entry.ticker} {entry.name}{shown}")
        own = [event for event in events if event[:2] == company]
        for event in own[-3:]:
            print(f"    {_event_line(event, practice)}")
        if not own:
            print("    기록 없음")
    with _reading(path) as con:
        run = con.execute(
            "SELECT * FROM runs LEFT JOIN run_ends USING (run_id) "
            "ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        failed = con.execute(
            "SELECT DISTINCT market, ticker, kind, result, status FROM checks "
            "WHERE result <> 'ok' AND run_id = (SELECT max(run_id) FROM runs)"
        ).fetchall()
    if run is None:
        return
    end = "끝나지 않은 바퀴"
    if run["ended_at"] is not None:
        end = (
            f"호출 DART {run['dart_calls']}, SEC {run['sec_calls']}, "
            f"Yahoo {run['yahoo_calls']}, 실패한 확인 {run['failed_checks']}"
        )
    print(f"\n마지막 바퀴 {run['started_at_kst']}: {end}")
    for row in failed:
        status = "" if row["status"] is None else f" {row['status']}"
        print(
            f"    {row['market']} {row['ticker']} {row['kind']} {row['result']}{status}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scheduler.earnings_calendar",
        description="실적일 달력을 한 바퀴 수집하고 보여 줍니다.",
    )
    parser.add_argument("--db", type=Path, help="저장 파일 (기본 runs/earnings.db)")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help="환경 변수에 DART_API_KEY가 없을 때 읽을 파일 (기본 저장소의 .env)",
    )
    parser.add_argument("--show", action="store_true", help="저장된 것만 보여 주기")
    args = parser.parse_args(argv)
    try:
        universe, calendar = load_universe(), load_trading_calendar()
        practice = load_practice()
        if args.show:
            _print_calendar(args.db, universe, practice)
            return 0
        budget = CallBudget()
        dart = DartSource(read_dart_key(args.env_file), budget)
        sources = Sources(dart, SecSource(budget), YahooSource(budget), budget)
        failed = run_round(args.db, universe, calendar, sources, _utc_now)
    except (
        UniverseError,
        TradingCalendarError,
        EarningsPracticeError,
        EarningsStoreError,
    ) as error:
        print(f"시작하지 못했습니다. {error}", file=sys.stderr)
        return 3
    _print_calendar(args.db, universe, practice)
    return 4 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
