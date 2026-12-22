---
paths: ["pipeline/**/*.py"]
---

# Pipeline (Data Collection) Gotchas

IO lives here (DART, SEC EDGAR, Yahoo Finance). `engine/` stays pure.

## Profile Generation

- `--auto` overwrites the entire profile YAML. Never use on hand-crafted test profiles (`_template`, `nav_test`, `multiples_test`, `kb_financial_rim`) or profiles with manual `valuation_method` override (e.g., `kb_financial` DDM).
- Silent zero defaults: `liabilities: 0` or `de_ratio: 0` in consolidated data is almost always a data ingestion error for operating companies — verify before running valuation.

## DART (KR)

- DART `parse_financial_statements()` includes `capex` key only when a matching PPE-acquisition account is found in CF items; if absent, key is not created and `profile_generator` falls back to `capex_to_da=1.10`. DART investing outflows are reported negative — stored via `abs()`.
- `estimate_borrowings()` is called inside `parse_financial_statements()` — `gross_borr`/`net_borr` are included in the DART result automatically. Calling it again externally on the same items double-counts debt.

## Yahoo Finance / yfinance

- `get_market_cap()` (`pipeline/yahoo_finance.py`) returns raw currency units (full KRW or USD, not millions). `scoring.py _fetch_market_cap_usd` divides raw KRW by `_KRW_TO_USD=1350` — do not pre-convert to millions before passing.
- `pipeline/yfinance_fetcher.py` calls `yf.Ticker().info` which may return price but omit `marketCap` for KR tickers. When `market_cap_raw == 0`, the KR path breaks out of the retry loop and falls back to `get_quote_summary()`. The `if market == "KR" and not market_cap_raw: break` guard enables this fallback — do not remove it.

## Earnings Calendar Calls (earnings_sources.py, K-1C-3)

- Every outside call of the earnings calendar is here. It does not use `api_guard.py`, `dart_client.py` or yfinance: those put the DART key into the URL that gets logged, or turn an error into an empty answer.
- DART and SEC are called through `http.client` (`_https_get`), not httpx: httpx and httpcore log the address they call and the bytes they get, and a server can send the address back, key included, in any part of its answer (a `Location`, the status line, a broken chunk). Filtering those logs was tried twice and leaked twice. Do not move these calls to httpx or requests. Do not pass the key as a parameter (a parameter named like a secret raises `ValueError`), and do not log or re-raise the original exception: a `SourceError` has a source, a code and a status, nothing else.
- "Nothing there" has exactly two forms: DART status `013`, and an empty `earningsDate` list from Yahoo. Everything else that cannot be read is `BAD_REPLY`, also a page of `000` without rows, a page count that changes between pages, a filing day outside the question, a 10-Q without a period or about days after its filing, and `earningsCallDate: null`. Do not loosen one of these to make a round pass; look at the reply first.
- Calls are counted before they are sent, retries included, against a limit per round. One retry, for a transport error or a 5xx. 401, 403, 429, a DART status about the key or quota, or three failed calls in a row stop the source for the round. The status is read before the body: a refusal with a broken body is still a refusal. A 200 that cannot be unpacked is `BAD_REPLY` and not asked for again.
- Yahoo: cookie, crumb, then `quoteSummary` through `curl_cffi`, redirects never followed (a consent page is not accepted). `isEarningsDateEstimate` counts as confirmed only when it is exactly `false`.

## Caching & Data Sharing

- **Persistent ticker cache**: KR ticker → KOSPI/KOSDAQ resolution persists to `.cache/kr_tickers.json`. No TTL needed (exchange assignments are permanent).
- **Pipeline data sharing**: Scoring phase `market_cap_usd` flows into valuation via `scored_data` parameter in `auto_analyze()`.
