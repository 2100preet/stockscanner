#!/usr/bin/env python3
"""
astro_report.py - deterministic financial-astrology overlay for the US stock market.

ENTERTAINMENT ONLY. Astrology has no demonstrated ability to predict prices.

What it does
------------
For a given NYSE trading day (default: the next trading day after "now"), it splits
the regular session (9:30-16:00 ET = 8:30 AM-3:00 PM CT) into 15-minute slots and,
at each slot start, computes from REAL planetary positions (JPL DE440 via Skyfield):
  * Moon sign, degree, phase and illumination
  * Moon void-of-course status (modern definition, Sun..Pluto, Ptolemaic aspects)
  * Transit-to-transit aspects among Sun..Pluto (conj/sext/square/trine/opp)
  * Transit-to-natal aspects to the NYSE chart (see NATAL below)
  * Retrograde planets
  * Ascendant / MC for the NYSE location and which planets are angular
  * Planetary hour ruler (Chaldean order, unequal hours from real sunrise/sunset)
Each slot gets a transparent score (weights in the tables below), mapped to a 7-level
rating, with the 1-2 dominant factors as a plain-English reason.
It also ranks a fixed universe of ~40 liquid US tickers via traditional planetary
sector rulerships and outputs a Top 5.

Outputs: reports/YYYY-MM-DD.md and reports/YYYY-MM-DD.csv (next to this script).

Usage
-----
  .venv/bin/python astro_report.py                 # next NYSE trading day
  .venv/bin/python astro_report.py 2026-10-09      # specific date (must be a trading day)
  .venv/bin/python astro_report.py 2026-10-09 --no-prices
  .venv/bin/python astro_report.py --selftest 2026-10-09

Ephemeris: Skyfield JPL file, preferring de440.bsp when present locally, otherwise
de440s.bsp (~32 MB, 1849-2150) or de421.bsp (~17 MB, 1900-2050). de440.bsp is not
committed (115 MB). The 1792 NYSE natal longitudes are the DE440 values, used when
the loaded kernel does not cover 1792. Positions are geocentric, apparent, tropical
(true ecliptic & equinox of date).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

import numpy as np
from skyfield import almanac
from skyfield.api import Loader, wgs84
from skyfield.framelib import ecliptic_frame

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.environ.get("ASTRO_REPORT_DIR") or os.path.join(HERE, "reports")
ET = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
UTC = dt.timezone.utc

# DE440 natal longitudes for the Buttonwood chart (1792-05-17 08:52 LMT).
# de440s/de421 do not cover 1792, so these constants keep day scores identical.
NATAL_DE440 = {
    "Sun": 57.2424113414,
    "Moon": 19.1752802516,
    "Mercury": 53.8118649338,
    "Venus": 35.4422631917,
    "Mars": 168.7336284898,
    "Jupiter": 202.9544614927,
    "Saturn": 26.3730678967,
    "Uranus": 135.1521726744,
    "Neptune": 207.7056747491,
    "Pluto": 323.5256280188,
    "ASC": 116.2286541832,
    "MC": 9.8294188779,
}

# NYSE location (Wall St)
NYSE_LAT, NYSE_LON = 40.7069, -74.0113

# ---------------------------------------------------------------------------
# NATAL chart of the NYSE.
# Choice: the Buttonwood Agreement chart, 17 May 1792, 8:52 AM Local Mean Time,
# New York - the most commonly used NYSE chart in financial astrology.
# LMT at 74.0113 W = UT - 4h56m02.7s  ->  13:48:02.7 UT. Positions computed from DE440.
# ---------------------------------------------------------------------------
NATAL_LMT = dt.datetime(1792, 5, 17, 8, 52, 0)
NATAL_UT = NATAL_LMT + dt.timedelta(hours=-NYSE_LON / 15.0)   # LMT -> UT

PLANETS = ["Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn",
           "Uranus", "Neptune", "Pluto"]
EPH_KEY = {"Sun": "sun", "Moon": "moon", "Mercury": "mercury", "Venus": "venus",
           "Mars": "mars barycenter", "Jupiter": "jupiter barycenter", "Saturn": "saturn barycenter",
           "Uranus": "uranus barycenter", "Neptune": "neptune barycenter",
           "Pluto": "pluto barycenter"}
GLYPH = {"Sun": "☉", "Moon": "☽", "Mercury": "☿", "Venus": "♀", "Mars": "♂",
         "Jupiter": "♃", "Saturn": "♄", "Uranus": "♅", "Neptune": "♆", "Pluto": "♇",
         "ASC": "Asc", "MC": "MC"}
SIGNS = ["Aries", "Taurus", "Gemini", "Cancer", "Leo", "Virgo", "Libra", "Scorpio",
         "Sagittarius", "Capricorn", "Aquarius", "Pisces"]

ASPECTS = {"conjunction": 0, "sextile": 60, "square": 90, "trine": 120, "opposition": 180}

# ======================= WEIGHT TABLES (all scoring lives here) ======================
# Planet "nature" in traditional financial astrology (+ = bullish, - = bearish).
NATURE = {
    "Jupiter": +2.0,   # greater benefic: expansion, optimism, credit
    "Venus":   +1.5,   # lesser benefic: money, value, buying appetite
    "Sun":     +0.5,   # vitality, large caps
    "Moon":     0.0,   # neutral trigger: crowd mood
    "Mercury":  0.0,   # neutral: news, data, volume
    "Uranus":  -0.5,   # sudden shocks / reversals
    "Neptune": -0.5,   # fog, illusion, deflation of hype
    "Pluto":   -1.0,   # heavy institutional power, liquidation
    "Mars":    -1.5,   # lesser malefic: aggression, fear spikes
    "Saturn":  -2.0,   # greater malefic: contraction, restriction
    "ASC": 0.0, "MC": 0.0,
}
# Aspect base value. Final aspect value = ASPECT_BASE + 0.5*(NATURE[a] + NATURE[b]).
ASPECT_BASE = {"trine": +1.5, "sextile": +1.0, "conjunction": 0.0,
               "square": -1.5, "opposition": -1.5}
# Max orbs in degrees (pair orb = min of the two). Tighter for fast movers (esp. Moon) so
# intraday triggers are short-lived; slow pairs are background.
ORB = {"Moon": 3.0, "Sun": 4.0, "Mercury": 3.5, "Venus": 3.5, "Mars": 3.5,
       "Jupiter": 4.0, "Saturn": 4.0, "Uranus": 3.0, "Neptune": 3.0, "Pluto": 3.0}
SEXTILE_ORB_FACTOR = 0.75          # sextiles get 75% of the pair orb
NATAL_ORB = {"Moon": 2.0, "fast": 1.5, "slow": 1.0}   # transit -> NYSE natal
APPLYING_MULT, SEPARATING_MULT = 1.0, 0.6
WEIGHT_MOON_TT = 1.0       # transit-transit aspects involving the Moon (intraday trigger)
WEIGHT_OTHER_TT = 0.6      # other transit-transit aspects (day background)
WEIGHT_NATAL = 0.75        # transit -> NYSE natal aspects
# Strength = (1 - orb/maxorb) ** 0.5 * mult * weight * value

VOID_MOON = -1.5           # void-of-course Moon: drifting, choppy, "nothing comes of it"
RETRO = {"Mercury": -0.75, "Venus": -0.75, "Mars": -0.5, "Jupiter": -0.5,
         "Saturn": 0.0, "Uranus": 0.0, "Neptune": 0.0, "Pluto": 0.0}
MOON_WAXING, MOON_WANING = +0.4, -0.4
MOON_SIGN = {"Taurus": +0.5, "Cancer": +0.5,      # exaltation / domicile
             "Scorpio": -0.5, "Capricorn": -0.5}  # fall / detriment
ANGULAR_ORB = 6.0          # deg from Asc/MC/Dsc/IC counted as angular
ANGULAR = {"Jupiter": +1.5, "Venus": +1.0, "Sun": +0.5, "Moon": 0.0, "Mercury": 0.0,
           "Mars": -1.0, "Saturn": -1.5, "Pluto": -0.75, "Uranus": -0.5, "Neptune": -0.5}
HOUR_RULER = {"Jupiter": +0.75, "Venus": +0.5, "Sun": +0.25, "Mercury": 0.0,
              "Moon": 0.0, "Mars": -0.5, "Saturn": -0.75}
DAY_RULER = {"Jupiter": +0.5, "Venus": +0.4, "Sun": +0.2, "Mercury": 0.0,
             "Moon": 0.0, "Mars": -0.4, "Saturn": -0.5}

# Factor-group multipliers (v2, set from the SPY backtest - see backtest/summary.md).
# score = sum over factors of value * GROUP_WEIGHTS[group]. A weight of 0 removes the group.
GROUP_WEIGHTS = {
    "moon_tt": 1.0,     # transit-transit aspects involving the Moon
    "slow_tt": 1.0,     # transit-transit aspects not involving the Moon (day background)
    "natal": 0.5,       # NYSE 1792 natal: no signal either way in backtest, but it dominated reads -> halved
    "moon_state": 0.0,  # waxing/waning + Moon sign: significantly NEGATIVE in-sample, ~0 OOS -> off
    "voc": 1.0,         # void-of-course Moon
    "retro": 1.0,       # retrograde planets
    "angular": 0.0,     # angular planets: wrong sign in all 4 backtests -> off
    "hour": 1.0,        # planetary hour ruler
    "day_ruler": 1.0,   # planetary day ruler
    "clarity": 0.0,     # "Cursor-style": Moon conjunct Mercury as bullish clarity (tested, off by default)
}
CLARITY_BASE = +1.0         # raw value of a Moon-Mercury conjunction for the "clarity" group

# 7-level scale (score thresholds, checked top-down)
RATINGS = [( 4.0, "Extremely Bullish", "🟢🟢🟢"),
           ( 2.0, "Strong Bullish",    "🟢🟢"),
           ( 0.75, "Bullish",          "🟢"),
           (-0.75, "Neutral",          "⚪"),
           (-2.0, "Bearish",           "🔴"),
           (-4.0, "Strong Bearish",    "🔴🔴"),
           (-1e9, "Extremely Bearish", "🔴🔴🔴")]

# Dignities used for the stock-pick planet scores
DOMICILE = {"Sun": ["Leo"], "Moon": ["Cancer"], "Mercury": ["Gemini", "Virgo"],
            "Venus": ["Taurus", "Libra"], "Mars": ["Aries", "Scorpio"],
            "Jupiter": ["Sagittarius", "Pisces"], "Saturn": ["Capricorn", "Aquarius"],
            "Uranus": ["Aquarius"], "Neptune": ["Pisces"], "Pluto": ["Scorpio"]}
EXALT = {"Sun": "Aries", "Moon": "Taurus", "Mercury": "Virgo", "Venus": "Pisces",
         "Mars": "Capricorn", "Jupiter": "Cancer", "Saturn": "Libra"}
OPP = lambda s: SIGNS[(SIGNS.index(s) + 6) % 12]
PICK_W = {"domicile": +2.0, "exalt": +1.5, "detriment": -2.0, "fall": -1.5,
          "retro": -1.5, "combust": -1.0, "cazimi": +2.0, "angular": +0.5,
          "aspect_scale": 1.0, "natal_scale": 0.5}

# Fixed universe: ticker -> (name, primary ruler, secondary ruler)
UNIVERSE = {
    "JPM": ("JPMorgan Chase", "Jupiter", "Pluto"),
    "BAC": ("Bank of America", "Venus", "Jupiter"),
    "GS": ("Goldman Sachs", "Pluto", "Jupiter"),
    "V": ("Visa", "Venus", "Mercury"),
    "XLF": ("Financial Select SPDR", "Jupiter", "Venus"),
    "LLY": ("Eli Lilly", "Jupiter", "Neptune"),
    "JNJ": ("Johnson & Johnson", "Jupiter", "Moon"),
    "UNH": ("UnitedHealth", "Jupiter", "Saturn"),
    "MRNA": ("Moderna", "Neptune", "Uranus"),
    "XBI": ("SPDR S&P Biotech", "Neptune", "Jupiter"),
    "XOM": ("Exxon Mobil", "Neptune", "Pluto"),
    "CVX": ("Chevron", "Neptune", "Mars"),
    "XLE": ("Energy Select SPDR", "Pluto", "Neptune"),
    "LMT": ("Lockheed Martin", "Mars", "Saturn"),
    "RTX": ("RTX (Raytheon)", "Mars", "Uranus"),
    "NUE": ("Nucor (steel)", "Mars", "Saturn"),
    "CAT": ("Caterpillar", "Mars", "Saturn"),
    "AAPL": ("Apple", "Mercury", "Venus"),
    "MSFT": ("Microsoft", "Mercury", "Saturn"),
    "GOOGL": ("Alphabet", "Mercury", "Uranus"),
    "META": ("Meta Platforms", "Mercury", "Neptune"),
    "AMZN": ("Amazon", "Mercury", "Moon"),
    "UPS": ("United Parcel Service", "Mercury", "Saturn"),
    "T": ("AT&T", "Mercury", "Moon"),
    "NVDA": ("NVIDIA", "Uranus", "Mercury"),
    "TSLA": ("Tesla", "Uranus", "Mars"),
    "QQQ": ("Invesco QQQ (Nasdaq-100)", "Uranus", "Mercury"),
    "AMD": ("Advanced Micro Devices", "Uranus", "Mars"),
    "NEE": ("NextEra Energy", "Saturn", "Uranus"),
    "XLU": ("Utilities Select SPDR", "Saturn", "Moon"),
    "PLD": ("Prologis (REIT)", "Saturn", "Moon"),
    "FCX": ("Freeport-McMoRan", "Saturn", "Pluto"),
    "NEM": ("Newmont (gold)", "Sun", "Pluto"),
    "GLD": ("SPDR Gold Shares", "Sun", "Venus"),
    "SPY": ("SPDR S&P 500", "Sun", "Jupiter"),
    "BRK-B": ("Berkshire Hathaway", "Sun", "Saturn"),
    "WMT": ("Walmart", "Moon", "Saturn"),
    "COST": ("Costco", "Moon", "Jupiter"),
    "PG": ("Procter & Gamble", "Moon", "Venus"),
    "KO": ("Coca-Cola", "Moon", "Neptune"),
    "TPR": ("Tapestry (luxury)", "Venus", "Moon"),
    "MA": ("Mastercard", "Venus", "Pluto"),
}
MAX_PICKS_PER_RULER = 2    # keep the Top 5 diversified across planets

# ============================== ephemeris helpers ===================================
def ephemeris_dir() -> str:
    """Runtime cache for Skyfield kernels. Never stores de440.bsp in git."""
    env = (os.environ.get("ASTRO_EPHEMERIS_DIR") or "").strip()
    if env:
        return env
    docker = os.path.join(HERE, "ephe")
    if os.path.isdir(docker):
        return docker
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(cache, "odte_scanner", "skyfield")


def _kernel_candidates() -> list[str]:
    raw = (os.environ.get("ASTRO_EPHEMERIS") or "").strip()
    if raw:
        return [raw]
    return ["de440s.bsp", "de421.bsp", "de440.bsp"]


def load_ephemeris(directory: str | None = None):
    """Load a local kernel if present; otherwise download de440s.bsp via Skyfield."""
    directory = directory or ephemeris_dir()
    os.makedirs(directory, exist_ok=True)
    loader = Loader(directory, verbose=False)
    search_dirs = [directory, HERE]
    for name in _kernel_candidates():
        for folder in search_dirs:
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                if folder != directory:
                    return loader.timescale(), Loader(folder, verbose=False)(name), name
                return loader.timescale(), loader(name), name
    # CI / first run: Skyfield fetches the smaller kernel into the cache dir.
    kernel = "de440s.bsp" if not (os.environ.get("ASTRO_EPHEMERIS") or "").strip() else os.environ["ASTRO_EPHEMERIS"]
    return loader.timescale(), loader(kernel), kernel


_loader = Loader(ephemeris_dir(), verbose=False)
TS, EPH, EPH_NAME = load_ephemeris()
EARTH = EPH["earth"]
NYSE_TOPOS = wgs84.latlon(NYSE_LAT, NYSE_LON)


def sign_of(lon):
    return SIGNS[int(lon % 360 // 30)]


def fmt_lon(lon):
    lon %= 360
    d = lon % 30
    return f"{int(d):02d}°{int(round((d % 1) * 60)) % 60:02d}' {sign_of(lon)}"


def wrap180(x):
    return (np.asarray(x) + 180.0) % 360.0 - 180.0


def to_t(dts):
    """list of aware datetimes -> skyfield Time array"""
    return TS.from_datetimes([d.astimezone(UTC) for d in dts])


def longitudes(t):
    """apparent geocentric ecliptic longitude of date for all planets, t may be array"""
    e = EARTH.at(t)
    out = {}
    for p in PLANETS:
        _, lon, _ = e.observe(EPH[EPH_KEY[p]]).apparent().frame_latlon(ecliptic_frame)
        out[p] = np.asarray(lon.degrees) % 360.0
    return out


def positions_with_speed(dts):
    """dict planet -> (lon array, speed deg/day array)"""
    h = dt.timedelta(hours=6)
    l0 = longitudes(to_t(dts))
    lm = longitudes(to_t([d - h for d in dts]))
    lp = longitudes(to_t([d + h for d in dts]))
    return {p: (l0[p], wrap180(lp[p] - lm[p]) * 2.0) for p in PLANETS}


def obliquity(t):
    T = (t.tt - 2451545.0) / 36525.0
    return 23.4392911 - 0.0130042 * T - 1.64e-7 * T * T + 5.04e-7 * T ** 3


def asc_mc(t, lat=NYSE_LAT, lon=NYSE_LON):
    ramc = np.radians((np.asarray(t.gast) * 15.0 + lon) % 360.0)
    eps = np.radians(obliquity(t))
    phi = np.radians(lat)
    mc = np.degrees(np.arctan2(np.sin(ramc), np.cos(ramc) * np.cos(eps))) % 360
    asc = np.degrees(np.arctan2(np.cos(ramc),
                                -(np.sin(ramc) * np.cos(eps) + np.tan(phi) * np.sin(eps)))) % 360
    return asc, mc


# ============================== NYSE calendar =======================================
def _nth_weekday(y, m, wd, n):
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(wd - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(y, m, wd):
    d = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(y, month, day)


def _observed(d):
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def nyse_holidays(y):
    hol = set()
    ny = dt.date(y, 1, 1)
    if ny.weekday() != 5:          # NYSE does not observe on Fri Dec 31
        hol.add(_observed(ny))
    hol.add(_nth_weekday(y, 1, 0, 3))      # MLK
    hol.add(_nth_weekday(y, 2, 0, 3))      # Presidents
    hol.add(_easter(y) - dt.timedelta(days=2))  # Good Friday
    hol.add(_last_weekday(y, 5, 0))        # Memorial
    if y >= 2022:
        hol.add(_observed(dt.date(y, 6, 19)))  # Juneteenth
    hol.add(_observed(dt.date(y, 7, 4)))
    hol.add(_nth_weekday(y, 9, 0, 1))      # Labor
    hol.add(_nth_weekday(y, 11, 3, 4))     # Thanksgiving
    hol.add(_observed(dt.date(y, 12, 25)))
    return hol


def early_close(d):
    """returns close time ET (13:00) on NYSE half days, else None"""
    tg = _nth_weekday(d.year, 11, 3, 4)
    if d == tg + dt.timedelta(days=1):
        return dt.time(13, 0)
    if d.month == 12 and d.day == 24 and d.weekday() < 5:
        return dt.time(13, 0)
    if d.month == 7 and d.day == 3 and d.weekday() < 5 and dt.date(d.year, 7, 4).weekday() < 5:
        return dt.time(13, 0)
    return None


def session_notes(d):
    """holiday / thin-liquidity notes for the report header (calendar facts, not astrology)"""
    notes = []
    ec = early_close(d)
    if ec:
        notes.append(f"⏰ NYSE early close {ec:%-I:%M %p} ET ({(dt.datetime.combine(d, ec) - dt.timedelta(hours=1)):%-I:%M %p} CT): thin, holiday-shortened trade")
    if d == _nth_weekday(d.year, 10, 0, 2):
        notes.append("🏦 Columbus Day: US bond market closed (SIFMA), stocks open; volume often lighter")
    vet = _observed(dt.date(d.year, 11, 11)) if dt.date(d.year, 11, 11).weekday() == 6 else dt.date(d.year, 11, 11)
    if d == vet and d.weekday() < 5:
        notes.append("🏦 Veterans Day: US bond market closed (SIFMA), stocks open; volume often lighter")
    bond_early = {_easter(d.year) - dt.timedelta(days=3), _last_weekday(d.year, 5, 0) - dt.timedelta(days=3),
                  dt.date(d.year, 12, 31)}
    if d in bond_early or ec:
        notes.append("🏦 Bond market early close (2:00 PM ET recommended by SIFMA)")
    third_fri = _nth_weekday(d.year, d.month, 4, 3)
    if d == third_fri:
        notes.append("📅 " + ("Quarterly 'triple witching' options/futures expiry: heavy volume, pinning near the close"
                              if d.month in (3, 6, 9, 12) else "Monthly options expiry: possible pinning near the close"))
    nxt = d + dt.timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += dt.timedelta(days=1)
    if nxt in nyse_holidays(nxt.year) and not ec:
        notes.append(f"📅 Market closed {nxt:%a %b %-d} (holiday): pre-holiday trade is often thin")
    return notes


def is_trading_day(d):
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def next_trading_day(now_et):
    d = now_et.date()
    close = early_close(d) or dt.time(16, 0)
    if not (is_trading_day(d) and now_et.time() < close):
        d += dt.timedelta(days=1)
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


# ============================== astro computations ==================================
def pair_orb(a, b, asp):
    o = min(ORB[a], ORB[b])
    return o * SEXTILE_ORB_FACTOR if asp == "sextile" else o


def natal_orb(transiting):
    if transiting == "Moon":
        return NATAL_ORB["Moon"]
    return NATAL_ORB["fast"] if transiting in ("Sun", "Mercury", "Venus", "Mars") else NATAL_ORB["slow"]


def aspect_value(a, b, asp):
    return ASPECT_BASE[asp] + 0.5 * (NATURE.get(a, 0) + NATURE.get(b, 0))


def find_aspect(sep):
    """sep = angular separation 0..180 -> (aspect, exact_angle, orb)"""
    best = None
    for name, ang in ASPECTS.items():
        o = abs(sep - ang)
        if best is None or o < best[2]:
            best = (name, ang, o)
    return best


def compute_natal():
    try:
        t = TS.from_datetime(NATAL_UT.replace(tzinfo=UTC))
        lon = {p: float(v) for p, v in longitudes(t).items()}
        asc, mc = asc_mc(t)
        lon["ASC"], lon["MC"] = float(asc), float(mc)
        return lon
    except Exception:
        return dict(NATAL_DE440)


def phase_info(moon, sun):
    elong = (moon - sun) % 360
    illum = (1 - math.cos(math.radians(elong))) / 2 * 100
    names = ["New Moon", "Waxing Crescent", "First Quarter", "Waxing Gibbous",
             "Full Moon", "Waning Gibbous", "Last Quarter", "Waning Crescent"]
    idx = int(((elong + 22.5) % 360) // 45)
    return names[idx], illum, elong < 180


class DayGrid:
    """10-minute grid of positions spanning date-3d .. date+4d, used for event search."""

    def __init__(self, day):
        start = dt.datetime.combine(day, dt.time(0), ET) - dt.timedelta(days=3)
        n = 7 * 24 * 6 + 1
        self.dts = [start + dt.timedelta(minutes=10 * i) for i in range(n)]
        self.t = to_t(self.dts)
        self.lon = longitudes(self.t)
        self.unw = {p: np.unwrap(np.radians(self.lon[p])) * 180 / np.pi for p in PLANETS}

    def dt_at(self, i, frac):
        return self.dts[i] + dt.timedelta(minutes=10 * frac)

    def exact_aspects(self, a, b_lon_fixed=None, b=None):
        """yield (aspect, datetime) when a-b separation hits an aspect angle exactly"""
        da = self.unw[a]
        db = self.unw[b] if b is not None else np.full_like(da, b_lon_fixed)
        diff = da - db
        out = []
        for name, ang in ASPECTS.items():
            for target in ({ang, -ang} if ang not in (0, 180) else {ang}):
                f = wrap180(diff - target)
                s = np.sign(f)
                idx = np.where((s[:-1] * s[1:] <= 0) & (np.abs(f[:-1]) < 20) & (s[:-1] != s[1:]))[0]
                for i in idx:
                    frac = f[i] / (f[i] - f[i + 1]) if f[i] != f[i + 1] else 0.0
                    out.append((name, self.dt_at(i, frac)))
        return sorted(out, key=lambda x: x[1])

    def moon_ingresses(self):
        m = self.lon["Moon"]
        s = (m // 30).astype(int)
        res = []
        for i in np.where(s[1:] != s[:-1])[0]:
            a, b = m[i], m[i + 1]
            bnd = (s[i + 1]) * 30.0
            if b < a:
                b += 360
                bnd = 360.0 if s[i + 1] == 0 else bnd
            frac = (bnd - a) / (b - a)
            res.append((SIGNS[s[i + 1]], self.dt_at(i, frac)))
        return res

    def moon_last_aspects(self):
        """all exact Moon aspects to Sun..Pluto in the grid window, sorted"""
        ev = []
        for p in PLANETS:
            if p == "Moon":
                continue
            for name, when in self.exact_aspects("Moon", b=p):
                ev.append((when, p, name))
        return sorted(ev)

    def voc_periods(self):
        """list of (start, end, last_aspect_desc, next_sign)"""
        ingress = self.moon_ingresses()
        asp = self.moon_last_aspects()
        out = []
        for k in range(1, len(ingress)):
            prev_t, nxt = ingress[k - 1][1], ingress[k]
            inside = [e for e in asp if prev_t <= e[0] < nxt[1]]
            if inside:
                last = inside[-1]
                out.append((last[0], nxt[1], f"Moon {last[2]} {last[1]}", nxt[0]))
            else:
                out.append((prev_t, nxt[1], "no aspects in sign", nxt[0]))
        return out


def planetary_hours(day):
    """list of (start_dt, end_dt, ruler) for the day's daylight + night hours."""
    chaldean = ["Saturn", "Jupiter", "Mars", "Sun", "Venus", "Mercury", "Moon"]
    day_ruler_by_weekday = {0: "Moon", 1: "Mars", 2: "Mercury", 3: "Jupiter",
                            4: "Venus", 5: "Saturn", 6: "Sun"}
    f = almanac.sunrise_sunset(EPH, NYSE_TOPOS)
    t0 = TS.from_datetime(dt.datetime.combine(day, dt.time(0), ET))
    t1 = TS.from_datetime(dt.datetime.combine(day + dt.timedelta(days=1), dt.time(12), ET))
    times, ups = almanac.find_discrete(t0, t1, f)
    ev = [(ti.utc_datetime().astimezone(ET), bool(u)) for ti, u in zip(times, ups)]
    rise = [e[0] for e in ev if e[1] and e[0].date() == day][0]
    sset = [e[0] for e in ev if not e[1] and e[0].date() == day][0]
    rise2 = [e[0] for e in ev if e[1] and e[0].date() > day][0]
    ruler0 = day_ruler_by_weekday[day.weekday()]
    i0 = chaldean.index(ruler0)
    hours = []
    dlen = (sset - rise) / 12
    nlen = (rise2 - sset) / 12
    for k in range(12):
        hours.append((rise + dlen * k, rise + dlen * (k + 1), chaldean[(i0 + k) % 7]))
    for k in range(12):
        hours.append((sset + nlen * k, sset + nlen * (k + 1), chaldean[(i0 + 12 + k) % 7]))
    return ruler0, rise, sset, hours


def rating_for(score):
    for thr, name, emo in RATINGS:
        if score >= thr:
            return name, emo
    return RATINGS[-1][1], RATINGS[-1][2]


POS_KW = {"Sun": "large-cap leadership", "Moon": "upbeat crowd mood", "Mercury": "constructive news flow",
          "Venus": "buying appetite", "Mars": "energetic buying", "Jupiter": "risk-on optimism",
          "Saturn": "steady support", "Uranus": "breakout / innovation bid",
          "Neptune": "hopeful speculation", "Pluto": "strong-hand accumulation"}
NEG_KW = {"Sun": "leadership wobble", "Moon": "jittery crowd", "Mercury": "noisy headlines",
          "Venus": "buyers pull back", "Mars": "aggressive selling/volatility", "Jupiter": "overreach / excess",
          "Saturn": "restriction, selling pressure", "Uranus": "sudden reversals",
          "Neptune": "confusion, fading conviction", "Pluto": "heavy institutional pressure"}
POS_ORDER = ["Jupiter", "Venus", "Sun", "Pluto", "Uranus", "Saturn", "Mars", "Neptune", "Mercury", "Moon"]
NEG_ORDER = ["Saturn", "Mars", "Pluto", "Uranus", "Neptune", "Jupiter", "Venus", "Mercury", "Sun", "Moon"]


def phrase(a, b, asp, val):
    """short plain-English meaning for an aspect (keyword of the planet that drives the sign)"""
    flavor = {"trine": "easy flow", "sextile": "opportunity", "conjunction": "focus",
              "square": "friction", "opposition": "tug-of-war"}[asp]
    pl = [x for x in (a, b) if x in POS_KW]
    if not pl:
        return flavor
    if val >= 0:
        pri = next(o for o in POS_ORDER if o in pl)
        return f"{flavor}, {POS_KW[pri]}"
    pri = next(o for o in NEG_ORDER if o in pl)
    return f"{flavor}, {NEG_KW[pri]}"


# ============================== slot scoring ========================================
def score_slots(day, grid, natal, slots=None):
    """score the regular-session 15-min slots of `day`, or any list of aware datetimes on that date (`slots`).
    Times before that day's sunrise use the previous day's planetary night hours and day ruler."""
    if slots is None:
        close = early_close(day) or dt.time(16, 0)
        start = dt.datetime.combine(day, dt.time(9, 30), ET)
        end = dt.datetime.combine(day, close, ET)
        slots = []
        s = start
        while s < end:
            slots.append(s)
            s += dt.timedelta(minutes=15)
        expected = 26 if close == dt.time(16, 0) else int((dt.datetime.combine(day, close) - dt.datetime.combine(day, dt.time(9, 30))).total_seconds() // 900)
        assert len(slots) == expected, f"slot count {len(slots)} != {expected}"
    pos = positions_with_speed(slots)
    t = to_t(slots)
    ascs, mcs = asc_mc(t)
    voc = grid.voc_periods()
    day_ruler, rise, sset, hours = planetary_hours(day)
    _prev = None
    rows = []
    for i, st in enumerate(slots):
        L = {p: float(pos[p][0][i]) for p in PLANETS}
        V = {p: float(pos[p][1][i]) for p in PLANETS}
        factors = []   # (label, value, reason)
        aspects_txt, natal_txt = [], []
        # --- transit-transit aspects
        for ai in range(len(PLANETS)):
            for bi in range(ai + 1, len(PLANETS)):
                a, b = PLANETS[ai], PLANETS[bi]
                sep = abs(float(wrap180(L[a] - L[b])))
                name, ang, orb = find_aspect(sep)
                mo = pair_orb(a, b, name)
                if orb > mo:
                    continue
                # applying if separation moves toward exact angle
                sep2 = abs(float(wrap180((L[a] + V[a] / 96) - (L[b] + V[b] / 96))))
                applying = abs(sep2 - ang) < orb
                w = WEIGHT_MOON_TT if "Moon" in (a, b) else WEIGHT_OTHER_TT
                val = aspect_value(a, b, name)
                contrib = val * w * (1 - orb / mo) ** 0.5 * (APPLYING_MULT if applying else SEPARATING_MULT)
                lab = f"{a} {name} {b} ({'applying' if applying else 'separating'}, {orb:.1f}°)"
                aspects_txt.append(f"{GLYPH[a]}{name[:3]}{GLYPH[b]} {orb:.1f}{'a' if applying else 's'}")
                factors.append((lab, contrib, phrase(a, b, name, val), "moon_tt" if "Moon" in (a, b) else "slow_tt"))
                if {a, b} == {"Moon", "Mercury"} and name == "conjunction":
                    factors.append((f"Moon conjunct Mercury clarity ({orb:.1f}°)",
                                    CLARITY_BASE * (1 - orb / mo) ** 0.5 * (APPLYING_MULT if applying else SEPARATING_MULT),
                                    "clarity, news-driven buying", "clarity"))
        # --- transit -> NYSE natal
        for a in PLANETS:
            for nb, nl in natal.items():
                sep = abs(float(wrap180(L[a] - nl)))
                name, ang, orb = find_aspect(sep)
                mo = natal_orb(a) * (SEXTILE_ORB_FACTOR if name == "sextile" else 1)
                if orb > mo:
                    continue
                sep2 = abs(float(wrap180(L[a] + V[a] / 96 - nl)))
                applying = abs(sep2 - ang) < orb
                val = aspect_value(a, nb, name)
                contrib = val * WEIGHT_NATAL * (1 - orb / mo) ** 0.5 * (APPLYING_MULT if applying else SEPARATING_MULT)
                lab = f"{a} {name} NYSE natal {nb} ({orb:.1f}°)"
                natal_txt.append(f"{GLYPH[a]}{name[:3]}n{GLYPH[nb]} {orb:.1f}")
                factors.append((lab, contrib, phrase(a, nb, name, val), "natal"))
        # --- Moon state
        msign = sign_of(L["Moon"])
        ph, illum, waxing = phase_info(L["Moon"], L["Sun"])
        factors.append((f"{'Waxing' if waxing else 'Waning'} Moon ({ph})",
                        MOON_WAXING if waxing else MOON_WANING,
                        "growing optimism" if waxing else "fading momentum", "moon_state"))
        if msign in MOON_SIGN:
            factors.append((f"Moon in {msign}", MOON_SIGN[msign],
                            "Moon dignified, steady mood" if MOON_SIGN[msign] > 0 else "Moon debilitated, uneasy mood", "moon_state"))
        is_voc = None
        for vs, ve, desc, nxt in voc:
            if vs <= st < ve:
                is_voc = (vs, ve, desc, nxt)
        if is_voc:
            factors.append((f"Void-of-course Moon (until {is_voc[1].astimezone(CT):%-I:%M %p} CT)", VOID_MOON,
                            "directionless, choppy trade", "voc"))
        # --- retrogrades
        retro = [p for p in PLANETS if p not in ("Sun", "Moon") and V[p] < 0]
        for p in retro:
            if RETRO.get(p):
                factors.append((f"{p} retrograde", RETRO[p],
                                {"Mercury": "miscommunication, choppy", "Venus": "buyers hesitate, value re-assessed",
                                 "Mars": "stalled drive", "Jupiter": "optimism muted"}[p], "retro"))
        # --- angularity
        asc, mc = float(ascs[i]), float(mcs[i])
        angles = {"Asc": asc, "MC": mc, "Dsc": (asc + 180) % 360, "IC": (mc + 180) % 360}
        angular = []
        for p in PLANETS:
            for an, al in angles.items():
                o = abs(float(wrap180(L[p] - al)))
                if o <= ANGULAR_ORB:
                    angular.append(f"{p}@{an}")
                    if ANGULAR[p]:
                        factors.append((f"{p} angular on {an} ({o:.1f}°)",
                                        ANGULAR[p] * (1 - o / ANGULAR_ORB * 0.5),
                                        "benefic in power" if ANGULAR[p] > 0 else "malefic in power", "angular"))
        # --- planetary hour / day
        if st < rise:                       # before sunrise: still the previous planetary day
            if _prev is None:
                _prev = planetary_hours(day - dt.timedelta(days=1))
            hrs, slot_day_ruler = _prev[3], _prev[0]
        else:
            hrs, slot_day_ruler = hours, day_ruler
        hr = [h for h in hrs if h[0] <= st < h[1]][0][2]
        if HOUR_RULER[hr]:
            factors.append((f"{hr} planetary hour", HOUR_RULER[hr],
                            "benefic hour" if HOUR_RULER[hr] > 0 else "malefic hour", "hour"))
        if DAY_RULER[slot_day_ruler]:
            factors.append((f"{slot_day_ruler}'s day", DAY_RULER[slot_day_ruler], "day ruler tone", "day_ruler"))
        groups_raw = {g: 0.0 for g in GROUP_WEIGHTS}
        for f in factors:
            groups_raw[f[3]] += f[1]
        factors = [(f[0], f[1] * GROUP_WEIGHTS[f[3]], f[2], f[3]) for f in factors if GROUP_WEIGHTS[f[3]] != 0]
        if not factors:
            factors = [("No active factors", 0.0, "quiet sky", "none")]
        score = sum(f[1] for f in factors)
        rname, emo = rating_for(score)
        # dominant factors: biggest contributors pushing in the direction of the score
        sgn = 1 if score >= 0 else -1
        dom = sorted([f for f in factors if f[1] * sgn > 0], key=lambda f: -abs(f[1]))
        if abs(score) < 0.75:   # neutral: show the biggest push on each side
            pos_f = max(factors, key=lambda f: f[1])
            neg_f = min(factors, key=lambda f: f[1])
            dom = [pos_f, neg_f]
        why = "; ".join(f"{f[0].split(' (')[0]} — {f[2]}" for f in dom[:2])
        rows.append(dict(
            time_ct=st.astimezone(CT), time_et=st, score=round(score, 2), rating=rname, emoji=emo,
            why=why, moon_sign=msign, moon_pos=fmt_lon(L["Moon"]), phase=ph, illum=round(illum, 1),
            voc="yes" if is_voc else "no", retro=",".join(retro), asc=fmt_lon(asc), mc=fmt_lon(mc),
            angular=",".join(angular), hour_ruler=hr, aspects="; ".join(aspects_txt),
            natal="; ".join(natal_txt),
            factors="; ".join(f"{f[0]}={f[1]:+.2f}" for f in factors),
            _L=L, _V=V, _angles=angles, _hr=hr, _groups=groups_raw))
    return rows, dict(day_ruler=day_ruler, sunrise=rise, sunset=sset, voc=voc)


# ============================== picks ===============================================
def planet_strengths(day, natal):
    """score each planet's condition at mid-session (12:45 ET)"""
    mid = dt.datetime.combine(day, dt.time(12, 45), ET)
    pos = positions_with_speed([mid])
    L = {p: float(pos[p][0][0]) for p in PLANETS}
    V = {p: float(pos[p][1][0]) for p in PLANETS}
    asc, mc = asc_mc(to_t([mid]))
    asc, mc = float(asc[0]), float(mc[0])
    res = {}
    for p in PLANETS:
        sc, notes = 0.0, []
        sg = sign_of(L[p])
        if sg in DOMICILE.get(p, []):
            sc += PICK_W["domicile"]; notes.append(f"in its own sign {sg}")
        elif any(OPP(d) == sg for d in DOMICILE.get(p, [])):
            sc += PICK_W["detriment"]; notes.append(f"in detriment in {sg}")
        if EXALT.get(p) == sg:
            sc += PICK_W["exalt"]; notes.append(f"exalted in {sg}")
        elif p in EXALT and OPP(EXALT[p]) == sg:
            sc += PICK_W["fall"]; notes.append(f"in fall in {sg}")
        if p not in ("Sun", "Moon") and V[p] < 0:
            sc += PICK_W["retro"]; notes.append("retrograde")
        if p != "Sun":
            so = abs(float(wrap180(L[p] - L["Sun"])))
            if so < 17 / 60:
                sc += PICK_W["cazimi"]; notes.append("cazimi (heart of the Sun)")
            elif so < 8.5 and p != "Moon":
                sc += PICK_W["combust"]; notes.append("combust")
        for an, al in {"Asc": asc, "MC": mc, "Dsc": asc + 180, "IC": mc + 180}.items():
            if abs(float(wrap180(L[p] - al))) <= ANGULAR_ORB:
                sc += PICK_W["angular"]; notes.append(f"angular on {an}")
        asp_list = []
        for q in PLANETS:
            if q == p:
                continue
            sep = abs(float(wrap180(L[p] - L[q])))
            name, ang, orb = find_aspect(sep)
            mo = pair_orb(p, q, name)
            if orb <= mo:
                v = (ASPECT_BASE[name] + NATURE[q]) * (1 - orb / mo) ** 0.5 * PICK_W["aspect_scale"]
                sc += v
                asp_list.append((v, f"{name} {q}"))
        for nb, nl in natal.items():
            sep = abs(float(wrap180(L[p] - nl)))
            name, ang, orb = find_aspect(sep)
            mo = natal_orb(p) * (SEXTILE_ORB_FACTOR if name == "sextile" else 1)
            if orb <= mo and p != "Moon":
                v = (ASPECT_BASE[name] + NATURE.get(nb, 0)) * (1 - orb / mo) ** 0.5 * PICK_W["natal_scale"]
                sc += v
                asp_list.append((v, f"{name} NYSE natal {nb}"))
        asp_list.sort(key=lambda x: -x[0])
        res[p] = dict(score=round(sc, 2), sign=sg, pos=fmt_lon(L[p]), notes=notes, aspects=asp_list,
                      retro=V[p] < 0)
    return res


def pick_reason(p, info):
    good = [a[1] for a in info["aspects"] if a[0] > 0][:2]
    bits = [n for n in info["notes"] if not n.startswith(("in detriment", "in fall", "retro", "combust"))]
    txt = f"{p} at {info['pos']}"
    extra = bits + [f"{g}" for g in good]
    if extra:
        txt += " — " + ", ".join(extra)
    else:
        txt += " — free of hard aspects today"
    return txt


def rank_picks(strengths):
    scored = []
    for tk, (name, r1, r2) in UNIVERSE.items():
        sc = strengths[r1]["score"] + 0.5 * strengths[r2]["score"]
        scored.append((round(sc, 3), tk, name, r1, r2))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picks, per = [], {}
    for row in scored:
        if per.get(row[3], 0) >= MAX_PICKS_PER_RULER:
            continue
        picks.append(row)
        per[row[3]] = per.get(row[3], 0) + 1
        if len(picks) == 5:
            break
    return picks, scored


# ============================== price data / best long ===============================
# Everything in this block uses REAL daily bars from Yahoo's public chart endpoint.
# If the fetch fails, the numbers are omitted (never invented).
#
# COMBINATION RULE for "Best long of the day" (applied to the Top 5 only):
#   trend_score = (+1 if close > SMA20 else -1) + (+1 if close > SMA50 else -1)   -> -2, 0 or +2
#   combined    = astro_score + TREND_WEIGHT * trend_score
#   (no price data -> combined = astro_score, trend "n/a")
#   Highest combined wins; ties -> higher astro score, then stronger momentum (close/SMA20 - 1),
#   then ticker A-Z.
# CONVICTION:
#   High   : astro >= 2.0 and trend_score == +2
#   Medium : (astro >= 1.0 and trend_score >= 0) or (astro > 0 and trend_score == +2)
#   Low    : everything else (e.g. astro < +1 and trend down / mixed)
#   A Bearish-or-worse day bias downgrades one level (High->Medium, Medium->Low).
# LEVELS (from ATR14 = mean true range of the last 14 daily bars; NOT from astrology):
#   reference entry = prior regular-session close (live price unknown when the report is made)
#   Target 1 = entry + k * 1.0 * ATR14,  Target 2 = entry + k * 1.5 * ATR14,  Stop = entry - 0.75 * ATR14
#   k = 1.0 for High/Medium conviction, 0.75 for Low conviction (targets scaled down; stop unchanged).
# ENTRY WINDOW: for every slot, stock_slot_score = market slot score + ruler factors below
#   (primary ruler weight 1.0, co-ruler 0.5); best 30-min window (2 consecutive slots, highest mean, earliest on tie).
TREND_WEIGHT = 0.5
HIST_BARS = 60
TARGET_MULT = (1.0, 1.5)
STOP_MULT = 0.75
LOW_CONV_TARGET_SCALE = 0.75
RULER_ANGULAR = +1.0       # stock's ruler on Asc/MC/Dsc/IC: its sector "in focus" (scaled by closeness)
RULER_HOUR = +0.75         # planetary hour ruled by the stock's ruler
RULER_MOON_ASPECT = 1.0    # multiplier on aspect_value(Moon, ruler) * orb strength * applying factor
CO_RULER_WEIGHT = 0.5
_HIST_CACHE = {}


def fetch_history(ticker, day):
    """last HIST_BARS completed daily bars strictly before `day`: list of (date, o, h, l, c); None on failure"""
    key = (ticker, day)
    if key in _HIST_CACHE:
        return _HIST_CACHE[key]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=6mo&interval=1d"
    out = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
        res = data["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        now_et = dt.datetime.now(ET)
        bars = []
        for i, tsv in enumerate(res["timestamp"]):
            d = dt.datetime.fromtimestamp(tsv, ET).date()
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None in (o, h, l, c) or d >= day:
                continue
            # skip today's still-forming bar if the session hasn't closed yet
            if d == now_et.date() and now_et.time() < (early_close(d) or dt.time(16, 0)):
                continue
            bars.append((d, float(o), float(h), float(l), float(c)))
        out = bars[-HIST_BARS:] if bars else None
    except Exception:
        out = None
    _HIST_CACHE[key] = out
    return out


def fetch_prior_close(ticker, day):
    bars = fetch_history(ticker, day)
    return (bars[-1][0], bars[-1][4]) if bars else None


def tech_stats(bars):
    """SMA20, SMA50, ATR14 (simple mean of last 14 true ranges) and trend score; None if too little data"""
    if not bars or len(bars) < 51:
        return None
    closes = [b[4] for b in bars]
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i][2], bars[i][3], bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    close = closes[-1]
    sma20 = sum(closes[-20:]) / 20
    sma50 = sum(closes[-50:]) / 50
    atr14 = sum(trs[-14:]) / 14
    ts_ = (1 if close > sma20 else -1) + (1 if close > sma50 else -1)
    label = {2: "up (above SMA20 & SMA50)", 0: "mixed", -2: "down (below SMA20 & SMA50)"}[ts_]
    return dict(date=bars[-1][0], close=close, sma20=sma20, sma50=sma50, atr14=atr14,
                trend_score=ts_, trend=label, nbars=len(bars))


def conviction(astro, trend_score, bias_score):
    if trend_score is None:
        trend_score = 0
    if astro >= 2.0 and trend_score == 2:
        lvl = 2
    elif (astro >= 1.0 and trend_score >= 0) or (astro > 0 and trend_score == 2):
        lvl = 1
    else:
        lvl = 0
    if bias_score < -0.75:          # day bias Bearish or worse -> downgrade one level
        lvl = max(0, lvl - 1)
    return ["Low", "Medium", "High"][lvl]


def ruler_slot_factors(row, rulers):
    """stock-specific factors at a slot from its ruling planet(s): [(label, value)]"""
    L, V = row["_L"], row["_V"]
    out = []
    for p, w in rulers:
        tag = "ruler" if w == 1.0 else "co-ruler"
        if p != "Moon":
            sep = abs(float(wrap180(L["Moon"] - L[p])))
            name, ang, orb = find_aspect(sep)
            mo = pair_orb("Moon", p, name)
            if orb <= mo:
                sep2 = abs(float(wrap180((L["Moon"] + V["Moon"] / 96) - (L[p] + V[p] / 96))))
                applying = abs(sep2 - ang) < orb
                v = aspect_value("Moon", p, name) * (1 - orb / mo) ** 0.5 * \
                    (APPLYING_MULT if applying else SEPARATING_MULT) * RULER_MOON_ASPECT * w
                out.append((f"Moon {name} {tag} {p} ({'applying' if applying else 'separating'}, {orb:.1f}°)", v))
        for an, al in row["_angles"].items():
            o = abs(float(wrap180(L[p] - al)))
            if o <= ANGULAR_ORB:
                out.append((f"{tag} {p} angular on {an} ({o:.1f}°)", RULER_ANGULAR * w * (1 - o / ANGULAR_ORB * 0.5)))
        if row["_hr"] == p:
            out.append((f"{p} planetary hour ({tag}'s own hour)", RULER_HOUR * w))
    return out


def best_entry_window(rows, r1, r2):
    rulers = [(r1, 1.0)] + ([(r2, CO_RULER_WEIGHT)] if r2 != r1 else [])
    per = []
    for r in rows:
        ff = ruler_slot_factors(r, rulers)
        per.append((r["score"] + sum(v for _, v in ff), ff))
    if len(rows) < 2:
        i = 0
        span = 1
    else:
        span = 2
        means = [((per[i][0] + per[i + 1][0]) / 2, i) for i in range(len(rows) - 1)]
        i = max(means, key=lambda x: (round(x[0], 6), -x[1]))[1]
    st = rows[i]["time_ct"]
    en = rows[i + span - 1]["time_ct"] + dt.timedelta(minutes=15)
    mean = sum(per[j][0] for j in range(i, i + span)) / span
    # reasons: strongest positive stock-specific factors in the window, then the market slot's own reason
    fac = {}
    for j in range(i, i + span):
        for lab, v in per[j][1]:
            k = lab.split(" (")[0]
            fac[k] = max(fac.get(k, -1e9), v)
    pos = [k for k, v in sorted(fac.items(), key=lambda x: -x[1]) if v > 0][:2]
    return dict(start=st, end=en, mean=mean, ruler_factors=pos,
                market_scores=[rows[j]["score"] for j in range(i, i + span)],
                market_why=rows[i]["why"], per=per)


def best_long_section(day, picks, strengths, rows, bias_name, bias_score, with_prices):
    cands = []
    for sc, tk, name, r1, r2 in picks:
        st = tech_stats(fetch_history(tk, day)) if with_prices else None
        trend = st["trend_score"] if st else None
        comb = sc + TREND_WEIGHT * (trend if trend is not None else 0)
        cands.append(dict(score=sc, tk=tk, name=name, r1=r1, r2=r2, st=st, comb=comb))
    for c in cands:
        c["mom"] = (c["st"]["close"] / c["st"]["sma20"] - 1) if c["st"] else -1e9
    cands.sort(key=lambda c: (-round(c["comb"], 6), -round(c["score"], 6), -c["mom"], c["tk"]))
    best = cands[0]
    conv = conviction(best["score"], best["st"]["trend_score"] if best["st"] else None, bias_score)
    win = best_entry_window(rows, best["r1"], best["r2"])
    L = []
    L.append("**🎯 Best long of the day**")
    L.append("")
    L.append("| Pick | Astro | Prior close | SMA20 | SMA50 | ATR14 | Trend | Combined |")
    L.append("|---|---|---|---|---|---|---|---|")
    for c in cands:
        st = c["st"]
        if st:
            L.append(f"| {c['tk']} | {c['score']:+.2f} | ${st['close']:,.2f} | ${st['sma20']:,.2f} | ${st['sma50']:,.2f} | "
                     f"${st['atr14']:,.2f} | {st['trend_score']:+d} | {c['comb']:+.2f} |")
        else:
            L.append(f"| {c['tk']} | {c['score']:+.2f} | n/a | n/a | n/a | n/a | n/a | {c['comb']:+.2f} |")
    L.append("")
    L.append(f"_Combined = astro score + {TREND_WEIGHT} × trend (trend = ±1 for close vs SMA20, ±1 vs SMA50). "
             f"Stats from the last {HIST_BARS} daily bars._")
    L.append("")
    st = best["st"]
    runner = cands[1] if len(cands) > 1 else None
    L.append(f"**{best['tk']}** – {best['name']} · ruler {GLYPH[best['r1']]} {best['r1']} · conviction: **{conv}**")
    why = f"- **Why:** highest combined score {best['comb']:+.2f} (astro {best['score']:+.2f}"
    why += f", trend {st['trend']})" if st else ", no price data)"
    if runner:
        why += f"; next best {runner['tk']} {runner['comb']:+.2f}"
        if round(runner["comb"], 6) == round(best["comb"], 6) and st and runner["st"]:
            why += (f", tie broken by stronger momentum: {best['tk']} {100 * best['mom']:+.1f}% vs "
                    f"{runner['tk']} {100 * runner['mom']:+.1f}% above SMA20")
    L.append(why + ".")
    rf = ", ".join(win["ruler_factors"]) if win["ruler_factors"] else "no special ruler trigger; best overall market slots"
    L.append(f"- **Entry window:** {win['start']:%-I:%M}–{win['end']:%-I:%M %p} CT (stock score {win['mean']:+.2f}; "
             f"market {' / '.join(f'{x:+.1f}' for x in win['market_scores'])}). Why: {rf}.")
    if st:
        k = LOW_CONV_TARGET_SCALE if conv == "Low" else 1.0
        e, atr = st["close"], st["atr14"]
        t1, t2, stop = e + k * TARGET_MULT[0] * atr, e + k * TARGET_MULT[1] * atr, e - STOP_MULT * atr
        scale_txt = f" (targets scaled ×{k} for low conviction)" if k != 1.0 else ""
        L.append(f"- **Levels** (from ATR14 = ${atr:,.2f}, the stock's typical daily range, *not* from astrology){scale_txt}:")
        L.append(f"  - Reference entry: ${e:,.2f} = prior close {st['date']:%b %-d} (live price unknown; re-anchor at your actual fill)")
        L.append(f"  - Target 1: ${t1:,.2f} (+{k * TARGET_MULT[0]:g}×ATR, {100 * (t1 / e - 1):+.1f}%)")
        L.append(f"  - Target 2: ${t2:,.2f} (+{k * TARGET_MULT[1]:g}×ATR, {100 * (t2 / e - 1):+.1f}%)")
        L.append(f"  - Stop: ${stop:,.2f} (−{STOP_MULT}×ATR, {100 * (stop / e - 1):+.1f}%)")
    else:
        reason = "price lookup disabled with --no-prices" if not with_prices else \
            "Yahoo price data could not be fetched (or < 51 bars), so no levels are shown"
        L.append(f"- **Levels:** omitted: {reason}.")
    if bias_score < -0.75:
        L.append(f"- ⚠️ Day bias is **{bias_name}**: the astro read favors waiting or a small position size today.")
    elif conv == "Low":
        L.append("- ⚠️ Low conviction: astro and/or trend support is weak; if acting at all, size small.")
    return "\n".join(L), dict(cands=cands, best=best, conv=conv, win=win)


# ============================== report ==============================================
def backtest_line():
    """one-line out-of-sample track record from backtest/results.json (if the backtest has been run)"""
    p = os.path.join(HERE, "backtest", "results.json")
    try:
        r = json.load(open(p))
        key = r.get("report_key", "v1")   # v1 = the only rule set whose held-out numbers are clean
        i, d = r["intraday"][f"{key}_r15_OOS"], r["daily"][f"{key}_OOS"]
        return (f"_📊 Backtest (SPY, held-out data, pre-change rules): 15-min calls hit {100 * i['hit']:.0f}% of {i['n_hit']} "
                f"(ρ {i['rho']:+.2f}, p {i['p_perm']:.2f}); day-bias calls hit {100 * d['hit']:.0f}% of {d['n_hit']} "
                f"(ρ {d['rho']:+.2f}, p {d['p_perm']:.2f}). No demonstrated edge: treat as entertainment._")
    except Exception:
        return ""


def fmt_ct(d):
    return d.astimezone(CT).strftime("%-I:%M %p")


def day_score(day) -> float:
    """Mean regular-session slot score. Matches Astrologer day figures."""
    grid = DayGrid(day)
    natal = compute_natal()
    rows, _meta = score_slots(day, grid, natal)
    if not rows:
        return 0.0
    return sum(float(r["score"]) for r in rows) / len(rows)


def build_report(day, with_prices=True):
    grid = DayGrid(day)
    natal = compute_natal()
    rows, meta = score_slots(day, grid, natal)
    strengths = planet_strengths(day, natal)
    picks, allscored = rank_picks(strengths)

    day0 = dt.datetime.combine(day, dt.time(0), CT)
    day1 = day0 + dt.timedelta(days=1)
    # exact transit-transit aspects during the CT calendar day
    events = []
    for ai in range(len(PLANETS)):
        for bi in range(ai + 1, len(PLANETS)):
            a, b = PLANETS[ai], PLANETS[bi]
            for name, when in grid.exact_aspects(a, b=b):
                if day0 <= when < day1:
                    events.append((when, f"{GLYPH[a]} {a} {name} {GLYPH[b]} {b}", aspect_value(a, b, name)))
    # transit -> natal exact hits (fixed natal longitude)
    for a in PLANETS:
        for nb, nl in natal.items():
            da = grid.unw[a]
            f_all = da - nl
            for name, ang in ASPECTS.items():
                for target in ({ang, -ang} if ang not in (0, 180) else {ang}):
                    f = wrap180(f_all - target)
                    s = np.sign(f)
                    for i in np.where((s[:-1] != s[1:]) & (np.abs(f[:-1]) < 20))[0]:
                        frac = f[i] / (f[i] - f[i + 1])
                        when = grid.dt_at(i, frac)
                        if day0 <= when < day1:
                            events.append((when, f"{GLYPH[a]} {a} {name} NYSE natal " + (nb if nb in ("ASC", "MC") else f"{GLYPH[nb]} {nb}"),
                                           aspect_value(a, nb, name)))
    events.sort()
    ingress = [(s, w) for s, w in grid.moon_ingresses() if day0 <= w < day1]
    vocs = [v for v in meta["voc"] if v[0] < day1 and v[1] > day0]

    # day bias + windows
    scores = [r["score"] for r in rows]
    avg = sum(scores) / len(scores)
    bias, bias_emo = rating_for(avg)
    win = 4 if len(rows) >= 4 else len(rows)
    means = [(sum(scores[i:i + win]) / win, i) for i in range(len(rows) - win + 1)]
    best = max(means, key=lambda x: (x[0], -x[1]))
    worst = min(means, key=lambda x: (x[0], x[1]))

    def wtxt(i):
        st = rows[i]["time_ct"]
        en = rows[i + win - 1]["time_ct"] + dt.timedelta(minutes=15)
        return f"{st:%-I:%M}–{en:%-I:%M %p} CT"

    r0 = rows[0]
    retro = [p for p in PLANETS if strengths[p]["retro"] and p not in ("Sun", "Moon")]
    lines = []
    lines.append(f"# 🔮 Astro-Market Report: {day:%A, %b %-d, %Y}")
    sess_end = rows[-1]["time_ct"] + dt.timedelta(minutes=15)
    lines.append(f"_US regular session {rows[0]['time_ct']:%-I:%M %p}–{sess_end:%-I:%M %p} CT · "
                 f"{len(rows)} × 15-min slots · charts cast for the NYSE (New York)_")
    for nt in session_notes(day):
        lines.append(f"_{nt}_  ")
    bt = backtest_line()
    if bt:
        lines.append(bt + "  ")
    lines.append("_Slot ratings: low confidence (≈49% hit rate in backtests)._  ")
    lines.append("")
    lines.append(f"**Day bias: {bias_emo} {bias}** (avg score {avg:+.2f})  ")
    lines.append(f"**Best window:** {wtxt(best[1])} ({best[0]:+.2f}) · **Weakest window:** {wtxt(worst[1])} ({worst[0]:+.2f})")
    lines.append("")
    lines.append("**Sky today**")
    lines.append(f"- ☉ Sun {strengths['Sun']['pos']} · ☽ Moon {r0['moon_pos']} at the open, {r0['phase']} ({r0['illum']:.0f}% lit)")
    if ingress:
        for s_, w in ingress:
            lines.append(f"- ☽ Moon enters **{s_}** at {fmt_ct(w)} CT")
    else:
        lines.append(f"- ☽ Moon stays in {r0['moon_sign']} all day")
    lun = [(n, w) for n, w in grid.exact_aspects("Moon", b="Sun")
           if n in ("conjunction", "opposition") and w >= day0 - dt.timedelta(days=1)]
    if lun:
        n, w = lun[0]
        lines.append(f"- {'🌑 New Moon' if n == 'conjunction' else '🌕 Full Moon'} exact {w.astimezone(CT):%a %b %-d, %-I:%M %p} CT "
                     f"at {fmt_lon(float(longitudes(to_t([w]))['Sun'][0]))}")
    for vs, ve, desc, nxt in vocs:
        lines.append(f"- ⚠️ Moon void-of-course {vs.astimezone(CT):%a %-I:%M %p} → {ve.astimezone(CT):%a %-I:%M %p} CT "
                     f"(after {desc}, then enters {nxt})")
    lines.append(f"- Retrograde: {', '.join(retro) if retro else 'none'} · Day ruler: {meta['day_ruler']} "
                 f"({GLYPH[meta['day_ruler']]})")
    if events:
        lines.append("- Exact aspects today (CT): " + "; ".join(
            f"{e[1]} {fmt_ct(e[0])}{' ✅' if e[2] > 0.25 else (' ⛔' if e[2] < -0.25 else '')}" for e in events))
    else:
        lines.append("- No exact aspects perfect today")
    lines.append("")
    lines.append("| Time CT | Rating | Why |")
    lines.append("|---|---|---|")
    for r in rows:
        lines.append(f"| {r['time_ct']:%-I:%M %p} | {r['emoji']} {r['rating']} ({r['score']:+.1f}) | {r['why']} |")
    lines.append("")
    lines.append("**🌟 Top 5 astro picks**")
    for k, (sc, tk, name, r1, r2) in enumerate(picks, 1):
        price = ""
        if with_prices:
            pc = fetch_prior_close(tk, day)
            if pc:
                price = f" · prev close ${pc[1]:,.2f} ({pc[0]:%b %-d})"
        co = strengths[r2]
        co_txt = f"; co-ruler {r2} {co['score']:+.1f}" if co["score"] > 0 else ""
        lines.append(f"{k}. **{tk}** – {name} · ruler {GLYPH[r1]} {r1}{price} · score {sc:+.1f}  \n"
                     f"   {pick_reason(r1, strengths[r1])}{co_txt}.")
    if picks and picks[0][0] < 1.0:
        lines.append("")
        lines.append("_Astro support for individual sectors is modest today (top score < +1), so treat picks as low-conviction._")
    lines.append("")
    bl_md, bl = best_long_section(day, picks, strengths, rows, bias, avg, with_prices)
    lines.append(bl_md)
    lines.append("")
    lines.append("_Scale: 🟢🟢🟢 Extremely Bullish · 🟢🟢 Strong Bullish · 🟢 Bullish · ⚪ Neutral · 🔴 Bearish · "
                 "🔴🔴 Strong Bearish · 🔴🔴🔴 Extremely Bearish. ✅/⛔ = supportive/stressful aspect._")
    lines.append("")
    lines.append("> ⚠️ For entertainment only: astrology has no proven ability to predict markets, and the price levels are generic volatility math. Not financial advice.")
    md = "\n".join(lines) + "\n"

    os.makedirs(REPORT_DIR, exist_ok=True)
    mdp = os.path.join(REPORT_DIR, f"{day:%Y-%m-%d}.md")
    csvp = os.path.join(REPORT_DIR, f"{day:%Y-%m-%d}.csv")
    with open(mdp, "w") as fh:
        fh.write(md)
    cols = ["time_ct", "time_et", "score", "rating", "why", "moon_sign", "moon_pos", "phase", "illum",
            "voc", "retro", "asc", "mc", "angular", "hour_ruler", "aspects", "natal", "factors"]
    with open(csvp, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            d = {c: r[c] for c in cols}
            d["time_ct"] = r["time_ct"].strftime("%Y-%m-%d %H:%M")
            d["time_et"] = r["time_et"].strftime("%Y-%m-%d %H:%M")
            w.writerow(d)
    return md, mdp, csvp, rows, strengths, natal, allscored, bl


def g_lun(day):
    return DayGrid(day).exact_aspects("Moon", b="Sun")


def selftest(day):
    natal = compute_natal()
    print("NYSE natal (17 May 1792 08:52 LMT):")
    for k, v in natal.items():
        print(f"  {k:8s} {fmt_lon(v)}")
    noon = dt.datetime.combine(day, dt.time(12, 0), ET)
    pos = positions_with_speed([noon])
    print(f"Positions {noon.isoformat()}:")
    for p in PLANETS:
        print(f"  {p:8s} {fmt_lon(float(pos[p][0][0]))}  speed {float(pos[p][1][0]):+.3f}°/d")
    a, m = asc_mc(to_t([noon]))
    print(f"  ASC {fmt_lon(float(a[0]))}  MC {fmt_lon(float(m[0]))}")
    g = DayGrid(day)
    print("Sun sign check:", sign_of(float(pos["Sun"][0][0])))
    print("Lunations in window (UT):", [(n, w.astimezone(UTC).strftime('%Y-%m-%d %H:%M UT'))
                                       for n, w in g_lun(day) if n in ("conjunction", "opposition")])
    print("Moon ingresses:", [(s, w.astimezone(CT).strftime('%a %H:%M CT')) for s, w in g.moon_ingresses()])
    print("VOC:", [(a.astimezone(CT).strftime('%a %H:%M'), b.astimezone(CT).strftime('%a %H:%M'), d, n) for a, b, d, n in g.voc_periods()])
    dr, rise, sset, hours = planetary_hours(day)
    print("Day ruler", dr, "sunrise", rise.strftime('%H:%M ET'), "sunset", sset.strftime('%H:%M ET'))
    for h in hours[:12]:
        print("  hour", h[0].strftime('%H:%M'), h[1].strftime('%H:%M'), h[2])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("date", nargs="?", help="YYYY-MM-DD (default: next NYSE trading day)")
    ap.add_argument("--no-prices", action="store_true", help="skip prior-close price lookup")
    ap.add_argument("--selftest", action="store_true", help="print raw positions for checking")
    ap.add_argument("--force", action="store_true", help="allow non-trading dates")
    a = ap.parse_args()
    if a.date:
        day = dt.date.fromisoformat(a.date)
        if not is_trading_day(day) and not a.force:
            sys.exit(f"{day} is not an NYSE trading day (weekend/holiday). Use --force to override.")
    else:
        day = next_trading_day(dt.datetime.now(ET))
    if a.selftest:
        selftest(day)
        return
    md, mdp, csvp, rows, *_ = build_report(day, with_prices=not a.no_prices)
    print(md)
    print(f"[written] {mdp}\n[written] {csvp}\n[slots] {len(rows)}")


if __name__ == "__main__":
    main()
