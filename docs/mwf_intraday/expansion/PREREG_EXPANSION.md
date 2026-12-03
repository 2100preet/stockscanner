# Pre-registration: universe expansion for Rules A–E

Written Thursday, December 3, 2026 (America/Chicago) — timestamp and sha256 are in PREREG_EXPANSION.sha256 — BEFORE any bar for a new
ticker was downloaded or any expansion backtest was run. Requested by Nikita 9:35 AM CT ("do test others with different tickers and add").

## What does NOT change
Rule definitions A–E, signal logic, filters, entries (next-bar open), stops, exits, TP grid, time-stop grids, strike definitions
(A–D ATM primary; E CHEAP primary), cost model, IV source, half-spread model, split date (H1 < 2026-10-17 <= H2), weekly walk-forward and
pass bars P1–P3 are EXACTLY as in PREREG.md and PREREG_VREV.md (and the code in bt.py / bt_vrev.py). Only the ticker list changes. No re-tuning.
Sample window = whatever 5-minute bars exist for each name through 2026-12-02 (Yahoo 5m cache; ~Sep 9–Dec 2, the same 60-day window as the existing
cache). Dec 3 stays held out. No Polygon is called (market hours).

## Candidates (tested count: 17 names)
- G1 high-beta singles (8): PLTR COIN MSTR SMCI HOOD SHOP ARM SOFI
- G2 large-cap / other singles (5): NFLX ORCL CRM UBER INTC
- G3 index / leveraged ETFs: IWM (rules B, C, D) and TQQQ (rule B only; already in C, D, E). For C and D, G3 = IWM alone (a group of one is judged by the single-name bar).
- G4 metals (2, "if relevant"): GLD SLV, tested on every rule so relevance is judged by the data, not a priori.
- SMH and XLF: already measured in Rule E, not re-tested; they are not candidates for A–D.
- Group tests by rule: A {G1,G2,G4}=3, B {G1,G2,G3,G4}=4, C {G1,G2,G3,G4}=4, D {G1,G2,G3,G4}=4, E {G1,G2,G4}=3 → 18 group tests.
- Name tests: A 15, B 17, C 16, D 16, E 15 = 79 name-rule tests.

## Days / expiry convention for added names
Rule days stay the same (A Mon/Wed, B Fri, C/D Mon/Wed/Fri, E every weekday). Expiry (per Nikita: "0DTE where listed, else the nearest weekly or 1DTE"):
- If the study calendar (study.has_0dte, or DAILY for SPY/QQQ/IWM) lists a same-day expiry for the name, use 0DTE.
- Otherwise use the nearest later listed weekly. Tradier's live chain (checked Dec 3) lists ONLY Friday weeklies for PLTR COIN MSTR SMCI HOOD SHOP ARM SOFI NFLX ORCL CRM UBER INTC,
  so for those names the expiry is the next Friday (0DTE on Fridays; Mon = 4DTE, Tue = 3DTE, Wed = 2DTE, Thu = 1DTE). Calendar assumption: same weekly structure across Sep–Dec.
- The model prices the call/put with the real days to that expiry (T to 15:00 CT on the expiry date).

## Multiple-testing control (18 group tests, 79 name tests)
Group path (a whole added group joins together). A group passes a rule only if ALL hold, on the group's pooled trades:
1. P1–P3 exactly as before: ex-Nov 25 mean > 0 in BOTH halves (each half >= 8 trades); weekly walk-forward pooled OOS ex-Nov 25 mean > 0 with >= 15 OOS trades; full-period ex-Nov 25 mean > 0 with >= 20 trades AND including Nov 25 mean > 0.
2. Day-clustered t-stat (ex-Nov 25, trades averaged per date) >= 2.0 (guards against 18 group tests: ~1 would pass at the plain bar by luck).
3. Breadth: among group names with >= 5 ex-Nov 25 trades, at least 60% (and at least 2 names) have mean > 0 (one name must not carry the group).
Single-name path (a name joins alone, group failing): ALL of: >= 15 ex-Nov 25 trades; ex-Nov 25 mean > 0 in both halves (each half >= 5 trades) and including Nov 25 mean > 0; day-clustered t >= 3.2
(Bonferroni for 79 name tests, one-sided alpha 0.05/79). Walk-forward is not required alone because a single name rarely has 15 OOS trades; this stricter t bar replaces it.
P4 (real prints) is n/a (modeled; no Polygon in market hours). Everything is labeled MODELED and reported with and without Nov 25.

## Deployment rule (decided before results)
- B and C are paper rules: a name/group joins PAPER only if it passes; names that fail are NOT added to B or C (not even alert-only).
- A, D, E are already alert-only (failed): ALL tested new names in G1 and G2 are added alert-only with the failed-backtest warning, and a passing group/name is also noted but stays alert-only because the rule's own original universe failed its P1–P3
  (a passing added group on a rule whose original book failed is reported but does not flip the rule to paper without a separate promotion step). GLD/SLV (G4) are added only if they pass; otherwise left out as not relevant.
- Paper caps unchanged: 1 contract, <= 2 per rule per day, <= 3 per day, Webull PAPER only, never live.
