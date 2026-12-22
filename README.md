# Business Valuation Tool

AI-powered corporate valuation platform supporting Korean (KOSPI/KOSDAQ) and US (NYSE/NASDAQ) markets. Combines quantitative financial modeling with LLM-driven scenario analysis to produce institutional-grade valuation reports.

**7 valuation methods** | **48 tracked root YAML profiles** | **BVT, forecast, and calibration test suites**

See [TODO.md](TODO.md) for verified completion status, pending work, and review evidence.

## Highlights

- **End-to-end automation**: Company name → data collection → AI analysis → probability-weighted valuation → Excel report
- **Dual-market data pipeline**: DART OpenAPI (Korea) + SEC EDGAR XBRL (US) + Yahoo Finance
- **Two-Pass scenario design**: Haiku classification → Sonnet refinement with multi-variable news drivers and correlation dampening
- **Market data calibration**: FRED macro signals, analyst consensus, FinBERT sentiment, and options IV injected into scenario prompts to anchor LLM outputs against observable data
- **Backtesting infrastructure**: Prediction snapshots at T0 → outcome tracking at T+3m/6m/12m → 6 calibration metrics with A/B comparison

## Forward Earnings Layer (`forecast/`)

The embedded forward-earnings layer projects quarterly and annual EPS, compares the model with consensus, backtests prior quarters, and produces a sensitivity bridge for the valuation engine. See [`forecast/README.md`](forecast/README.md) for commands and methodology, or open the [interactive HTML report example](forecast/reports/sk_hynix_20260624.html) locally.

## Representative Case: SK Ecoplant

`profiles/sk_ecoplant.yaml` — 1조 원 규모 CPS·RCPS 자본조달 구조의 시나리오별 가치 평가 사례. 자본구조 전제와 사업 전제를 한 모델 위에서 함께 다룬다.

- **Capital structure**: CPS 6,000억 + RCPS 4,000억 (총 1조 원, FI 보유)
- **Three scenarios** (probability-weighted; IPO withdrawn in all three):
  - Base. 자력 상환 — CPS 질서있는 상환, FI IRR 5%, DLOM 15% (prob 65%)
  - Bull. 상환 + 하이테크 마진 정착 — 세그먼트 EBITDA +15%, DLOM 12% (prob 20%)
  - Bear. 상환 지연·분쟁 잔존 — FI IRR 12%, 세그먼트 EBITDA −10%, DLOM 25% (prob 15%)
- **Cross-validation**: Segment-level SOTP (HI 8.0× / GAS 10.0× / ALC 13.0× / SOL 5.0×) vs DCF
- **Adjustments**: scenario DLOM as above (Monte Carlo mean 17%, σ 5%), small-cap premium, holding-company discount
- **Output**: Excel report with scenario tables, sensitivity, Monte Carlo (10K runs), reconciliation notes

Reproduce: `python cli.py --profile profiles/sk_ecoplant.yaml --excel`

> **Superseded conclusion (Sep 2026).** This profile is the July 2026 snapshot and has not been updated. A later review (R10, Sep 4, 2026) floored equity value at zero, used a fully diluted share count, re-treated non-controlling interests in proportion to EV, fixed DLOM at 15% across scenarios and capped the bull-case Asset Lifecycle multiple at 6.0×. That moved the probability-weighted value to ₩42,098 per share, 9.5% below the ₩46,500 OTC price. The revision has not yet been ported to `profiles/sk_ecoplant.yaml`.

## Valuation Methods

| Method | Use Case | Key Inputs |
|--------|----------|------------|
| **SOTP** (Sum-of-the-Parts) | Multi-segment conglomerates | Segment EBITDA × EV/EBITDA multiples, D&A allocation by asset weight |
| **DCF** (Discounted Cash Flow) | Single-segment operating companies | FCFF 5-year projection + Gordon Growth / Exit Multiple terminal value |
| **DDM** (Dividend Discount Model) | Banks, insurance, mature dividend payers | DPS + growth rate, Total Payout variant for US financials |
| **RIM** (Residual Income Model) | BV-based financial sector valuation | ROE forecasts, book value, cost of equity |
| **NAV** (Net Asset Value) | Holding companies, REITs, asset-heavy | Revaluation adjustments, holding company discount |
| **rNPV** (Risk-adjusted NPV) | Pharma/biotech pipelines | Drug revenue curves, success probabilities, margins, and discount rate; see [engine/rnpv.py](engine/rnpv.py) |
| **Multiples** (Relative Valuation) | Quick comparable analysis | EV/EBITDA, P/E, P/BV, EV/Revenue, P/S, P/FFO |

Selection rules in [engine/method_selector.py](engine/method_selector.py) include explicit rNPV parameters for rNPV, mixed financial/non-financial segments for SOTP, financials for DDM/RIM, and real-estate/asset-centric cases for NAV. [valuation_runner.py](valuation_runner.py) dispatches the selected method and supports manual overrides.

## Architecture

Selected files are shown below. Counts are tracked Python files, including
`__init__.py`, measured with `git ls-files` on 2026-09-07 (HEAD `6634c1f`).

```
cli.py                CLI entry point (5 modes: profile, company, discover, weekly, backtest)
app.py                Streamlit web UI (8 tabs)
orchestrator.py       Profile → valuation → Excel pipeline
valuation_runner.py   Method dispatch (SOTP/DCF/DDM/RIM/NAV/Multiples/rNPV)

engine/          32 Python files — pure calculation (no IO, no state)
├── wacc.py              CAPM with Hamada beta unlevering, size premium
├── sotp.py              D&A allocation + segment EV aggregation
├── dcf.py               FCFF projection + dual terminal value (Gordon + Exit Multiple)
├── scenario.py          Dynamic equity bridge + DLOM + probability weighting
├── drivers.py           Multi-variable news driver resolution (√N/N dampening)
├── sensitivity.py       3× two-way sensitivity tables
├── monte_carlo.py       Stochastic simulation (10K runs default)
├── gap_diagnostics.py   Reverse-DCF gap analysis (implied WACC/TGR/growth)
├── quality.py           0-100 quality score with grade (A-F)
├── ddm.py               Gordon Growth DDM + Total Payout variant
├── rim.py               Residual Income Model with terminal RI
├── nav.py               Net Asset Value with revaluation
├── growth.py            Revenue/EBITDA growth rate estimation
├── multiples.py         5-method cross-validation
├── peer_analysis.py     Per-segment peer statistics (median, IQR)
├── market_comparison.py Intrinsic vs market price gap (±50% warning)
├── method_selector.py   Auto-routing by company characteristics
├── units.py             Auto-detect display unit by revenue scale
└── __init__.py

schemas/         Pydantic v2 models (ValuationInput ↔ ValuationResult)
├── models.py            30+ models including MarketSignals, NewsDriver, ScenarioParams

pipeline/        21 Python files — external data collection and processing
├── data_fetcher.py      Unified multi-market data adapter
├── dart_client.py       DART OpenAPI client (KR financials)
├── edgar_client.py      SEC EDGAR XBRL client (US financials)
├── yahoo_finance.py     Stock info, market cap, analyst data
├── yfinance_fetcher.py  3-year financials, KR ticker resolution
├── market_data.py       KRX market data + 38.co.kr OTC data
├── macro_data.py        FRED terminal growth, effective tax rate
├── market_signals.py    Phase 4: FRED/analyst/sentiment/IV aggregator
├── sentiment.py         FinBERT news sentiment (optional, lazy-loaded)
├── peer_fetcher.py      Yahoo Finance peer multiples
├── profile_generator.py Auto-fetch + AI-enriched YAML generation
├── api_guard.py         Rate limiting + circuit breaker + exp backoff
└── ...

ai/              6 Python files — LLM orchestration
├── analyst.py           6-step AI analyst (identify → classify → peers → WACC → scenarios → note)
├── prompts.py           Structured prompts with market signals injection
├── validators.py        Deterministic post-LLM validation (ranges, consistency, signals cross-check)
├── llm_client.py        Anthropic/OpenRouter dual-model client with caching
└── __init__.py

backtest/        7 Python files — calibration infrastructure
├── metrics.py           Forecast Error (MAPE), Gap Closure, Interval Score, Calibration Curve
├── price_tracker.py     Outcome price fetching at T+3m/6m/12m
├── dataset.py           Build BacktestRecord from Supabase snapshots
├── report.py            Console report + A/B comparison (signals v0 vs v1)
├── models.py            BacktestRecord, ScenarioSnapshot
└── __init__.py

discovery/       News-driven company recommendation pipeline
scheduler/       Weekly automation (news → scoring → valuation → delivery) + local run state (runs/state.db) + selection universe reader (universe.py) + trading calendar (trading_calendar.py) + earnings calendar (earnings_calendar.py)
references/      Dated assumption files + the selection universe (universe.yaml) + the KR/US trading calendar (trading_calendar.yaml) + how each company announces (earnings_practice.yaml)
output/          Excel builder (7-sheet workbook with charts)
db/              Supabase persistence (valuations, snapshots, outcomes)
```

## Key Design Decisions

**Multi-variable news drivers with correlation dampening**
Instead of asking the LLM to produce final scenario numbers directly, drivers are extracted as independent variables with partial effects. When multiple drivers affect the same field, a √N/N dampening factor prevents overestimation from correlated inputs.

**Two-Pass scenario design**
Pass 1 (Haiku, cheap): classify scenario codes, probability ranges, driver directions.
Pass 2 (Sonnet, precise): refine exact numeric values, probability rationale with conditional decomposition (P(macro) × P(industry|macro) × P(company|industry)).

**Market signals as LLM context, not post-processing**
FRED macro data, analyst consensus, FinBERT sentiment, and options IV are rendered into `<market_signals>` XML blocks and injected into the LLM prompt. This lets the model reason about observable data rather than hallucinating base rates, while deterministic validators cross-check outputs afterward.

**Graceful degradation everywhere**
Every external data source is wrapped with `api_guard` (rate limiting + circuit breaker). Every signal in `MarketSignals` is Optional. FinBERT requires `transformers[torch]` but the tool works without it. The system never blocks on a single API failure.

## Quick Start

Supported setup: keep a local checkout of this repository, install it in editable
mode (`pip install -e ...`), and run commands from the repository root. The tools
use profiles and other files from that checkout. Standalone wheel installation
without the checkout is not supported.

```bash
# Install
pip install -e ".[dev,pipeline,ai]"

# Profile-based valuation
python cli.py --profile profiles/sk_ecoplant.yaml --excel

# Auto-fetch (company name or ticker)
python cli.py --company "AAPL"
python cli.py --company "삼성전자"

# AI end-to-end analysis
python cli.py --company "MSFT" --auto

# News-based discovery
python cli.py --discover --market KR

# Weekly automation (recorded in runs/state.db; see "Weekly Run State")
python cli.py --weekly --markets KR,US --max-per-market 5

# Backtesting calibration report
python cli.py --backtest --backtest-min-age 90

# Web UI
streamlit run app.py

# Tests
python -m pytest  # BVT + forecast + calibration; network tests excluded by default
```

## Weekly Run State

Every weekly run started with `python cli.py --weekly` or `python -m scheduler.weekly_run` is recorded in one local SQLite file, `runs/state.db` ([scheduler/run_state.py](scheduler/run_state.py)): when the run, each market's discovery, each valuation and each delivery step started, and how it ended. `runs/<run id>/events.jsonl` is exported from the database; when the two differ, the database is right. `runs/` is host-local and not tracked.

- **One writer.** A second run is refused while one is alive; it does not wait.
- **Every start gets an end.** A start left open by a killed process is closed as interrupted by the next run. An unfinished delivery is marked `UNKNOWN_DELIVERY` and is not sent again.
- **Fail closed.** A damaged or foreign file is refused and left untouched, and the run does not start.
- **No free text.** Only codes, counts, flags and shape-checked identifiers are stored — no messages, URLs or paths.

| Situation | `python -m scheduler.weekly_run` | `python cli.py --weekly` |
|-----------|----------------------------------|--------------------------|
| The state file cannot be opened, or another run holds it: nothing runs | exit code 3 | traceback, exit code 1 |
| A state write failed during the run: later deliveries were not started | exit code 4 | traceback, exit code 1 |

`run_weekly()` called directly from Python records nothing and behaves as it did before.

## Selection Universe

[references/universe.yaml](references/universe.yaml) lists the companies the planned target selection will pick from, and [scheduler/universe.py](scheduler/universe.py) is its reader: `load_universe()` returns the whole validated list or raises `UniverseError` with every problem it found (an unquoted ticker that YAML read as a number, a sector outside the fixed list, a repeated ticker, and so on). The file currently holds **30 pilot companies** (15 Korea, 15 US) and says so itself (`coverage: pilot`). It is not the full KOSPI200 + S&P500 universe, and nothing in the weekly run reads it yet; the earnings calendar below does. The sector, the financial flag and the semiconductor flag are this repository's own hand classification, not an official one; the industry code is the raw KSIC or SIC code, kept as a record.

## Trading Calendar

[references/trading_calendar.yaml](references/trading_calendar.yaml) lists the weekdays on which the Korean and US stock markets are closed, and the trading days with other hours than usual, from **2024-12-01 to 2027-12-31**. The days come from the exchanges' own schedules and notices; the hours of the four Korean special days come from press reports of KRX notices. [scheduler/trading_calendar.py](scheduler/trading_calendar.py) is its reader. `load_trading_calendar()` returns the whole validated calendar or raises `TradingCalendarError`, and the calendar answers the date questions of the planned earnings pipeline:

| Question | Call |
|----------|------|
| Is it a trading day? | `is_trading_day(market, day)` |
| Which day is ten trading days before the announcement day D? | `nth_trading_day(market, D, -10)` |
| How many trading days are left until D? | `trading_days_left(market, day, D)` |
| When does the market open and close, in local and Korean time? | `session(market, day)` |
| Which is the last regular session before the results come out? | `seal_deadline(market, D, timing)` |

A day outside the period is refused, never guessed, so the file needs the next year's dates every December. Holidays announced after its `as_of` date are not in it until someone adds them. Nothing in the weekly run reads the calendar yet.

## Earnings Calendar

```bash
python -m scheduler.earnings_calendar          # ask once about every company of the universe, then show the calendar
python -m scheduler.earnings_calendar --show   # show what is stored; no outside call
```

One round asks, for each company of the selection universe, when its next results come out and whether they are out. Korean days come from the notices companies file with DART, US days from Yahoo Finance, US releases from SEC EDGAR. The answers are kept in `runs/earnings.db` (SQLite, local, not tracked), and nothing in the weekly run uses them yet. A round over the 30 pilot companies takes about half a minute and 60 to 80 requests, none of them paid (63 when no new notice has to be read). It needs `DART_API_KEY` for the Korean half.

| What is stored | Meaning |
|----------------|---------|
| `scheduled` | The company has announced the day (KR), or Yahoo marks it as confirmed (US) |
| `unconfirmed` | Yahoo only estimates the day. The estimate is kept for the record and never shown as a schedule |
| `conflict` | Yahoo confirms two different days, one for the results and one for the call |
| `none` | The source answered, and there is no day |
| `not_recorded` | Only the release is known: no day was stored for that quarter before the results were out |
| `released` / `suspected` | The results are out, with the first public day / a filing that may be the results and may not |

Every change of a day is a new numbered revision with the time it was first seen; nothing is overwritten. A question that failed is recorded as a failed check, never as "no schedule". The exit code is 0 when every check succeeded, 4 when some failed, and 3 when the round did not start.

The day is the local day on which the numbers are first public: the New York day for a US company. Korean notices give the time of the conference call, not of the results, so the part of the day is always `unknown` for Korean companies.

[references/earnings_practice.yaml](references/earnings_practice.yaml) records by hand how each company announced its last eight quarters. It only labels what is shown. Seven of the 15 Korean pilots announced the day six or more trading days ahead in at least seven of those eight quarters; three usually published preliminary results without announcing a day first.

## Environment Variables

| Variable | Required For | Purpose |
|----------|-------------|---------|
| `DART_API_KEY` | KR companies | DART OpenAPI financial data |
| `ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY` | `--auto` mode | LLM analysis (Claude Sonnet/Haiku) |
| `NAVER_CLIENT_ID` + `NAVER_CLIENT_SECRET` | `--discover --market KR` | Naver News API |
| `SUPABASE_URL` + `SUPABASE_KEY` | `--backtest`, DB persistence | Supabase PostgREST |

## Company Profiles

`profiles/` holds **48 tracked YAML files**, which break down as **41 distinct companies**, four alternate-methodology variants of companies already counted (NVDA at FY27E and TTM anchors, KB Financial under RIM, Novo Nordisk under SOTP), and three template/test fixtures.

By listing market: **18 Korea** (KOSPI/KOSDAQ), **21 US-listed**, **2 Japan**.

Representative names — **Korea**: SK Ecoplant, Samsung Electronics (005930), SK Hynix (000660), Hyundai Motor (005380), Kia (000270), LG Chem (051910), Naver (035420), Krafton (259960), Hanwha Aerospace (012450), KB Financial. **US-listed**: Apple, Microsoft, Alphabet, Amazon, Meta, Nvidia, Broadcom, ASML, Tesla, Novo Nordisk, UnitedHealth, Chevron, Johnson & Johnson. **Japan**: Sony (6758.T), Toyota (7203.T).

## Tech Stack

Python 3.11+ | Pydantic v2 | httpx | NumPy | Pandas | openpyxl | PyYAML | Anthropic SDK | yfinance | Streamlit | Plotly | Supabase | defusedxml | transformers (optional)

## Testing

Default collection is configured in [pyproject.toml](pyproject.toml); CI runs BVT/calibration and forecast in separate jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml). Network-marked tests are excluded by default.

Tracked test files measured by Python AST on 2026-09-07 (working tree, including I-1):

| Suite | Test files | Test function definitions |
|-------|-----------:|--------------------------:|
| `tests/` | 49 | 1,071 |
| `forecast/tests/` | 54 | 348 |
| `calibration/tests/` | 3 | 34 |

These are `test_` function definitions, including class methods, rather than parametrized pytest execution counts. The last recorded local run passed 1,510 tests with 3 skipped and 1 deselected; see [the validation record](PLAN_project_improvements_2026-09-07.md) section 14 for environment and limitations.

## Data Sources & Disclaimer

Built on public data from DART OpenAPI (Korea), SEC EDGAR XBRL (US), Yahoo Finance, FRED (Federal Reserve Economic Data), and Naver/Google News RSS. Weekly reports, run logs, the weekly run-state database (`runs/`), and calibration outputs are generated locally and are **not** included in this repository. Company profiles under `profiles/` are partially tracked: only profiles serving as validation, research, or release baselines are committed (snapshotted deliberately, e.g. `fd902b1`); the weekly pipeline regenerates them, so tracked copies are point-in-time snapshots, not live data.

This project is for **research and educational purposes only**. It does not constitute investment advice, and the author is not registered as an investment adviser under any jurisdiction. Past valuations or backtested results do not guarantee future returns. Use at your own discretion.
