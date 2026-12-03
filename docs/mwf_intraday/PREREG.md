# MWF Intraday rules: pre-registration
Written 2026-12-03 08:27 AM CT (America/Chicago), BEFORE any backtest of these rules was run.
Source of the ideas: the descriptive per-ticker study (/workspace/mwf_reversal/per_ticker/REPORT*.md, h11_12_*.csv).
That study was hindsight/descriptive; every rule below uses only information available at the signal bar's close.

## Data and universe
- 5-minute RTH bars from the existing cache (/workspace/mwf_reversal/data/b5_*.parquet), Sep 1 - Dec 2 2026, CT bar-start times (08:30 ... 14:55).
- Only days with a same-day (0DTE) expiry for that ticker (study.py has_0dte calendar).
- Session VWAP = cumulative typical-price x volume from 08:30. ATR = 20-day daily ATR as of the prior close.
- Entry = OPEN of the bar after the signal bar. One trade per rule per ticker per day.

## Rule A - Mon/Wed early-low call
- Days: Monday and Wednesday. Tickers: TSLA AAPL MSFT AMZN SPY.
- Signal bar between 08:40 and 10:25 (bar start), the first bar that:
  1. closes above session VWAP after the previous bar closed at/below VWAP (first VWAP reclaim of the day), and
  2. the running day low (as of this bar) was set by a bar starting at or before 09:25 (low inside 08:30-09:30), and
  3. SPY's same 5m bar closed above SPY's VWAP (for SPY itself, its own reclaim satisfies this).
- Instrument: 0DTE CALL. PRIMARY strike ATM (first listed strike >= spot). Alt: 1 strike OTM.
- Stop: first 5m close below the running day low as of the signal. Exit at that bar's close.

## Rule B - Friday early-high put
- Days: Friday. Tickers: NVDA GOOGL META SPCX TSLA.
- Signal bar between 08:45 and 10:25, the first bar that:
  1. closes below session VWAP after the previous bar closed at/above VWAP (first VWAP loss after trading above it), and
  2. the running day high was set by a bar starting at or before 09:25 (high inside the first hour 08:30-09:30).
- Instrument: 0DTE PUT. PRIMARY strike ATM (first listed strike <= spot). Alt: 1 strike OTM.
- Stop: first 5m close above the running day high as of the signal.

## Rule C - 11-12 CT continuation put (down >= 1% by 11:00)
- Days: Mon/Wed/Fri. Tickers: MU AMD TQQQ SPCX NVDA AVGO.
- Filter (known at 11:00): the 11:00 bar's open <= day open x 0.99, and that price is below session VWAP (as of the 10:55 bar close).
- Signal: the first bar starting 11:05-11:55 that closes below the lowest low of the bars from 11:00 up to the prior bar (breakdown of the 11-12 range).
- Instrument: 0DTE PUT, PRIMARY ATM, alt 1 OTM.
- Stop: first 5m close above the highest high of the 11:00..signal bars.

## Rule D - noon VWAP-rejection fade put ("noon fade")
- Days: Mon/Wed/Fri. Tickers: MU AMD TQQQ SPCX NVDA AVGO (same high-mover list).
- Signal: the first bar starting 11:00-12:25 whose HIGH is >= session VWAP while its CLOSE is < VWAP, with the 3 prior bars all closing below VWAP (a failed retest of VWAP from below at noon).
- Instrument: 0DTE PUT, PRIMARY ATM, alt 1 OTM.
- Stop: first 5m close above the signal bar's high.

## Exits (all rules)
- Take-profit: option bid reaches TP x cost. Grid TP in {1.5x, 2.0x, 3.0x}.
- Time stop: A/B {11:00, 13:00, 14:55}; C/D {13:00, 14:00, 14:55}. Exit at that bar's close bid.
- Otherwise the underlying stop above, else the 14:55 bar close.
- PRIMARY (fixed now): ATM, TP 2.0x, time stop 13:00 (A/B) or 14:00 (C/D).

## Costs
- Modeled prices: Black-Scholes + smile (reversal_study/optmodel.py), IV from the Bullflow flow cache else 1.15 x ATR-vol; modeled half-spread (study.py hs) on both sides, commission $0.0065/share-equivalent,
  PLUS extra slippage of 2% of premium on entry and 2% on exit.
- Real prints (where cached Polygon 1m option aggs exist): entry at the 1m VWAP of the entry minute + 3% half-spread + 2% slippage; exits at the bid proxy (price - 3% - 2%).
- Every result is labeled MODELED or ACTUAL.

## Validation
- Split-half: H1 Sep 1 - Oct 16, H2 Oct 19 - Dec 2.
- Walk-forward weekly: for each test week (from the 5th week on), pick the (strike, TP, time-stop) combo with the best mean on all prior weeks (min 5 prior trades), then apply it to that week. Pooled OOS reported.
- Every number is reported with and without Nov 25 2026.

## PASS criteria per rule (ALL required for paper auto-trade; otherwise alert-only with a backtest warning)
- P1: PRIMARY mean return/trade > 0 in BOTH halves, ex-Nov 25, each half with >= 8 trades.
- P2: walk-forward pooled OOS mean > 0, ex-Nov 25, with >= 15 OOS trades.
- P3: PRIMARY full-period mean > 0 ex-Nov 25 with >= 20 trades, and also > 0 including Nov 25.
- P4: where ACTUAL prints exist for >= 5 trades, the actual mean has the same sign as the model.
- Even a passing rule goes to Webull PAPER only, capped at 3 paper trades/day per rule; no live money; Sniper LIVE untouched.
