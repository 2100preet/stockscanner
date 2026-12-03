# SC-24 PREREG — Expected-move band entries for 0DTE calls/puts (SPY, QQQ)

Written 2026-12-03 ~11:30 CT, BEFORE any strategy results were computed. The hash of this file is
recorded in PREREG.sha256 and quoted in REPORT.md. Nothing below may be changed after results.

## Data (free / cached only; no new Polygon calls)
- 5-minute RTH bars SPY, QQQ: /workspace/mwf_reversal/data/b5_{SPY,QQQ}.parquet (cached earlier;
  2026-06-01 .. 2026-12-02, America/Chicago). Half-day 2026-11-27 is included as-is.
- Prior closes: Yahoo daily (NY-dated) SPY/QQQ. Vol indices: Cboe official daily closes VIX, VIX1D, VXN.
- Dec 3, 2026 is NOT in the test sample; it is reconstructed separately as a case study (Yahoo 5m).

## Bands (prior-close anchor, all from prior-day closes, no look-ahead)
- EM(x) = prior_close * (x/100)/sqrt(252)
- Inner band = VIX1D band: prior_close ± EM(VIX1D)   (same for SPY and QQQ; matches the card's VIX1D line)
- Outer band = VIX band:  prior_close ± EM(VIX)     (same for SPY and QQQ; matches the card's VIX line)

## Rules (family of 4; one trade per rule per ticker per day, first trigger only)
Trigger window: 5m bars starting 08:35–13:30 CT. Entry = close of the trigger bar (alert time = bar close).
Exits checked on subsequent 5m bars using high/low. If stop and target are both inside one bar, STOP first.
Hard time exit: close of the 14:40 bar (= 14:45 CT).

R1 FADE_LOW_CALL: bar low <= inner lower. Buy ATM call (strike = round(entry) to $1).
   Target: underlying >= prior close (take profit at prior close). Stop: underlying <= inner lower - 0.5*EM(VIX1D).
R2 FADE_HIGH_PUT: mirror. bar high >= inner upper. ATM put. Target <= prior close. Stop >= inner upper + 0.5*EM(VIX1D).
R3 BREAK_UP_CALL: 5m CLOSE > inner upper. Buy call at strike = ceil(outer upper) (at/just OTM of the VIX-band edge).
   No take-profit (let it run); exit on stop or time. Stop: a 5m CLOSE back below inner upper - 0.25*EM(VIX1D)
   (exit at that bar's close). "Target hit" is recorded as high >= outer upper before exit (for hit rate only).
R4 BREAK_DOWN_PUT: mirror. 5m CLOSE < inner lower. Put strike = floor(outer lower). Stop: 5m close > inner lower + 0.25*EM(VIX1D).

## Option model (MODELED, not fills)
- Black-Scholes, 0DTE expiring 15:00 CT same day; r = 0. T = minutes to 15:00 / (390*252) years, floored at 1 minute.
- IV fixed for the whole trade: SPY = VIX1D prior close; QQQ = VIX1D prior close * (VXN/VIX prior closes)
  (the study showed unscaled SPX vol is too tight for QQQ). No smile, no intraday IV change.
- Costs: pay mid + half-spread at entry, receive mid - half-spread at exit; half-spread = max($0.01, 3% of mid);
  commission $0.65/contract per side. Return = net P&L / entry cost. Value floor: intrinsic.

## Testing bar (per rule; SPY+QQQ pooled)
- Primary metric: mean net modeled option return per trade. Day-clustered t (average trades within a day, t on day means).
- PASS requires ALL: (a) day-clustered t >= 2.50 (Bonferroni for 4 rules, two-sided 5%); (b) both split halves
  (by date, first vs second half of trading days) mean > 0; (c) walk-forward: >= 4 of 6 calendar months (Jun–Nov;
  Dec 1–2 folded into Nov) with positive mean, and positive with Nov 25 excluded; (d) n >= 20 trades.
- Also reported (not pass criteria): hit rate to target, win rate, median return, per-ticker splits, ex-Nov-25.
- No VIX-regime conditionals are pre-registered; any regime cut shown later is descriptive only.
- Descriptive only (not tested): daily-OHLC base rates, 2004+ SPX/VIX and 2022+ VIX1D, of touch-one-edge then
  close back at/through prior close, and close beyond the touched edge.
