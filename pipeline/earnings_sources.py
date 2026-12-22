"""Every outside call of the earnings calendar: DART, SEC EDGAR and Yahoo.

``scheduler/earnings_calendar.py`` asks; this module calls, checks the shape of
the reply and hands back plain values, or raises ``SourceError``. A reply that
cannot be read is never an empty answer: only DART status 013 and an empty
``earningsDate`` list mean "there is nothing".

Rules kept here (policy K-1C-3, section 3):

* GET to fixed addresses only, redirects not followed.
* Every request is counted before it is sent, retries included, and none is
  sent past the limit of the round (``CallBudget``).
* One retry after two seconds, for a transport error or a 5xx only. A refusal
  (401, 403, 429, or a DART status about the key or the quota) and a third
  failed call in a row stop the source for the rest of the round.
* Secrets stay inside. The DART key joins the address in the one function that
  sends, which logs nothing. Yahoo's crumb and cookies live in the source object. A ``SourceError`` carries a code and a status and no
  trace of the original exception, which may hold an address with a secret.

This module logs nothing. Importing this module opens no connection and reads no file.
"""

from __future__ import annotations

import contextlib
import functools
import gzip
import html
import http.client
import io
import json
import os
import re
import ssl
import time
import zipfile
import zlib
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

import httpx

ROUND_LIMITS = {"DART": 80, "SEC": 20, "YAHOO": 25}
TIMEOUT_S = 30.0
RETRY_WAIT_S = 2.0
FAILURES_IN_A_ROW = 3
MAX_PAGES = 3
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024

ERROR_CODES = frozenset(
    {
        "NO_KEY",
        "CALL_LIMIT",
        "SOURCE_STOPPED",
        "TRANSPORT",
        "HTTP_STATUS",
        "DART_STATUS",
        "BAD_REPLY",
        "TOO_MANY_PAGES",
        "UNKNOWN_TICKER",
    }
)
_REFUSED = frozenset({401, 403, 429})
# Unregistered or blocked key, blocked address, quota, maintenance, expired key.
_DART_STOPS = frozenset({10, 11, 12, 20, 800, 901})
_DART_NOTHING = 13

_DART_LIST = "https://opendart.fss.or.kr/api/list.json"
_DART_DOCUMENT = "https://opendart.fss.or.kr/api/document.xml"
_SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
_SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{:010d}.json"
_YAHOO_COOKIE = "https://fc.yahoo.com/"
_YAHOO_CRUMB = "https://query1.finance.yahoo.com/v1/test/getcrumb"
_YAHOO_QUOTE = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{}"
_DART_HEADERS = {"User-Agent": "KoreanValuationTool/1.0"}
_SEC_HEADERS = {"User-Agent": "KoreanValuationTool/1.0 (contact@example.com)"}
_SEC_REPORTS = ("10-Q", "10-K")
_CURL_BAD_ENCODING = 61  # curl: the body is not packed the way its header says

_SECRET_NAME = re.compile(r"(?i)key|token|secret|password|auth|crumb|cookie|session")
_SEC_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z"
)
# A year outside this is a reply that went wrong, not a day to reckon with.
_YEARS = range(1990, 2100)
_KEY_LINE = re.compile(r"\s*(?:export\s+)?DART_API_KEY\s*=(.*)")


class SourceError(Exception):
    """A call that gave no usable answer: where, why, and the status if any."""

    def __init__(self, source: str, code: str, status: int | None = None):
        if code not in ERROR_CODES:
            raise ValueError("not a source error code")
        super().__init__(f"{source} {code}" + ("" if status is None else f" {status}"))
        self.source, self.code, self.status = source, code, status


class Filing(NamedTuple):
    """One row of a DART filing list."""

    rcept_no: str
    day: date
    title: str


class SecFiling(NamedTuple):
    """One row of a company's SEC submissions.

    ``report_day`` is the last day of the period of a 10-Q or 10-K, else None.
    """

    accession: str
    form: str
    items: tuple[str, ...]
    accepted: datetime
    report_day: date | None


class YahooCalendar(NamedTuple):
    """Yahoo's next results: times as given, and whether it calls them estimates."""

    days: tuple[datetime, ...]
    call_days: tuple[datetime, ...]
    is_estimate: bool | None


class CallBudget:
    """How many requests each source may still send in this round."""

    def __init__(self, limits: Mapping[str, int] = ROUND_LIMITS):
        self.limits = dict(limits)
        self.sent = dict.fromkeys(self.limits, 0)


def read_dart_key(env_file: Path) -> str | None:
    """The DART key from the environment, else from its one line of ``env_file``."""
    key = os.environ.get("DART_API_KEY", "")
    if not key:
        try:
            with open(env_file, encoding="utf-8-sig", errors="replace") as lines:
                found = [match[1] for match in map(_KEY_LINE.match, lines) if match]
        except OSError:
            return None
        key = found[-1].strip().strip("\"'") if found else ""
    return key if re.fullmatch(r"[0-9A-Za-z]{40}", key) else None


class _Source:
    """Counting, spacing, retrying and stopping, the same for every source."""

    name = ""
    interval_s = 0.5

    def __init__(
        self,
        budget: CallBudget,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._budget, self._sleep, self._clock = budget, sleep, clock
        self._last_sent: float | None = None
        self._failures = 0
        self._stopped = False

    def _error(self, code: str, status: int | None = None) -> SourceError:
        return SourceError(self.name, code, status)

    def _request(self, url: str, params: Mapping[str, str]) -> tuple[int, bytes]:
        raise NotImplementedError

    def _send(
        self, url: str, params: Mapping[str, str], wait: float
    ) -> tuple[int | None, bytes]:
        """One request: (status, body), or (None, b"") when no reply came."""
        if self._budget.sent[self.name] >= self._budget.limits[self.name]:
            raise self._error("CALL_LIMIT")
        if self._last_sent is not None:
            wait = max(wait, self._last_sent + self.interval_s - self._clock())
        if wait > 0:
            self._sleep(wait)
        self._last_sent = self._clock()
        self._budget.sent[self.name] += 1
        try:
            return self._request(url, params)
        except Exception:
            # Whatever the client raises. The exception may hold the address
            # and with it a secret, so it ends here.
            return None, b""

    def _get(
        self, url: str, params: Mapping[str, str] | None = None, any_status=False
    ) -> bytes:
        """The body of an answered GET; ``any_status`` takes an error page too."""
        params = params or {}
        if any(_SECRET_NAME.search(name) for name in params):
            raise ValueError("a parameter is named like a secret")
        if self._stopped:
            raise self._error("SOURCE_STOPPED")
        for wait in (0.0, RETRY_WAIT_S):
            status, body = self._send(url, params, wait)
            answered = status is not None and (any_status or status < 500)
            if answered:
                break

        self._failures = 0 if answered else self._failures + 1
        if status in _REFUSED or self._failures >= FAILURES_IN_A_ROW:
            self._stopped = True
        if status is None:
            raise self._error("TRANSPORT")
        if status in _REFUSED or not (any_status or status == 200):
            raise self._error("HTTP_STATUS", status)
        return body

    def _read(self, parse: Callable, *args):
        """What ``parse`` makes of a reply; a reply it cannot read is BAD_REPLY."""
        try:
            return parse(*args)
        except Exception:
            # A reply can be broken in any way, and the exception may quote it.
            pass
        raise self._error("BAD_REPLY")


def _must(condition: bool) -> None:
    if not condition:
        raise ValueError("not the expected shape")


class _Reply(http.client.HTTPResponse):
    def _read_status(self):
        """Every 1xx is passed over, as http.client itself does with 100 only."""
        version, status, reason = super()._read_status()
        return version, http.client.CONTINUE if status < 200 else status, reason


class _Connection(http.client.HTTPSConnection):
    response_class = _Reply
    debuglevel = 0  # http.client's own switch, one for all, prints the address

    def close(self):
        # Also called while the answer is fetched; its status must survive.
        with contextlib.suppress(Exception):
            super().close()


def _https_get(
    url: str, params: Mapping[str, str], headers: Mapping[str, str]
) -> tuple[int, bytes]:
    """One GET: the status, and the body of a 200.

    Through http.client because it logs nothing. httpx and httpcore log what
    they send and receive, and a server can send the address back, with the key
    in it, in any part of its answer: a header, the status line, a broken chunk.
    What http.client can print by itself is switched off in ``_Connection``.

    The status is judged before the body is read, so a refusal counts also when
    its body is broken.
    """
    parts = urlsplit(url)
    target = f"{parts.path}?{urlencode(params)}" if params else parts.path
    connection = _Connection(parts.netloc, timeout=TIMEOUT_S, context=_tls_context())
    try:
        connection.request(
            "GET", target, headers={**headers, "Accept-Encoding": "gzip"}
        )
        reply = connection.getresponse()
        if reply.status != 200:
            return reply.status, b""
        body = reply.read()
        if reply.headers.get("Content-Encoding", "").strip().lower() != "gzip":
            return 200, body
    finally:
        connection.close()
    try:
        return 200, gzip.decompress(body)
    except (OSError, EOFError, zlib.error):
        return 200, b""  # it came and is no answer: BAD_REPLY, not TRANSPORT


@functools.cache
def _tls_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()  # the certificates the other modules trust


# ── DART ─────────────────────────────────────────────────────────────────────


class DartSource(_Source):
    """Filing lists and filing texts. ``key`` None: every question is NO_KEY."""

    name = "DART"

    def __init__(
        self,
        key: str | None,
        budget: CallBudget,
        get: Callable[..., tuple[int, bytes]] = _https_get,
        **timing,
    ):
        super().__init__(budget, **timing)
        self._key, self._https_get = key, get

    def _request(self, url, params):
        return self._https_get(url, {**params, "crtfc_key": self._key}, _DART_HEADERS)

    def _get(self, url, params=None, any_status=False):
        if not self._key:
            raise self._error("NO_KEY")
        return super()._get(url, params, any_status)

    def _refused(self, status: int) -> SourceError:
        if status in _DART_STOPS:
            self._stopped = True
        return self._error("DART_STATUS", status)

    def filings(
        self, corp_code: str, kind: str, first: date, last: date
    ) -> tuple[Filing, ...]:
        """A company's filings of one kind: I (exchange) or A (periodic reports)."""
        found: list[Filing] = []
        sizes = set()
        page = pages = 1
        while page <= pages:
            body = self._get(
                _DART_LIST,
                {
                    "corp_code": corp_code,
                    "pblntf_ty": kind,
                    "bgn_de": f"{first:%Y%m%d}",
                    "end_de": f"{last:%Y%m%d}",
                    "page_no": str(page),
                    "page_count": "100",
                },
            )
            status, reply = self._read(_dart_reply, body)
            if status == _DART_NOTHING and page == 1:
                return ()
            if status != 0:
                raise self._refused(status)
            rows, total, pages = self._read(_dart_rows, reply, corp_code, first, last)
            if pages > MAX_PAGES:
                raise self._error("TOO_MANY_PAGES")
            found += rows
            sizes.add((total, pages))
            page += 1
        numbers = {row.rcept_no for row in found}
        if len(sizes) > 1 or not len(found) == len(numbers) == total:
            raise self._error("BAD_REPLY")
        return tuple(found)

    def document_text(self, rcept_no: str) -> str:
        """The text of a filing, one line per paragraph or table row."""
        body = self._get(_DART_DOCUMENT, {"rcept_no": rcept_no})
        refusal = re.search(rb"<status>\s*([0-9]{3})\s*</status>", body[:2000])
        if body[:2] != b"PK" and refusal:
            raise self._refused(int(refusal[1]))
        return self._read(_document_text, body, f"{rcept_no}.xml")


def _dart_reply(body: bytes) -> tuple[int, dict]:
    reply = json.loads(body)
    _must(re.fullmatch(r"[0-9]{3}", reply["status"]) is not None)
    return int(reply["status"]), reply


def _dart_rows(
    reply: dict, corp_code: str, first: date, last: date
) -> tuple[list[Filing], int, int]:
    """(rows, rows on all pages, number of pages). No page of them is empty."""
    total, pages = reply["total_count"], reply["total_page"]
    _must(
        type(total) is int and type(pages) is int and pages >= 1 and bool(reply["list"])
    )
    rows = []
    for row in reply["list"]:
        title = row["report_nm"].strip()
        _must(row["corp_code"] == corp_code and title != "")
        _must(re.fullmatch(r"[0-9]{14}", row["rcept_no"]) is not None)
        _must(re.fullmatch(r"[0-9]{8}", row["rcept_dt"]) is not None)
        day = datetime.strptime(row["rcept_dt"], "%Y%m%d").date()
        _must(first <= day <= last)
        rows.append(Filing(row["rcept_no"], day, title))
    return rows, total, pages


# Inside a table, a line break or only blanks between two tags: what stands on
# its two sides may be one word or two. scheduler.earnings_rules reads it.
BREAK = "\t"
# What a reader of the page does not see: scripts, styles, comments, CDATA.
_NO_TEXT = re.compile(
    r"(?is)<(script|style)\b[^<>]*>.*?(?:</\1>|\Z)"
    r"|<!--.*?(?:-->|\Z)|<!\[CDATA\[.*?(?:\]\]>|\Z)"
)
_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)(?![A-Za-z0-9:_-])[^<>]*>|<[^<>]+>")
_CELL_TAGS = frozenset({"td", "th", "te", "tu"})
_LINE_TAGS = frozenset({"p", "div", "li", "title", "h1", "h2", "h3", "h4", "h5", "h6"})


_BLANKS = re.compile(r"\s+")


def _plain(between_tags: str) -> str:
    """Entities resolved; every run of blanks, written or resolved, one blank."""
    return _BLANKS.sub(" ", html.unescape(between_tags))


def _tidy(parts: list[str]) -> str:
    """The text of a cell or a line; the line breaks in it are single BREAKs."""
    pieces = (" ".join(piece.split()) for piece in "".join(parts).split(BREAK))
    return BREAK.join(piece for piece in pieces if piece)


def _document_text(body: bytes, member: str) -> str:
    """A DART document as lines of text; a row of a table is one line.

    A cell ends with a bar. Inside a table every line has a bar and a line
    break does not end the line: it is a BREAK in it. So a line without a bar
    stands outside every table, and the name of a form written in a cell is
    never the heading above the form. Tags inside a comment are no tags. Blanks
    and new lines of the file are one blank; where nothing else stands between
    two tags of a table they are a BREAK, since a browser shows a blank there
    and the writer may have meant none. A blank written as an entity is a blank.
    """
    with zipfile.ZipFile(io.BytesIO(body)) as archive, archive.open(member) as file:
        raw = file.read(MAX_DOCUMENT_BYTES + 1)
    _must(len(raw) <= MAX_DOCUMENT_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp949", errors="replace")
    # No pattern may look past the next "<" or scan the rest of the text twice:
    # a broken document would otherwise take hours.
    text = _NO_TEXT.sub("", text)
    lines: list[str] = []
    row: list[str] = []  # the cells of this line that have ended
    cell: list[str] = []  # what has been read since
    depth = 0  # of tables, one inside another

    def end_line() -> None:
        if not (cell or row):
            return
        rest = _tidy(cell)
        cell.clear()
        if rest and depth:  # text of a table outside its cells
            row.append(rest)
            rest = ""
        if rest or any(row):
            lines.append(
                " ".join([f"{text} |".lstrip() for text in row] + [rest]).strip()
            )
        row.clear()

    position = 0
    for tag in _TAG.finditer(text):
        if position < tag.start():
            between = text[position : tag.start()]
            in_doubt = depth and not between.strip(" \t\r\n\f")
            cell.append(BREAK if in_doubt else _plain(between))
        position = tag.end()
        closing, name = tag[1], (tag[2] or "").lower()
        if name == "table" and not tag[0].endswith("/>"):  # not an empty element
            end_line()
            depth = max(depth - 1, 0) if closing else depth + 1
        elif name == "tr":
            end_line()
        elif closing and name in _CELL_TAGS:
            row.append(_tidy(cell))
            cell.clear()
        elif name == "br" or (closing and name in _LINE_TAGS):
            if depth:
                cell.append(BREAK)
            else:
                end_line()
    cell.append(_plain(text[position:]))
    end_line()
    return "\n".join(lines)


# ── SEC EDGAR ────────────────────────────────────────────────────────────────


class SecSource(_Source):
    """A company's recent SEC filings, by ticker."""

    name = "SEC"
    interval_s = 0.2

    def __init__(
        self,
        budget: CallBudget,
        get: Callable[..., tuple[int, bytes]] = _https_get,
        **timing,
    ):
        super().__init__(budget, **timing)
        self._https_get = get
        self._ciks: dict[str, int] = {}

    def _request(self, url, params):
        return self._https_get(url, params, _SEC_HEADERS)

    def filings(self, ticker: str) -> tuple[SecFiling, ...]:
        if not self._ciks:
            body = self._get(_SEC_TICKERS)
            self._stopped = True  # no company can be asked about without the list
            self._ciks = self._read(_sec_ciks, body)
            self._stopped = False
        cik = self._ciks.get(ticker.replace(".", "-"))
        if cik is None:
            raise self._error("UNKNOWN_TICKER")
        return self._read(_sec_filings, self._get(_SEC_SUBMISSIONS.format(cik)))


def _sec_ciks(body: bytes) -> dict[str, int]:
    rows = list(json.loads(body).values())
    _must(bool(rows) and all(type(row["cik_str"]) is int for row in rows))
    return {row["ticker"].replace(".", "-"): row["cik_str"] for row in rows}


def _sec_filings(body: bytes) -> tuple[SecFiling, ...]:
    recent = json.loads(body)["filings"]["recent"]
    names = ("accessionNumber", "form", "items", "acceptanceDateTime", "reportDate")
    found = []
    for number, form, items, accepted, report_day in zip(
        *(recent[name] for name in names), strict=True
    ):
        _must(type(form) is str and _SEC_TIME.fullmatch(accepted) is not None)
        _must(re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", number) is not None)
        when = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
        ended = date.fromisoformat(report_day) if form in _SEC_REPORTS else None
        _must(when.year in _YEARS and (ended is None or ended.year in _YEARS))
        found.append(
            SecFiling(
                number,
                form,
                tuple(item.strip() for item in items.split(",") if item.strip()),
                when,
                ended,
            )
        )
    _must(bool(found))  # every company has filed something
    return tuple(found)


# ── Yahoo ────────────────────────────────────────────────────────────────────


def _yahoo_session():
    """A browser-like session; Yahoo refuses plain clients."""
    from forecast.pipeline._ssl_setup import ensure_ssl_env

    ensure_ssl_env()  # before curl_cffi: it cannot read a CA path with Hangul
    from curl_cffi import requests

    return requests.Session(impersonate="chrome")


class YahooSource(_Source):
    """The ``calendarEvents`` of a ticker, with Yahoo's own estimate flag.

    Not through yfinance, which turns an error into "no date", accepts a
    consent page by itself and drops the flag.
    """

    name = "YAHOO"

    def __init__(self, budget: CallBudget, session=None, **timing):
        super().__init__(budget, **timing)
        self._session = session
        self._crumb = ""

    def _request(self, url, params):
        if self._crumb:
            params = {**params, "crumb": self._crumb}
        try:
            reply = self._session.get(
                url, params=params, timeout=TIMEOUT_S, allow_redirects=False
            )
        except Exception as error:
            # The status counts also when the body could not be read.
            status = getattr(getattr(error, "response", None), "status_code", None)
            arrived = getattr(error, "code", None) == _CURL_BAD_ENCODING
            if status in (None, 0) or (status == 200 and not arrived):
                raise
            return status, b""
        return reply.status_code, reply.content

    def _sign_in(self) -> None:
        """Cookie first, then the crumb that goes with it."""
        if self._stopped:
            raise self._error("SOURCE_STOPPED")
        if self._session is None:
            with contextlib.suppress(Exception):  # no CA file, no package, ...
                self._session = _yahoo_session()
        if self._session is None:
            self._stopped = True
            raise self._error("TRANSPORT")
        self._get(_YAHOO_COOKIE, any_status=True)  # the cookie comes with a 404
        crumb = self._get(_YAHOO_CRUMB).decode("ascii", errors="replace")
        if not re.fullmatch(r"[!-;=-~]{1,64}", crumb):  # printable, no blank, no "<"
            self._stopped = True
            raise self._error("BAD_REPLY")
        self._crumb = crumb

    def calendar(self, ticker: str) -> YahooCalendar:
        if not self._crumb:
            self._sign_in()
        params = {"modules": "calendarEvents", "formatted": "false"}
        return self._read(
            _yahoo_calendar, self._get(_YAHOO_QUOTE.format(ticker), params)
        )


def _yahoo_calendar(body: bytes) -> YahooCalendar:
    summary = json.loads(body)["quoteSummary"]
    _must(summary.get("error") is None)
    earnings = summary["result"][0]["calendarEvents"]["earnings"]
    flag = earnings.get("isEarningsDateEstimate")
    return YahooCalendar(
        _moments(earnings["earningsDate"]),
        _moments(earnings.get("earningsCallDate", [])),
        flag if type(flag) is bool else None,
    )


def _moments(values: list) -> tuple[datetime, ...]:
    _must(type(values) is list and all(type(value) is int for value in values))
    moments = tuple(datetime.fromtimestamp(value, tz=timezone.utc) for value in values)
    _must(all(moment.year in _YEARS for moment in moments))
    return moments
