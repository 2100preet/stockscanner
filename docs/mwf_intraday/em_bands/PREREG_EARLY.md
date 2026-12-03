# SC-24b PREREG_EARLY — Early (pre-9:30 CT) expected-move breakout for 0DTE calls/puts (SPY, QQQ)

Written 2026-12-03 ~11:35 CT BEFORE computing any result for these rules. Hash in PREREG_EARLY.sha256.
HONESTY NOTE: this family was designed AFTER seeing the Dec 3 QQQ 674C trade (and after SC-24's late
breakout rules failed). It is therefore hypothesis-generating. Even if it passes, the only allowed
recommendation is a FORWARD alert-only shadow (no paper, no live). Dec 3 is an illustration, not a test.

## Data / bands / option model
Same as PREREG.md (sha 68a400fc…): cached 5m SPY/QQQ RTH bars 2026-06-01..2026-12-02 (CT); prior-close
bands; inner = VIX1D band (pc ± pc*VIX1D/100/sqrt252); outer = VIX band. Modeled Black-Scholes 0DTE (expiry
15:00 CT), IV fixed = prior VIX1D (QQQ scaled by VXN/VIX), half-spread max($0.01, 3% of mid) each side,
$0.65/contract/side. Completed bars only: a signal on the bar starting HH:MM is acted on at its close (HH:MM+5).
Strikes $1 grid.

## Triggers (one trade per rule per ticker per day; direction set by trigger)
MOMO (E1, E2): evaluated once, at the close of the 08:45 bar (08:50 CT; first 20 minutes complete).
  move = close(08:45 bar) - prior close. If move >= +0.35*EM(VIX1D) AND close < inner upper -> CALL.
  If move <= -0.35*EM(VIX1D) AND close > inner lower -> PUT. Otherwise no trade.
EDGE (E3, E4): first 5m bar starting 08:30..09:25 (bar end <= 09:30) whose CLOSE is beyond the inner band
  (above upper -> CALL; below lower -> PUT). Entry at that bar's close.

## Strikes
E1 MOMO_EDGE:  call K = ceil(inner upper) ; put K = floor(inner lower)  (OTM at the VIX1D edge)
E2 MOMO_CHEAP: the strike nearest the money (OTM side) whose modeled entry mid <= $0.50; must be >= $0.30
               else take the first OTM strike with mid <= $0.50 (if none <= $0.50 within 60 strikes, skip)
E3 EDGE_NEXT:  call K = ceil(outer upper); put K = floor(outer lower)  (VIX-edge strike)
E4 EDGE_CHEAP: cheap-strike rule as E2, applied at the E3 trigger

## Exits (all rules)
Stop: E1/E2 — a 5m CLOSE back through the prior close (against the trade); exit at that close.
      E3/E4 — a 5m CLOSE back inside the inner band by 0.25*EM(VIX1D) (call: < inner upper - 0.25 EM; put mirror).
No take-profit. Time exit: close of 14:40 bar (14:45 CT).

## Metrics and pass bar (per rule, SPY+QQQ pooled)
Report: n, win % (net return > 0), % doubled (net >= +100%), % 5x+ (net >= +400%), mean, median, day-clustered t,
halves (by date), monthly means (Jun..Nov, Dec 1-2 folded into Nov), ex-Nov-25, SPY vs QQQ.
Descriptive only (not pass criteria): % trades whose modeled bid at ANY later 5m close before exit reached 2x / 5x
of entry cost (the "best exit" a perfect trader could get).
PASS = day-clustered t >= 2.50 (Bonferroni, 4 rules) AND both halves > 0 AND >= 4/6 months > 0 AND ex-Nov-25 mean > 0
AND n >= 20.
