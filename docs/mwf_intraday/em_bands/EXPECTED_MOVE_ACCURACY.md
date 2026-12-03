# Expected-move accuracy: VIX, VIX1D, and the morning card

Computed Thursday, Dec 3, 2026 (America/Chicago). Free daily data only: Yahoo Finance OHLC for SPX, SPY, QQQ, and NDX; Cboe official daily closes for VIX, VIX1D, and VXN. Polygon was not used. Completed sessions run through Wednesday, Dec 2, 2026. Dec 3 is reported separately as a live snapshot, not in the historical percentages.

## How the morning card is constructed

The box **SPX ±94 pts (7,307–7,495)** is centered at **7,401**, which is the **Wednesday, Dec 2 SPX close of 7401.26**. So the card anchors to **prior close**, not today’s open (SPX opened at 7,356.76).

**VIX 20.1 → ±1.3%** is a **live morning VIX print**, not the prior close. Dec 2 VIX closed at **18.38**. On Dec 3, VIX traded near **20.08–20.16 between 8:00 and 8:25 CT** (cash open is 8:30 CT). (20.1 / 100) / √252 = **1.27%**; 7,401.26 × that = **93.7 pts**, which rounds to the card’s ±94 and the printed 7,307–7,495 band.

Using the prior VIX close of 18.38 instead would have been **±1.16% / ±86 pts** (roughly 7,315–7,487) — about 8 points tighter.

**VIX1D 13.4 → ±0.8%** matches the **Dec 2 VIX1D close of 13.39** ((13.39 / 100) / √252 = **0.84%**, which they rounded to 0.8%). SPX band: **±62 pts** (7,339–7,464).

SPY and QQQ dollar bands use the same live-VIX percentage on each prior close: SPY 738.86 × 1.266% = **$9.36** (card $9.3); QQQ 666.26 × 1.266% = **$8.44** (card $8.4).

## Method

- **VIX rule (primary, pre-registered):** next-day expected-move % = **(prior close of VIX / 100) / √252**. VIX is quoted in vol points (20.1 means 20.1% annualized), so this is ±1.27%, not ±126%. Range = **prior underlying close ± EM**. This is the usual 1-sigma daily translation of 30-day implied vol.
- **VIX1D rule:** same formula with **(prior close of VIX1D / 100) / √252**. VIX1D is a 1-day implied-vol index, so this is the cleaner 1-day measure. Official Cboe history starts May 13, 2022 (Yahoo’s VIX1D series only starts April 23, 2023; Cboe is used here).
- **Open-anchor check:** same EM%, but range = **today’s open ± EM**. Reported in a separate table. The card itself uses prior close.
- **Close inside:** the session close is between the lower and upper bound.
- **Full range inside:** both the session high and low stayed inside the bound (stricter, and the right test if you treat the box as a day-range).
- **Up / down breaks:** days the high cleared the upper bound, or the low broke the lower bound. A day can count in both.
- **Realized / EM:** |close − prior close| / EM. A fairly priced 1-sigma normal move has median |z| ≈ 0.67 and about 68% of closes inside.
- **Regimes:** buckets use the **prior** vol close that generated that day’s EM.
- **VIX redesign:** Cboe switched to the modern 30-day SPX-option VIX on September 22, 2003. A 2004+ cut is included. Figures for 1990–2003 use the old VIX and are only in the full-history row.
- **0DTE straddles:** no complete free historical ATM 0DTE SPY/QQQ straddle series is available (Cboe tick/interval quotes are paid). Those card lines are **not backtested**. A VIX/VXN percentage is not a substitute and is not presented as straddle accuracy.

Data QA: Cboe official closes are the vol source. Yahoo matches Cboe on almost every day (VIX: 9,297 overlapping days, mean abs diff 0.0006, 9 days differ by more than 0.05, largest 2.61 on 2026-02-06; VIX1D: 907 days, mean abs diff 0.0010, one 0.91 difference on 2023-04-26).

## Results: prior-close anchor

| Method | Sample | % close inside | % full range inside | Median |close move| / EM | Range breaks (up / down) |
| --- | --- | --- | --- | --- | --- |
| VIX / √252 on SPX | 2004+ (modern VIX) (n=5766) | 80.6% | 67.9% | 0.47 | 879 up / 985 down (14 both) |
| VIX / √252 on SPX | full history (n=9297) | 81.6% | 69.5% | 0.46 | 1326 up / 1525 down (17 both) |
| VIX / √252 on SPX | last 2 years (n=501) | 83.6% | 70.1% | 0.45 | 61 up / 92 down (3 both) |
| VIX / √252 on SPX | last 60 trading days (n=60) | 76.7% | 63.3% | 0.49 | 9 up / 13 down |
| VIX / √252 on SPX | last 20 trading days (n=20) | 60.0% | 40.0% | 0.65 | 5 up / 7 down |
| VIX1D / √252 on SPX | full history (n=1142) | 72.8% | 52.6% | 0.60 | 268 up / 277 down (4 both) |
| VIX1D / √252 on SPX | last 2 years (n=501) | 75.0% | 52.1% | 0.59 | 108 up / 133 down (1 both) |
| VIX1D / √252 on SPX | last 60 trading days (n=60) | 73.3% | 48.3% | 0.65 | 13 up / 18 down |
| VIX1D / √252 on SPX | last 20 trading days (n=20) | 60.0% | 40.0% | 0.70 | 4 up / 8 down |
| VIX / √252 on SPY | 2004+ (modern VIX) (n=5766) | 80.4% | 66.3% | 0.47 | 922 up / 1043 down (23 both) |
| VIX / √252 on SPY | last 2 years (n=501) | 83.2% | 69.7% | 0.45 | 61 up / 94 down (3 both) |
| VIX / √252 on QQQ | 2004+ (modern VIX) (n=5766) | 70.4% | 48.4% | 0.61 | 1526 up / 1521 down (69 both) |
| VIX / √252 on QQQ | last 2 years (n=501) | 67.9% | 43.9% | 0.65 | 140 up / 149 down (8 both) |
| VIX1D / √252 on SPY | full history (n=1142) | 73.3% | 52.0% | 0.59 | 272 up / 281 down (5 both) |
| VIX1D / √252 on QQQ | full history (n=1142) | 58.1% | 28.0% | 0.82 | 439 up / 407 down (24 both) |
| VXN / √252 on QQQ | full history (n=4331) | 78.1% | 62.1% | 0.50 | 805 up / 854 down (16 both) |
| VXN / √252 on QQQ | last 2 years (n=501) | 76.6% | 58.7% | 0.52 | 100 up / 111 down (4 both) |

Theory check: a true 1-sigma normal band should hold about **68% of closes**, with median |realized|/EM ≈ **0.67**. Numbers well above 68% (and median ratios well below 0.67) mean the forecast is **wide** — it overstates typical daily moves (the usual volatility risk premium). Full-range containment is a different question: highs and lows are more extreme than the close, so that rate should be far below 68% even if the close-band is well calibrated.

## Results: today’s-open anchor (same prior-vol EM%)

Same EM percentage, but the box is centered on the cash open. Close-inside here is |close − open| vs EM, i.e. the cash-session move, not close-to-close.

| Method | Sample | % close inside (vs open) | % full range inside (vs open) | Median |close−open| / EM | Range breaks (up / down) |
| --- | --- | --- | --- | --- | --- |
| VIX / √252 on SPX | 2004+ (modern VIX) (n=5766) | 85.2% | 74.8% | 0.41 | 602 up / 855 down |
| VIX / √252 on SPX | last 2 years (n=501) | 92.2% | 85.0% | 0.38 | 22 up / 53 down |
| VIX / √252 on SPX | last 60 trading days (n=60) | 86.7% | 76.7% | 0.33 | 4 up / 10 down |
| VIX1D / √252 on SPX | full history (n=1142) | 83.7% | 68.0% | 0.49 | 149 up / 216 down |
| VIX1D / √252 on SPX | last 2 years (n=501) | 86.4% | 68.5% | 0.48 | 57 up / 101 down |
| VIX1D / √252 on SPX | last 60 trading days (n=60) | 85.0% | 66.7% | 0.46 | 7 up / 13 down |

## By vol regime (prior close)

SPX, prior-close anchor. 2004+ for VIX; full VIX1D history (May 2022–Dec 2, 2026).

| Rule | Regime | n | % close inside | % full range inside | Median |close move| / EM | Range breaks (up / down) |
| --- | --- | --- | --- | --- | --- | --- |
| VIX | VIX <15 | 2107 | 85.0% | 73.8% | 0.40 | 261 up / 296 down |
| VIX | VIX 15–20 | 1869 | 80.2% | 68.1% | 0.47 | 270 up / 328 down |
| VIX | VIX 20–25 | 900 | 79.3% | 65.2% | 0.51 | 148 up / 169 down |
| VIX | VIX >25 | 890 | 72.2% | 56.5% | 0.60 | 200 up / 192 down |
| VIX1D | VIX1D <15 | 630 | 73.8% | 53.2% | 0.58 | 138 up / 160 down |
| VIX1D | VIX1D 15–20 | 267 | 74.5% | 52.8% | 0.61 | 63 up / 64 down |
| VIX1D | VIX1D 20–25 | 125 | 70.4% | 51.2% | 0.67 | 32 up / 29 down |
| VIX1D | VIX1D >25 | 120 | 65.8% | 50.8% | 0.63 | 35 up / 24 down |

Same regime split, last 2 years only:

| Rule | Regime | n | % close inside | % full range inside | Median |close move| / EM | Range breaks (up / down) |
| --- | --- | --- | --- | --- | --- | --- |
| VIX | VIX <15 | 53 | 92.5% | 84.9% | 0.42 | 2 up / 6 down |
| VIX | VIX 15–20 | 332 | 85.2% | 74.1% | 0.43 | 28 up / 58 down |
| VIX | VIX 20–25 | 73 | 78.1% | 52.1% | 0.58 | 18 up / 18 down |
| VIX | VIX >25 | 43 | 69.8% | 51.2% | 0.45 | 13 up / 10 down |
| VIX1D | VIX1D <15 | 306 | 76.8% | 52.9% | 0.59 | 63 up / 81 down |
| VIX1D | VIX1D 15–20 | 105 | 76.2% | 50.5% | 0.60 | 21 up / 32 down |
| VIX1D | VIX1D 20–25 | 49 | 67.3% | 49.0% | 0.61 | 12 up / 13 down |
| VIX1D | VIX1D >25 | 41 | 68.3% | 53.7% | 0.53 | 12 up / 7 down |

## Today (Thursday, Dec 3, 2026) — live, not in the historical %

As of **2026-12-03 11:15 CT** (Yahoo 5-minute bars, America/Chicago). Prior close **7401.26**. Session so far: open 7356.76, high 7414.31, low 7345.47, last 7409.85.

- vs prior close: last **+8.6 pts**, high **+13.1**, low **-55.8**.
- **Card band (live VIX 20.1, 7,307–7,495, ±94):** last inside = **yes so far**; high and low still inside = **yes so far**. Max excursion is **60%** of the card EM (the low has used most of the room).
- **Prior-close VIX 18.38 band (±86 pts, 7316–7487):** last inside = **yes so far**; range inside = **yes so far**; max excursion **65%** of EM.
- **VIX1D 13.39 band (±62 pts, 7339–7464):** last inside = **yes so far**; range inside = **yes so far**; max excursion **89%** of EM. The session low (**7345.47**) is close to the VIX1D lower edge (**7339**).

SPY as of 2026-12-03 11:15 CT: last 739.56 (prior close 738.86, high 740.00, low 732.98). Card ±$9.3 band: last yes so far, range yes so far (max excursion 63% of card EM). VIX1D band: last yes so far, range yes so far (max excursion 94% of EM).

QQQ as of 2026-12-03 11:15 CT: last 673.34 (prior close 666.26, high 674.87, low 663.42). Card ±$8.4 band: last yes so far, range no, already outside (max excursion 102% of card EM; high vs upper 674.70). VIX1D band (±$5.62, 660.64–671.88): last no, already outside, range no, already outside (max excursion 153% of EM).

Live VIX as of 11:00 CT: last 18.46 (session high 21.87, low 18.46; opened 18.61). It has already fallen back from the ~20.1 print used on the card.

Live VIX1D as of 11:00 CT: last 12.17 (opened 14.33, high 14.33, low 11.82).

## Takeaways for trading

1. **The VIX card is a wide 1-sigma box, not a typical-day range.** Since 2004, SPX’s close has stayed inside the prior-close VIX/√252 band on **80.6%** of days (n=5,766) — well above the 68% you would expect from a fair 1-sigma forecast. Median |close move| / EM is **0.47** vs ~0.67 if the band were fairly priced. VIX, which is 30-day implied vol, systematically **overstates** one-day moves (volatility risk premium plus term structure). Fading a touch of the VIX edge *just because price got there* is not a high-probability fade by itself: the **high or low has breached at least one side on 32.1% of days**. Use the close-inside rate for “will we settle inside,” and the range-inside rate (**67.9%**) if you treat the box as a day-trading range — that second number is the one that usually disappoints.

2. **VIX1D is the tighter, more honest 1-day measure — and the one that matches the card’s second line.** Over the Cboe VIX1D history, SPX closes stayed inside VIX1D/√252 on **72.8%** of days (n=1,142), closer to the 68% benchmark, with median realized/EM **0.60**. Full-day containment is only **52.6%**. If you want a band that is actually near 1-sigma for the close, use **VIX1D**, not VIX. The card’s ±0.8% VIX1D line is the one to respect first; the ±1.3% VIX line is a looser outer box.

3. **Recent tape has been wilder than the long-run VIX overstatement suggests.** Last 2 years, SPX close-inside for VIX is **83.6%** (still rich vs 68%). Last 60 trading days it is **76.7%**, and last 20 days **60.0%**, with median realized/EM **0.65**. VIX1D close-inside over the last 60 days is **73.3%**. QQQ vs the same VIX band was even looser: last 20 days close-inside **45.0%** and full-range inside only **10.0%** (median realized/EM **1.10**). The late-November flush is in that window, so do not treat the long-run “VIX always overstates” edge as a given this month.

4. **Applying SPX’s VIX percentage to QQQ makes the Nasdaq box too tight.** The morning card used the same ±1.3% VIX figure on QQQ. Since 2004, QQQ closes stayed inside that VIX band only **70.4%** of the time, and the full range stayed inside on just **48.4%** of days — Nasdaq simply moves more than SPX. VXN/√252 on QQQ is the consistent analog: close-inside **78.1%**, range-inside **62.1%**. The printed QQQ straddle (±1.1% today, wider than SPY’s ±0.9%) is telling you the same thing; that straddle line itself was **not** backtested here because there is no free complete 0DTE straddle history.

5. **About today specifically (as of the 11:15 CT snapshot):** SPX and SPY are still inside all three boxes. SPX’s low (7,345) used about 89% of the VIX1D downside and 60% of the live-VIX card downside, then bounced back through the prior close. QQQ is the exception: its high of 674.87 has already nicked the card’s ±$8.4 upper edge (~674.70), and the last print is already outside the tighter VIX1D box. That fits the history — a SPX/VIX percentage is too tight for Nasdaq. The card’s VIX input was also a rich morning print (20.1 vs yesterday’s 18.38 close), so the SPX/SPY outer box is wider than a strict prior-close VIX rule would have drawn.

## Files

- `summary.csv` — all methods and sample windows
- `summary_regimes.csv` — VIX/VIX1D/VXN regime splits
- `daily_SPX_VIX.csv`, `daily_SPX_VIX1D.csv`, `daily_SPY_VIX.csv`, `daily_QQQ_VIX.csv`, `daily_QQQ_VIX1D.csv`, `daily_QQQ_VXN.csv`, `daily_NDX_VXN.csv`, `daily_SPY_VIX1D.csv` — one row per completed session with bounds and flags
- `today_snapshot.json` — Dec 3 live snapshot and card reconstruction
- `data/` — Cboe CSVs and cleaned daily/5-minute source files

Sources: [Cboe VIX history](https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv), [VIX1D](https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX1D_History.csv), [VXN](https://cdn.cboe.com/api/global/us_indices/daily_prices/VXN_History.csv); Yahoo Finance for `^GSPC`, `SPY`, `QQQ`, `^NDX` and the Dec 3 5-minute bars.
