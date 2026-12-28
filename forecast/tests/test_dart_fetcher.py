from __future__ import annotations

import logging
import socket
import threading
import traceback

import httpx
import pytest

from forecast.pipeline import dart_fetcher
from forecast.pipeline.dart_fetcher import extract_quarterly_actual


SEGMENT_SPLIT = {"dram": 0.70, "nand": 0.25, "other": 0.05}


def test_q4_is_annual_minus_q3_cumulative(sk_hynix_dart_raw, sk_hynix_dart_q3_raw):
    actual = extract_quarterly_actual(
        sk_hynix_dart_raw,
        "2024Q4",
        q3_raw_dart=sk_hynix_dart_q3_raw,
        segment_revenue_split=SEGMENT_SPLIT,
    )

    assert actual["revenue_total"] == pytest.approx(19_767.035)
    assert actual["gross_profit"] == pytest.approx(10_365.653)
    assert actual["operating_profit"] == pytest.approx(8_082.796)


def test_q3_uses_standalone_quarter_amount(sk_hynix_dart_q3_raw):
    actual = extract_quarterly_actual(
        sk_hynix_dart_q3_raw,
        "2024Q3",
        segment_revenue_split=SEGMENT_SPLIT,
    )

    assert actual["revenue_total"] == pytest.approx(17_573.069)
    assert [segment["segment_id"] for segment in actual["revenue_by_segment"]] == ["dram", "nand", "other"]


FAKE_KEY = "FAKEKEY0" * 5


def _status(status: int, **headers: str):
    return lambda request: httpx.Response(status, headers=headers, request=request)


def _error_body(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "010", "message": f"bad url {request.url}"}, request=request)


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


class _FalsyError(Exception):
    def __bool__(self) -> bool:
        return False


def _falsy_cause(request: httpx.Request) -> httpx.Response:
    raise httpx.RemoteProtocolError(f"broken: {request.url}", request=request) from _FalsyError(f"sent {request.url}")


class _SealedError(Exception):
    """Refuses "error.args = ...", as an error that is a frozen dataclass does."""

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"cannot assign to field {name!r}")


def _sealed_cause(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"down: {request.url}", request=request) from _SealedError(f"sent {request.url}")


def _not_text(request: httpx.Request) -> httpx.Response:
    """A body that repeats the request and is not UTF-8: the error keeps the bytes as an arg."""
    return httpx.Response(200, content=str(request.url).encode() + b"\xff", request=request)


# httpx writes the request URL into the text of HTTPStatusError, and a server can
# repeat the URL it was sent in a redirect, in an error body or in a broken answer.
ANSWERS = {
    "403": _status(403),
    "429": _status(429),
    "500": _status(500),
    "redirect": _status(302, location=f"/moved?crtfc_key={FAKE_KEY}"),
    "redirect-after-a-quote": _status(302, location=f"/m?x=a'b&crtfc_key={FAKE_KEY}"),
    "redirect-as-an-invalid-port": _status(302, location=f"https://example.test:{FAKE_KEY}/path"),
    "error-body": _error_body,
    "malformed-answer": _malformed,
    "malformed-answer-with-a-falsy-cause": _falsy_cause,
    "error-with-a-cause-that-refuses-a-change": _sealed_cause,
    "body-that-is-not-text": _not_text,
}


def _serve(monkeypatch, tmp_path, respond, key: str = FAKE_KEY) -> list[str]:
    """Make httpx.get() answer with respond(request); returns the URLs requested."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return respond(request)

    def get(url, params=None, timeout=None):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return client.get(url, params=params)

    monkeypatch.setattr(dart_fetcher.httpx, "get", get)
    monkeypatch.setattr(dart_fetcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(dart_fetcher, "CACHE_DIR", tmp_path)
    monkeypatch.setenv("DART_API_KEY", key)
    return sent


@pytest.mark.parametrize("respond", ANSWERS.values(), ids=ANSWERS.keys())
def test_api_key_is_in_neither_the_log_nor_the_raised_error(monkeypatch, caplog, tmp_path, respond):
    sent = _serve(monkeypatch, tmp_path, respond)

    with pytest.raises((httpx.HTTPError, RuntimeError, UnicodeDecodeError)) as raised:
        dart_fetcher.fetch_quarterly_financials("00164779", 2024, "11011")
    with caplog.at_level(logging.WARNING):
        assert dart_fetcher.fetch_quarterly_actuals_series("00164779", 2024, 2024, SEGMENT_SPLIT, skip_unavailable=True) == []

    assert len(sent) == 3 + 4 * 3  # three tries for the one report, then for each of four quarters
    assert all(FAKE_KEY in url for url in sent)  # the key was sent in the query
    assert "skipping 2024Q1" in caplog.text
    assert FAKE_KEY not in caplog.text
    shown = str(raised.value) + repr(raised.value) + "".join(traceback.format_exception(raised.value))
    assert FAKE_KEY not in shown
    assert "***" in str(raised.value) + repr(raised.value)  # the error did hold it


def test_api_key_that_needs_encoding_is_masked_in_the_form_it_was_sent(monkeypatch, tmp_path):
    odd_key = "FAKE KEY+/=" + "0" * 30
    sent = _serve(monkeypatch, tmp_path, _status(500), key=odd_key)

    with pytest.raises(httpx.HTTPStatusError) as raised:
        dart_fetcher.fetch_quarterly_financials("00164779", 2024, "11011")

    assert odd_key not in sent[0] and "0" * 30 in sent[0]  # it travelled percent-encoded
    assert "0" * 30 not in str(raised.value) + repr(raised.value)


def test_api_key_in_the_error_chain_httpx_really_raises_is_masked(monkeypatch, tmp_path):
    # Not MockTransport: a socket on 127.0.0.1 answers with a broken status line that
    # repeats the request line, and httpx, httpcore and h11 build the chain themselves.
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
                connection.settimeout(0.1)  # accept() hands out a socket that waits for ever
                head = b""
                # the whole request, so the close is clean
                while b"\r\n\r\n" not in head and not stop.is_set():
                    try:
                        chunk = connection.recv(65536)
                    except TimeoutError:
                        continue
                    if not chunk:
                        break
                    head += chunk
                connection.sendall(b"HTTP/1.1 " + head.split(b"\r\n")[0] + b"\r\n\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    monkeypatch.setattr(dart_fetcher, "API_URL", f"http://127.0.0.1:{server.getsockname()[1]}/api/x.json")
    monkeypatch.setattr(dart_fetcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(dart_fetcher, "CACHE_DIR", tmp_path)
    try:
        with pytest.raises(httpx.RemoteProtocolError) as raised:
            dart_fetcher.fetch_quarterly_financials("00164779", 2024, "11011")
    finally:
        stop.set()
        thread.join(timeout=5)
        server.close()

    assert not thread.is_alive()
    assert "***" in str(raised.value)
    shown = str(raised.value) + repr(raised.value) + "".join(traceback.format_exception(raised.value))
    assert FAKE_KEY not in shown
