"""Earnings catalyst helper for swing + $1k→$1M challenge.

Strategy bias (research / paper):
- Prefer **post-earnings** continuation (IV already crushed) for swing/LEAP calls & puts.
- Treat **pre-earnings** (today → next ~2 weeks) as high-risk for short-dated long premium;
  flag clearly and prefer LEAP / WAIT into the print.
- Surface an **earnings watch** list (today / this week / next week) even when a name
  is not yet a hist-win ENTRY.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE = ROOT / "outputs" / "earnings_cache.json"

# this week + next week for swing/challenge awareness
PRE_EARNINGS_DAYS = 14
POST_EARNINGS_DAYS = 10
SOON_EARNINGS_DAYS = 21  # label-only horizon beyond pre window

# Curated "most anticipated" prints (Earnings Whispers–style) for names Yahoo
# often lacks — fills next_earnings so they surface on the earnings board.
# Dates are calendar report days; session is bmo | amc (informational).
CURATED_EARNINGS: dict[str, dict[str, str]] = {
    # Week of Aug 10, 2026 — Earnings Whispers liquid / high-attention set
    "BTDR": {"next_earnings": "2026-08-10", "session": "bmo", "name": "Bitdeer"},
    "QUBT": {"next_earnings": "2026-08-10", "session": "amc", "name": "Quantum Computing"},
    "USAR": {"next_earnings": "2026-08-10", "session": "amc", "name": "USA Rare Earth"},
    "BRK-B": {"next_earnings": "2026-08-10", "session": "bmo", "name": "Berkshire Hathaway"},
    "RKLB": {"next_earnings": "2026-08-10", "session": "amc", "name": "Rocket Lab"},
    "ASTS": {"next_earnings": "2026-08-10", "session": "amc", "name": "AST SpaceMobile"},
    "PLUG": {"next_earnings": "2026-08-10", "session": "amc", "name": "Plug Power"},
    "HIMS": {"next_earnings": "2026-08-10", "session": "amc", "name": "Hims & Hers"},
    "VG": {"next_earnings": "2026-08-11", "session": "bmo", "name": "Venture Global"},
    "ONON": {"next_earnings": "2026-08-11", "session": "bmo", "name": "On"},
    "SE": {"next_earnings": "2026-08-11", "session": "bmo", "name": "Sea"},
    "CRWV": {"next_earnings": "2026-08-11", "session": "amc", "name": "CoreWeave"},
    "FLY": {"next_earnings": "2026-08-11", "session": "amc", "name": "Firefly Aerospace"},
    "LITE": {"next_earnings": "2026-08-11", "session": "amc", "name": "Lumentum"},
    "CAVA": {"next_earnings": "2026-08-11", "session": "amc", "name": "Cava"},
    "SMCI": {"next_earnings": "2026-08-11", "session": "amc", "name": "Supermicro"},
    "NBIS": {"next_earnings": "2026-08-12", "session": "bmo", "name": "Nebius"},
    "BETA": {"next_earnings": "2026-08-12", "session": "bmo", "name": "Beta Technologies"},
    "CSCO": {"next_earnings": "2026-08-12", "session": "amc", "name": "Cisco"},
    "INFQ": {"next_earnings": "2026-08-12", "session": "amc", "name": "Infleqtion"},
    "CBRS": {"next_earnings": "2026-08-12", "session": "amc", "name": "Cerebras"},
    "COHR": {"next_earnings": "2026-08-12", "session": "amc", "name": "Coherent"},
    "ENVX": {"next_earnings": "2026-08-12", "session": "amc", "name": "Enovix"},
    "XE": {"next_earnings": "2026-08-13", "session": "bmo", "name": "X-Energy"},
    "BLSH": {"next_earnings": "2026-08-13", "session": "bmo", "name": "Bullish"},
    "LUNR": {"next_earnings": "2026-08-13", "session": "bmo", "name": "Intuitive Machines"},
    "JD": {"next_earnings": "2026-08-13", "session": "bmo", "name": "JD.com"},
    "FIGR": {"next_earnings": "2026-08-13", "session": "amc", "name": "Figure"},
    "FAC": {"next_earnings": "2026-08-13", "session": "amc", "name": "Factorial"},
    "GEMI": {"next_earnings": "2026-08-13", "session": "amc", "name": "Gemini"},
    "TMC": {"next_earnings": "2026-08-13", "session": "amc", "name": "The Metals Company"},
    "AMAT": {"next_earnings": "2026-08-13", "session": "amc", "name": "Applied Materials"},
    "TMS": {"next_earnings": "2026-08-14", "session": "bmo", "name": "Teamshares"},
    # High-attention liquid names traders expect on the desk
    "CRCL": {"last_earnings": "2026-08-05", "session": "bmo", "name": "Circle"},
    "CRM": {"next_earnings": "2026-08-26", "session": "amc", "name": "Salesforce"},
    # Week of Sep 1 2026 — user IV expected-move list (pre-earnings caution)
    "MDB": {"next_earnings": "2026-09-03", "session": "amc", "name": "MongoDB", "iv_move_pct": 20.6},
    "AVGO": {"next_earnings": "2026-09-04", "session": "amc", "name": "Broadcom", "iv_move_pct": 8.1},
    "SNOW": {"next_earnings": "2026-09-03", "session": "amc", "name": "Snowflake", "iv_move_pct": 12.3},
    "NTAP": {"next_earnings": "2026-09-04", "session": "amc", "name": "NetApp", "iv_move_pct": 12.2},
    "AMBA": {"next_earnings": "2026-09-04", "session": "amc", "name": "Ambarella", "iv_move_pct": 11.8},
    "YEXT": {"next_earnings": "2026-09-03", "session": "amc", "name": "Yext", "iv_move_pct": 19.9},
    "ASAN": {"next_earnings": "2026-09-03", "session": "amc", "name": "Asana", "iv_move_pct": 19.2},
    "GTLB": {"next_earnings": "2026-09-03", "session": "amc", "name": "GitLab", "iv_move_pct": 16.0},
    "AI": {"next_earnings": "2026-09-04", "session": "amc", "name": "C3.ai", "iv_move_pct": 13.9},
    "ZS": {"next_earnings": "2026-09-03", "session": "amc", "name": "Zscaler", "iv_move_pct": 13.7},
    "PATH": {"next_earnings": "2026-09-04", "session": "amc", "name": "UiPath", "iv_move_pct": 13.5},
    "CIEN": {"next_earnings": "2026-09-04", "session": "amc", "name": "Ciena", "iv_move_pct": 12.7},
    "PVH": {"next_earnings": "2026-09-03", "session": "bmo", "name": "PVH", "iv_move_pct": 12.6},
    "HPE": {"next_earnings": "2026-09-03", "session": "amc", "name": "Hewlett Packard Enterprise", "iv_move_pct": 11.6},
    "DELL": {"next_earnings": "2026-09-04", "session": "amc", "name": "Dell Technologies", "iv_move_pct": 11.6},
    "DOCU": {"next_earnings": "2026-09-04", "session": "amc", "name": "DocuSign", "iv_move_pct": 11.1},
    "FIVE": {"next_earnings": "2026-09-03", "session": "amc", "name": "Five Below", "iv_move_pct": 10.6},
    "NIO": {"next_earnings": "2026-09-04", "session": "bmo", "name": "NIO", "iv_move_pct": 9.7},
    "PANW": {"next_earnings": "2026-09-03", "session": "amc", "name": "Palo Alto Networks", "iv_move_pct": 9.6},
    "LULU": {"next_earnings": "2026-09-04", "session": "amc", "name": "Lululemon", "iv_move_pct": 9.5},
    "MDT": {"next_earnings": "2026-09-03", "session": "bmo", "name": "Medtronic", "iv_move_pct": 5.1},
}


def curated_earnings_row(symbol: str) -> dict[str, Any] | None:
    """Return a synthetic earnings cache row from the curated darling calendar."""
    key = str(symbol).replace(".", "-").upper()
    hit = CURATED_EARNINGS.get(key)
    if not hit:
        return None
    next_e = hit.get("next_earnings")
    last_e = hit.get("last_earnings")
    return {
        "symbol": key,
        "next_earnings": next_e,
        "last_earnings": last_e,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": "curated",
        "available": bool(next_e or last_e),
        "error": None,
        "earnings_session": hit.get("session"),
        "company_name": hit.get("name"),
        "darling": True,
        "iv_move_pct": float(hit["iv_move_pct"]) if hit.get("iv_move_pct") is not None else None,
    }


def merge_curated_earnings(symbol: str, row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Fill missing next/last earnings from curated darlings calendar (Yahoo often blank on new IPOs)."""
    curated = curated_earnings_row(symbol)
    if not curated:
        return row
    if not row:
        return curated
    out = dict(row)
    filled = False
    if not out.get("next_earnings") and curated.get("next_earnings"):
        out["next_earnings"] = curated["next_earnings"]
        filled = True
    if not out.get("last_earnings") and curated.get("last_earnings"):
        out["last_earnings"] = curated["last_earnings"]
        filled = True
    if filled:
        out["available"] = True
        src = out.get("source")
        if not src or src == "yfinance":
            out["source"] = "yfinance+curated" if src == "yfinance" else "curated"
        out["earnings_session"] = curated.get("earnings_session") or out.get("earnings_session")
        out["company_name"] = curated.get("company_name") or out.get("company_name")
        out["darling"] = True
        out["error"] = None
    elif out.get("source") != "curated":
        out["darling"] = True
        if curated.get("earnings_session") and not out.get("earnings_session"):
            out["earnings_session"] = curated.get("earnings_session")
        if curated.get("company_name") and not out.get("company_name"):
            out["company_name"] = curated.get("company_name")
    if curated.get("iv_move_pct") is not None and out.get("iv_move_pct") is None:
        out["iv_move_pct"] = curated.get("iv_move_pct")
    return out


def merge_nasdaq_earnings(symbol: str, row: dict[str, Any] | None, *, today: date | None = None,
                          window: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Nasdaq's calendar is the source of truth for dates inside its cached window.

    Yahoo sometimes stamps an after-close report on the next morning (ASAN
    reported Tue Dec 1 2026 AMC; Yahoo said Wed Dec 2). Reads the cache file
    only; never touches the network. No-op when the window cache is empty.
    """
    try:
        from odte_scanner.ext_hours.earnings_calendar import nasdaq_events

        events = nasdaq_events(symbol, window)
    except Exception:  # noqa: BLE001
        return row
    if not events:
        return row
    today = today or _today()
    out = dict(row or {"symbol": str(symbol).upper(), "next_earnings": None, "last_earnings": None,
                       "error": None, "available": False})
    past = [e for e in events if date.fromisoformat(e["date"]) < today]
    future = [e for e in events if date.fromisoformat(e["date"]) >= today]
    if past:
        last = past[-1]
        last_d = date.fromisoformat(last["date"])
        out["last_earnings"] = last["date"]
        nxt = _parse_day(out.get("next_earnings"))
        # Same report mis-dated a day or two later by Yahoo: it's already out.
        if nxt is not None and last_d < nxt <= last_d + timedelta(days=3) and not future:
            out["next_earnings"] = None
        if last.get("session"):
            out["last_earnings_session"] = last["session"]
    if future:
        nxt_e = future[0]
        out["next_earnings"] = nxt_e["date"]
        if nxt_e.get("session"):
            out["earnings_session"] = nxt_e["session"]
    if not out.get("company_name") and events[-1].get("name"):
        out["company_name"] = events[-1]["name"]
    out["available"] = bool(out.get("next_earnings") or out.get("last_earnings"))
    src = str(out.get("source") or "")
    if "nasdaq" not in src:
        out["source"] = f"{src}+nasdaq" if src else "nasdaq"
    out["error"] = None
    return out


def _today() -> date:
    """US session date for earnings. UTC date rolls at 19:00 ET and is too early."""
    return datetime.now(ET).date()


def _as_et(value: datetime) -> datetime:
    if value.tzinfo is None:
        # A clock time with no zone is exchange time. A naive midnight is
        # treated as a date-only stamp and is not shifted.
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.replace(tzinfo=ET)
        return value.replace(tzinfo=ET)
    return value.astimezone(ET)


def _parse_day(value: Any) -> date | None:
    """Calendar report date in America/New_York.

    After-close prints are often 16:00 ET on the report day, or midnight UTC
    the next morning. Taking ``.date()`` on the UTC stamp would move an AMC
    report (e.g. PANW 2026-11-18 16:00 ET) to the next calendar day.
    Bare YYYY-MM-DD strings and naive midnights stay as written, so curated
    rows and tests do not shift.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_et(value).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except Exception:  # noqa: BLE001
            return None
    if parsed.tzinfo is None and parsed.hour == 0 and parsed.minute == 0 and parsed.second == 0:
        return parsed.date()
    return _as_et(parsed).date()


def _load_cache(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def fetch_earnings_row(
    symbol: str,
    *,
    yahoo_symbol: str | None = None,
    cache_path: str | Path | None = None,
    force: bool = False,
    max_age_hours: float = 18.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return next/last earnings dates for a symbol (cached)."""
    path = Path(cache_path) if cache_path else DEFAULT_CACHE
    cache = _load_cache(path)
    key = symbol.upper()
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    hit = cache.get(key)
    if hit and not force:
        try:
            fetched = datetime.fromisoformat(str(hit.get("fetched_at")).replace("Z", "+00:00"))
            age_h = (now - fetched).total_seconds() / 3600.0
            # Reuse successes; retry recent failures after 2h
            ttl = max_age_hours
            # Near-term dates change as Yahoo fills in the 16:00 ET stamp.
            # An 18h cache can leave "tomorrow" on a name that reports today AMC.
            next_cached = _parse_day((hit or {}).get("next_earnings"))
            if next_cached is not None and 0 <= (next_cached - now.astimezone(ET).date()).days <= 2:
                ttl = min(ttl, 2.0)
            if hit.get("available") and age_h <= ttl:
                return merge_nasdaq_earnings(key, merge_curated_earnings(key, hit) or hit)
            if (not hit.get("available")) and age_h < 2.0:
                return merge_nasdaq_earnings(key, merge_curated_earnings(key, hit) or hit)
        except Exception:  # noqa: BLE001
            pass

    row: dict[str, Any] = {
        "symbol": key,
        "next_earnings": None,
        "last_earnings": None,
        "fetched_at": now.isoformat(),
        "source": "yfinance",
        "available": False,
        "error": None,
    }
    try:
        import yfinance as yf

        t = yf.Ticker(yahoo_symbol or key)
        ed = t.get_earnings_dates(limit=8)
        if ed is None or getattr(ed, "empty", True):
            row["error"] = "no earnings dates"
        else:
            today = _today()
            next_d: date | None = None
            last_d: date | None = None
            next_session: str | None = None
            for idx in ed.index:
                d = _parse_day(idx)
                if d is None:
                    continue
                session = None
                try:
                    stamp = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
                    if isinstance(stamp, datetime) and not (
                        stamp.tzinfo is None and stamp.hour == 0 and stamp.minute == 0
                    ):
                        hour = _as_et(stamp).hour
                        if hour >= 16:
                            session = "amc"
                        elif hour <= 10:
                            session = "bmo"
                except Exception:  # noqa: BLE001
                    session = None
                reported = None
                try:
                    reported = ed.loc[idx].get("Reported EPS")
                except Exception:  # noqa: BLE001
                    reported = None
                has_report = reported is not None and str(reported).lower() != "nan"
                if d >= today and (next_d is None or d < next_d):
                    next_d = d
                    next_session = session
                if (d < today or has_report) and d <= today and (last_d is None or d > last_d):
                    last_d = d
            row["next_earnings"] = next_d.isoformat() if next_d else None
            row["last_earnings"] = last_d.isoformat() if last_d else None
            if next_session:
                row["earnings_session"] = next_session
            row["available"] = bool(next_d or last_d)
    except Exception as exc:  # noqa: BLE001
        logger.debug("earnings fetch %s: %s", key, exc)
        row["error"] = str(exc)

    cache[key] = row
    try:
        _save_cache(path, cache)
    except Exception as exc:  # noqa: BLE001
        logger.debug("earnings cache write failed: %s", exc)
    return merge_nasdaq_earnings(key, merge_curated_earnings(key, row) or row)


def classify_earnings(
    row: dict[str, Any] | None,
    *,
    as_of: date | None = None,
    pre_days: int = PRE_EARNINGS_DAYS,
    post_days: int = POST_EARNINGS_DAYS,
    soon_days: int = SOON_EARNINGS_DAYS,
) -> dict[str, Any]:
    """Classify catalyst window for challenge / swing strategy."""
    as_of = as_of or _today()
    out = {
        "window": "none",  # none | earnings_day | pre_earnings | earnings_soon | post_earnings
        "next_earnings": None,
        "last_earnings": None,
        "days_to_earnings": None,
        "days_since_earnings": None,
        "label": "No near-term earnings catalyst",
        "strategy_bias": "neutral",
        "prefer_leap": False,
        "boost": 0,
        "bucket": None,  # today | this_week | next_week | soon | post | none
    }
    if not row:
        return out
    next_d = _parse_day(row.get("next_earnings"))
    last_d = _parse_day(row.get("last_earnings"))
    # Curated calendars often keep report day as next_earnings; once past, treat as last
    if next_d is not None and next_d < as_of:
        if last_d is None or next_d > last_d:
            last_d = next_d
        next_d = None
    out["next_earnings"] = next_d.isoformat() if next_d else None
    out["last_earnings"] = last_d.isoformat() if last_d else None

    if next_d is not None:
        days_to = (next_d - as_of).days
        out["days_to_earnings"] = days_to
        if days_to == 0:
            out["window"] = "earnings_day"
            out["bucket"] = "today"
            out["label"] = "Earnings TODAY — IV crush risk extreme for long premium"
            out["strategy_bias"] = "avoid_short_premium"
            out["prefer_leap"] = True
            out["boost"] = -2
            return out
        if 0 < days_to <= 7:
            out["window"] = "pre_earnings"
            out["bucket"] = "this_week"
            out["label"] = f"Earnings in {days_to}d ({next_d.isoformat()}) — this week · IV crush risk"
            out["strategy_bias"] = "caution_pre"
            out["prefer_leap"] = True
            out["boost"] = -1
            return out
        if 7 < days_to <= pre_days:
            out["window"] = "pre_earnings"
            out["bucket"] = "next_week"
            out["label"] = f"Earnings in {days_to}d ({next_d.isoformat()}) — next week · IV crush risk"
            out["strategy_bias"] = "caution_pre"
            out["prefer_leap"] = True
            out["boost"] = -1
            return out
        if pre_days < days_to <= soon_days:
            out["window"] = "earnings_soon"
            out["bucket"] = "soon"
            out["label"] = f"Earnings in {days_to}d ({next_d.isoformat()}) — on the radar"
            out["strategy_bias"] = "watch"
            out["prefer_leap"] = False
            out["boost"] = 0
            # fall through — still check post window first? post takes priority if recent
            # actually if next is soon, last is usually old — return soon
            return out

    if last_d is not None:
        days_since = (as_of - last_d).days
        out["days_since_earnings"] = days_since
        if 0 <= days_since <= post_days:
            out["window"] = "post_earnings"
            out["bucket"] = "post"
            out["label"] = f"{days_since}d after earnings ({last_d.isoformat()}) — prefer continuation"
            out["strategy_bias"] = "prefer_post"
            out["prefer_leap"] = False
            out["boost"] = 2
            return out

    if next_d is not None and out["days_to_earnings"] is not None:
        out["label"] = f"Next earnings {next_d.isoformat()} ({out['days_to_earnings']}d)"
        out["bucket"] = "none"
    return out


def earnings_map_for(
    symbols: list[str],
    *,
    aliases: dict[str, str] | None = None,
    fetch: bool = True,
    max_fetch: int = 24,
    cache_path: str | Path | None = None,
    force: bool = False,
    as_of: date | None = None,
) -> dict[str, dict[str, Any]]:
    """Build symbol → classified earnings for a candidate list."""
    aliases = aliases or {}
    out: dict[str, dict[str, Any]] = {}
    fetched = 0
    path = Path(cache_path) if cache_path else DEFAULT_CACHE
    cache = _load_cache(path)
    for sym in symbols:
        key = str(sym).upper()
        row = cache.get(key)
        need = force or row is None or not row.get("available")
        if fetch and need and fetched < max_fetch:
            row = fetch_earnings_row(
                key, yahoo_symbol=aliases.get(key), cache_path=path, force=force
            )
            fetched += 1
            cache = _load_cache(path)
        row = merge_nasdaq_earnings(key, merge_curated_earnings(key, row), today=as_of)
        out[key] = classify_earnings(row, as_of=as_of)
        out[key]["raw"] = row
        out[key]["symbol"] = key
        if row and row.get("darling"):
            out[key]["darling"] = True
            out[key]["earnings_session"] = row.get("earnings_session")
            out[key]["company_name"] = row.get("company_name")
        if row and row.get("iv_move_pct") is not None:
            out[key]["iv_move_pct"] = row.get("iv_move_pct")
    return out


def scan_earnings_calendar(
    symbols: list[str],
    *,
    aliases: dict[str, str] | None = None,
    fetch: bool = True,
    max_fetch: int = 30,
    within_pre_days: int = PRE_EARNINGS_DAYS,
    within_post_days: int = POST_EARNINGS_DAYS,
    within_soon_days: int = SOON_EARNINGS_DAYS,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Return near-term earnings rows sorted: today → this week → next week → post → soon."""
    emap = earnings_map_for(
        symbols,
        aliases=aliases,
        fetch=fetch,
        max_fetch=max_fetch,
        force=False,
        as_of=as_of,
    )
    bucket_rank = {"today": 0, "this_week": 1, "next_week": 2, "post": 3, "soon": 4}
    rows: list[dict[str, Any]] = []
    for sym, c in emap.items():
        win = c.get("window") or "none"
        days_to = c.get("days_to_earnings")
        days_since = c.get("days_since_earnings")
        keep = False
        if win in {"earnings_day", "pre_earnings", "post_earnings", "earnings_soon"}:
            keep = True
        elif days_to is not None and 0 <= int(days_to) <= within_soon_days:
            keep = True
        elif days_since is not None and 0 <= int(days_since) <= within_post_days:
            keep = True
        if not keep:
            continue
        rows.append(
            {
                "symbol": sym,
                "window": win,
                "bucket": c.get("bucket") or "none",
                "label": c.get("label"),
                "next_earnings": c.get("next_earnings"),
                "last_earnings": c.get("last_earnings"),
                "days_to_earnings": days_to,
                "days_since_earnings": days_since,
                "strategy_bias": c.get("strategy_bias"),
                "prefer_leap": c.get("prefer_leap"),
                "boost": c.get("boost") or 0,
                "darling": bool(c.get("darling")),
                "earnings_session": c.get("earnings_session"),
                "company_name": c.get("company_name"),
                "iv_move_pct": c.get("iv_move_pct"),
            }
        )
    rows.sort(
        key=lambda r: (
            bucket_rank.get(str(r.get("bucket")), 9),
            0 if r.get("darling") else 1,
            int(r.get("days_to_earnings") if r.get("days_to_earnings") is not None else 999),
            int(r.get("days_since_earnings") if r.get("days_since_earnings") is not None else 999),
            r.get("symbol") or "",
        )
    )
    return rows


def earnings_before_expiry(symbol: str, expiry: Any, *, today: date | None = None,
                           cache_path: str | Path | None = None,
                           window: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """{'date', 'session'} when the next report falls on/before ``expiry`` (cache only, no network)."""
    sym = str(symbol or "").upper()
    exp = _parse_day(expiry)
    if not sym or exp is None:
        return None
    today = today or _today()
    try:
        row = _load_cache(Path(cache_path) if cache_path else DEFAULT_CACHE).get(sym)
    except Exception:  # noqa: BLE001
        row = None
    row = merge_nasdaq_earnings(sym, merge_curated_earnings(sym, row), today=today, window=window)
    nxt = _parse_day((row or {}).get("next_earnings"))
    if nxt is None or nxt < today or nxt > exp:
        return None
    return {"date": nxt.isoformat(), "session": (row or {}).get("earnings_session")}
