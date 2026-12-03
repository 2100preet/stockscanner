# SC-24 — Expected-move band strategy for 0DTE calls/puts (SPY, QQQ)

Built Thursday, Dec 3, 2026 (CT). Pre-registration: `PREREG.md`, sha256 `68a400fcaa8fe31a8698bd16cf97f18b1697877f5fea0505ca2b4be133a5b3af`, written and hashed before any result was computed. No rules were changed after.
Data: cached 5-min RTH bars (Jun 1–Dec 2, 2026; 129 sessions) for SPY and QQQ, Cboe VIX, VIX1D, and VXN closes, plus Yahoo daily data. No new Polygon calls. **Option P&L is MODELED** (Black-Scholes 0DTE, fixed IV = prior VIX1D; QQQ scaled by VXN/VIX), net of half-spread max($0.01, 3%) each side and $0.65 per contract per side. These are not real fills.
Pass bar: day-clustered t ≥ 2.50 (Bonferroni for 4 rules), both halves > 0, ≥ 4 of 6 months positive, still positive without Nov 25, and n ≥ 20.

## Results (SPY + QQQ pooled, net modeled option return per trade)

| Rule | n | Target hit | Win | Mean | Median | Day-clust. t | Halves (H1 / H2) | Walk-forward months + | ex-Nov 25 | By ticker | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|
| R1 Fade low → ATM call, TP prior close | 88 (58 d) | 12% | 42% | -2.8% | -31.0% | -0.04 | +8.1% / -12.3% | 3/6 (06:+4 07:+10 08:+1 09:-13 10:-6 11:-15) | -5.2% | SPY -40% / QQQ +17% | FAIL |
| R2 Fade high → ATM put, TP prior close | 73 (49 d) | 7% | 22% | -32.0% | -45.4% | -3.83 | -18.5% / -45.9% | 0/6 (06:-17 07:-14 08:-25 09:-59 10:-58 11:-26) | -32.0% | SPY -54% / QQQ -20% | FAIL |
| R3 5m close > VIX1D upper → call @ VIX-edge strike | 68 (46 d) | 79% | 24% | -10.1% | -44.6% | -1.15 | +8.1% / -27.3% | 2/6 (06:-36 07:-42 08:+117 09:+17 10:-77 11:-19) | -10.1% | SPY +14% / QQQ -22% | FAIL |
| R4 5m close < VIX1D lower → put @ VIX-edge strike | 84 (55 d) | 68% | 27% | +15.3% | -54.8% | 0.02 | +6.9% / +22.2% | 3/6 (06:+79 07:-13 08:-68 09:-70 10:+8 11:+93) | +17.9% | SPY +62% / QQQ -9% | FAIL |

For R1/R2, "target hit" means price got back to the prior close. For R3/R4, it means price reached the VIX-band edge before the exit.

**No rule passes.** None comes close on t. The best mean (R4, +15%) comes from a few lottery days (Nov 5 and Jun 5 SPY puts at +1,000–1,700%). Its median trade is −55%, t = 0.02, and only 3 of 6 months are positive.

## How often breakouts pay vs fail (base rate)
```
SPX VIX1D band (n=1142 days 2022-05-16–2026-12-02):
  touched lower 277 (24.3%): closed >= prior close 5.8% | closed back inside band 48.4% | closed below lower 51.6%
  touched upper 268 (23.5%): closed <= prior close 4.9% | closed back inside 37.3% | closed above upper 62.7%
SPX VIX band (n=5766 days 2004-01-02–2026-12-02):
  touched lower 985 (17.1%): closed >= prior close 4.3% | closed back inside band 43.4% | closed below lower 56.6%
  touched upper 879 (15.2%): closed <= prior close 3.6% | closed back inside 36.2% | closed above upper 63.8%
QQQ VIX1D band (n=1142 days 2022-05-16–2026-12-02):
  touched lower 407 (35.6%): closed >= prior close 8.1% | closed back inside band 45.7% | closed below lower 54.3%
  touched upper 439 (38.4%): closed <= prior close 8.7% | closed back inside 41.2% | closed above upper 58.8%
QQQ VXN band (n=4331 days 2009-09-15–2026-12-02):
  touched lower 854 (19.7%): closed >= prior close 5.5% | closed back inside band 46.7% | closed below lower 53.3%
  touched upper 805 (18.6%): closed <= prior close 4.3% | closed back inside 38.6% | closed above upper 61.4%
R3 5m-close breakouts n=68: reached VIX edge before exit 79%; stopped 40%; option +100% or more 6%; lost >50% 43%; median entry 08:45 CT; share firing at 08:35 43%
R4 5m-close breakouts n=84: reached VIX edge before exit 68%; stopped 52%; option +100% or more 15%; lost >50% 54%; median entry 08:50 CT; share firing at 08:35 44%
```
In plain terms: once price breaks the VIX1D band, it usually keeps going to the VIX edge (68–79% of the time). The 0DTE option still loses most of the time. By the time a 5-minute close confirms the break, the VIX-edge strike is near the money and already priced for that move. Only 6% (calls) and 15% (puts) of breakout trades doubled, and about half lost more than 50%. On daily data, a touch of either edge is close to a coin flip between closing beyond it (52–64%) and closing back inside. A full trip back to the prior close is rare (4–9%), which is why the fade-to-midpoint targets almost never hit.

## Dec 3 case: QQQ 674C (live Yahoo 5m, through 11:25 CT; not in the sample)
- Bands, all from Dec 2 closes: VIX1D upper **671.88**; VIX-edge upper **673.97**, so the R3 strike = **674**. That is exactly Nikita's strike. The card's live-VIX edge was 674.70.
- **R3 trigger: the 10:00 CT bar closed at 673.77, above 671.88. Alert at 10:05 CT.** Modeled entry for the 674C: **about $2.73** (model mid; pay about $2.81 after costs).
- After entry, the high was 674.87 (10:05 bar), worth about $3.27 on the model, or +16% net at best. As of 11:25 CT the model mark is $2.28, or **−22% net**. The stop (5m close < 670.48) has not hit. The pre-registered exit is 14:45 CT, so the final result is still open.
- The ~1,000% came from **before** the breakout. On the model, the 674C was about $0.57–0.83 between 8:30 and 8:45 CT and about $2.8 by 10:00–10:05. Real early-morning prices were likely lower than the model (skew/IV), which fits a 10× claim. **No band rule here would have bought it at those prices**: at 8:30–8:45, QQQ (≈665–667) sat right on the prior close, with no edge touched. Today was a trend day from the open. Catching it would need a different trigger, such as the opening-range / VWAP-reclaim momentum rules already in the MWF work, not an expected-move band.
- SPY never reached either VIX1D band (range 732.98–740.00 vs 732.63/745.09), so no SPY trigger fired.

## Verdict
The expected-move bands describe **where** price tends to go, but on their own they do not give a tradable 0DTE edge, at least on this 6-month sample with modeled prices. The fades lose because the target (the prior close) is rarely revisited; R2 put-fades are reliably negative (t = −3.8). The breakouts are right on direction but too late on price: the option has already repriced the move when the confirmation prints. Following the pre-registration, **no shadow spec is proposed**. Nothing should be added to the portal or Telegram as a trade alert.

Two honest options, both needing a fresh pre-registration:
1. Use the bands as **context/targets** on existing momentum signals (e.g., an opening-range / VWAP-reclaim call alert shows "VIX1D edge 671.88, VIX edge 673.97" as profit-taking levels). This is display only, so no backtest is needed.
2. Test an *early* breakout version: enter when price crosses 50% of the VIX1D band before 9:30 CT, with the strike at the VIX1D edge. This is a new hypothesis and must be tested on new data (forward shadow), since today's case inspired it.

Caveats: 6 months of data and modeled premiums (no skew, fixed IV; real 0DTE wings are usually cheaper OTM early, which would help breakout calls, and IV crush would hurt). There is no 1DTE test. 0DTE was assumed available daily for SPY/QQQ.

Files: `PREREG.md`/`.sha256`, `bt.py`, `evaluate.py`, `trades.csv` (every trade), `results.csv`, `base_rates.txt`, `today_case.py`/`.json`, `today_QQQ_5m.csv`.
