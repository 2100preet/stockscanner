# Pre-registration addendum: V-Reversal 0DTE vs 1DTE expiry variant

Written: Thursday, December 3, 2026, 9:18 AM CT, **before** any 1DTE backtest of this rule.

The original `PREREG_VREV.md` (sha256 saved) already locked Rule E as a **same-day expiry (0DTE) call**, with PRIMARY strike CHEAP ($0.30–$0.50 mid), TP 2×, time stop 13:00 CT. That 0DTE evaluation on Sep 1–Dec 2, 2026 is finished and is not reopened. This addendum only adds a pre-registered **expiry comparison**: the same signal, entry, stop, TP, time stop, and CHEAP/ATM/OTM1 strike rules, but the contract expires on the **next listed expiry after today** (1DTE when the next session has an expiry, otherwise the nearest weekly).

## Why this is locked now

Nikita reported a second same-morning case: AAPL $350 call expiring December 4 (a 1DTE / next-day contract on Thursday, December 3). 1DTE may carry less same-day theta than 0DTE. This file locks the comparison before those returns are computed.

## Variant definition

- Same flush and first-VWAP-reclaim trigger, same universe and days, same next-bar-open entry, same stop (5-minute close below the running low), same PRIMARY TP 2× and time stop 13:00 CT, same cost model (MODELED, labeled as such).
- Expiry at entry: the earliest listed expiry **strictly after** the session date (typically the next trading day, or the next weekly if the name has no daily). A name/day with no later expiry is skipped for the 1DTE book only; it can still appear in the 0DTE book.
- Strike grid is recomputed on the 1DTE contract: CHEAP / ATM / OTM1 as already defined.
- Thursday, December 3, 2026 (today’s IWM 0DTE and AAPL 1DTE cases) remains held out of the pass/fail window and is scored only after this comparison is finished.

## Pass criteria (1DTE book only)

Same P1, P2, and P3 as `PREREG_VREV.md`, applied to the 1DTE PRIMARY (CHEAP, TP 2×, 13:00 CT), with and without Nov 25. P4 is n/a unless cached real 1DTE prints already exist (no Polygon during market hours).

A 1DTE pass does not change the 0DTE fail. Paper auto-trade is allowed only for a variant that passes its own pre-registered tests. A fail is alert-only, with the failed-backtest warning, and no order is placed.
