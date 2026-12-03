# Pre-registration: V-Reversal early-flush call (Rule E)

Written: Thursday, December 3, 2026, 9:20 AM CT, **before** any backtest of this rule.
A sha256 of this file is saved alongside it. The Sep 1–Dec 2, 2026 sample is the evaluation window. Thursday, December 3 (today, including the IWM 275C case) is held out and is scored only after the backtest is finished.

This rule is a named sub-strategy of the MWF Intraday desk. It is distinct from Rule A (Mon/Wed early-low call on TSLA/AAPL/MSFT/AMZN/SPY only). Rule A stays unchanged.

## Motivation (not a result)

Nikita pointed at a same-morning IWM 0DTE call that cheapened into an early flush and then ran. The desk should be able to fire a V-Reversal call on daily-expiry ETFs every weekday, not only on Monday/Wednesday, and IWM should be in the universe. This file locks the rule and the pass/fail tests before those numbers are computed.

## Universe and days

- SPY, QQQ, IWM: every weekday that has a same-day listed expiry. (These three already list daily 0DTE. The older `has_0dte` helper, which returns false on Tuesday and Thursday even for these names, is not used for them.)
- TQQQ: only on days with a same-day listed expiry. In this historical sample that is treated as Monday/Wednesday/Friday; the live desk will confirm the expiry with Tradier.
- Single names, Monday/Wednesday/Friday with a same-day listed expiry only: TSLA, AAPL, MSFT, AMZN, NVDA, META, AVGO, GOOGL, AMD, MU, SPCX, SMH, XLF.
- Skip a name/day with no same-day expiry.

## Bars, entry, and exits

- 5-minute regular-hours bars. Times are the start of each bar, America/Chicago (CT).
- Signal is evaluated at the bar close. Entry is the **next** bar's open (real-time; no hindsight session low or close).
- Right: same-day expiry **call**.
- Stop: 5-minute close below the running low as of the signal bar.
- Take-profit grid: {1.5, 2.0, 3.0}× the entry debit, evaluated at the bid. PRIMARY: 2.0×.
- Time-stop grid: {11:00, 13:00, 14:55} CT, exit at the bid. PRIMARY: 13:00 CT.
- Size in live/paper: 1 contract. Not used in the backtest P&L, which is percent return per contract after costs.

## Early flush (real-time)

At every candidate bar, the running low is the lowest low of the session so far.

All of the following must hold at the signal bar:

1. The running low was set by a bar starting at or before 09:25 CT.
2. That running low is either below the opening-range low (the 08:30 CT five-minute bar's low) **or** at least 0.25% below the 08:30 open.
3. The running low printed on the signal bar or in one of the prior three five-minute bars (the reclaim has to be close to the flush, not a late grind).

## Reclaim (first only)

- Signal-bar start: 08:40–10:25 CT.
- The first five-minute close above session VWAP after the immediately prior bar closed at or below VWAP. Only the first such reclaim of the day counts; if it fails the flush or SPY filter, the day is skipped.
- For every name other than SPY: the SPY bar with the same start time must close above SPY VWAP.

Volume is logged on the signal bar versus the median of earlier regular-hours bars that day, but it is **not** a hard filter (a 5-minute reclaim bar can be quieter than the flush bars).

## Strike grid (locked)

Evaluated at the entry fill (next bar open):

- ATM: first listed call strike at or above the entry price (calls).
- OTM1: one strike above ATM.
- CHEAP: the **highest** call strike whose mid price at entry is in [$0.30, $0.50]. If none sit in that band, the nearest mid below $0.50. If none, fall back to OTM1, then ATM.

PRIMARY strike: CHEAP.

Backtest prices are **MODELED** (Black-Scholes + smile; flow-cache IV else 1.15×ATR vol; modeled half-spread + 2% slippage each side + commission 0.0065), the same cost model as Rules A–D. They will be labeled MODELED. No Polygon pulls during market hours. A real-print sign check (P4) is only reported if cached prints already exist.

## Pass criteria (same bar as Rules A–D)

- P1: PRIMARY mean return > 0 in both halves, excluding Nov 25, with at least 8 trades in each half.
  - H1: Sep 1–Oct 16, 2026. H2: Oct 19–Dec 2, 2026.
- P2: Walk-forward out-of-sample mean > 0 excluding Nov 25, with at least 15 trades. Walk-forward is weekly over the (strike × TP × time-stop) grid.
- P3: Full period excluding Nov 25: mean > 0 with at least 20 trades, **and** mean > 0 including Nov 25.
- P4: If at least 5 trades have real option prints, the sign of the mean must match the modeled mean. Otherwise P4 is n/a.

A pass is P1 and P2 and P3. Passing rules may use Webull PAPER only (1 contract, existing desk caps). A fail is alert-only, with the failed-backtest warning, and no order is placed.

Thursday, December 3, 2026 is not in the pass/fail window. After the backtest is done, that day's IWM 0DTE call is scored as a held-out case only.
