"""Alerts-only desks: the signal and its Telegram alert go out, no paper order is placed.

Set by ``live_trading.alerts_only_desks`` in config.yaml. The env var
``ALERTS_ONLY_DESKS`` (comma list, or ``none``) overrides the config without a
code change. This never mutes a signal, never touches a daily loss limit and
never touches exits: a lot that is already open keeps its stop, target and
flatten. Sniper LIVE does not read this module.
"""

from __future__ import annotations

import os
from typing import Any, Iterable, Mapping

ENV = "ALERTS_ONLY_DESKS"
_NONE = {"none", "off", "0", "false", "no"}
_ALIASES = {
    "gold": "sure_winner",
    "gold_setup": "sure_winner",
    "goldsetup": "sure_winner",
    "sure_winner_gold": "sure_winner",
    "mwf": "mwf_intraday",
    "million_challenge": "million",
}


def _norm(name: Any) -> str:
    text = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _ALIASES.get(text, text)


def _names(raw: Any) -> Iterable[Any]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return raw.split(",")
    if isinstance(raw, (list, tuple, set, frozenset)):
        return raw
    return ()


def alerts_only_desks(
    live_trading: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    env = environ if environ is not None else os.environ
    text = str(env.get(ENV) or "").strip()
    if text:
        if text.lower() in _NONE:
            return frozenset()
        return frozenset(n for n in (_norm(x) for x in text.split(",")) if n)
    raw = (live_trading or {}).get("alerts_only_desks")
    return frozenset(n for n in (_norm(x) for x in _names(raw)) if n)


def is_alerts_only(desk: str, live_trading: Mapping[str, Any] | None = None, environ: Mapping[str, str] | None = None) -> bool:
    return _norm(desk) in alerts_only_desks(live_trading, environ)


def config_alerts_only(desk: str) -> bool:
    """Same check for code that has no config in hand (loads config.yaml once per call)."""
    try:
        from odte_scanner.config import load_config

        lt = dict((load_config(None) or {}).get("live_trading") or {})
    except Exception:  # noqa: BLE001
        lt = {}
    return is_alerts_only(desk, lt)
