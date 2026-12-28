"""An API key sent in the query string must not reach a log line or an error text.

httpx puts the whole request URL into the text of HTTPStatusError, and DART and
EDINET take their key as a query parameter. That text was logged by the retry
warning of api_guard() and again by the callers that log what was raised. A
server can also repeat what it was sent in a redirect, in an error body or in
an answer it breaks.

Fake keys and httpx.MockTransport. One test opens a socket, on 127.0.0.1 only:
nothing here reaches the network.
"""

from __future__ import annotations

import logging
import socket
import threading
import traceback
from datetime import date
from pathlib import Path

import httpx
import pytest

import pipeline.api_guard as api_guard_module
from pipeline import dart_client, edinet_client
from pipeline.api_guard import ApiGuard, api_guard
from pipeline.data_fetcher import CompanyIdentity, DataFetcher

FAKE_KEY = "FAKEKEY0" * 5  # DART
EDINET_FAKE_KEY = "FAKEEDI1" * 5  # another value: each provider is masked with its own


@pytest.fixture(autouse=True)
def sleeps(tmp_path: Path, monkeypatch) -> list[float]:
    """Fresh guard, files under tmp_path, the fake key; waits are recorded, not slept."""
    waited: list[float] = []
    ApiGuard._reset_singleton()
    monkeypatch.setattr(api_guard_module, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(api_guard_module, "_USAGE_FILE", tmp_path / "api_usage.json")
    monkeypatch.setattr(api_guard_module, "_USAGE_LOCK", tmp_path / "api_usage.lock")
    monkeypatch.setattr(api_guard_module.time, "sleep", waited.append)
    monkeypatch.setattr(api_guard_module.random, "uniform", lambda low, high: 0.0)
    monkeypatch.setattr(dart_client, "_CORP_CODE_CACHE", tmp_path / "corpCode.xml")
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    monkeypatch.setenv("EDINET_API_KEY", EDINET_FAKE_KEY)
    yield waited
    ApiGuard._reset_singleton()


def _serve(monkeypatch, respond) -> list[httpx.Request]:
    """Make httpx.get() answer with respond(request); returns the requests seen."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)

    def get(url, params=None, timeout=None):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return client.get(url, params=params)

    monkeypatch.setattr(httpx, "get", get)
    return seen


def _sent_key(request: httpx.Request) -> str:
    params = request.url.params
    return params.get("crtfc_key") or params["Subscription-Key"]


def _status(status: int, **headers: str):
    """An answer with this status. {key} in a header is the key the request carried."""

    def respond(request: httpx.Request) -> httpx.Response:
        key = _sent_key(request)
        sent = {name: value.replace("{key}", key) for name, value in headers.items()}
        return httpx.Response(status, headers=sent, request=request)

    return respond


def _shown(exc: BaseException) -> str:
    """Every form in which an error reaches a log, a console or a file."""
    return str(exc) + repr(exc) + "".join(traceback.format_exception(exc))


def _holds_a_key(text: str) -> bool:
    return FAKE_KEY in text or EDINET_FAKE_KEY in text


CALLS = {
    "dart-financials": lambda: dart_client.get_financial_statements("00126380", 2024),
    "dart-document": lambda: dart_client.get_report_document("20250311001085"),
    "dart-company": lambda: dart_client.get_single_company_info("00126380"),
    "dart-shares": lambda: dart_client.get_stock_total_info("00126380", 2024),
    "dart-corp-code": lambda: dart_client._load_corp_code_xml(),
    "edinet-list": lambda: edinet_client.get_document_list(date(2026, 6, 20)),
    "edinet-document": lambda: edinet_client.download_xbrl_zip("S100TEST"),
}
ONE_OF_EACH = ("dart-company", "dart-corp-code", "edinet-list")


@pytest.mark.parametrize("status", [302, 403, 429, 500, 503])
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_key_is_in_neither_the_log_nor_the_raised_error(
    monkeypatch, caplog, call, status
):
    # httpx quotes the redirect target in the error text as well
    headers = {"location": "/moved?crtfc_key={key}"} if status == 302 else {}
    requests = _serve(monkeypatch, _status(status, **headers))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPStatusError) as raised:
            call()

    assert _holds_a_key(str(requests[0].url))  # the key was sent in the query
    assert not _holds_a_key(caplog.text)
    assert not _holds_a_key(_shown(raised.value))
    # What a reader of the log needs is still there.
    assert str(status) in str(raised.value)
    assert requests[0].url.host in str(raised.value)
    assert raised.value.response.status_code == status


# Where a server could repeat the key. The fifth is not a status error: httpx
# refuses the Location itself and quotes the refused part.
REPEATED = {
    "after-a-quote": "/m?x=a'b&crtfc_key={key}",
    "after-a-double-quote": '/m?x=a"b&crtfc_key={key}',
    "after-a-space": "/m?x=a b&crtfc_key={key}",
    "encoded-question-mark": "/m%3Fcrtfc_key%3D{key}",
    "as-an-invalid-port": "https://example.test:{key}/path",
}


@pytest.mark.parametrize("location", REPEATED.values(), ids=REPEATED.keys())
@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_key_repeated_in_a_redirect_is_masked_wherever_it_stands(
    monkeypatch, caplog, name, location
):
    _serve(monkeypatch, _status(302, location=location))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPError) as raised:
            CALLS[name]()

    assert not _holds_a_key(caplog.text)
    assert not _holds_a_key(_shown(raised.value))
    assert "***" in str(raised.value)  # the text did hold it


@pytest.mark.parametrize("name", ["dart-financials", "dart-company", "edinet-list"])
def test_key_repeated_in_an_error_body_is_masked(monkeypatch, caplog, name):
    def respond(request: httpx.Request) -> httpx.Response:
        body = {
            "status": "010",
            "statusCode": "400",
            "message": f"bad url {request.url}",
        }
        return httpx.Response(200, json=body, request=request)

    _serve(monkeypatch, respond)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="bad url") as raised:
            CALLS[name]()

    assert not _holds_a_key(caplog.text)
    assert not _holds_a_key(_shown(raised.value))
    assert "***" in str(raised.value)


@pytest.mark.parametrize("name", ["dart-company", "edinet-list"])
def test_key_in_a_body_that_is_not_text_is_masked(monkeypatch, name):
    def respond(request: httpx.Request) -> httpx.Response:
        body = str(request.url).encode() + b"\xff"  # not UTF-8
        return httpx.Response(200, content=body, request=request)

    _serve(monkeypatch, respond)

    # The error keeps the bytes it could not read as an arg, and repr() shows them.
    with pytest.raises(UnicodeDecodeError) as raised:
        CALLS[name]()

    assert any(isinstance(arg, bytes) and b"***" in arg for arg in raised.value.args)
    assert not _holds_a_key(_shown(raised.value))


def _malformed(request: httpx.Request) -> httpx.Response:
    """A broken status line that repeats the request, in the shape httpx raises it.

    httpcore gives the h11 error to its own error as the only arg and hides the
    context; httpx raises from that one with the same text.
    """
    try:
        try:
            raise ValueError(f"illegal status line: {request.url}")  # h11's
        except ValueError as inner:
            raise OSError(inner) from None  # httpcore's
    except OSError as cause:
        raise httpx.RemoteProtocolError(str(cause), request=request) from cause


@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_key_in_a_chained_error_is_masked_too(monkeypatch, caplog, name):
    _serve(monkeypatch, _malformed)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.RemoteProtocolError) as raised:
            CALLS[name]()

    cause = raised.value.__cause__
    assert isinstance(cause, OSError) and "***" in str(cause)
    assert not _holds_a_key(caplog.text)
    # A traceback prints the cause as well.
    assert not _holds_a_key(_shown(raised.value))


@pytest.fixture
def echoing_server(monkeypatch):
    """A server on 127.0.0.1 whose status line is broken and repeats the request line."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.1)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                # accept() hands out a socket that waits for ever.
                connection.settimeout(0.1)
                head = b""
                # The whole request is read, so that the close is a clean one.
                while b"\r\n\r\n" not in head and not stop.is_set():
                    try:
                        chunk = connection.recv(65536)
                    except TimeoutError:
                        continue
                    if not chunk:
                        break
                    head += chunk
                line = head.split(b"\r\n")[0]
                connection.sendall(b"HTTP/1.1 " + line + b"\r\n\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    stop.set()
    thread.join(timeout=5)
    server.close()
    assert not thread.is_alive()


def test_key_in_the_error_chain_httpx_really_raises_is_masked(
    monkeypatch, caplog, echoing_server
):
    # Not MockTransport: the chain is built by httpx, httpcore and h11 themselves.
    monkeypatch.setattr(dart_client, "DART_BASE", f"{echoing_server}/api")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.RemoteProtocolError) as raised:
            dart_client.get_single_company_info("00126380")

    assert "***" in str(raised.value)
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in _shown(raised.value)


class _FalsyError(Exception):
    def __bool__(self) -> bool:
        return False


def test_cause_that_is_falsy_is_followed_as_well(monkeypatch):
    def respond(request: httpx.Request) -> httpx.Response:
        cause = _FalsyError(f"sent {request.url}")
        raise httpx.RemoteProtocolError("broken", request=request) from cause

    _serve(monkeypatch, respond)

    with pytest.raises(httpx.RemoteProtocolError) as raised:
        dart_client.get_single_company_info("00126380")

    assert "***" in str(raised.value.__cause__)
    assert FAKE_KEY not in _shown(raised.value)


def test_an_error_in_the_chain_that_holds_no_key_is_not_touched(monkeypatch):
    _serve(monkeypatch, _status(403))
    outer = LookupError("something else", {"not": "text"})
    args_before = outer.args

    try:
        raise outer
    except LookupError:
        with pytest.raises(httpx.HTTPStatusError) as raised:
            dart_client.get_single_company_info("00126380")

    assert raised.value.__context__ is outer
    assert outer.args is args_before


class _SealedError(Exception):
    """Refuses "error.args = ...", as an error that is a frozen dataclass does."""

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"cannot assign to field {name!r}")


def _sealed_itself() -> None:
    raise _SealedError(f"sent crtfc_key={FAKE_KEY}")


def _sealed_as_the_cause() -> None:
    raise httpx.ConnectError("down") from _SealedError(f"sent crtfc_key={FAKE_KEY}")


# What is raised and how often the call is tried: the sealed error is not one
# that api_guard() retries, a connection error is (max_retries=3 for dart).
SEALED = {
    "the-error-raised": (_sealed_itself, _SealedError, 1),
    "its-cause": (_sealed_as_the_cause, httpx.ConnectError, 4),
}


@pytest.mark.parametrize("case", SEALED.values(), ids=SEALED.keys())
def test_error_that_refuses_a_change_of_its_args_is_masked_as_well(caplog, case):
    fail, raised_type, tries = case
    calls: list[int] = []

    @api_guard("dart")
    def call():
        calls.append(1)
        fail()

    with caplog.at_level(logging.WARNING):
        with pytest.raises(raised_type) as raised:
            call()

    # Tried and counted as any other error: the masking raises nothing of its own.
    assert len(calls) == tries
    assert ApiGuard.get()._circuits["dart"].consecutive_failures == 1
    assert not _holds_a_key(caplog.text)
    assert not _holds_a_key(_shown(raised.value))
    assert "***" in _shown(raised.value)  # the text did hold it


def test_key_that_changes_while_the_call_retries_is_masked_too(monkeypatch, caplog):
    later_key = "LATERKEY" * 5

    def respond(request: httpx.Request) -> httpx.Response:
        monkeypatch.setenv("DART_API_KEY", later_key)  # read again by the next attempt
        return httpx.Response(500, request=request)

    requests = _serve(monkeypatch, respond)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPStatusError) as raised:
            dart_client.get_single_company_info("00126380")

    assert FAKE_KEY in str(requests[0].url) and later_key in str(requests[-1].url)
    assert FAKE_KEY not in caplog.text and later_key not in caplog.text
    assert later_key not in _shown(raised.value)


def test_key_that_needs_encoding_is_masked_in_the_form_it_was_sent(monkeypatch, caplog):
    odd_key = "FAKE KEY+/=" + "0" * 30
    monkeypatch.setenv("DART_API_KEY", odd_key)
    requests = _serve(monkeypatch, _status(500))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPStatusError) as raised:
            dart_client.get_single_company_info("00126380")

    assert odd_key not in str(requests[0].url)  # it travelled percent-encoded
    assert "0" * 30 in str(requests[0].url)
    assert "0" * 30 not in caplog.text + _shown(raised.value)


def test_only_the_key_is_taken_out_of_the_text(monkeypatch):
    requests = _serve(monkeypatch, _status(403))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        dart_client.get_single_company_info("00126380")

    with pytest.raises(httpx.HTTPStatusError) as unguarded:  # what httpx wrote
        httpx.Response(403, request=requests[0]).raise_for_status()
    assert FAKE_KEY in str(unguarded.value)
    assert str(raised.value) == str(unguarded.value).replace(FAKE_KEY, "***")
    assert "corp_code=00126380" in str(raised.value)
    # Type, response and request are the ones httpx made.
    assert raised.value.request is requests[0]
    assert raised.value.response.request is requests[0]


def test_retries_waits_and_counts_are_as_before(monkeypatch, caplog, sleeps):
    requests = _serve(monkeypatch, _status(500))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(httpx.HTTPStatusError):
            dart_client.get_single_company_info("00126380")

    retries = [r.getMessage() for r in caplog.records if ": retry " in r.getMessage()]
    assert len(requests) == 4  # max_retries=3 for dart
    assert len(retries) == 3
    assert all("500 Internal Server Error" in line for line in retries)
    assert sleeps == [2.0, 4.0, 8.0]  # base_delay 2.0, doubled; the jitter is 0 here
    guard = ApiGuard.get()
    circuit = guard._circuits["dart"]
    assert guard.get_usage_summary()["dart"]["calls"] == 1
    assert (circuit.status, circuit.consecutive_failures) == ("closed", 1)


def test_retry_after_is_still_honoured(monkeypatch, sleeps):
    requests = _serve(monkeypatch, _status(429, **{"retry-after": "7"}))

    with pytest.raises(httpx.HTTPStatusError):
        edinet_client.get_document_list(date(2026, 6, 20))

    assert len(requests) == 4
    assert sleeps == [7.0, 7.0, 7.0]


def test_caller_that_logs_the_raised_error_shows_no_key(monkeypatch, caplog):
    _serve(monkeypatch, _status(500))
    identity = CompanyIdentity(
        name="unlisted", market="KR", corp_code="00126380", legal_status="비상장"
    )

    with caplog.at_level(logging.WARNING):
        assert DataFetcher()._fetch_kr(identity, [2024]) == {}

    assert "2024년 데이터 수집 실패" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_provider_without_a_key_in_the_query_is_untouched():
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat?x=1")
    original = f"Client error '403 Forbidden?Policy' for url '{request.url}' {FAKE_KEY}"

    @api_guard("openrouter")
    def refused():
        response = httpx.Response(403, request=request)
        raise httpx.HTTPStatusError(original, request=request, response=response)

    with pytest.raises(httpx.HTTPStatusError) as raised:
        refused()
    assert str(raised.value) == original


NO_DATA = {
    # the documented case: HTTP 200, DART status 013
    "api-answer": lambda request: httpx.Response(
        200,
        json={"status": "013", "message": "조회된 데이타가 없습니다."},
        request=request,
    ),
    # record_failure() reads the text after the key was masked in it
    "text-that-also-held-the-key": _status(
        302, location="/m?msg=No data&crtfc_key={key}"
    ),
}


@pytest.mark.parametrize("respond", NO_DATA.values(), ids=NO_DATA.keys())
def test_dart_no_data_answer_still_does_not_count_as_a_failure(monkeypatch, respond):
    _serve(monkeypatch, respond)

    for _ in range(5):  # failure_threshold is 3
        with pytest.raises((RuntimeError, httpx.HTTPStatusError)) as raised:
            dart_client.get_single_company_info("00126380")
        assert FAKE_KEY not in _shown(raised.value)

    guard = ApiGuard.get()
    circuit = guard._circuits["dart"]
    assert (circuit.status, circuit.consecutive_failures) == ("closed", 0)
    assert guard.get_usage_summary()["dart"]["calls"] == 0
