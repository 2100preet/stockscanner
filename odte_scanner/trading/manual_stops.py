"""Protective stop-loss for the owner's own (manual) Webull option trades.

Every few seconds during the option session the watcher reads the account's
option positions. For each long position the owner opened himself it keeps
one protective sell order on Webull:

* STOP_LOSS_LIMIT, stop = average cost x (1 - MANUAL_STOP_PCT), Limit about
  MANUAL_STOP_LIMIT_GAP_PCT below the stop, both snapped to legal ticks.
* Quantity = the owner's quantity. Contracts the bots hold (Sniper LIVE on
  the live account, any ``wb-`` order on paper) are never touched.
* He adds to the position: the stop is replaced at the new average cost.
* He closes the position: the stop is cancelled.
* A stop (ours or his own sell order) already rests: no duplicate.
* He cancels our stop by hand: we leave it alone for the rest of the day,
  unless the position size changes (he sold part), then the rest is protected.
* He edits our stop in the app: we keep his edit.
* Restarts adopt the open ``ms-`` orders already at Webull, so they are
  idempotent.

Webull single-leg sell options orders only accept time in force DAY, so every
stop expires at the close. The watcher places a fresh one at the next open.

If Webull refuses STOP_LOSS_LIMIT on options for the account, the watcher falls
back to a price watch: when the position's last price is at or under the stop
it sends a Limit sell.

Switches (env):
  MANUAL_STOP_LIVE    off (default) | observe (read live, place nothing) | 1 (live)
  MANUAL_STOP_PAPER   1 runs on the paper sandbox (MANUAL_STOP_PAPER_ACCOUNT_ID,
                      else WEBULL_ACCOUNT_ID). Ignored when live is on.
  MANUAL_STOP_PCT     15
  MANUAL_STOP_LIMIT_GAP_PCT 5
  MANUAL_STOP_POLL_SEC 8 (clamped 5..10)
  MANUAL_STOP_STYLE   auto (default) | stop_limit | watch

Live mode protects NEW contracts only. The first time live (or observe) mode
runs, every option contract held in the live account is written once to
`outputs/manual_stops_live_baseline.json`. That file is never refreshed.
Contracts listed in it never get a stop, even if the owner adds to them.
Only contracts first opened after the baseline get one. If the baseline is
missing and cannot be built (positions unreadable), or the file is corrupt,
live mode places and cancels nothing and sends a [MANUAL STOP] alert.
  MANUAL_STOP_LIVE_BASELINE  optional path override for the baseline file

Never logs or alerts secret values.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from odte_scanner.trading.ticks import is_tick_reject
from odte_scanner.trading.webull import format_occ_contract, parse_occ_contract

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS = ROOT / "outputs"
CT = ZoneInfo("America/Chicago")

LIVE_ENV = "MANUAL_STOP_LIVE"
PAPER_ENV = "MANUAL_STOP_PAPER"
PAPER_ACCOUNT_ENV = "MANUAL_STOP_PAPER_ACCOUNT_ID"
PCT_ENV = "MANUAL_STOP_PCT"
GAP_ENV = "MANUAL_STOP_LIMIT_GAP_PCT"
POLL_ENV = "MANUAL_STOP_POLL_SEC"
STYLE_ENV = "MANUAL_STOP_STYLE"
BASELINE_PATH_ENV = "MANUAL_STOP_LIVE_BASELINE"
BASELINE_NAME = "manual_stops_live_baseline.json"

OWN_PREFIX = "ms-"
# Client-id prefixes the app's bots use. On the live account only Sniper
# trades (``wb-``); the rest are listed so nothing a bot placed is ever adopted.
BOT_PREFIXES = ("wb-", "exp-", "mil-", "kot-", "rec-")
# Paper accounts are shared with every paper desk, so paper mode only protects
# positions bought with these test prefixes (a simulated manual buy).
PAPER_MANUAL_PREFIXES = ("mstest-", "manual-")
WORKING = {"SUBMITTED", "PARTIAL_FILLED", "PENDING", "WORKING", "NEW", "PENDING_SUBMIT", "QUEUED"}
DONE_FILLED = {"FILLED"}
SESSION_OPEN = dt_time(8, 30)
PLACE_CLOSE = dt_time(15, 0)  # last minute we place new protection (CT)
SESSION_CLOSE = dt_time(15, 15)  # ETF options trade to 3:15 PM CT
MIN_STOP = 0.02
HISTORY_DAYS = 45
ERROR_BACKOFF_SEC = 60.0

_TRUTHY = {"1", "true", "yes", "on", "live"}


# ---------------------------------------------------------------- config
def _env(name: str, environ: Mapping[str, str] | None = None) -> str:
    return str((environ if environ is not None else os.environ).get(name) or "").strip()


def _env_float(name: str, default: float, environ: Mapping[str, str] | None = None) -> float:
    try:
        return float(_env(name, environ) or default)
    except ValueError:
        return default


def resolve_mode(environ: Mapping[str, str] | None = None) -> str:
    """off | observe | live | paper. Live needs MANUAL_STOP_LIVE=1 exactly (kill switch)."""
    live = _env(LIVE_ENV, environ).lower()
    if live in _TRUTHY:
        return "live"
    if live == "observe":
        return "observe"
    if _env(PAPER_ENV, environ).lower() in _TRUTHY:
        return "paper"
    return "off"


def stop_pct(environ: Mapping[str, str] | None = None) -> float:
    pct = _env_float(PCT_ENV, 15.0, environ)
    return min(max(pct, 1.0), 90.0) / 100.0


def limit_gap(environ: Mapping[str, str] | None = None) -> float:
    gap = _env_float(GAP_ENV, 5.0, environ)
    return min(max(gap, 0.0), 50.0) / 100.0


def poll_sec(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(POLL_ENV, 8.0, environ), 5.0), 10.0)


def floor_tick(price: float) -> float:
    """Floor onto the legal option grid: $0.01 under $3.00, $0.05 at or above."""
    cents = int(float(price) * 100 + 1e-6)
    if cents >= 300:
        cents = (cents // 5) * 5
    return cents / 100.0


def stop_prices(cost: float, pct: float = 0.15, gap: float = 0.05) -> tuple[float, float] | None:
    """(stop, Limit) for a long bought at ``cost``. None when too cheap to stop.

    Both are floored onto the tick grid, so the stop is never above
    cost x (1 - pct) and the Limit is at least one tick under the stop.
    """
    try:
        cost_f = float(cost)
    except (TypeError, ValueError):
        return None
    if cost_f <= 0:
        return None
    stop = floor_tick(cost_f * (1.0 - pct))
    if stop < MIN_STOP or stop >= cost_f:
        return None
    limit = floor_tick(stop * (1.0 - gap))
    if limit >= stop:
        limit = floor_tick(stop - (0.01 if stop <= 3.0 else 0.05))
    if limit <= 0:
        return None
    return stop, limit


def nickel(price: float) -> float:
    """Floor onto a $0.05 grid (for names outside the penny program)."""
    cents = int(float(price) * 100 + 1e-6)
    return ((cents // 5) * 5) / 100.0


def ct_now(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(CT)


def session_state(now: datetime | None = None) -> str:
    """closed | place (protect) | late (watch fills only)."""
    local = ct_now(now)
    if local.weekday() >= 5:
        return "closed"
    t = local.time()
    if SESSION_OPEN <= t < PLACE_CLOSE:
        return "place"
    if PLACE_CLOSE <= t < SESSION_CLOSE:
        return "late"
    return "closed"


def new_client_id(now: datetime | None = None) -> str:
    return f"{OWN_PREFIX}{ct_now(now):%y%m%d}-{uuid.uuid4().hex[:10]}"


# ---------------------------------------------------------------- parsing
def _f(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def flatten_orders(payload: Any) -> list[dict[str, Any]]:
    """One row per single-leg option order from an open-orders/detail payload."""
    groups: list[Any]
    if isinstance(payload, list):
        groups = payload
    elif isinstance(payload, dict):
        inner = payload.get("data") if isinstance(payload.get("data"), list) else None
        groups = inner if inner is not None else [payload]
    else:
        return []
    rows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        orders = group.get("orders") if isinstance(group.get("orders"), list) else [group]
        for order in orders:
            if not isinstance(order, dict):
                continue
            legs = order.get("legs") if isinstance(order.get("legs"), list) else []
            leg = legs[0] if legs and isinstance(legs[0], dict) else {}
            symbol = str(leg.get("symbol") or order.get("symbol") or "").upper()
            contract = None
            parsed = parse_occ_contract(symbol)
            if parsed:
                contract = parsed["contract"]
            elif leg.get("option_type") and leg.get("strike_price") and leg.get("option_expire_date"):
                contract = format_occ_contract(
                    symbol, str(leg.get("option_expire_date")), str(leg.get("option_type")), _f(leg.get("strike_price")) or 0
                )
            rows.append(
                {
                    "client_order_id": str(order.get("client_order_id") or group.get("client_order_id") or ""),
                    "contract": contract,
                    "symbol": symbol,
                    "side": str(order.get("side") or leg.get("side") or "").upper(),
                    "status": str(order.get("status") or order.get("order_status") or "").upper(),
                    "order_type": str(order.get("order_type") or "").upper(),
                    "quantity": _f(order.get("total_quantity") or order.get("quantity") or leg.get("quantity")) or 0.0,
                    "filled_quantity": _f(order.get("filled_quantity")) or 0.0,
                    "limit_price": _f(order.get("limit_price")),
                    "stop_price": _f(order.get("stop_price")),
                    "filled_price": _f(order.get("filled_price")),
                    "legs": len(legs),
                }
            )
    return rows


def history_contract(row: dict[str, Any]) -> str | None:
    parsed = parse_occ_contract(str(row.get("symbol") or ""))
    if parsed:
        return parsed["contract"]
    if not (row.get("option_type") and row.get("strike") and row.get("expiry")):
        return None
    return format_occ_contract(str(row.get("symbol") or ""), str(row.get("expiry")), str(row.get("option_type")), _f(row.get("strike")) or 0)


def bot_net_from_history(rows: list[dict[str, Any]] | None, prefixes: tuple[str, ...] = BOT_PREFIXES) -> dict[str, float]:
    """Net filled quantity per contract whose client ids start with ``prefixes``."""
    net: dict[str, float] = {}
    for row in rows or []:
        cid = str(row.get("client_order_id") or "")
        if not cid.startswith(prefixes):
            continue
        contract = history_contract(row)
        if not contract:
            continue
        qty = _f(row.get("filled_quantity")) or 0.0
        if qty <= 0:
            continue
        side = str(row.get("side") or "").upper()
        net[contract] = net.get(contract, 0.0) + (qty if side == "BUY" else -qty)
    return {c: q for c, q in net.items() if q > 0}


def build_stop_body(
    *, client_order_id: str, position: dict[str, Any], quantity: int, stop: float | None, limit: float
) -> dict[str, Any]:
    """Single-leg SELL_TO_CLOSE body. STOP_LOSS_LIMIT when ``stop`` is set, else LIMIT."""
    right = "PUT" if str(position.get("right") or "").upper() in {"P", "PUT"} else "CALL"
    symbol = str(position["symbol"]).upper()
    qty = str(int(quantity))
    body: dict[str, Any] = {
        "client_order_id": client_order_id[:32],
        "combo_type": "NORMAL",
        "order_type": "STOP_LOSS_LIMIT" if stop is not None else "LIMIT",
        "quantity": qty,
        "limit_price": f"{float(limit):.2f}",
        "option_strategy": "SINGLE",
        "side": "SELL",
        "time_in_force": "DAY",  # Webull: single-leg option sells are DAY only
        "entrust_type": "QTY",
        "instrument_type": "OPTION",
        "market": "US",
        "symbol": symbol,
        "position_intent": "SELL_TO_CLOSE",
        "legs": [
            {
                "side": "SELL",
                "quantity": qty,
                "symbol": symbol,
                "strike_price": f"{float(position['strike']):.2f}",
                "option_expire_date": str(position["expiry"])[:10],
                "instrument_type": "OPTION",
                "option_type": right,
                "market": "US",
                "position_intent": "SELL_TO_CLOSE",
            }
        ],
    }
    if stop is not None:
        body["stop_price"] = f"{float(stop):.2f}"
    return body


# ---------------------------------------------------------------- gateway
class WebullGateway:
    """Thin wrapper over a WebullBroker (paper) or SniperLiveBroker (live) object.

    Uses the broker's host lock (sandbox for paper, production for live), its
    rate-limit budget, and its 2FA token directory. Never writes to any desk
    ledger: orders go straight to the SDK.
    """

    def __init__(self, broker: Any, *, live: bool, sniper_ledger: Path | None = None):
        self.broker = broker
        self.live = live
        self.account_id = str(broker.account_id or "")
        self.sniper_ledger = sniper_ledger
        self._sniper_reader: Any = None

    def _api(self) -> Any:
        return self.broker._trade_api()

    def _call(self, fn: Callable[[], Any], endpoint: str) -> Any:
        from odte_scanner.trading.webull import _response_body, _response_status, _response_text

        def _once() -> Any:
            res = fn()
            status = _response_status(res)
            if status is not None and status not in {200, 201}:
                raise RuntimeError(f"Webull HTTP {status}: {_response_text(res)[:400]}")
            return _response_body(res)

        return self.broker._call_with_backoff(_once, endpoint)

    def positions(self) -> list[dict[str, Any]] | None:
        from odte_scanner.trading.webull import parse_option_positions

        try:
            self._api()
            account = getattr(self.broker._trade, "account_v2", None) or self.broker._trade.account
            payload = self._call(lambda: account.get_account_position(self.account_id), "positions")
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop: positions failed: %s", str(exc)[:200])
            return None
        return parse_option_positions(payload)

    def open_orders(self) -> list[dict[str, Any]] | None:
        try:
            payload = self._call(lambda: self._api().get_order_open(self.account_id, page_size=100), "open_orders")
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop: open orders failed: %s", str(exc)[:200])
            return None
        return flatten_orders(payload)

    def order_detail(self, client_order_id: str) -> dict[str, Any] | None:
        try:
            payload = self._call(lambda: self._api().get_order_detail(self.account_id, client_order_id), "detail")
        except Exception as exc:  # noqa: BLE001
            logger.info("manual stop: detail %s failed: %s", client_order_id, str(exc)[:200])
            return None
        rows = flatten_orders(payload)
        return rows[0] if rows else None

    def place(self, body: dict[str, Any]) -> str:
        payload = self._call(lambda: self._api().place_option(self.account_id, [body]), "place")
        if isinstance(payload, dict) and payload.get("order_id"):
            return str(payload["order_id"])
        return str(body["client_order_id"])

    def cancel(self, client_order_id: str) -> None:
        self._call(lambda: self._api().cancel_option(self.account_id, client_order_id), "cancel")

    def ownership(self) -> tuple[str, dict[str, float]] | None:
        """("bot", qty the bots own) on live; ("manual", test-buy qty) on paper. None = unknown."""
        from odte_scanner.trading.webull import WebullBroker

        end = ct_now().date()
        start = end - timedelta(days=HISTORY_DAYS if self.live else 10)
        rows = WebullBroker.order_history(self.broker, start.isoformat(), end.isoformat(), max_pages=20)
        if rows is None:
            return None
        if not self.live:
            return "manual", bot_net_from_history(rows, PAPER_MANUAL_PREFIXES)
        owned = bot_net_from_history(rows)
        if self.live and self.sniper_ledger is not None:
            try:
                from odte_scanner.trading.sniper_live import SniperLiveBroker

                if self._sniper_reader is None:
                    self._sniper_reader = SniperLiveBroker(
                        app_key=None, app_secret=None, account_id=None, ledger_path=self.sniper_ledger, enabled=False
                    )
                else:
                    self._sniper_reader.reload()
                for contract, qty in self._sniper_reader._own_net_qty().items():
                    owned[contract] = max(owned.get(contract, 0.0), float(qty))
            except Exception as exc:  # noqa: BLE001
                logger.warning("manual stop: sniper ledger unreadable: %s", exc)
                return None
        return "bot", owned


# ---------------------------------------------------------------- watcher
class ManualStopWatcher:
    def __init__(
        self,
        gateway: Any,
        *,
        mode: str,
        state_path: Path,
        notify: Callable[[str], Any] | None = None,
        pct: float = 0.15,
        gap: float = 0.05,
        style: str = "auto",
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Any] | None = None,
        baseline_path: Path | None = None,
    ):
        self.gw = gateway
        # Live/observe only: contracts held when live mode first started.
        if baseline_path is None and mode in {"live", "observe"}:
            baseline_path = OUTPUTS / BASELINE_NAME
        self.baseline_path = Path(baseline_path) if baseline_path else None
        self.baseline: set[str] | None = None
        self._baseline_alerted = False
        self.mode = mode
        self.state_path = Path(state_path)
        self.notify_fn = notify
        self.pct = pct
        self.gap = gap
        self.style = style if style in {"auto", "stop_limit", "watch"} else "auto"
        self._clock = clock or time.time
        self._sleep = sleeper or time.sleep
        self.state = self._load()
        self._owned: dict[str, float] | None = None
        self._owned_sig: str | None = None
        self._owned_at = 0.0
        self.events: list[dict[str, Any]] = []

    # -- persistence
    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text())
            if isinstance(data, dict):
                data.setdefault("stops", {})
                return data
        except Exception:  # noqa: BLE001
            pass
        return {"stops": {}, "style": None}

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True))
        os.replace(tmp, self.state_path)

    @property
    def placing(self) -> bool:
        return self.mode in {"live", "paper"}

    def _alert(self, text: str, **event: Any) -> None:
        tag = {"live": "[MANUAL STOP]", "paper": "[MANUAL STOP · PAPER]", "observe": "[MANUAL STOP · OBSERVE]"}.get(
            self.mode, "[MANUAL STOP]"
        )
        stamp = ct_now().strftime("%-I:%M %p CT")
        line = f"{tag} {text} ({stamp})"
        self.events.append({"text": line, **event})
        logger.info("%s", line)
        if self.notify_fn:
            try:
                self.notify_fn(line)
            except Exception as exc:  # noqa: BLE001
                logger.info("manual stop alert not sent: %s", exc)

    def _alert_once(self, rec: dict[str, Any], key: str, text: str, **event: Any) -> None:
        seen = rec.setdefault("alerted", [])
        if key in seen:
            return
        seen.append(key)
        self._alert(text, **event)

    @staticmethod
    def _label(pos: dict[str, Any]) -> str:
        right = "C" if str(pos.get("right") or "").upper() in {"C", "CALL"} else "P"
        strike = float(pos.get("strike") or 0)
        strike_s = f"{strike:g}"
        exp = str(pos.get("expiry") or "")[5:10].replace("-", "/")
        return f"{pos.get('symbol')} {strike_s}{right} {exp}"

    def _style(self) -> str:
        if self.style != "auto":
            return self.style
        return self.state.get("style") or "stop_limit"

    # -- ownership
    def _owned_for(self, positions: dict[str, dict[str, Any]]) -> tuple[str, dict[str, float]] | None:
        sig = json.dumps(sorted((c, p["quantity"]) for c, p in positions.items()))
        if self._owned is not None and sig == self._owned_sig and self._clock() - self._owned_at < 600:
            return self._owned
        owned = self.gw.ownership()
        if owned is None:
            return None
        self._owned, self._owned_sig = owned, sig
        self._owned_at = self._clock()
        return owned

    # -- live baseline (new contracts only)
    @property
    def uses_baseline(self) -> bool:
        return self.mode in {"live", "observe"} and self.baseline_path is not None

    def _baseline_fail(self, why: str) -> bool:
        logger.warning("manual stop: live baseline unavailable (%s); placing nothing", why)
        if not self._baseline_alerted:
            self._baseline_alerted = True
            self._alert(
                f"Live baseline unavailable ({why}). No live stops will be placed or changed until it is fixed.",
                kind="baseline_missing",
            )
        return False

    def ensure_baseline(self) -> bool:
        """True when the live baseline is loaded. Creates it once if missing."""
        if not self.uses_baseline:
            return True
        if self.baseline is not None:
            return True
        path = self.baseline_path
        assert path is not None
        if path.exists():
            try:
                data = json.loads(path.read_text())
                contracts = data["contracts"]
                if not isinstance(contracts, list) or not all(isinstance(c, str) for c in contracts):
                    raise ValueError("contracts must be a list of symbols")
            except Exception as exc:  # noqa: BLE001
                return self._baseline_fail(f"baseline file unreadable: {type(exc).__name__}")
            self.baseline = set(contracts)
            self._baseline_alerted = False
            return True
        rows = self.gw.positions()
        if rows is None or not isinstance(rows, list):
            return self._baseline_fail("could not read live positions")
        contracts = sorted({str(r["contract"]) for r in rows if isinstance(r, dict) and r.get("contract") and float(r.get("quantity") or 0) > 0})
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_ct": ct_now().isoformat(),
            "note": "Option contracts held in the live account when live manual-stop mode first started. Never refreshed. These contracts never get a manual stop.",
            "contracts": contracts,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive create: never overwrite an existing baseline.
            with open(path, "x") as fh:
                fh.write(json.dumps(payload, indent=1, sort_keys=True))
        except FileExistsError:
            return self.ensure_baseline()
        except Exception as exc:  # noqa: BLE001
            return self._baseline_fail(f"could not write baseline: {type(exc).__name__}")
        self.baseline = set(contracts)
        self._baseline_alerted = False
        self._alert(
            f"Live baseline saved: {len(contracts)} contract(s) already held will never get a stop. Only contracts opened after this get the 15% stop.",
            kind="baseline_created",
        )
        return True

    # -- main tick
    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        session = session_state(now)
        today = ct_now(now).date().isoformat()
        if self.uses_baseline and not self.ensure_baseline():
            return {"skipped": "live baseline unavailable"}
        if session == "closed":
            return {"skipped": "session closed"}
        rows = self.gw.positions()
        if rows is None:
            return {"skipped": "positions unavailable"}
        positions = {str(r["contract"]): r for r in rows if r.get("contract") and float(r.get("quantity") or 0) > 0}
        stops: dict[str, dict[str, Any]] = self.state["stops"]
        if not positions and not stops:
            return {"positions": 0}
        orders = self.gw.open_orders()
        if orders is None:
            return {"skipped": "open orders unavailable"}
        working = [o for o in orders if o["status"] in WORKING and o.get("contract")]
        owned = self._owned_for(positions) if positions else ("bot", {})
        if owned is None:
            return {"skipped": "bot ownership unknown"}
        summary: dict[str, Any] = {"positions": len(positions), "actions": []}
        baseline = self.baseline if self.uses_baseline else None
        if baseline:
            skipped = sorted(c for c in set(positions) | set(stops) if c in baseline)
            if skipped:
                summary["baseline_skipped"] = skipped
        for contract in sorted(set(positions) | set(stops)):
            if baseline is not None and contract in baseline:
                continue  # held before live mode started: never place, modify or cancel
            try:
                act = self._handle(contract, positions.get(contract), working, owned, session, today)
            except Exception as exc:  # noqa: BLE001
                logger.exception("manual stop %s failed: %s", contract, exc)
                act = f"error {type(exc).__name__}"
            if act:
                summary["actions"].append(f"{contract}: {act}")
        self.save()
        return summary

    def _ours(self, contract: str, working: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            o
            for o in working
            if o["contract"] == contract and o["side"] == "SELL" and o["client_order_id"].startswith(OWN_PREFIX)
        ]

    def _cancel(self, cid: str) -> bool:
        if not self.placing:
            return True
        try:
            self.gw.cancel(cid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop cancel %s failed: %s", cid, str(exc)[:200])
            return False
        for _ in range(6):  # Webull holds the contracts until the cancel lands
            self._sleep(0.5)
            detail = self.gw.order_detail(cid)
            if detail is None or detail["status"] not in WORKING:
                return True
        return False

    def _handle(
        self,
        contract: str,
        pos: dict[str, Any] | None,
        working: list[dict[str, Any]],
        owned: tuple[str, dict[str, float]],
        session: str,
        today: str,
    ) -> str | None:
        stops = self.state["stops"]
        rec = stops.get(contract)
        ours = self._ours(contract, working)

        # 1. Position gone: cancel what is left, report a fill.
        if pos is None:
            if rec is None:
                return None
            label = rec.get("label") or contract
            for o in ours:
                self._cancel(o["client_order_id"])
            cid = rec.get("cid")
            detail = self.gw.order_detail(cid) if cid and not ours else None
            if detail and detail["status"] in DONE_FILLED:
                px = detail.get("filled_price")
                self._alert(
                    f"STOP FILLED {label}: sold {int(detail['filled_quantity'] or detail['quantity'])} at ${px:.2f}"
                    if px
                    else f"STOP FILLED {label}",
                    kind="filled",
                    contract=contract,
                    cid=cid,
                    filled_price=px,
                )
            elif ours:
                self._alert(f"{label} closed by you. Stop cancelled ({ours[0]['client_order_id']}).", kind="cancelled", contract=contract, cid=ours[0]["client_order_id"])
            else:
                self._alert(f"{label} closed. No stop left to cancel.", kind="closed", contract=contract, cid=cid)
            stops.pop(contract, None)
            return "closed"

        held = float(pos.get("quantity") or 0)
        cost = _f(pos.get("cost"))
        label = self._label(pos)
        kind, table = owned
        if kind == "manual":
            manual = int(min(held, float(table.get(contract, 0.0))))
            bot_qty = held - manual
        else:
            bot_qty = float(table.get(contract, 0.0))
            manual = int(max(0.0, held - bot_qty))
        if rec is None:
            rec = stops[contract] = {"label": label, "first_seen": today}
        rec["label"] = label

        # 2. Our previous stop vanished while the position is still open.
        cid = rec.get("cid")
        if cid and not any(o["client_order_id"] == cid for o in ours):
            detail = self.gw.order_detail(cid)
            status = (detail or {}).get("status", "")
            if status in DONE_FILLED or (detail and (detail.get("filled_quantity") or 0) > 0):
                px = detail.get("filled_price")
                self._alert(
                    f"STOP FILLED {label}: sold {int(detail.get('filled_quantity') or 0)} at ${px or 0:.2f}; {int(held)} left",
                    kind="filled",
                    contract=contract,
                    cid=cid,
                )
            elif status and rec.get("placed_day") == today and not rec.get("we_cancelled"):
                rec["user_cancelled"] = {"day": today, "qty": held}
                self._alert(
                    f"You cancelled the stop on {label}. I won't re-place it today unless the size changes.",
                    kind="user_cancel",
                    contract=contract,
                    cid=cid,
                )
            rec["cid"] = None
            rec.pop("we_cancelled", None)

        if manual <= 0:
            for o in ours:  # bot-only contract: never ours to protect
                self._cancel(o["client_order_id"])
            if bot_qty > 0:
                rec["skip"] = "bot position"
            return None if not ours else "bot-owned, cancelled"
        if cost is None:
            self._alert_once(rec, "nocost", f"{label}: Webull shows no average cost, so no stop placed.")
            return None

        uc = rec.get("user_cancelled")
        if uc and uc.get("day") == today and float(uc.get("qty") or 0) == held:
            return None
        rec.pop("user_cancelled", None)

        others = [
            o
            for o in working
            if o["contract"] == contract and o["side"] == "SELL" and not o["client_order_id"].startswith(OWN_PREFIX)
        ]
        other_qty = sum(max(0.0, o["quantity"] - o["filled_quantity"]) for o in others)
        want = int(min(manual, held - other_qty))
        prices = stop_prices(cost, self.pct, self.gap)
        if prices is None:
            self._alert_once(rec, f"cheap{cost}", f"{label}: avg ${cost:.2f} is too cheap for a 15% stop. No stop placed.", kind="skip_cheap")
            return None
        stop, limit = prices

        if want <= 0:
            for o in ours:
                rec["we_cancelled"] = True
                self._cancel(o["client_order_id"])
            if others:
                self._alert_once(
                    rec,
                    f"own{held}",
                    f"{label}: you already have a sell order resting ({others[0]['order_type'] or 'order'}), so I didn't add a stop.",
                    kind="user_order",
                )
            return "covered by your order"

        style = self._style()
        # Keep exactly one of ours. Cancel extras (duplicates after a crash).
        keep = None
        for o in ours:
            if keep is None and (rec.get("cid") in (None, o["client_order_id"])):
                keep = o
            else:
                rec["we_cancelled"] = True
                self._cancel(o["client_order_id"])
        if keep is not None:
            rec["cid"] = keep["client_order_id"]
            same_qty = int(keep["quantity"] - keep["filled_quantity"]) == want
            same_cost = rec.get("cost") is not None and abs(float(rec["cost"]) - cost) < 0.005
            if rec.get("placed_stop") is None and keep.get("stop_price") is not None:
                # Adopted after a restart with no state: trust it when it matches.
                rec["placed_stop"], rec["placed_limit"] = keep["stop_price"], keep["limit_price"]
                rec["cost"] = cost if abs((keep["stop_price"] or 0) - stop) < 0.011 else rec.get("cost")
                same_cost = rec.get("cost") is not None and abs(float(rec["cost"]) - cost) < 0.005
            edited = (
                keep.get("stop_price") is not None
                and rec.get("placed_stop") is not None
                and abs(float(keep["stop_price"]) - float(rec["placed_stop"])) > 0.001
            )
            if same_qty and (same_cost or edited):
                if edited and not rec.get("edit_seen"):
                    rec["edit_seen"] = True
                    self._alert(f"You edited the stop on {label} to ${keep['stop_price']:.2f}. Keeping your edit.", kind="user_edit")
                return None
            if session != "place":
                return None
            # Size or average changed: replace.
            rec["we_cancelled"] = True
            if not self._cancel(keep["client_order_id"]):
                return "replace pending cancel"
            rec["cid"] = None
            rec.pop("edit_seen", None)
            return self._place(contract, pos, rec, want, cost, stop, limit, style, today, change=True)

        if session != "place":
            return None
        if style == "watch":
            return self._watch(contract, pos, rec, want, cost, stop, limit, today)
        return self._place(contract, pos, rec, want, cost, stop, limit, style, today, change=False)

    def _place(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        qty: int,
        cost: float,
        stop: float,
        limit: float,
        style: str,
        today: str,
        *,
        change: bool,
    ) -> str:
        label = rec["label"]
        if self._clock() < float(rec.get("retry_after") or 0):
            return "backoff"
        verb = "CHANGED" if change else "PLACED"
        if not self.placing:
            self._alert_once(
                rec,
                f"obs{qty}{cost}",
                f"would place stop on {label}: SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f} (avg ${cost:.2f})",
                kind="observe",
            )
            return "observe"
        if style == "watch":
            return self._watch(contract, pos, rec, qty, cost, stop, limit, today)
        cid = new_client_id()
        body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=stop, limit=limit)
        try:
            order_id = self.gw.place(body)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:300]
            if is_tick_reject(exc):
                stop = nickel(stop)
                limit = nickel(stop * (1.0 - self.gap))
                if limit >= stop:
                    limit = round(stop - 0.05, 2)
                if limit <= 0:
                    return self._place_failed(rec, label, err)
                cid = new_client_id()
                body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=stop, limit=limit)
                try:
                    order_id = self.gw.place(body)
                except Exception as exc2:  # noqa: BLE001
                    return self._place_failed(rec, label, str(exc2)[:300])
            elif self._unsupported(err) and self.style == "auto":
                self.state["style"] = "watch"
                self._alert(
                    f"Webull refused a stop-limit on options ({err[:120]}). Switching to price watch: Limit sell when the price hits the stop.",
                    kind="fallback",
                )
                return self._watch(contract, pos, rec, qty, cost, stop, limit, today)
            else:
                return self._place_failed(rec, label, err)
        rec.update(
            cid=cid,
            order_id=order_id,
            qty=qty,
            cost=cost,
            placed_stop=stop,
            placed_limit=limit,
            placed_day=today,
            style="stop_limit",
        )
        rec.pop("alerted", None)
        rec.pop("we_cancelled", None)
        rec.pop("retry_after", None)
        self._alert(
            f"STOP {verb} {label}: SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f} (avg ${cost:.2f}, -{self.pct*100:.0f}%)",
            kind="changed" if change else "placed",
            contract=contract,
            cid=cid,
            order_id=order_id,
            stop=stop,
            limit=limit,
            qty=qty,
        )
        return verb.lower()

    @staticmethod
    def _unsupported(err: str) -> bool:
        text = err.lower()
        return any(
            k in text
            for k in ("order_type", "order type", "not support", "unsupported", "stop_loss", "invalid_order_type")
        ) and not any(k in text for k in ("position", "quantity", "insufficient"))

    def _place_failed(self, rec: dict[str, Any], label: str, err: str) -> str:
        rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
        self._alert_once(rec, f"err{err[:40]}", f"Could not place stop on {label}: {err[:160]}. Retrying every minute.", kind="error")
        return "place failed"

    def _watch(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        qty: int,
        cost: float,
        stop: float,
        limit: float,
        today: str,
    ) -> str | None:
        """Fallback: Limit sell when the position's price is at or under the stop."""
        label = rec["label"]
        mark = _f(pos.get("mark"))
        rec.update(qty=qty, cost=cost, placed_stop=stop, placed_limit=limit, style="watch")
        self._alert_once(rec, f"watch{qty}{cost}", f"WATCHING {label}: Limit sell {qty} if price ≤ ${stop:.2f} (avg ${cost:.2f})", kind="watch")
        if mark is None or mark > stop or not self.placing:
            return None
        px = floor_tick(min(mark, stop) * (1.0 - self.gap))
        cid = new_client_id()
        body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=None, limit=px)
        try:
            self.gw.place(body)
        except Exception as exc:  # noqa: BLE001
            return self._place_failed(rec, label, str(exc)[:300])
        rec.update(cid=cid, placed_day=today, placed_stop=None, placed_limit=px)
        self._alert(f"STOP HIT {label}: price ${mark:.2f} ≤ ${stop:.2f}. SELL {qty} Limit ${px:.2f}", kind="watch_sell", cid=cid)
        return "watch sell"


# ---------------------------------------------------------------- wiring
def build_gateway(mode: str, environ: Mapping[str, str] | None = None) -> WebullGateway | None:
    env = environ if environ is not None else os.environ
    if mode in {"live", "observe"}:
        from odte_scanner.trading.sniper_live import (
            ACCOUNT_ENV,
            DEFAULT_LEDGER,
            KEY_ENV,
            SECRET_ENV,
            SniperLiveBroker,
        )

        key, secret, acct = _env(KEY_ENV, env), _env(SECRET_ENV, env), _env(ACCOUNT_ENV, env)
        if not (key and secret and acct):
            logger.warning("manual stop: live creds missing; watcher off")
            return None
        broker = SniperLiveBroker(
            app_key=key,
            app_secret=secret,
            account_id=acct,
            ledger_path=OUTPUTS / "manual_stops_live_unused.json",
            enabled=True,
        )
        return WebullGateway(broker, live=True, sniper_ledger=DEFAULT_LEDGER)
    if mode == "paper":
        from odte_scanner.trading.webull import WebullBroker

        acct = _env(PAPER_ACCOUNT_ENV, env) or _env("WEBULL_ACCOUNT_ID", env)
        broker = WebullBroker(
            enabled=True,
            dry_run=False,
            account_id=acct,
            ledger_path=OUTPUTS / "manual_stops_paper_unused.json",
        )
        if not (broker.app_key and broker.app_secret and acct):
            logger.warning("manual stop: paper creds missing; watcher off")
            return None
        return WebullGateway(broker, live=False)
    return None


def _telegram(text: str) -> None:
    from odte_scanner.alerts.telegram import send_telegram_text

    send_telegram_text(text)


def build_watcher(environ: Mapping[str, str] | None = None) -> ManualStopWatcher | None:
    mode = resolve_mode(environ)
    if mode == "off":
        return None
    gw = build_gateway(mode, environ)
    if gw is None:
        return None
    state_name = "manual_stops_paper.json" if mode == "paper" else "manual_stops_live.json"
    baseline_path = None
    if mode in {"live", "observe"}:
        override = _env(BASELINE_PATH_ENV, environ)
        baseline_path = Path(override) if override else OUTPUTS / BASELINE_NAME
    return ManualStopWatcher(
        gw,
        mode=mode,
        state_path=OUTPUTS / state_name,
        notify=_telegram,
        pct=stop_pct(environ),
        gap=limit_gap(environ),
        style=_env(STYLE_ENV, environ).lower() or "auto",
        baseline_path=baseline_path,
    )


_started = False
_start_lock = threading.Lock()
_status: dict[str, Any] = {"mode": "off"}


def status() -> dict[str, Any]:
    return dict(_status)


def _loop() -> None:
    watcher = None
    while True:
        try:
            if watcher is None:
                watcher = build_watcher()
                if watcher is None:
                    _status.update(mode="off", note="not configured")
                    return
                _status.update(mode=watcher.mode)
                logger.info("Manual stop watcher started mode=%s pct=%s", watcher.mode, watcher.pct)
            res = watcher.tick()
            _status.update(last=res, at=datetime.now(timezone.utc).isoformat())
        except Exception as exc:  # noqa: BLE001
            logger.exception("manual stop tick failed: %s", exc)
            watcher = None
        time.sleep(poll_sec() if session_state() != "closed" else 30.0)


def start_manual_stop_worker() -> bool:
    """Start once per process. Does nothing unless MANUAL_STOP_LIVE or MANUAL_STOP_PAPER is on."""
    global _started
    if resolve_mode() == "off":
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="manual-stop-watcher", daemon=True).start()
    return True
