"""META-class RIP / CONTINUATION lane — liquid megas ripping on tape.

Separate from gated Options BUY NOW (hist ≥80% n≥5) and from far-OTM chase.

Surfaces names like META/GOOGL/AMD/BABA when session + short-term momentum
confirm a continuation. Still never rebuys the same losing OCC contract.
Symbol loss-cooldown is waived here when the tape is ripping — that is what
blocked META before yesterday's melt-up.

When tape is hot but the snapshot's 0–1 DTE call ask is missing/thin/junk,
fall back to the nearest liquid weekly call (≤14 DTE ATM–near OTM) from a
real Tradier/Yahoo chain before staying on WATCH_RIP.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from odte_scanner.time_cst import (
    append_asked_cst,
    load_signal_store,
    prune_signal_store_to_active,
    resolve_first_signal_time,
    save_signal_store,
    signal_store_key,
    signal_timestamps,
)

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# Liquid megas / China ADRs / semis / airline sector the desk wants on RIP alerts
MEGA_RIP_SYMBOLS = {
    "META", "GOOGL", "GOOG", "AMD", "BABA", "NVDA", "TSLA", "AAPL", "AMZN",
    "MSFT", "NFLX", "AVGO", "MU", "SMCI", "PLTR", "TSM", "QCOM", "ARM",
    "SPOT", "SHOP", "CRWD", "PANW", "ORCL", "IBM", "INTC", "SNDK",
    # Airlines — oil easing + pre-earnings group rips (AAL/DAL/UAL Oct 20 miss)
    "AAL", "DAL", "UAL", "LUV", "JBLU",
    # Neocloud / AI infra — session rips while daily ensemble stays crushed (CRWV Oct 26 miss)
    "CRWV", "NBIS", "IREN", "APLD", "CORZ",
    # Anthropic — Nasdaq IPO Nov 19 2026. Same RIP rules; paper boards only.
    "ANT",
    # Direxion 3x semiconductor bull. Same RIP rules; paper boards only.
    "SOXL",
}


@dataclass
class RipAction:
    action: str  # BUY_RIP | WATCH_RIP | RIP_COOL
    symbol: str
    strength: float
    headline: str
    detail: str
    lane: str = "rip"
    risk_tag: str = "continuation"  # continuation | mega_rip | cool
    playbook: list[str] = field(default_factory=list)
    confirms: int = 0
    contract: str | None = None
    strike: float | None = None
    expiry: str | None = None
    ask: float | None = None
    bid: float | None = None
    dte: int | None = None
    dte_bucket: str | None = None
    spot: float | None = None
    moneyness_pct: float | None = None
    ensemble_score: float | None = None
    live_change_pct: float | None = None
    mom_5m_pct: float | None = None
    mom_15m_pct: float | None = None
    volume: int | None = None
    open_interest: int | None = None
    win_pct: float | None = None
    win_samples: int | None = None
    hit_1pct: float | None = None
    hit_2pct: float | None = None
    cooldown_waived: bool = False
    right: str = "C"
    signaled_at: str | None = None
    signaled_at_cst: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.action == "BUY_RIP" and not d.get("signaled_at"):
            d.update(signal_timestamps())
        return d


def _apply_persisted_rip(
    sig: "RipAction",
    store: dict[str, Any],
) -> tuple["RipAction", dict[str, Any]]:
    if sig.action != "BUY_RIP":
        return sig, store
    utc, cst, store = resolve_first_signal_time(
        store,
        symbol=sig.symbol,
        action=sig.action,
        contract=getattr(sig, "contract", None),
    )
    sig.signaled_at = utc
    sig.signaled_at_cst = cst
    sig.detail = append_asked_cst(sig.detail, action=sig.action, signaled_at_cst=cst)
    return sig, store


def _live_pct(quote: dict[str, Any] | None, candidate: dict[str, Any] | None = None) -> float | None:
    if quote:
        for k in ("session_change_pct", "change_pct", "live_change_pct", "day_change_pct"):
            v = quote.get(k)
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
    if candidate:
        for k in ("live_change_pct", "session_change_pct", "change_pct"):
            v = candidate.get(k)
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
    return None


def is_mega_rip_symbol(symbol: str) -> bool:
    return str(symbol or "").upper() in MEGA_RIP_SYMBOLS


def bounce_from_day_low_pct(quote: dict[str, Any] | None, spot: float | None = None) -> float | None:
    """Percent reclaim off the day low — catches TSLA 346→351 while still red vs prior close."""
    if not quote:
        return None
    low = quote.get("day_low")
    last = spot
    if last is None:
        last = quote.get("last")
    if low is None or last is None:
        return None
    try:
        low_f = float(low)
        last_f = float(last)
    except (TypeError, ValueError):
        return None
    if low_f <= 0:
        return None
    return (last_f / low_f - 1.0) * 100.0


def pick_rip_continuation_call(
    symbol: str,
    spot: float,
    *,
    yahoo_symbol: str | None = None,
    max_weekly_dte: int = 14,
    min_ask: float = 0.25,
    max_ask: float = 25.0,
    max_otm_pct: float = 5.5,
    max_itm_pct: float = 0.35,
    prefer_otm: bool = True,
    loss_cooldown_contracts: set[str] | None = None,
) -> dict[str, Any] | None:
    """Pick a liquid call for RIP: prefer 0–1 DTE, else nearest weekly ≤ max_weekly_dte.

    Prefer ATM→slight OTM (not ITM). TSLA Oct 19 miss: 365c ITM while spot ~368 —
    continuation should quote the next OTM (370), not the deep ITM print.
    Uses real chain quotes (Tradier when token set, else Yahoo via select_calls).
    Never invents synthetic strikes or zone premiums.
    """
    sym = str(yahoo_symbol or symbol or "").upper()
    if not sym or float(spot or 0) <= 0:
        return None
    blocked = {str(c).upper() for c in (loss_cooldown_contracts or set())}
    min_a = float(min_ask)
    max_a = float(max_ask)
    otm_cap = float(max_otm_pct)
    itm_cap = float(max_itm_pct)
    weekly_dte = int(max_weekly_dte)

    def _accept(picked: dict[str, Any], *, weekly: bool) -> dict[str, Any] | None:
        ask = float(picked.get("ask") or 0)
        if ask < min_a or ask > max_a:
            return None
        contract = str(picked.get("contract") or "").upper()
        if contract and contract in blocked:
            return None
        dte = int(picked.get("dte") if picked.get("dte") is not None else (99 if weekly else 0))
        strike = picked.get("strike")
        mny = picked.get("moneyness_pct")
        if mny is None and spot and strike:
            try:
                mny = (float(strike) - float(spot)) / float(spot) * 100.0
            except (TypeError, ValueError, ZeroDivisionError):
                mny = None
        if mny is not None and float(mny) > otm_cap:
            return None
        # Reject ITM deeper than cap when prefer_otm (RIP wants upside convexity)
        if prefer_otm and mny is not None and float(mny) < -itm_cap:
            return None
        out = {
            "symbol": str(symbol).upper(),
            "strike": strike,
            "expiry": picked.get("expiry"),
            "dte": dte,
            "dte_bucket": "0dte" if dte <= 1 else "weekly",
            "ask": ask,
            "bid": picked.get("bid"),
            "contract": contract or None,
            "volume": int(picked.get("volume") or 0),
            "open_interest": int(
                picked.get("open_interest") or picked.get("oi") or 0
            ),
            "moneyness_pct": float(mny) if mny is not None else None,
            "right": "C",
            "mark_source": picked.get("mark_source") or "ask",
            "source": picked.get("source") or "chain",
        }
        if dte > 1 or weekly:
            out["nearest_listed"] = True
            out["weekly_fallback"] = True
            out["note"] = (
                f"0–1 DTE ask thin/missing — nearest liquid weekly "
                f"{out.get('expiry')} (DTE {dte})"
            )
        return out

    # Prefer Tradier when token set — Pages offline Yahoo chains often empty
    try:
        from odte_scanner.data.tradier import access_token_from_env, pick_option_contract

        if access_token_from_env() and float(spot or 0) > 0:
            for min_dte, max_dte, prefer in (
                (0, 1, 0),
                (2, weekly_dte, min(5, weekly_dte)),
            ):
                picked = pick_option_contract(
                    sym,
                    float(spot),
                    right="C",
                    min_dte=min_dte,
                    max_dte=max_dte,
                    prefer_dte=prefer,
                    otm_pct_max=otm_cap,
                    # Prefer ATM→OTM: cap ITM so TSLA 365c (~0.8% ITM vs ~368) loses to 370c
                    itm_pct_max=itm_cap if prefer_otm else 1.5,
                    min_volume=50 if max_dte <= 1 else 25,
                    min_oi=100 if max_dte <= 1 else 50,
                    require_bid=True,
                )
                if not picked or not picked.get("ask"):
                    continue
                accepted = _accept(
                    {
                        **picked,
                        "source": "tradier",
                        "mark_source": picked.get("mark_source") or "ask",
                    },
                    weekly=max_dte > 1,
                )
                if accepted:
                    return accepted
    except Exception as exc:  # noqa: BLE001
        logger.debug("rip call tradier pick %s: %s", symbol, exc)

    try:
        from odte_scanner.options.selector import select_calls

        for max_dte, odte_max in ((1, 1), (weekly_dte, 1)):
            calls = select_calls(
                symbol,
                float(spot),
                score=70.0,
                reasons=["RIP mega continuation"],
                max_dte=max_dte,
                odte_max_dte=odte_max,
                otm_pct_max=otm_cap,
                itm_pct_max=itm_cap if prefer_otm else 1.5,
                max_ask=max_a,
                min_open_interest=100 if max_dte <= 1 else 50,
                min_volume=50 if max_dte <= 1 else 25,
                yahoo_symbol=yahoo_symbol,
                per_bucket=3 if prefer_otm else 1,
            )
            if not calls:
                continue

            def _mny_of(p: Any) -> float:
                d = p.to_dict() if hasattr(p, "to_dict") else dict(p)
                m = d.get("moneyness_pct")
                if m is None and spot and d.get("strike") is not None:
                    try:
                        m = (float(d["strike"]) - float(spot)) / float(spot) * 100.0
                    except (TypeError, ValueError, ZeroDivisionError):
                        m = 99.0
                try:
                    return float(m if m is not None else 99.0)
                except (TypeError, ValueError):
                    return 99.0

            ranked = sorted(
                calls,
                key=lambda p: (
                    0
                    if int(
                        getattr(p, "dte", 99)
                        if not isinstance(p, dict)
                        else p.get("dte") or 99
                    )
                    <= 1
                    else 1,
                    int(
                        getattr(p, "dte", 99)
                        if not isinstance(p, dict)
                        else p.get("dte") or 99
                    ),
                    # Prefer slight OTM (≥0) over ITM when prefer_otm
                    (0 if _mny_of(p) >= 0 else 1) if prefer_otm else 0,
                    abs(_mny_of(p)),
                ),
            )
            # When scanning the weekly window, prefer soonest weekly over leftover 0DTE
            if max_dte > 1:
                weeklies = [
                    c
                    for c in ranked
                    if int(
                        getattr(c, "dte", 99)
                        if not isinstance(c, dict)
                        else c.get("dte") or 99
                    )
                    > 1
                ]
                if weeklies:
                    ranked = weeklies
            for cand in ranked:
                d = cand.to_dict() if hasattr(cand, "to_dict") else dict(cand)
                accepted = _accept(d, weekly=max_dte > 1)
                if accepted:
                    return accepted
    except Exception as exc:  # noqa: BLE001
        logger.debug("rip call yahoo pick %s: %s", symbol, exc)
        return None
    return None


def mega_rip_tape_ok(
    *,
    live: float | None,
    mom5: float | None,
    mom15: float | None = None,
    min_live_pct: float = 1.0,
    min_mom5: float = 0.05,
    bounce_from_low: float | None = None,
    min_bounce_from_low: float = 1.2,
) -> bool:
    """True when underlying is in a META-class rip (session + bounce).

    Pages offline often lacks 5m/15m bars — session ≥ min alone still counts
    as a rip so INTC/GOOGL-class +2–3% days are not stuck on RIP_COOL.

    Also treats a ≥min_bounce_from_low reclaim off the day low as a rip even when
    session % vs prior close is still flat/red (TSLA 347→351 case).
    """
    reclaim = (
        bounce_from_low is not None and float(bounce_from_low) >= float(min_bounce_from_low)
    )
    session_rip = live is not None and live >= float(min_live_pct)
    if not session_rip and not reclaim:
        return False
    if mom5 is None and mom15 is None:
        return True
    if mom5 is not None and mom5 < float(min_mom5):
        # Allow day-low reclaim through a soft 5m dip (washout bounce)
        if reclaim and mom5 >= -0.15:
            return True
        return False
    if mom5 is None and mom15 is not None and mom15 < float(min_mom5):
        if reclaim and mom15 >= -0.20:
            return True
        return False
    return True


def decide_rip_entry(
    ticket: dict[str, Any],
    *,
    quote: dict[str, Any] | None = None,
    ensemble_score: float | None = None,
    loss_cooldown_contracts: set[str] | None = None,
    min_live_pct: float = 1.0,
    min_mom5: float = 0.05,
    min_ask: float = 0.25,
    max_ask: float = 25.0,
    max_otm_pct: float = 5.5,
    min_volume: int = 50,
    now: datetime | None = None,
    market_change_pct: float | None = None,
    min_market_pct: float | None = None,
) -> RipAction:
    """Classify a mega call as BUY_RIP / WATCH_RIP / RIP_COOL.

    ``min_market_pct`` (config ``rip_min_market_pct``) is the market tailwind
    gate: BUY_RIP also needs QQQ up at least that much on the session and the
    name itself up ``min_live_pct`` (a day-low bounce alone stays WATCH). In the
    Nov 2026 replay (1,539 signals, Aug 26–Nov 17) the unfiltered lane lost
    about 11% per trade in both halves; with QQQ ≥ +1% and the name ≥ +1% it
    was about −1% (H1 −0.8%, H2 −0.4%), and the live v2 shadow's 56 trades
    inside the gate made +1.8% vs −14.1% outside it.
    """
    now = now or datetime.now(ET)
    symbol = str(ticket.get("symbol") or "").upper()
    contract = str(ticket.get("contract") or "").upper()
    ask = float(ticket.get("ask") or 0)
    bid = float(ticket.get("bid") or 0)
    dte = int(ticket.get("dte") if ticket.get("dte") is not None else 99)
    strike = ticket.get("strike")
    spot = float(ticket.get("spot") or ticket.get("live_spot") or 0)
    if quote and quote.get("last"):
        spot = float(quote["last"]) or spot
    mny = ticket.get("moneyness_pct")
    if mny is None and spot and strike:
        mny = (float(strike) - float(spot)) / float(spot) * 100.0
    live = _live_pct(quote, ticket)
    mom5 = float(quote["mom_5m_pct"]) if quote and quote.get("mom_5m_pct") is not None else None
    mom15 = float(quote["mom_15m_pct"]) if quote and quote.get("mom_15m_pct") is not None else None
    bounce_low = bounce_from_day_low_pct(quote, spot or None)
    vol = int(ticket.get("volume") or 0)
    oi = int(ticket.get("open_interest") or ticket.get("oi") or 0)
    score = float(ensemble_score if ensemble_score is not None else (ticket.get("score") or 0))
    blocked_ct = {str(c).upper() for c in (loss_cooldown_contracts or set())}

    base = dict(
        symbol=symbol,
        contract=contract or None,
        strike=strike,
        expiry=ticket.get("expiry"),
        ask=ask or None,
        bid=bid or None,
        dte=dte,
        dte_bucket=ticket.get("dte_bucket") or ("0dte" if dte <= 1 else "weekly"),
        spot=spot or None,
        moneyness_pct=float(mny) if mny is not None else None,
        ensemble_score=score,
        live_change_pct=live,
        mom_5m_pct=mom5,
        mom_15m_pct=mom15,
        volume=vol or None,
        open_interest=oi or None,
        win_pct=ticket.get("win_pct"),
        win_samples=ticket.get("win_samples"),
        hit_1pct=ticket.get("hit_1pct"),
        hit_2pct=ticket.get("hit_2pct"),
        right="C",
    )

    playbook = [
        "META-class continuation: liquid mega + session rip / day-low reclaim",
        "Never rebuy the same losing OCC contract",
        "Size small vs gated hist BUY NOW — premium can still go to zero",
        "Exit: bank +50–80% or trail; cut −35–45%",
    ]

    def _tape_ok() -> bool:
        return mega_rip_tape_ok(
            live=live,
            mom5=mom5,
            mom15=mom15,
            min_live_pct=min_live_pct,
            min_mom5=min_mom5,
            bounce_from_low=bounce_low,
        )

    def _tape_label() -> str:
        bits = []
        if live is not None:
            bits.append(f"session {live:+.2f}%")
        if bounce_low is not None:
            bits.append(f"off day-low +{bounce_low:.2f}%")
        return ", ".join(bits) if bits else "tape"

    if not is_mega_rip_symbol(symbol):
        return RipAction(
            action="RIP_COOL",
            strength=max(0.0, score * 0.4),
            headline=f"RIP COOL {symbol}",
            detail="Not in mega/continuation sleeve (META/GOOGL/AMD/BABA/AAL/…).",
            playbook=playbook,
            risk_tag="cool",
            **base,
        )

    if contract and contract in blocked_ct:
        return RipAction(
            action="RIP_COOL",
            strength=30.0,
            headline=f"RIP COOL {symbol}",
            detail=f"Contract {contract} on loss cooldown — pick a fresh strike/expiry.",
            playbook=playbook,
            risk_tag="cool",
            **base,
        )

    if ask <= 0 or ask < min_ask or ask > max_ask:
        if _tape_ok():
            if ticket.get("weekly_fallback_attempted"):
                detail = (
                    f"Mega reclaiming ({_tape_label()}) but no liquid call ask on this snapshot "
                    f"— weekly fallback tried, no liquid ≤14 DTE call."
                )
            else:
                detail = (
                    f"Mega reclaiming ({_tape_label()}) but no liquid call ask on this snapshot "
                    f"— pull a near-ATM weekly."
                )
            return RipAction(
                action="WATCH_RIP",
                strength=min(70.0, 45 + (live or 0) * 6 + (bounce_low or 0) * 4),
                headline=f"WATCH RIP {symbol}",
                detail=detail,
                playbook=playbook,
                risk_tag="continuation",
                confirms=2,
                **base,
            )
        return RipAction(
            action="RIP_COOL",
            strength=max(0.0, score * 0.5),
            headline=f"RIP COOL {symbol}",
            detail=f"Ask ${ask:.2f} outside rip band ${min_ask:.2f}–${max_ask:.2f}.",
            playbook=playbook,
            risk_tag="cool",
            **base,
        )

    if mny is not None and float(mny) > max_otm_pct:
        return RipAction(
            action="WATCH_RIP",
            strength=min(70.0, 40 + score * 0.3),
            headline=f"WATCH RIP {symbol}",
            detail=f"Too far OTM ({float(mny):.1f}% > {max_otm_pct:.0f}%) — prefer nearer strikes on the rip.",
            playbook=playbook,
            risk_tag="continuation",
            confirms=1,
            **base,
        )

    # Deep ITM kills convexity (TSLA 365c ITM vs spot ~368) — re-pick ATM/OTM via chain
    max_itm_pct = float(ticket.get("max_itm_pct") if ticket.get("max_itm_pct") is not None else 0.35)
    prefer_otm = bool(ticket.get("prefer_otm", True))
    if prefer_otm and mny is not None and float(mny) < -max_itm_pct:
        return RipAction(
            action="WATCH_RIP",
            strength=min(72.0, 42 + score * 0.3),
            headline=f"WATCH RIP {symbol}",
            detail=(
                f"Too far ITM ({float(mny):.1f}% < -{max_itm_pct:.2f}%) — "
                "prefer ATM/OTM strike on the rip."
            ),
            playbook=playbook,
            risk_tag="continuation",
            confirms=1,
            **base,
        )

    ripping = _tape_ok()
    # Offline Pages: session % alone can clear a softer watch
    offline_soft = live is not None and live >= min_live_pct and mom5 is None and mom15 is None
    reclaim_soft = bounce_low is not None and bounce_low >= 1.2

    confirms = 0
    if live is not None and live >= min_live_pct:
        confirms += 1
        # Pages often has no 5m/15m — count session rip as bounce proxy once
        if mom5 is None and mom15 is None:
            confirms += 1
    if reclaim_soft:
        confirms += 1
        if mom5 is None and mom15 is None and (live is None or live < min_live_pct):
            confirms += 1  # day-low reclaim stands in for session when still red vs prior
    if mom5 is not None and mom5 >= min_mom5:
        confirms += 1
    if mom15 is not None and mom15 >= 0:
        confirms += 1
    if score >= 65:
        confirms += 1
    if vol >= min_volume or oi >= 200:
        confirms += 1

    strength = min(
        100.0,
        35
        + (live or 0) * 8
        + (bounce_low or 0) * 3
        + (mom5 or 0) * 20
        + max(0.0, score - 60) * 0.8
        + confirms * 4,
    )

    if ripping and confirms >= 3 and (vol >= min_volume or oi >= 100 or ask > 0):
        gate_note = market_gate_block(live, market_change_pct, min_live_pct=min_live_pct, min_market_pct=min_market_pct)
        if gate_note:
            return RipAction(
                action="WATCH_RIP",
                strength=min(strength, 72.0),
                headline=f"WATCH RIP {symbol}",
                detail=f"Tape ok ({_tape_label()}) but {gate_note}.",
                playbook=playbook,
                risk_tag="continuation",
                confirms=confirms,
                **base,
            )
        weekly_fb = bool(ticket.get("weekly_fallback") or ticket.get("nearest_listed"))
        fb_note = ""
        if weekly_fb:
            fb_note = (
                f" · weekly fallback"
                + (f" ({ticket.get('note')})" if ticket.get("note") else " (0–1 DTE ask thin/missing)")
            )
        return RipAction(
            action="BUY_RIP",
            strength=strength,
            headline=f"BUY RIP {symbol} · continuation",
            detail=(
                f"Mega rip: {_tape_label()}"
                + (f", 5m {mom5:+.2f}%" if mom5 is not None else "")
                + f" · {base['dte_bucket']} call @ ${ask:.2f}"
                + (f" · {float(mny):.1f}% OTM" if mny is not None else "")
                + fb_note
                + " · META-class continuation (symbol cooldown waived; OCC still blocked)"
            ),
            playbook=playbook,
            risk_tag="mega_rip",
            confirms=confirms,
            cooldown_waived=True,
            **base,
        )

    if ripping or offline_soft or reclaim_soft or (live is not None and live >= min_live_pct * 0.7):
        return RipAction(
            action="WATCH_RIP",
            strength=min(strength, 72.0),
            headline=f"WATCH RIP {symbol}",
            detail=(
                f"Tape warming ({_tape_label()}) — need bounce confirm / liquidity for BUY RIP."
            ),
            playbook=playbook,
            risk_tag="continuation",
            confirms=confirms,
            **base,
        )

    return RipAction(
        action="RIP_COOL",
        strength=max(0.0, strength * 0.5),
        headline=f"RIP COOL {symbol}",
        detail=(
            f"No rip yet ({_tape_label() or 'flat'}; need ≥{min_live_pct:.1f}% session or ≥1.2% off day-low)."
        ),
        playbook=playbook,
        risk_tag="cool",
        confirms=confirms,
        **base,
    )


def market_gate_block(
    live: float | None,
    market_change_pct: float | None,
    *,
    min_live_pct: float = 1.0,
    min_market_pct: float | None = None,
) -> str | None:
    """Why a ripping name still waits, or None when the market tailwind gate passes."""
    if min_market_pct is None:
        return None
    if live is None or float(live) < float(min_live_pct):
        shown = "n/a" if live is None else f"{float(live):+.2f}%"
        return f"needs the name up ≥{float(min_live_pct):.1f}% on the session (now {shown}); a day-low bounce alone waits"
    if market_change_pct is None:
        return f"QQQ session change unknown; BUY RIP needs QQQ ≥{float(min_market_pct):+.1f}%"
    if float(market_change_pct) < float(min_market_pct):
        return f"QQQ {float(market_change_pct):+.2f}% < {float(min_market_pct):+.1f}% market tailwind gate"
    return None


def market_change_from_quotes(quotes: dict[str, dict[str, Any]] | None, symbol: str = "QQQ") -> float | None:
    q = (quotes or {}).get(symbol) or (quotes or {}).get(symbol.lower())
    return _live_pct(q) if isinstance(q, dict) else None


def _needs_rip_weekly_fallback(act: RipAction) -> bool:
    """True when tape is hot but the snapshot ask was missing/thin/junk/far OTM.

    META Oct 13 miss: 1DTE existed but ~4.3% OTM sat just over the old 4% cap —
    re-pick a nearer 0–1 DTE (or weekly) instead of dying on WATCH_RIP.

    ORCL Oct 13 miss: RIP_COOL with ask $0 because quotes were empty — once tape
    is stamped, treat missing ask as a chain-fallback case too.
    """
    detail = str(act.detail or "").lower()
    if act.action == "WATCH_RIP":
        return (
            "no liquid call ask" in detail
            or "too far otm" in detail
            or "too far itm" in detail
            or "prefer nearer strikes" in detail
            or "prefer atm/otm" in detail
        )
    if act.action == "RIP_COOL":
        return "ask $0.00" in detail or "outside rip band" in detail
    return False


def build_rip_board(
    *,
    candidates: list[dict[str, Any]],
    scores: list[dict[str, Any]] | None = None,
    quotes: dict[str, dict[str, Any]] | None = None,
    loss_cooldown_contracts: set[str] | list[str] | None = None,
    min_live_pct: float = 1.0,
    min_mom5: float = 0.05,
    min_ask: float = 0.25,
    max_ask: float = 25.0,
    max_otm_pct: float = 5.5,
    max_itm_pct: float = 0.35,
    prefer_otm: bool = True,
    max_weekly_dte: int = 14,
    allow_chain_fallback: bool = True,
    max_tickets: int = 12,
    win_rate_table: dict[str, Any] | None = None,
    now: datetime | None = None,
    signal_times_path: str | None = "outputs/rip_signal_times.json",
    min_market_pct: float | None = None,
) -> dict[str, Any]:
    quotes = quotes or {}
    market_pct = market_change_from_quotes(quotes) if min_market_pct is not None else None
    store = load_signal_store(signal_times_path)
    score_map = {
        str(s.get("symbol") or "").upper(): float(s.get("ensemble_score") or 0)
        for s in (scores or [])
    }
    blocked = {str(c).upper() for c in (loss_cooldown_contracts or [])}
    buys: list[RipAction] = []
    watches: list[RipAction] = []
    cool: list[RipAction] = []
    seen: set[str] = set()

    # Prefer megas; also scan any candidate already on the options board
    ranked = sorted(
        candidates or [],
        key=lambda c: (
            0 if is_mega_rip_symbol(str(c.get("symbol") or "")) else 1,
            -float(c.get("score") or score_map.get(str(c.get("symbol") or "").upper(), 0)),
        ),
    )
    for c in ranked:
        sym = str(c.get("symbol") or "").upper()
        if not sym or sym in seen:
            continue
        # One ticket per symbol on this lane
        if str(c.get("right") or "C").upper() == "P":
            continue
        seen.add(sym)
        q = dict(quotes.get(sym) or {})
        # Stamp tape onto the ticket so decide_rip_entry still works when the
        # quotes map missed a mega (Pages only refreshes a short quote_syms set).
        if c.get("live_change_pct") is None:
            live_pct = q.get("session_change_pct")
            if live_pct is None:
                live_pct = q.get("change_pct")
            if live_pct is not None:
                c = {**c, "live_change_pct": live_pct}
        # ORCL-class: empty quotes map → pull one live print before deciding COOL
        if is_mega_rip_symbol(sym) and (
            not q
            or (
                q.get("session_change_pct") is None
                and q.get("change_pct") is None
                and c.get("live_change_pct") is None
            )
        ):
            try:
                from odte_scanner.data.live_quotes import fetch_live_quote

                lq = fetch_live_quote(sym)
                if lq is not None:
                    qd = lq.to_dict() if hasattr(lq, "to_dict") else dict(lq)
                    q = {**q, **qd}
                    quotes[sym] = q
                    live_pct = q.get("session_change_pct")
                    if live_pct is None:
                        live_pct = q.get("change_pct")
                    if live_pct is not None and c.get("live_change_pct") is None:
                        c = {**c, "live_change_pct": live_pct}
                    if q.get("last") and not c.get("spot"):
                        c = {**c, "spot": q.get("last")}
            except Exception as exc:  # noqa: BLE001
                logger.debug("rip live quote %s: %s", sym, exc)
        c = {
            **c,
            "prefer_otm": prefer_otm,
            "max_itm_pct": max_itm_pct,
        }
        act = decide_rip_entry(
            c,
            quote=q or None,
            ensemble_score=score_map.get(sym) or c.get("score"),
            loss_cooldown_contracts=blocked,
            min_live_pct=min_live_pct,
            min_mom5=min_mom5,
            min_ask=min_ask,
            max_ask=max_ask,
            max_otm_pct=max_otm_pct,
            now=now,
            market_change_pct=market_pct,
            min_market_pct=min_market_pct,
        )
        # AVGO/ORCL-class: tape OK but 0–1 DTE ask thin → real weekly chain fallback
        # Also re-pick when the snapshot strike is too deep ITM (TSLA 365 vs ~368).
        if allow_chain_fallback and _needs_rip_weekly_fallback(act):
            spot = float(
                act.spot
                or q.get("last")
                or c.get("spot")
                or c.get("live_spot")
                or 0
            )
            picked = None
            if spot > 0:
                picked = pick_rip_continuation_call(
                    sym,
                    spot,
                    max_weekly_dte=max_weekly_dte,
                    min_ask=min_ask,
                    max_ask=max_ask,
                    max_otm_pct=max_otm_pct,
                    max_itm_pct=max_itm_pct,
                    prefer_otm=prefer_otm,
                    loss_cooldown_contracts=blocked,
                )
            if picked and float(picked.get("ask") or 0) >= float(min_ask):
                merged = {
                    **c,
                    **picked,
                    "live_change_pct": c.get("live_change_pct") or act.live_change_pct,
                    "score": c.get("score") or score_map.get(sym),
                }
                act2 = decide_rip_entry(
                    merged,
                    quote=q or None,
                    ensemble_score=score_map.get(sym) or c.get("score"),
                    loss_cooldown_contracts=blocked,
                    min_live_pct=min_live_pct,
                    min_mom5=min_mom5,
                    min_ask=min_ask,
                    max_ask=max_ask,
                    max_otm_pct=max_otm_pct,
                    now=now,
                    market_change_pct=market_pct,
                    min_market_pct=min_market_pct,
                )
                if act2.action in {"BUY_RIP", "WATCH_RIP"}:
                    act = act2
                else:
                    # Keep original WATCH but note the weekly attempt
                    act = decide_rip_entry(
                        {**c, "weekly_fallback_attempted": True},
                        quote=q or None,
                        ensemble_score=score_map.get(sym) or c.get("score"),
                        loss_cooldown_contracts=blocked,
                        min_live_pct=min_live_pct,
                        min_mom5=min_mom5,
                        min_ask=min_ask,
                        max_ask=max_ask,
                        max_otm_pct=max_otm_pct,
                        now=now,
                        market_change_pct=market_pct,
                        min_market_pct=min_market_pct,
                    )
            else:
                act = decide_rip_entry(
                    {**c, "weekly_fallback_attempted": True},
                    quote=q or None,
                    ensemble_score=score_map.get(sym) or c.get("score"),
                    loss_cooldown_contracts=blocked,
                    min_live_pct=min_live_pct,
                    min_mom5=min_mom5,
                    min_ask=min_ask,
                    max_ask=max_ask,
                    max_otm_pct=max_otm_pct,
                    now=now,
                    market_change_pct=market_pct,
                    min_market_pct=min_market_pct,
                )
        # Stamp walk-forward hist so sure-winner desk can promote elite RIP tickets
        if win_rate_table is not None and (act.win_pct is None or act.win_samples is None):
            try:
                from odte_scanner.backtest.win_rates import lookup_win_stats

                stats = lookup_win_stats(
                    win_rate_table, act.symbol, act.dte_bucket or "0dte"
                )
                if stats.get("win_pct") is not None:
                    act.win_pct = float(stats["win_pct"])
                    act.win_samples = int(stats.get("trades") or 0) or None
                    act.hit_1pct = stats.get("hit_1pct")
                    act.hit_2pct = stats.get("hit_2pct")
            except Exception as exc:  # noqa: BLE001
                logger.debug("rip hist stamp %s: %s", sym, exc)

        if act.action == "BUY_RIP":
            act, store = _apply_persisted_rip(act, store)
            buys.append(act)
        elif act.action == "WATCH_RIP":
            watches.append(act)
        else:
            cool.append(act)

    buys.sort(key=lambda a: a.strength, reverse=True)
    watches.sort(key=lambda a: a.strength, reverse=True)
    active_keys = {
        signal_store_key(a.symbol, a.action, getattr(a, "contract", None))
        for a in buys
    }
    store = prune_signal_store_to_active(store, active_keys)
    save_signal_store(signal_times_path, store)
    primary = buys[0] if buys else (watches[0] if watches else None)
    return {
        "label": "RIP / CONTINUATION",
        "purpose": (
            "META-class liquid megas (META, GOOGL, AMD, BABA, NVDA, …) when session "
            "is ripping and tape confirms. Waives symbol loss-cooldown; never rebuys "
            "the same losing OCC. Not hist-gated — size smaller than Options BUY NOW. "
            "If 0–1 DTE ask is thin, falls back to nearest liquid weekly call."
        ),
        "primary": primary.to_dict() if primary else None,
        "buy_now": [a.to_dict() for a in buys[:max_tickets]],
        "buy_rip": [a.to_dict() for a in buys[:max_tickets]],
        "watch": [a.to_dict() for a in watches[:max_tickets]],
        "cool": [a.to_dict() for a in cool[:max_tickets]],
        "all": [a.to_dict() for a in (buys + watches + cool)[: max_tickets * 2]],
        "counts": {
            "buy_rip": len(buys),
            "buy_now": len(buys),
            "watch": len(watches),
            "cool": len(cool),
        },
        "mega_symbols": sorted(MEGA_RIP_SYMBOLS),
        "market_gate": {"symbol": "QQQ", "change_pct": market_pct, "min_pct": min_market_pct},
        "signal_times": store,
        "rules": [
            "Need session ≥~1% OR ≥1.2% reclaim off the day low (TSLA 347→351 style).",
            *(
                [f"BUY RIP also needs QQQ ≥{float(min_market_pct):+.1f}% and the name ≥{float(min_live_pct):+.1f}% on the session; otherwise WATCH."]
                if min_market_pct is not None
                else []
            ),
            f"Prefer ATM→slight OTM (≤{float(max_otm_pct):g}%); reject deep ITM (≤{float(max_itm_pct):g}% ITM cap) for convexity.",
            "If 0–1 DTE ask missing/thin/far OTM/deep ITM, re-pick nearer ATM/OTM or weekly (≤14 DTE).",
            "Same OCC after a loss stays blocked ~45d.",
            "Symbol cooldown waived on this lane when tape is ripping.",
            "Hist stamped for the Gold Setup desk — size still smaller than gated Options BUY NOW.",
            "Research / discretionary — not auto-journal gated BUY NOW.",
        ],
        "generated_at": (now or datetime.now(ET)).isoformat(),
    }
