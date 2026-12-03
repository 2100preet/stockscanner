# Pre-registration: Rule B / G2 forward shadow (alert-only)

Written: Thursday, December 3, 2026 (America/Chicago). The timestamp and sha256 are recorded in
`PREREG_B_G2_FORWARD.sha256` **before** the desk is changed or deployed.

Nikita approved at 9:57 AM CT ("ok do it") a forward shadow test of the B/G2 group from
`PREREG_EXPANSION.md` (hashed 9:38 AM CT). That expansion test did **not** pass the locked bar:
B/G2 was +25.7% on 41 modeled trades ex-Nov 25 (win 53.7%, H1 +4.5% on 21, H2 +47.8% on 20,
walk-forward +47.3% on 28, all 5 names positive) but the day-clustered t-stat was 1.66, below
the pre-registered group bar of 2.0. This file does not reopen or retune that backtest. It only
locks how a live forward test may later be judged, and states that a pass still needs Nikita's
explicit approval before any paper promotion.

## What is being tested

- Rule: **B** (Friday early-high put). Signal, stop, exits, ATM strike, TP +100%, time stop 13:00 CT,
  and costs are unchanged from `PREREG.md`.
- Names: **NFLX, ORCL, CRM, UBER, INTC** (expansion group G2 only). G1, IWM, TQQQ, GLD and SLV stay out of B.
- Mode: **forward shadow, alert-only**. These five names must never place a paper or live order.
  Existing Rule B names (NVDA, GOOGL, META, SPCX, TSLA) keep their Webull PAPER auto-trade path,
  caps unchanged (1 contract, at most 2 per rule per day, 3 per desk per day). Never live money.
- Expiry: 0DTE when Tradier lists a same-day expiry, otherwise the nearest later weekly (these names
  currently list Friday weeklies).
- Alerts: Telegram and portal use the label **High-to-Low · Forward test (alert-only)**, include the
  backtest line above (+25.7% on 41 trades, t 1.66, did not pass), and quote **Limit** prices (ask in, bid out).
- Stale-alert suppression stays in: a signal whose 5-minute bar closed more than one bar ago is
  recorded as `stale_suppressed` and is not a forward-test trade.

## Sample for the promotion test

- Starts with the first **fresh** (not stale-suppressed) Rule B G2 alert after this file is hashed and
  the desk that implements it is deployed. The first possible session is Friday, December 4, 2026.
- Today's Thursday session and the historical Sep–Dec modeled book are not part of the forward sample.
- Returns are the live Limit path already used by the desk: (exit bid − entry ask − 2 commissions) / entry ask.
  That is net of the quoted spread and commission. No new Polygon pull; no mid-price restatement.

## Promotion bar (ALL required; then still needs a separate yes)

All of the following must hold on the pooled G2 forward trades (the five names together), using the
live Limit returns above:

1. At least **20** counted forward trades (closed with a Limit entry and Limit exit; `no_exit_quote`
   and `stale_suppressed` are not counted).
2. Day-clustered t-stat of the daily mean return **≥ 2.0**.
3. Mean return **> 0**, net of the quoted spread and commission as defined above.
4. Both halves of the forward sample (split at the median trade date) have mean **> 0**, and each
   half has at least **8** trades.
5. The same mean > 0 and t ≥ 2.0 also hold when the sample is left unchanged except for dropping
   any single calendar day (no one day may be the whole result).

Meeting this bar does **not** turn paper on. Promotion of these five names (or any subset) to Rule B
Webull PAPER still requires **Nikita's explicit approval** after the numbers are shown. Until that
yes, they stay alert-only. A fail, or a decision to stop the test, also leaves them alert-only (or
they may be removed later with a separate approval). The original Rule B paper names are not
affected either way.
