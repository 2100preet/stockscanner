# SC-24b — Early (pre-9:30 CT) breakout trigger + Dec 3 SPY/QQQ call check

PREREG_EARLY.md sha256 `11102a899ad225dabb01470275bc10936cdff6b253d1d95083551306e58c05b7`, hashed before results. This family was **designed after seeing Dec 3**, so it is hypothesis-generating only.
Sample: cached 5m SPY+QQQ, Jun 1–Dec 2 2026. MODELED 0DTE Black-Scholes (IV = prior VIX1D; QQQ × VXN/VIX), half-spread max($0.01, 3%) each side + $0.65/contract/side.
Pass bar: day-clustered t ≥ 2.50, both halves > 0, ≥ 4/6 months > 0, ex-Nov 25 > 0, n ≥ 20.

| Rule | n | Win % (net > 0) | Doubled | 5x+ | Mean | Median | t | Halves | Months + | ex-Nov 25 | SPY / QQQ mean | Best-exit hit 2x / 5x (descriptive) | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| E1 08:50 momentum ≥0.35·EM toward edge → VIX1D-edge strike | 106 (85d; 61C/45P) | 20% | 10% | 0.9% | -32% | -73% | -2.68 | -52% / -17% | 1/6 | -32% | -47% / -15% | 23% / 3% | FAIL |
| E2 same trigger → cheap strike ($0.30–0.50) | 106 (85d; 61C/45P) | 8% | 5% | 2.8% | -60% | -100% | -3.94 | -89% / -38% | 1/6 | -60% | -78% / -39% | 25% / 5% | FAIL |
| E3 first 5m close beyond VIX1D edge by 09:30 → VIX-edge strike | 114 (82d; 53C/61P) | 30% | 11% | 4.4% | +21% | -46% | 0.15 | +26% / +17% | 3/6 | +23% | +101% / -10% | 22% / 4% | FAIL |
| E4 same trigger → cheap strike ($0.30–0.50) | 114 (82d; 53C/61P) | 9% | 8% | 7.0% | +73% | -92% | 0.44 | +51% / +95% | 4/6 | +76% | +156% / +40% | 24% / 8% | FAIL |

Median −100% = expired worthless (commission takes it slightly past −100%, shown capped).

**Nothing passes.** E1/E2 (early momentum) lose reliably (t −2.7 / −3.9). E3/E4 have positive means and positive halves, and E4 has 4/6 months positive. But this is a lottery profile: E4 wins only 8.8% of the time, the median trade expires worthless, and t = 0.44 is nowhere near 2.5. A few huge days carry the mean.

## Dec 3 check (real Tradier 5m option prints, times CT)
- **There is no SPY 639C** (Tradier: symbol not found). SPY traded 732.98–740.00 (prior close 738.86), so a 639 strike would be about $95 in the money. **He almost certainly means the SPY 739C 0DTE.** Its real low was **$0.30 at 9:35 CT** (also $0.30 at 9:50) and its high was **$1.85 at 10:05 CT**, which is **+517%**. It was at $1.32 at 11:30 CT.
- QQQ 674C: real low **$0.26 at 9:00 CT**, high **$2.71 at 10:05 CT** (**+940%**, i.e., the ~1,000%). It was at $1.24 at 11:30 CT.
- Both moves launched on the **10:00 CT bar** (SPY 736.8 → 738.7; QQQ 671.1 → 673.8). **No pre-9:30 rule catches them.** E3/E4 never fired (no 5m close beyond VIX1D before 9:30). E1/E2 fired the **wrong way**: SPY was down 4.6 at 8:45 (≥ 0.35·EM), so it bought **SPY puts** (732P / 728P) at 8:50, and they were stopped at 10:05 for about −85% / −95% modeled. QQQ had no early trigger.
- The SC-24 late rule R3 caught QQQ at the 10:00-bar close (alert at 10:05 CT). The real 674C there was about **$2.02**, close to the top, and is now about $1.24 (−39% real).
- **Model check:** for these OTM 0DTE calls, BS with VIX1D IV overprices the real prints by about 1.4–2.5× (e.g., 739C at 9:35 CT: model $0.96 vs real $0.41). Modeled returns for cheap strikes are therefore unreliable in both directions, and a real-price backtest needs option history (Polygon after hours under the 2 calls/min cap, or Tradier, which only keeps recent days).

## Verdict
The early triggers do not produce a reliable edge, and they would not have caught Dec 3. The cheap-strike breakout (E4) has the right *shape* (rare, big winners) but not the statistics. Even if it had passed, it was found after seeing today, so the most it could become is a **forward, alert-only shadow** (no paper, no live). I would not run even that until a real-option-price backtest of E4 is done after hours.
