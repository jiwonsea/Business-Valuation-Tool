"""Tests for pipeline/earnings_sources.py: every call the earnings calendar makes (K-1C-3).

No network: DART and SEC answer through a function or a fake socket, Yahoo
through a fake session. The key and the crumb below are made up, and the tests look for
them in everything that leaves the module.
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
import logging
import time
import traceback
import zipfile
from datetime import date, datetime, timezone

import httpx
import pytest

from pipeline import earnings_sources as sources
from pipeline.earnings_sources import (
    CallBudget,
    DartSource,
    SecSource,
    SourceError,
    YahooSource,
    read_dart_key,
)

KEY = "0123456789abcdef" * 2 + "SECRETKY"
CRUMB = "cRuMb.Of/Tests"
COOKIE = "A3-cookie-of-tests"
FIRST, LAST = date(2026, 9, 7), date(2026, 12, 16)


class Clock:
    """Time that moves only when the code sleeps."""

    def __init__(self):
        self.now, self.slept = 100.0, []

    def sleep(self, seconds):
        self.slept.append(round(seconds, 3))
        self.now += seconds

    def __call__(self):
        return self.now


class Web:
    """Answers requests in order (the last answer repeats) and remembers them."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers[min(len(self.requests), len(self.answers)) - 1]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, text="an error page")
        if isinstance(answer, (dict, list)):
            return httpx.Response(200, json=answer)
        return httpx.Response(200, content=answer)

    def get(self, url, params, headers):
        """In place of the function that sends."""
        reply = self(httpx.Request("GET", url, params=params, headers=headers))
        return reply.status_code, reply.content


def dart(web, key=KEY, budget=None, clock=None):
    clock = clock or Clock()
    return DartSource(
        key,
        budget or CallBudget(),
        get=web.get,
        sleep=clock.sleep,
        clock=clock,
    )


def sec(web, budget=None, clock=None):
    clock = clock or Clock()
    return SecSource(
        budget or CallBudget(),
        get=web.get,
        sleep=clock.sleep,
        clock=clock,
    )


def failure(call) -> tuple:
    with pytest.raises(SourceError) as caught:
        call()
    error = caught.value
    return error.code, error.status


# ── DART lists ───────────────────────────────────────────────────────────────


def row(rcept_no="20261028800052", title="기업설명회(IR)개최(안내공시)", **more):
    return {
        "corp_code": "00126380",
        "report_nm": title + "   ",
        "rcept_no": rcept_no,
        "rcept_dt": rcept_no[:8],
        **more,
    }


def listing(*rows, status="000", count=None, pages=1):
    return {
        "status": status,
        "message": "정상",
        "total_count": len(rows) if count is None else count,
        "total_page": pages,
        "list": list(rows),
    }


NOTHING = {"status": "013", "message": "조회된 데이타가 없습니다."}


def filings(web, **more):
    return dart(web, **more).filings("00126380", "I", FIRST, LAST)


def test_a_dart_list():
    web = Web(listing(row(), row("20261101000001", "[기재정정]분기보고서 (2026.09)")))
    found = filings(web)
    assert [tuple(filing) for filing in found] == [
        ("20261028800052", date(2026, 10, 28), "기업설명회(IR)개최(안내공시)"),
        ("20261101000001", date(2026, 11, 1), "[기재정정]분기보고서 (2026.09)"),
    ]
    request = web.requests[0]
    assert request.method == "GET"
    assert (request.url.scheme, request.url.host, request.url.path) == (
        "https",
        "opendart.fss.or.kr",
        "/api/list.json",
    )
    assert dict(request.url.params) == {
        "corp_code": "00126380",
        "pblntf_ty": "I",
        "bgn_de": "20260907",
        "end_de": "20261216",
        "page_no": "1",
        "page_count": "100",
        "crtfc_key": KEY,
    }


def test_only_status_013_means_no_filings():
    assert filings(Web(NOTHING)) == ()
    assert failure(lambda: filings(Web(listing()))) == ("BAD_REPLY", None)


def test_a_page_without_a_row_is_not_an_answer():
    web = Web(listing(row(), count=1, pages=2), listing(count=1, pages=2))
    assert failure(lambda: filings(web)) == ("BAD_REPLY", None)


@pytest.mark.parametrize("first, last", [((3, 2), (2, 2)), ((2, 2), (2, 1))])
def test_the_pages_of_a_dart_list_must_agree(first, last):
    """(rows in all, pages): two rows came, as the last page alone would have it."""
    web = Web(
        listing(row("20261028800052"), count=first[0], pages=first[1]),
        listing(row("20261027800001"), count=last[0], pages=last[1]),
    )
    assert failure(lambda: filings(web)) == ("BAD_REPLY", None)


def test_the_pages_of_a_dart_list_are_joined():
    web = Web(
        listing(row("20261028800052"), count=2, pages=2),
        listing(row("20261027800001"), count=2, pages=2),
    )
    assert [f.rcept_no[:8] for f in filings(web)] == ["20261028", "20261027"]
    assert [r.url.params["page_no"] for r in web.requests] == ["1", "2"]


def test_more_than_three_pages_is_a_failure():
    web = Web(listing(row(), count=301, pages=4))
    assert failure(lambda: filings(web)) == ("TOO_MANY_PAGES", None)
    assert len(web.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        b"<html>maintenance</html>",
        b"[]",
        {},
        {"status": "000"},
        {"status": 13},
        {"status": "nonsense"},
        listing(row(), count=2),  # a row is missing
        listing(count=1),
        listing(row(rcept_no="2026102880005")),
        listing(row(rcept_dt="2026-10-28")),
        listing(row(rcept_dt="20261332")),
        listing(row(report_nm=None)),
        listing(row(report_nm=" ")),
        listing(row(corp_code="00164779")),  # another company
        listing("not a row"),
        listing(row(), pages="1"),
        listing(row(), pages=0),
        listing(row(), count="1"),
        listing(row("20260906800001")),  # the day before the first one asked for
        listing(row("20261217800001")),  # and the day after the last
    ],
)
def test_a_dart_list_that_cannot_be_trusted_is_a_failure(reply):
    assert failure(lambda: filings(Web(reply))) == ("BAD_REPLY", None)


@pytest.mark.parametrize("status", ["100", "101", "900"])
def test_a_dart_error_status_is_a_failure(status):
    source = dart(Web({"status": status, "message": "오류"}, NOTHING))
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    assert failure(call) == ("DART_STATUS", int(status))
    assert call() == ()


@pytest.mark.parametrize("status", ["010", "011", "012", "020", "800", "901"])
def test_a_dart_status_that_ends_the_round(status):
    web = Web({"status": status, "message": "오류"})
    source = dart(web)
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    assert failure(call) == ("DART_STATUS", int(status))
    assert failure(call) == ("SOURCE_STOPPED", None)
    assert len(web.requests) == 1


# ── DART documents ───────────────────────────────────────────────────────────


def zipped(text, name="20261028800052.xml", encoding="utf-8"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("other.xml", "another member")
        archive.writestr(name, text.encode(encoding))
    return out.getvalue()


def document(web, **more):
    return dart(web, **more).document_text("20261028800052")


@pytest.mark.parametrize("encoding", ["utf-8", "cp949"])
def test_a_dart_document_becomes_lines_of_text(encoding):
    body = (
        "<html><style>p {}</style><table><tr><td>1. 일시 및 장소</td></tr>"
        "<tr><td>일시</td><td> 2026-10-28\xa0</td></tr></table>가&amp;나<br/>끝"
    )
    if encoding == "cp949":
        body = body.replace("\xa0", "&nbsp;")
    text = document(Web(zipped(body, encoding=encoding)))
    assert text.split("\n") == [
        "1. 일시 및 장소 |",
        "일시 | 2026-10-28 |",
        "가&나",
        "끝",
    ]


@pytest.mark.parametrize(
    "tag", ["<br>", "<BR />", '<br xmlns:java="http://xml.apache.org/xalan/java">']
)
def test_a_line_break_in_a_cell_of_any_spelling_stays_in_its_row(tag):
    """DART writes the third one. Taken out without a trace, two days in one
    cell become one run of digits and the first day is lost."""
    body = f"<table><tr><td>2026-07-22{tag}2026-07-23</td></tr></table>"
    assert document(Web(zipped(body))) == "2026-07-22\t2026-07-23 |"


ROW = "<tr><td>a</td></tr>"


@pytest.mark.parametrize(
    "body, lines",
    [
        ("<table><tr><td>a<br>b</td><td>c</td></tr></table>", ["a\tb | c |"]),
        ("<table><tr><td><p>a</p><div>b</div></td></tr></table>", ["a\tb |"]),
        ("<TABLE><TR><TD>a<BR>b</TD></TR></TABLE>", ["a\tb |"]),
        ("<table><tr><td>a<br><br> <br>b<br></td></tr></table>", ["a\tb |"]),
        ("<table><tr><td></td><td>b</td></tr></table>", ["| b |"]),
        (f"<table><tr><td></td><td> <br> </td></tr>{ROW}</table>", ["a |"]),
        (f"<table>앞{ROW}뒤</table>밖", ["앞 |", "a |", "뒤 |", "밖"]),
        (
            f"<table><tr><td>앞<table>{ROW}</table>뒤</td></tr></table>밖",
            ["앞 |", "a |", "뒤 |", "밖"],
        ),
        (f"<table>{ROW}</table><table-group>밖", ["a |", "밖"]),
        (f"<table>{ROW}<div>이름</div>", ["a |", "이름 |"]),
        (
            f"<table>{ROW}</table></table><div>이름</div><table>{ROW}</table>",
            ["a |", "이름", "a |"],
        ),
        ("<table><tr><td>a&#9;b&#10;c&#12;d</td></tr></table>", ["a b c d |"]),
        ("<div>a&#9;b&#10;c<br>d</div>", ["a b c", "d"]),
        # what a comment holds is no tag
        (
            f"<table>{ROW}<!-- </table> --><tr><td>b</td></tr></table>밖",
            ["a |", "b |", "밖"],
        ),
        (
            f"<table>{ROW}<![CDATA[ </table> ]]><tr><td>b</td></tr></table>밖",
            ["a |", "b |", "밖"],
        ),
        (f"<!-- <table> -->밖<!----><table>{ROW}</table>", ["밖", "a |"]),
        ("<table><tr><td>가<!-- 나 -->다</td></tr></table>", ["가다 |"]),
        ("<div>가<script>x</script>나<style>y</style>다</div>", ["가나다"]),
        # a table that is one empty element
        (f"<table/>밖<table />에<table>{ROW}</table>", ["밖에", "a |"]),
        # only blanks between two tags of a table: a blank, or nothing at all
        (
            "<table><tr><td><b>가</b>\n  <b>나</b> <b>다</b></td></tr></table>",
            ["가\t나\t다 |"],
        ),
        (
            "<table><tr><td><b>가 </b><b>나</b><b>다</b></td></tr></table>",
            ["가 나다 |"],
        ),
        ("<div><b>가</b>\n  <b>나</b></div>", ["가 나"]),
        # a blank that somebody wrote is a blank
        (
            "<table><tr><td><b>가</b>&nbsp;<b>나</b> &#32; <b>다</b>\xa0<b>라</b></td></tr></table>",
            ["가 나 다 라 |"],
        ),
    ],
)
def test_inside_a_table_every_line_ends_with_a_bar(body, lines):
    """And a line break there stays in its line. So a line without a bar
    stands outside every table: the name of a form written in a cell cannot be
    taken for the heading above the form."""
    assert document(Web(zipped(body))).split("\n") == lines


def test_how_the_file_is_broken_into_lines_changes_nothing():
    body = (
        "<div><span>제목</span></div><table><tr><td>1. 가</td><td>나<br>다</td></tr>"
        "<tr><td>라 마</td></tr></table><div>끝</div>"
    )
    spread = (
        body.replace("><", ">\r\n   <").replace("나", "\n 나 \n").replace(" 마", "\n마")
    )
    assert spread != body
    assert document(Web(zipped(spread))) == document(Web(zipped(body)))
    assert document(Web(zipped(body))) == "제목\n1. 가 | 나\t다 |\n라 마 |\n끝"


def test_a_dart_document_request():
    web = Web(zipped("본문"))
    document(web)
    assert web.requests[0].url.path == "/api/document.xml"
    assert web.requests[0].url.params["rcept_no"] == "20261028800052"


@pytest.mark.parametrize(
    "reply, expected",
    [
        (b"not a zip", ("BAD_REPLY", None)),
        (b"PK\x03\x04 broken", ("BAD_REPLY", None)),
        (zipped("본문", name="unexpected.xml"), ("BAD_REPLY", None)),
        (
            "<result><status>014</status><message>파일 없음</message></result>".encode(),
            ("DART_STATUS", 14),
        ),
    ],
)
def test_a_dart_document_that_cannot_be_read_is_a_failure(reply, expected):
    assert failure(lambda: document(Web(reply))) == expected


def test_a_dart_document_that_unpacks_too_large_is_refused():
    web = Web(zipped(" " * (20 * 1024 * 1024 + 1)))
    assert failure(lambda: document(web)) == ("BAD_REPLY", None)


@pytest.mark.parametrize(
    "junk",
    [
        *("<", "<style>", "<style ", "</td", "<br ", "<br>", "<table>", "</td>"),
        *("</p>", "<!-- -->", "<!", "<![CDATA[]]>", "--><b> </b>"),
    ],
)
def test_a_broken_document_takes_no_longer_than_a_good_one(junk):
    """Time that grows with the square of the size would be a minute or more."""
    web = Web(zipped("<p>처음</p>" + junk * (400_000 // len(junk))))
    started = time.perf_counter()
    assert document(web).startswith("처음")
    assert time.perf_counter() - started < 10


def test_a_style_that_never_ends_hides_the_rest():
    assert document(Web(zipped("<p>앞</p><style>p {}<p>뒤</p>"))) == "앞"


@pytest.mark.parametrize("opened", ["<!--", "<![CDATA["])
def test_a_comment_that_never_ends_hides_the_rest(opened):
    assert document(Web(zipped(f"<p>앞</p>{opened} <p>뒤</p>"))) == "앞"


# ── SEC ──────────────────────────────────────────────────────────────────────

TICKERS = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}


def submissions(**changes):
    recent = {
        "accessionNumber": ["0000320193-26-000100", "0000320193-26-000090"],
        "form": ["10-Q", "8-K"],
        "items": ["", "2.02,9.01"],
        "acceptanceDateTime": ["2026-10-30T10:01:02.000Z", "2026-10-29T20:30:41.000Z"],
        "reportDate": ["2026-09-26", "2026-10-29"],
        **changes,
    }
    return {"filings": {"recent": recent}}


def test_sec_filings():
    web = Web(TICKERS, submissions(), submissions())
    source = sec(web)
    found = source.filings("AAPL")
    assert [tuple(filing) for filing in found] == [
        (
            "0000320193-26-000100",
            "10-Q",
            (),
            datetime(2026, 10, 30, 10, 1, 2, tzinfo=timezone.utc),
            date(2026, 9, 26),
        ),
        (
            "0000320193-26-000090",
            "8-K",
            ("2.02", "9.01"),
            datetime(2026, 10, 29, 20, 30, 41, tzinfo=timezone.utc),
            None,
        ),
    ]
    source.filings("AAPL")
    assert [str(request.url) for request in web.requests] == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
    ]
    assert "@example.com" in web.requests[0].headers["user-agent"]


@pytest.mark.parametrize("day", ["", "1905-01-01", "0001-01-01", None])
def test_the_report_day_of_another_form_is_not_looked_at(day):
    """It is the day of an event or a trade there, and nobody asks for it."""
    for form in ("8-K", "4", "10-Q/A"):
        reply = submissions(form=["10-Q", form], reportDate=["2026-09-26", day])
        assert sec(Web(TICKERS, reply)).filings("AAPL")[1].report_day is None


def test_an_unknown_us_ticker_is_a_failure():
    assert failure(lambda: sec(Web(TICKERS)).filings("ZZZZ")) == (
        "UNKNOWN_TICKER",
        None,
    )


def test_a_share_class_ticker_is_found():
    tickers = {"0": {"cik_str": 1067983, "ticker": "BRK-B", "title": "x"}}
    web = Web(tickers, submissions())
    assert sec(web).filings("BRK.B")


@pytest.mark.parametrize(
    "replies",
    [
        ([],),
        ({"0": {"ticker": "AAPL"}},),
        ({"0": {"ticker": "AAPL", "cik_str": "x"}},),
        (b"no json",),
        (TICKERS, {}),
        (TICKERS, {"filings": {"recent": []}}),
        (TICKERS, submissions(form=["10-Q"])),
        (TICKERS, submissions(items=None)),
        (TICKERS, submissions(acceptanceDateTime=["2026-10-30", "x"])),
        (TICKERS, submissions(acceptanceDateTime=["2026-10-30T10:01:02", "x"])),
        (TICKERS, submissions(reportDate=["2026-13-01", ""])),
        (TICKERS, submissions(reportDate=["", "2026-10-29"])),  # which quarter?
        (TICKERS, submissions(reportDate=["9999-12-31", "2026-10-29"])),
        (
            TICKERS,
            submissions(
                acceptanceDateTime=["2026-10-30X10:01:02Z", "2026-10-29T20:30:41Z"]
            ),
        ),
        (
            TICKERS,
            {
                "filings": {
                    "recent": {name: [] for name in submissions()["filings"]["recent"]}
                }
            },
        ),
    ],
)
def test_a_sec_reply_that_cannot_be_trusted_is_a_failure(replies):
    assert failure(lambda: sec(Web(*replies)).filings("AAPL")) == ("BAD_REPLY", None)


# ── Yahoo ────────────────────────────────────────────────────────────────────


class FakeSession:
    """The part of a curl_cffi session the module uses."""

    def __init__(self, *answers, cookie=404, crumb=CRUMB):
        self.web = Web(*answers)
        self.front = {"fc.yahoo.com": cookie, "query1.finance.yahoo.com": crumb}
        self.calls = []

    def get(self, url, params=None, **options):
        request = httpx.Request("GET", url, params=params)
        self.calls.append((request, options))
        answer = self.front.get(request.url.host)
        if answer is None:
            return self.web(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, headers={"set-cookie": COOKIE})
        return httpx.Response(200, text=answer)


def events(days=(1799933400,), calls=(1799933400,), estimate=False, **changes):
    earnings = {
        "earningsDate": list(days),
        "earningsCallDate": list(calls),
        "isEarningsDateEstimate": estimate,
        "revenueAverage": 1,
        **changes,
    }
    earnings = {name: value for name, value in earnings.items() if value != "left out"}
    return {"quoteSummary": {"result": [{"calendarEvents": {"earnings": earnings}}]}}


def yahoo(session, budget=None, clock=None):
    clock = clock or Clock()
    return YahooSource(
        budget or CallBudget(), session=session, sleep=clock.sleep, clock=clock
    )


JAN14 = datetime(2027, 1, 14, 13, 30, tzinfo=timezone.utc)


def test_a_yahoo_calendar():
    session = FakeSession(events())
    source = yahoo(session)
    assert tuple(source.calendar("JPM")) == ((JAN14,), (JAN14,), False)
    source.calendar("AAPL")
    urls = [str(request.url.copy_with(query=None)) for request, _ in session.calls]
    assert urls == [
        "https://fc.yahoo.com/",
        "https://query1.finance.yahoo.com/v1/test/getcrumb",
        "https://query2.finance.yahoo.com/v10/finance/quoteSummary/JPM",
        "https://query2.finance.yahoo.com/v10/finance/quoteSummary/AAPL",
    ]
    assert session.calls[2][0].url.params["modules"] == "calendarEvents"
    assert session.calls[2][0].url.params["crumb"] == CRUMB
    assert all(options["allow_redirects"] is False for _, options in session.calls)


@pytest.mark.parametrize(
    "reply, expected",
    [
        (events(days=()), ((), (JAN14,), False)),
        (events(calls=()), ((JAN14,), (), False)),
        (events(earningsCallDate="left out"), ((JAN14,), (), False)),
        (events(estimate=True), ((JAN14,), (JAN14,), True)),
        (events(isEarningsDateEstimate="left out"), ((JAN14,), (JAN14,), None)),
        (events(estimate="false"), ((JAN14,), (JAN14,), None)),
    ],
)
def test_what_yahoo_may_leave_out(reply, expected):
    assert tuple(yahoo(FakeSession(reply)).calendar("JPM")) == expected


@pytest.mark.parametrize(
    "reply",
    [
        b"<html>consent</html>",
        {},
        {"quoteSummary": {"result": None, "error": {"code": "Not Found"}}},
        {"quoteSummary": {"result": []}},
        {"quoteSummary": {"result": [{}]}},
        {"quoteSummary": {"result": [{"calendarEvents": {}}]}},
        events(earningsDate="left out"),
        events(earningsDate=None),
        events(days=("2027-01-14",)),
        events(days=(True,)),
        events(days=({"raw": 1799933400},)),
        events(days=(10**15,)),
        events(calls=("2027-01-14",)),
        events(earningsCallDate=1799933400),
        events(earningsCallDate=None),  # it is there and says nothing readable
        events(days=(32536065600,)),  # 10 January 3001
        {"quoteSummary": {**events()["quoteSummary"], "error": {"code": "x"}}},
        events(calls=(10**15,)),
    ],
)
def test_a_yahoo_reply_that_cannot_be_trusted_is_a_failure(reply):
    source = yahoo(FakeSession(reply))
    assert failure(lambda: source.calendar("JPM")) == ("BAD_REPLY", None)


@pytest.mark.parametrize("crumb", ["", "<html>x</html>", "Too Many Requests", "x" * 65])
def test_without_a_crumb_yahoo_is_not_asked_again(crumb):
    session = FakeSession(events(), crumb=crumb)
    source = yahoo(session)
    assert failure(lambda: source.calendar("JPM")) == ("BAD_REPLY", None)
    assert failure(lambda: source.calendar("AAPL")) == ("SOURCE_STOPPED", None)
    assert len(session.calls) == 2


def test_a_redirect_to_the_consent_page_is_not_followed():
    session = FakeSession(302, cookie=302)
    assert failure(lambda: yahoo(session).calendar("JPM")) == ("HTTP_STATUS", 302)
    assert {request.method for request, _ in session.calls} == {"GET"}


def test_the_yahoo_session_is_made_only_when_it_is_needed(monkeypatch):
    made = []
    monkeypatch.setattr(
        sources, "_yahoo_session", lambda: made.append(1) or FakeSession(events())
    )
    clock = Clock()
    source = YahooSource(CallBudget(), sleep=clock.sleep, clock=clock)
    assert made == []
    source.calendar("JPM")
    source.calendar("JPM")
    assert made == [1]


def test_without_a_session_yahoo_fails_like_any_source(monkeypatch):
    made = []

    def broken():
        made.append(1)
        raise OSError("no certificates")

    monkeypatch.setattr(sources, "_yahoo_session", broken)
    budget = CallBudget()
    source = YahooSource(budget, sleep=Clock().sleep, clock=Clock())
    assert failure(lambda: source.calendar("JPM")) == ("TRANSPORT", None)
    assert failure(lambda: source.calendar("AAPL")) == ("SOURCE_STOPPED", None)
    assert made == [1] and budget.sent["YAHOO"] == 0


# ── Counting, stopping, waiting ──────────────────────────────────────────────


def test_a_call_is_counted_before_it_is_sent():
    budget = CallBudget()
    seen = []

    def answer(_request):
        seen.append(budget.sent["DART"])
        return NOTHING

    source = dart(Web(answer), budget=budget)
    source.filings("00126380", "I", FIRST, LAST)
    source.filings("00126380", "A", FIRST, LAST)
    assert seen == [1, 2]


def test_no_call_is_sent_past_the_limit():
    web = Web(NOTHING)
    budget = CallBudget({"DART": 2, "SEC": 1, "YAHOO": 1})
    source = dart(web, budget=budget)
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    call(), call()
    assert failure(call) == ("CALL_LIMIT", None)
    assert len(web.requests) == 2 and budget.sent == {"DART": 2, "SEC": 0, "YAHOO": 0}


def test_the_limits_of_a_round():
    assert CallBudget().limits == {"DART": 80, "SEC": 20, "YAHOO": 25}


@pytest.mark.parametrize("first", [500, 503, httpx.ConnectTimeout("x")])
def test_one_retry_after_two_seconds_and_it_is_counted(first):
    clock, budget = Clock(), CallBudget()
    web = Web(first, listing(row()))
    assert len(filings(web, budget=budget, clock=clock)) == 1
    assert budget.sent["DART"] == 2
    assert clock.slept == [2.0]


def test_nothing_is_waited_for_when_no_call_is_left():
    clock, web = Clock(), Web(500)
    budget = CallBudget({"DART": 1, "SEC": 1, "YAHOO": 1})
    assert failure(lambda: filings(web, budget=budget, clock=clock)) == (
        "CALL_LIMIT",
        None,
    )
    assert clock.slept == [] and len(web.requests) == 1


@pytest.mark.parametrize(
    "answer, expected",
    [
        (500, ("HTTP_STATUS", 500)),
        (httpx.ConnectError("x"), ("TRANSPORT", None)),
        (httpx.ReadTimeout("x"), ("TRANSPORT", None)),
    ],
)
def test_the_third_failed_call_in_a_row_stops_the_source(answer, expected):
    web = Web(answer)
    source = dart(web)
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    assert [failure(call) for _ in range(4)] == [expected] * 3 + [
        ("SOURCE_STOPPED", None)
    ]
    assert len(web.requests) == 6


def test_an_answered_call_ends_a_row_of_failures():
    web = Web(500, 500, 500, 500, 404, 500, 500, 500, 500, NOTHING)
    source = dart(web)
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    codes = [failure(call)[1] for _ in range(5)]
    assert codes == [500, 500, 404, 500, 500]
    assert call() == ()


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_refusal_stops_the_source_at_once(status):
    web = Web(status)
    source = dart(web)
    call = lambda: source.filings("00126380", "I", FIRST, LAST)  # noqa: E731
    assert failure(call) == ("HTTP_STATUS", status)
    assert failure(call) == ("SOURCE_STOPPED", None)
    assert len(web.requests) == 1


class Wire:
    """A server behind the real http.client: it sends the same bytes every time."""

    def __init__(self, monkeypatch, reply, close=lambda: None):
        self.sent, self.hosts, self.closed = [], [], 0
        wire = self

        class Socket:
            def sendall(self, data):
                wire.sent.append(data.decode("ascii"))

            def makefile(self, _mode):
                return io.BytesIO(reply)

            def close(self):
                wire.closed += 1
                close()

        def connect(self):
            wire.hosts.append(self.host)
            self.sock = Socket()

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)


def over_the_wire(source_class, *key):
    clock = Clock()
    source = source_class(*key, CallBudget(), sleep=clock.sleep, clock=clock)
    if source_class is DartSource:
        return lambda: source.filings("00126380", "I", FIRST, LAST)
    return lambda: source.filings("AAPL")


def http_reply(body, head="200 OK", *headers):
    lines = [f"HTTP/1.1 {head}", f"Content-Length: {len(body)}", *headers, "", ""]
    return "\r\n".join(lines).encode("latin-1") + body


def test_what_goes_over_the_wire(monkeypatch):
    nothing = json.dumps(NOTHING).encode()
    wire = Wire(monkeypatch, http_reply(nothing))
    assert over_the_wire(DartSource, KEY)() == ()
    assert wire.hosts == ["opendart.fss.or.kr"] and wire.closed == 1
    first, *headers = wire.sent[0].split("\r\n")
    assert first == (
        "GET /api/list.json?corp_code=00126380&pblntf_ty=I&bgn_de=20260907"
        f"&end_de=20261216&page_no=1&page_count=100&crtfc_key={KEY} HTTP/1.1"
    )
    assert "Host: opendart.fss.or.kr" in headers and "Accept-Encoding: gzip" in headers
    packed = http_reply(gzip.compress(nothing), "200 OK", "Content-Encoding: gzip")
    Wire(monkeypatch, packed)
    assert over_the_wire(DartSource, KEY)() == ()


NO_ANSWER = {
    "a body that cannot be unpacked": (b"not gzip", "Content-Encoding: gzip"),
    "half a packed body": (gzip.compress(b"x" * 99)[:-9], "Content-Encoding: gzip"),
    "a header that is no text": (b"", "Content-Encoding: \xff"),
    "a broken chunk": (b"what?", "Transfer-Encoding: chunked"),
    "a server that hangs up": (b"", "Connection: close"),
}


@pytest.mark.parametrize("what", NO_ANSWER)
@pytest.mark.parametrize("source", [(DartSource, KEY), (SecSource,)])
@pytest.mark.parametrize("status", [302, 401, 403, 429])
def test_the_status_counts_whatever_comes_after_it(monkeypatch, status, source, what):
    body, header = NO_ANSWER[what]

    def broken_close():
        raise OSError("already gone")

    reply = http_reply(body, f"{status} no", header)
    wire = Wire(monkeypatch, reply, close=broken_close)
    call = over_the_wire(*source)
    assert failure(call) == ("HTTP_STATUS", status)
    assert len(wire.sent) == 1
    again = ("HTTP_STATUS", 302) if status == 302 else ("SOURCE_STOPPED", None)
    assert failure(call) == again


@pytest.mark.parametrize("what", list(NO_ANSWER)[:2])
def test_an_answer_that_cannot_be_unpacked_is_a_bad_reply(monkeypatch, what):
    body, header = NO_ANSWER[what]
    wire = Wire(monkeypatch, http_reply(body, "200 OK", header))
    assert failure(over_the_wire(DartSource, KEY)) == ("BAD_REPLY", None)
    assert len(wire.sent) == 1


@pytest.mark.parametrize("interim", ["100 Continue", "103 Early Hints"])
def test_an_interim_answer_is_passed_over(monkeypatch, interim):
    """The answer is what comes after it, also when that is a refusal."""
    early = f"HTTP/1.1 {interim}\r\nLink: </a>; rel=preload\r\n\r\n".encode()
    Wire(monkeypatch, early + http_reply(json.dumps(NOTHING).encode()))
    assert over_the_wire(DartSource, KEY)() == ()
    wire = Wire(monkeypatch, early + http_reply(b"", "429 stop"))
    call = over_the_wire(DartSource, KEY)
    assert failure(call) == ("HTTP_STATUS", 429)
    assert failure(call) == ("SOURCE_STOPPED", None)
    assert len(wire.sent) == 1


def test_a_client_told_to_print_what_it_sends_prints_nothing_of_ours(
    monkeypatch, capfd
):
    """http.client can print every request, and the switch is one for all."""
    monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)
    wire = Wire(monkeypatch, http_reply(json.dumps(NOTHING).encode()))
    assert over_the_wire(DartSource, KEY)() == ()
    assert KEY in wire.sent[0]
    assert "".join(capfd.readouterr()) == ""


def test_an_answer_that_breaks_off_is_asked_for_again(monkeypatch):
    wire = Wire(monkeypatch, http_reply(b"{}", "200 OK")[:-1])
    assert failure(over_the_wire(DartSource, KEY)) == ("TRANSPORT", None)
    assert len(wire.sent) == wire.closed == 2


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_yahoo_refusal_counts_also_when_its_body_cannot_be_read(status):
    session = FakeSession(lambda _request: curl_error(61, status))
    source = yahoo(session)
    assert failure(lambda: source.calendar("JPM")) == ("HTTP_STATUS", status)
    assert failure(lambda: source.calendar("JPM")) == ("SOURCE_STOPPED", None)
    assert len(session.calls) == 3  # the cookie, the crumb, one question


def curl_error(code, status):
    """As curl_cffi 0.13 raises it: curl's code, and the answer so far."""
    error = OSError("made up")
    error.code, error.response = code, httpx.Response(status)
    return error


@pytest.mark.parametrize(
    "code, expected, asked",
    [(61, "BAD_REPLY", 1), (18, "TRANSPORT", 2), (28, "TRANSPORT", 2)],
)
def test_a_yahoo_answer_that_could_not_be_read(code, expected, asked):
    """Packed wrongly (61) it came and is no answer; cut off or late it did not."""
    session = FakeSession(lambda _request: curl_error(code, 200))
    assert failure(lambda: yahoo(session).calendar("JPM")) == (expected, None)
    assert len(session.calls) == 2 + asked


def test_a_list_of_tickers_that_cannot_be_read_is_asked_for_once():
    web = Web({})
    source = sec(web)
    assert failure(lambda: source.filings("AAPL")) == ("BAD_REPLY", None)
    for ticker in ("AAPL", "JPM"):
        assert failure(lambda t=ticker: source.filings(t)) == ("SOURCE_STOPPED", None)
    assert len(web.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_refusal_at_the_cookie_stops_yahoo(status):
    session = FakeSession(events(), cookie=status)
    source = yahoo(session)
    assert failure(lambda: source.calendar("JPM")) == ("HTTP_STATUS", status)
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [204, 301, 302, 404])
def test_only_200_is_an_answer(status):
    web = Web(status)
    assert failure(lambda: filings(web)) == ("HTTP_STATUS", status)
    assert len(web.requests) == 1


def test_stopping_one_source_leaves_the_others():
    budget = CallBudget()
    assert failure(lambda: filings(Web(429), budget=budget)) == ("HTTP_STATUS", 429)
    assert sec(Web(TICKERS, submissions()), budget=budget).filings("AAPL")


def test_calls_keep_their_distance():
    clock = Clock()
    source = dart(Web(NOTHING), clock=clock)
    for _ in range(3):
        source.filings("00126380", "I", FIRST, LAST)
    assert clock.slept == [0.5, 0.5]
    clock.now += 10
    source.filings("00126380", "I", FIRST, LAST)
    assert clock.slept == [0.5, 0.5]


@pytest.mark.parametrize(
    "name",
    ["crtfc_key", "api_KEY", "token", "Secret", "password", "auth", "crumb", "session"],
)
def test_a_parameter_named_like_a_secret_is_refused_before_any_call(name):
    web, budget = Web(NOTHING), CallBudget()
    source = dart(web, budget=budget)
    with pytest.raises(ValueError):
        source._get("https://opendart.fss.or.kr/api/list.json", {name: "x"})
    assert web.requests == [] and budget.sent["DART"] == 0


# ── The key and the crumb stay inside ────────────────────────────────────────


@pytest.mark.parametrize("text", [None, "", "short", KEY + "1", KEY[:-1] + "-"])
def test_without_a_usable_key_dart_is_not_called(tmp_path, monkeypatch, text):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    if text is not None:
        env_file.write_text(f"OTHER=1\nDART_API_KEY={text}\n", encoding="utf-8")
    key = read_dart_key(env_file)
    assert key is None
    web, budget = Web(NOTHING), CallBudget()
    assert failure(lambda: filings(web, key=key, budget=budget)) == ("NO_KEY", None)
    assert web.requests == [] and budget.sent["DART"] == 0


@pytest.mark.parametrize(
    "line",
    [f"DART_API_KEY={KEY}", f'DART_API_KEY="{KEY}"', f"export DART_API_KEY='{KEY}' "],
)
def test_the_key_is_read_from_its_one_line(tmp_path, monkeypatch, line):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"# x\nOLD_DART_API_KEY=no\n{line}\n", encoding="utf-8-sig")
    assert read_dart_key(env_file) == KEY
    monkeypatch.setenv("DART_API_KEY", KEY[::-1])
    assert read_dart_key(env_file) == KEY[::-1]


def everything_in(error: BaseException) -> str:
    """Every text an exception and what hangs on it can give away."""
    parts = ["".join(traceback.format_exception(error))]
    waiting, seen = [error], set()
    while waiting:
        item = waiting.pop()
        if id(item) in seen or item is None:
            continue
        seen.add(id(item))
        parts += [str(item), repr(item), repr(getattr(item, "__dict__", ""))]
        if isinstance(item, BaseException):
            parts.append(repr(item.args))
            waiting += [item.__cause__, item.__context__]
    return "\n".join(parts)


@pytest.mark.parametrize(
    "answer",
    [200, 302, 404, 429, 500, httpx.ConnectError("boom"), httpx.ReadTimeout("boom")],
)
def test_the_dart_key_stays_inside(caplog, answer):
    web = Web(answer)
    source = dart(web)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(SourceError) as caught:
            source.filings("00126380", "I", FIRST, LAST)
    assert KEY in str(web.requests[0].url)  # it was sent
    error = caught.value
    assert error.__context__ is None and error.__cause__ is None
    assert KEY not in everything_in(error) + caplog.text + repr(source)


def test_a_body_that_echoes_the_key_stays_inside(caplog):
    web = Web(lambda request: f"not json {request.url}".encode())
    with caplog.at_level(logging.DEBUG), pytest.raises(SourceError) as caught:
        filings(web)
    assert KEY not in everything_in(caught.value) + caplog.text


@pytest.mark.parametrize(
    "reply",
    [
        "HTTP/1.1 200 OK\r\nX-Asked: {url}\r\n\r\nnot json {url}",
        "HTTP/1.1 302 Found\r\nLocation: {url}\r\n\r\n",
        "HTTP/1.1 404 no such page: {url}\r\n\r\n",
        "HTTP/1.1 429 {url}\r\nRetry-After: {url}\r\n\r\n",
        "HTTP/1.1 {url}\r\n\r\n",
        "HTTP/1.1 200 OK\r\nContent-Length: {url}\r\n\r\n",
        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{url}\r\n",
        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n{url}\r\n\r\n",
        "{url}",  # not HTTP at all
    ],
)
def test_a_server_that_sends_the_address_back_gives_nothing_away(
    caplog, capfd, monkeypatch, reply
):
    """Whatever part of the answer the key comes back in: no log, no exception."""
    url = f"https://opendart.fss.or.kr/api/list.json?crtfc_key={KEY}"
    wire = Wire(monkeypatch, reply.format(url=url).encode())
    with caplog.at_level(logging.DEBUG), pytest.raises(SourceError) as caught:
        over_the_wire(DartSource, KEY)()
    assert KEY in wire.sent[0]
    told = everything_in(caught.value) + caplog.text + "".join(capfd.readouterr())
    assert KEY not in told


class CurlLikeError(Exception):
    """Like curl_cffi's errors: the response, address included, hangs on it."""

    def __init__(self, request):
        super().__init__(f"failed: {request.url}")
        self.response = httpx.Response(500, request=request)


@pytest.mark.parametrize("answer", [404, 500, CurlLikeError, b"no json"])
def test_the_crumb_and_the_cookie_stay_inside(caplog, answer):
    session = FakeSession(answer)
    with caplog.at_level(logging.DEBUG), pytest.raises(SourceError) as caught:
        yahoo(session).calendar("JPM")
    assert CRUMB in session.calls[2][0].url.params["crumb"]
    error = caught.value
    assert error.__context__ is None and error.__cause__ is None
    told = everything_in(error) + caplog.text
    assert CRUMB not in told and "cRuMb" not in told and COOKIE not in told


def test_an_error_says_only_source_code_and_status():
    error = SourceError("DART", "HTTP_STATUS", 500)
    assert str(error) == "DART HTTP_STATUS 500"
    assert str(SourceError("YAHOO", "TRANSPORT")) == "YAHOO TRANSPORT"
    with pytest.raises(ValueError):
        SourceError("DART", "https://opendart.fss.or.kr")


def test_replies_are_plain_json_shapes():
    # The fakes above must keep matching what json gives back.
    assert json.loads(json.dumps(events())) == events()
