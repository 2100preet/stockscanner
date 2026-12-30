from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

from odte_scanner.config import load_config
from odte_scanner.json_util import atomic_write_text, dumps_strict, sanitize_for_json
from odte_scanner.signals.actions import build_action_board
from odte_scanner.backtest.win_rates import (
    build_win_rate_table,
    ensure_challenge_win_table,
    load_win_rate_table,
)

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]

PAGE = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ZeroLoss Desk — 0DTE $1K IN/OUT</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg: #0c1210; --panel: rgba(18,28,24,.72); --ink: #eef4f0; --muted: #8b9e94;
      --line: rgba(238,244,240,.1); --long: #3ecf8e; --short: #ff6b5a; --wait: #e0b35a;
      --accent: #7ec8b8;
      --sure-gold: #f0c14b; --sure-amber: #e8a83a; --sure-soft: #c9a06a;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; color: var(--ink);
      font-family: "DM Sans", sans-serif;
      background:
        radial-gradient(900px 480px at 8% -5%, rgba(62,207,142,.16), transparent 55%),
        radial-gradient(700px 420px at 95% 5%, rgba(126,200,184,.1), transparent 50%),
        linear-gradient(165deg, #08100e, var(--bg) 40%, #0e1814);
    }
    .wrap { width: min(1240px, calc(100% - 1.4rem)); margin: 0 auto; padding: 1.1rem 0 2.5rem; }
    .brand { font-family: "Instrument Serif", Georgia, serif; font-size: clamp(2.1rem, 5vw, 3.1rem); margin: 0; letter-spacing: -.03em; }
    .brand em { font-style: italic; color: var(--long); }
    .lede { color: var(--muted); margin: .35rem 0 1rem; max-width: 42rem; }
    .toolbar { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; margin-bottom: .9rem; }
    button, .pill {
      border: 1px solid var(--line); background: rgba(255,255,255,.03); color: var(--ink);
      border-radius: .55rem; padding: .48rem .9rem; font: 500 .86rem/1 "DM Sans", sans-serif; cursor: pointer;
    }
    button.primary { background: var(--long); color: #062016; border-color: transparent; }
    button:disabled { opacity: .55; cursor: wait; }
    .status { color: var(--muted); font-family: "JetBrains Mono", monospace; font-size: .76rem; }
    .tabs { display: flex; flex-wrap: wrap; gap: .35rem; border-bottom: 1px solid var(--line); padding-bottom: .55rem; margin-bottom: 1rem; }
    .tabs button { background: transparent; border: none; color: var(--muted); border-radius: .4rem; padding: .45rem .75rem; }
    .tabs button.active { color: var(--ink); background: rgba(255,255,255,.07); }
    .tabs button[data-tab="scorecard"],
    .tabs button[data-tab="edge"] { color: var(--sure-gold); }
    .sc-input {
      background: rgba(255,255,255,.03); color: var(--ink);
      border: 1px solid var(--line); border-radius: .45rem; padding: .28rem .45rem;
      font: 500 .8rem/1.2 "DM Sans", sans-serif;
    }
    .tabpane { display: none; }
    .tabpane.active { display: block; animation: fade .25s ease; }
    .pinned-desk { border: 1px solid var(--line); border-radius: .85rem; padding: .85rem 1rem; margin: 0 0 .75rem; background: rgba(255,255,255,.025); }
    .pinned-desk h2 { margin: 0 0 .45rem; font-size: 1.05rem; }
    @keyframes fade { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
    .cards { display: grid; gap: .75rem; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }
    .action-card {
      border: 1px solid var(--line); border-radius: .85rem; padding: .95rem 1rem;
      background: var(--panel); backdrop-filter: blur(8px);
      transition: transform .2s ease, border-color .2s ease;
    }
    .action-card:hover { transform: translateY(-2px); border-color: rgba(62,207,142,.35); }
    .action-card.long { box-shadow: inset 3px 0 0 var(--long); }
    .action-card.wait { box-shadow: inset 3px 0 0 var(--wait); }
    .action-card.short { box-shadow: inset 3px 0 0 var(--short); }
    .ac-top { display: flex; justify-content: space-between; align-items: baseline; gap: .5rem; }
    .ac-sym { font-family: "Instrument Serif", Georgia, serif; font-size: 1.45rem; }
    .ac-dir { font-family: "JetBrains Mono", monospace; font-size: .72rem; letter-spacing: .08em; font-weight: 500; }
    .ac-dir.long { color: var(--long); } .ac-dir.wait { color: var(--wait); } .ac-dir.short { color: var(--short); }
    .badge.skip { background: rgba(139,158,148,.14); color: var(--muted); }
    .badge.golden { background: rgba(224,179,90,.22); color: #f0d48a; }
    .badge.unusual { background: rgba(126,200,184,.18); color: var(--accent); }
    .badge.aggressive { background: rgba(62,207,142,.14); color: var(--long); }
    .playbook { display: flex; flex-wrap: wrap; gap: .25rem; margin-top: .45rem; }
    .echo-grid { display: grid; gap: .85rem; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); }
    .gex-bar { height: 8px; border-radius: 99px; background: rgba(255,255,255,.06); overflow: hidden; }
    .gex-bar > i { display: block; height: 100%; background: linear-gradient(90deg, var(--short), var(--wait), var(--long)); }
    .ac-conf { margin: .45rem 0 .2rem; font-size: .8rem; color: var(--muted); }
    .bar { height: 4px; border-radius: 99px; background: rgba(255,255,255,.08); overflow: hidden; margin-bottom: .55rem; }
    .bar > i { display: block; height: 100%; background: linear-gradient(90deg, var(--accent), var(--long)); }
    .ac-meta { display: grid; grid-template-columns: 1fr 1fr; gap: .35rem .6rem; font-family: "JetBrains Mono", monospace; font-size: .72rem; color: var(--muted); }
    .ac-meta strong { color: var(--ink); font-weight: 500; display: block; }
    .metric-row { display: grid; gap: .65rem; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); margin-bottom: 1rem; }
    .metric { border: 1px solid var(--line); border-radius: .75rem; padding: .7rem .8rem; background: rgba(255,255,255,.03); }
    .metric .k { color: var(--muted); font-size: .68rem; text-transform: uppercase; letter-spacing: .06em; }
    .metric .v { font-family: "Instrument Serif", Georgia, serif; font-size: 1.45rem; margin-top: .15rem; }
    table { width: 100%; border-collapse: collapse; font-size: .84rem; }
    th, td { text-align: left; padding: .5rem .28rem; border-bottom: 1px solid var(--line); vertical-align: top; }
    th { color: var(--muted); font-size: .68rem; text-transform: uppercase; letter-spacing: .05em; font-weight: 500; }
    .mono { font-family: "JetBrains Mono", monospace; }
    .up { color: var(--long); } .down { color: var(--short); }
    .empty { color: var(--muted); padding: .6rem 0; }
    .badge { font-family: "JetBrains Mono", monospace; font-size: .68rem; padding: .2rem .4rem; border-radius: .3rem; }
    .badge.buy, .badge.long { background: rgba(62,207,142,.16); color: var(--long); }
    .badge.sell { background: rgba(255,107,90,.16); color: var(--short); }
    .badge.wait, .badge.hold { background: rgba(224,179,90,.14); color: var(--wait); }
    .why { color: var(--muted); font-size: .76rem; max-width: 20rem; }
    .tag { display: inline-block; padding: .12rem .4rem; border-radius: .3rem; background: rgba(62,207,142,.1); color: #9BE7C0; font-size: .68rem; font-family: "JetBrains Mono", monospace; margin-right: .25rem; }
    h2 { font-family: "Instrument Serif", Georgia, serif; font-size: 1.25rem; font-weight: 400; margin: 0 0 .65rem; }
    .panel { margin-top: 1.1rem; }
    footer { margin-top: 1.6rem; color: var(--muted); font-size: .72rem; line-height: 1.45; }
    .loading { color: var(--wait); font-family: "JetBrains Mono", monospace; font-size: .8rem; }
    .pulse-banner {
      display: none; margin: 0 0 .95rem; border-radius: .9rem; overflow: hidden;
      border: 1px solid rgba(62,207,142,.35);
      background:
        linear-gradient(105deg, rgba(62,207,142,.18), rgba(18,28,24,.55) 42%, rgba(255,107,90,.12));
      box-shadow: 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.active { display: block; animation: fade .3s ease; }
    .pulse-banner.diamond {
      border-color: rgba(125, 211, 252, .7);
      background: linear-gradient(105deg, rgba(224, 242, 254, .72), rgba(12, 36, 52, .78) 48%, rgba(125, 211, 252, .2));
      box-shadow: 0 10px 28px rgba(125, 211, 252, .12), 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.diamond .pb-title em { color: #0369a1; }
    .pulse-banner.sniper {
      border-color: rgba(52, 211, 153, .75);
      background: linear-gradient(105deg, rgba(209, 250, 229, .7), rgba(6, 32, 24, .78) 48%, rgba(52, 211, 153, .18));
      box-shadow: 0 10px 28px rgba(16, 185, 129, .14), 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.sniper .pb-title em { color: #047857; }
    .pulse-banner.afternoon {
      border-color: rgba(251, 146, 60, .75);
      background: linear-gradient(105deg, rgba(255, 237, 213, .72), rgba(40, 18, 8, .78) 48%, rgba(251, 146, 60, .18));
      box-shadow: 0 10px 28px rgba(234, 88, 12, .14), 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.afternoon .pb-title em { color: #c2410c; }
    .pulse-banner.lunch {
      border-color: rgba(56, 189, 248, .75);
      background: linear-gradient(105deg, rgba(224, 242, 254, .72), rgba(8, 30, 40, .78) 48%, rgba(250, 204, 21, .16));
      box-shadow: 0 10px 28px rgba(14, 165, 233, .14), 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.lunch .pb-title em { color: #0369a1; }
    .pulse-banner.expected {
      border-color: rgba(147, 197, 253, .75);
      background: linear-gradient(105deg, rgba(219, 234, 254, .72), rgba(15, 23, 42, .78) 48%, rgba(147, 197, 253, .16));
      box-shadow: 0 10px 28px rgba(37, 99, 235, .12), 0 10px 28px rgba(0,0,0,.28);
    }
    .pulse-banner.expected .pb-title em { color: #1d4ed8; }
    .pulse-banner.sure-active {
      border-color: rgba(240,193,75,.55);
      background:
        linear-gradient(105deg, rgba(240,193,75,.22), rgba(18,28,24,.55) 48%, rgba(232,168,58,.14));
      box-shadow: 0 10px 28px rgba(240,193,75,.12), 0 10px 28px rgba(0,0,0,.28);
      animation: fade .3s ease, surePulse 2.8s ease-in-out infinite;
    }
    @keyframes surePulse {
      0%, 100% { box-shadow: 0 10px 28px rgba(240,193,75,.10), 0 10px 28px rgba(0,0,0,.28); }
      50% { box-shadow: 0 12px 36px rgba(240,193,75,.22), 0 10px 28px rgba(0,0,0,.28); }
    }
    .pulse-banner .pb-head {
      display: flex; flex-wrap: wrap; gap: .45rem .75rem; align-items: baseline;
      justify-content: space-between; padding: .7rem 1rem .35rem;
      border-bottom: 1px solid var(--line);
    }
    .pulse-banner .pb-title {
      font-family: "Instrument Serif", Georgia, serif; font-size: 1.35rem; letter-spacing: -.02em; margin: 0;
    }
    .pulse-banner .pb-title em { color: var(--long); font-style: italic; }
    .pulse-banner.sure-active .pb-title em { color: var(--sure-gold); }
    .pulse-banner .pb-sub { color: var(--muted); font-size: .72rem; max-width: 36rem; }
    .pulse-banner .pb-grid {
      display: grid; gap: .55rem; padding: .75rem 1rem 1rem;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    }
    .pulse-card {
      border: 1px solid var(--line); border-radius: .7rem; padding: .7rem .8rem;
      background: rgba(8,16,14,.55);
    }
    .pulse-card.must { box-shadow: inset 3px 0 0 var(--long); }
    .pulse-card.exit { box-shadow: inset 3px 0 0 var(--short); }
    .pulse-card.sure-max {
      border-color: rgba(240,193,75,.45);
      background: linear-gradient(160deg, rgba(240,193,75,.18), rgba(8,16,14,.75) 55%);
      box-shadow: inset 4px 0 0 var(--sure-gold), 0 6px 18px rgba(240,193,75,.12);
    }
    .pulse-card.diamond {
      border-color: rgba(125, 211, 252, .75);
      background: linear-gradient(165deg, rgba(224, 242, 254, .92), rgba(186, 230, 253, .55) 42%, rgba(8, 16, 22, .88) 78%);
      box-shadow: inset 4px 0 0 #7dd3fc, 0 8px 22px rgba(125, 211, 252, .18);
      color: #082f49;
    }
    .pulse-card.diamond .pc-sym { color: #0c4a6e; }
    .pulse-card.diamond .pc-tag.diamond {
      color: #0369a1;
      background: rgba(255, 255, 255, .72);
      border-radius: 999px;
      padding: .12rem .45rem;
    }
    .pulse-card.diamond .pc-meta span,
    .pulse-card.diamond .pc-why { color: #155e75; }
    .pulse-card.diamond .pc-meta strong { color: #082f49; }
    .pulse-card.sniper {
      border-color: rgba(52, 211, 153, .8);
      background: linear-gradient(165deg, rgba(209, 250, 229, .94), rgba(167, 243, 208, .5) 42%, rgba(6, 24, 18, .9) 78%);
      box-shadow: inset 4px 0 0 #34d399, 0 8px 22px rgba(16, 185, 129, .16);
      color: #064e3b;
    }
    .pulse-card.sniper .pc-sym { color: #064e3b; }
    .pulse-card.sniper .pc-tag.sniper {
      color: #047857;
      background: rgba(255, 255, 255, .72);
      border-radius: 999px;
      padding: .12rem .45rem;
    }
    .pulse-card.sniper .pc-meta span,
    .pulse-card.sniper .pc-why { color: #065f46; }
    .pulse-card.sniper .pc-meta strong { color: #022c22; }
    .pulse-banner.sniper-live {
      border: 1px solid rgba(220, 80, 70, .45);
      background: rgba(80, 18, 16, .35);
    }
    .pulse-banner.sniper-live .pb-title em { color: #fecaca; }
    .pulse-card.sniper-live {
      border: 1px solid rgba(248, 113, 113, .45);
      background: rgba(127, 29, 29, .25);
    }
    .pulse-card.sniper-live .pc-sym { color: #fecaca; }
    .pulse-card.sniper-live .pc-tag.sniper-live {
      color: #fecaca;
      letter-spacing: .08em;
      font-size: .72rem;
    }
    .pulse-card.sniper-live .pc-meta span,
    .pulse-card.sniper-live .pc-why { color: #fca5a5; }
    .pulse-card.sniper-live .pc-meta strong { color: #fff7ed; }
    .pulse-card.expected {
      border-color: rgba(147, 197, 253, .8);
      background: linear-gradient(165deg, rgba(219, 234, 254, .94), rgba(191, 219, 254, .5) 42%, rgba(15, 23, 42, .9) 78%);
      box-shadow: inset 4px 0 0 #60a5fa, 0 8px 22px rgba(37, 99, 235, .14);
      color: #1e3a8a;
    }
    .pulse-card.expected .pc-sym { color: #1e3a8a; }
    .pulse-card.expected .pc-tag.expected {
      color: #1d4ed8;
      background: rgba(255, 255, 255, .72);
      border-radius: 999px;
      padding: .12rem .45rem;
    }
    .pulse-card.expected .pc-meta span,
    .pulse-card.expected .pc-why { color: #1e40af; }
    .pulse-card.expected .pc-meta strong { color: #172554; }
    .retest-astro-card {
      border: 1px solid var(--line); border-radius: .85rem; padding: .85rem 1rem;
      background: rgba(255,255,255,.03); color: var(--ink);
    }
    .retest-astro-card p { margin: .28rem 0; color: var(--ink); font-size: .86rem; line-height: 1.45; }
    .retest-astro-card strong { color: var(--ink); }
    .pulse-banner.retest-astro {
      border-color: rgba(126, 200, 184, .45);
      background: linear-gradient(105deg, rgba(62,207,142,.14), rgba(18,28,24,.82) 48%, rgba(126,200,184,.12));
    }
    .pulse-banner.retest-astro .pb-title em { color: var(--accent); }
    .pulse-banner.retest-astro .pb-sub { color: #c5d5cc; }
    .pulse-banner.retest-astro .pulse-card { margin: .7rem 1rem 1rem; color: var(--ink); }
    .pulse-banner.retest-astro .pulse-card .pc-why { color: var(--ink); }
    .spx-trap-eqh-card {
      border: 1px solid var(--line); border-radius: .85rem; padding: .85rem 1rem;
      background: rgba(255,255,255,.03); color: var(--ink);
    }
    .spx-trap-eqh-card p { margin: .28rem 0; color: var(--ink); font-size: .86rem; line-height: 1.45; }
    .spx-trap-eqh-card strong { color: var(--ink); }
    .pulse-banner.spx-trap-eqh {
      border-color: rgba(232, 168, 58, .45);
      background: linear-gradient(105deg, rgba(232,168,58,.14), rgba(18,28,24,.82) 48%, rgba(126,200,184,.10));
    }
    .pulse-banner.spx-trap-eqh .pb-title em { color: var(--accent); }
    .pulse-banner.spx-trap-eqh .pb-sub { color: #c5d5cc; }
    .pulse-banner.spx-trap-eqh .pulse-card { margin: .7rem 1rem 1rem; color: var(--ink); }
    .pulse-banner.spx-trap-eqh .pulse-card .pc-why { color: var(--ink); }
    .graded-path-card {
      border: 1px solid var(--line); border-radius: .85rem; padding: .85rem 1rem;
      background: rgba(255,255,255,.03); color: var(--ink);
    }
    .graded-path-card p { margin: .28rem 0; color: var(--ink); font-size: .86rem; line-height: 1.45; }
    .pulse-banner.graded-path {
      border-color: rgba(126, 200, 184, .45);
      background: linear-gradient(105deg, rgba(126,200,184,.14), rgba(18,28,24,.82) 48%, rgba(232,168,58,.10));
    }
    .pulse-banner.graded-path .pb-title em { color: var(--accent); }
    .pulse-banner.graded-path .pb-sub { color: #c5d5cc; }
    .pulse-banner.graded-path .pulse-card { margin: .7rem 1rem 1rem; color: var(--ink); }
    .pulse-banner.graded-path .pulse-card .pc-why { color: var(--ink); }
    .pulse-card.sure-high {
      border-color: rgba(232,168,58,.4);
      background: linear-gradient(160deg, rgba(232,168,58,.14), rgba(8,16,14,.75) 55%);
      box-shadow: inset 4px 0 0 var(--sure-amber);
    }
    .pulse-card.sure-solid {
      border-color: rgba(201,160,106,.35);
      box-shadow: inset 4px 0 0 var(--sure-soft);
    }
    .pulse-card .pc-tag.sure-max { color: var(--sure-gold); }
    .pulse-card .pc-tag.sure-high { color: var(--sure-amber); }
    .pulse-card .pc-tag.sure-solid { color: var(--sure-soft); }
    .badge.sure-max { background: rgba(240,193,75,.22); color: var(--sure-gold); }
    .badge.sure-high { background: rgba(232,168,58,.2); color: var(--sure-amber); }
    .badge.sure-solid { background: rgba(201,160,106,.18); color: var(--sure-soft); }
    .action-card.sure-max {
      border-color: rgba(240,193,75,.5);
      background: linear-gradient(165deg, rgba(240,193,75,.24), rgba(8,16,14,.92) 52%);
      box-shadow: inset 4px 0 0 var(--sure-gold), 0 8px 22px rgba(240,193,75,.12);
      animation: sureCardIn .45s ease;
    }
    .action-card.sure-high {
      border-color: rgba(232,168,58,.42);
      background: linear-gradient(165deg, rgba(232,168,58,.18), rgba(8,16,14,.92) 52%);
      box-shadow: inset 4px 0 0 var(--sure-amber), 0 6px 16px rgba(232,168,58,.08);
      animation: sureCardIn .45s ease;
    }
    .action-card.sure-solid {
      border-color: rgba(201,160,106,.35);
      box-shadow: inset 4px 0 0 var(--sure-soft);
    }
    .action-card.sure-max .ac-dir, .action-card.sure-high .ac-dir { color: var(--sure-gold); font-weight: 600; }
    @keyframes sureCardIn {
      from { opacity: 0; transform: translateY(6px) scale(.98); }
      to { opacity: 1; transform: none; }
    }
    .alert-toast.sure {
      border-color: rgba(240,193,75,.45);
      box-shadow: inset 3px 0 0 var(--sure-gold), 0 8px 28px rgba(0,0,0,.35);
    }
    .pulse-card .pc-top { display: flex; justify-content: space-between; gap: .5rem; align-items: baseline; }
    .pulse-card .pc-sym { font-family: "Instrument Serif", Georgia, serif; font-size: 1.35rem; }
    .pulse-card .pc-tag {
      font-family: "JetBrains Mono", monospace; font-size: .68rem; letter-spacing: .06em;
      font-weight: 500;
    }
    .pulse-card .pc-tag.must { color: var(--long); }
    .pulse-card .pc-tag.exit { color: var(--short); }
    .pulse-card .pc-meta {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .25rem .55rem;
      margin-top: .45rem; font-size: .78rem;
    }
    .pulse-card .pc-meta strong { color: var(--ink); font-weight: 600; }
    .pulse-card .pc-meta span { color: var(--muted); }
    .pulse-card .pc-why { margin: .4rem 0 0; color: var(--muted); font-size: .72rem; line-height: 1.35; }
    .pulse-empty { padding: .85rem 1rem 1rem; color: var(--muted); font-size: .8rem; }
    #alertToasts {
      position: fixed; right: 1rem; bottom: 1rem; z-index: 80;
      display: flex; flex-direction: column; gap: .45rem; max-width: min(360px, 92vw);
      pointer-events: none;
    }
    .alert-toast {
      pointer-events: auto;
      border: 1px solid var(--line); border-radius: .65rem; padding: .65rem .75rem;
      background: rgba(8,16,14,.92); box-shadow: 0 8px 28px rgba(0,0,0,.35);
      font-size: .78rem; line-height: 1.35;
    }
    .alert-toast.buy { box-shadow: inset 3px 0 0 var(--long), 0 8px 28px rgba(0,0,0,.35); }
    .alert-toast.sell { box-shadow: inset 3px 0 0 var(--short), 0 8px 28px rgba(0,0,0,.35); }
    .alert-toast strong { display: block; font-size: .86rem; margin-bottom: .15rem; }
    .alert-toast .at-meta { color: var(--muted); font-family: "JetBrains Mono", monospace; font-size: .7rem; }
    button.alerts-on { border-color: rgba(62,207,142,.55); color: var(--long); }
    .action-card.enter-now {
      background: linear-gradient(165deg, rgba(62,207,142,.22), rgba(8,16,14,.92) 52%);
      border-color: rgba(62,207,142,.45);
      box-shadow: inset 4px 0 0 var(--long), 0 8px 20px rgba(62,207,142,.08);
    }
    .action-card.enter-now .ac-dir { color: var(--long); font-weight: 600; }
    .zl-tape { font-size: .8rem; width: 100%; border-collapse: collapse; }
    .zl-tape th, .zl-tape td { border-bottom: 1px solid var(--line); padding: .35rem .45rem; text-align: left; vertical-align: top; }
    .zl-tape tbody tr:hover { background: rgba(62,207,142,.06); }
    .tabs button[data-tab="nowboard"].active { color: var(--long); }
    .now-desk { font-family: "Instrument Serif", Georgia, serif; font-size: 1.05rem; font-weight: 400; margin: 1rem 0 .5rem; }
    .now-desk .status { margin-left: .4rem; }
    .pulse-banner.top-strip { border-color: rgba(148,163,184,.45); background: linear-gradient(105deg, rgba(30,41,59,.95), rgba(15,23,42,.95)); }
    .pulse-banner.top-strip .pb-title em { color: #93c5fd; }
    .pulse-banner.top-strip .pb-sub { color: #cbd5e1; }
    .top-strip .pb-table { width: 100%; font-size: 12px; border-collapse: collapse; }
    .top-strip .pb-table th, .top-strip .pb-table td { text-align: left; padding: .2rem .4rem; border-bottom: 1px solid var(--line); white-space: nowrap; }
    .top-strip .pb-table td.num, .top-strip .pb-table th.num { text-align: right; }
    .top-strip .ts-grid { display: grid; gap: .6rem; grid-template-columns: repeat(auto-fit, minmax(min(100%, 380px), 1fr)); padding: 0 .9rem .8rem; }
    .top-strip .ts-box { border: 1px solid var(--line); border-radius: .6rem; padding: .45rem .6rem; background: rgba(0,0,0,.18); }
    .top-strip .ts-box h3 { margin: 0 0 .3rem; font-size: .8rem; }
    .top-strip .ts-total { font-size: .78rem; margin: .3rem 0 0; }
    .top-strip .ts-line { font-size: .74rem; margin: .12rem 0; }
    .paper-desk-grid { display: grid; gap: .65rem; grid-template-columns: repeat(auto-fit, minmax(min(100%, 460px), 1fr)); margin: .35rem 0 .85rem; }
    .paper-desk-card h4 { margin: .6rem 0 .25rem; font-size: .74rem; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
    .paper-desk-card .pd-note { font-size: .72rem; color: var(--muted); margin: .15rem 0 .35rem; }
    .paper-desk-card .pd-table-wrap { overflow-x: auto; }
    .paper-desk-card table.pd-table { width: 100%; border-collapse: collapse; font-size: .74rem; }
    .paper-desk-card table.pd-table th, .paper-desk-card table.pd-table td { text-align: left; padding: .22rem .35rem; border-bottom: 1px solid var(--line); white-space: nowrap; }
    .paper-desk-card dl.pd-rules { display: grid; grid-template-columns: max-content 1fr; gap: .2rem .6rem; font-size: .74rem; margin: .3rem 0; }
    .paper-desk-card dl.pd-rules dt { color: var(--muted); }
    .paper-desk-card dl.pd-rules dd { margin: 0; }
    .paper-desk-card { border: 1px solid var(--line); border-radius: .75rem; padding: .7rem .85rem; background: rgba(255,255,255,.03); }
    .paper-desk-card .k { color: var(--muted); font-size: .68rem; text-transform: uppercase; letter-spacing: .06em; }
    .paper-desk-card .v { font-family: "JetBrains Mono", ui-monospace, monospace; font-size: .92rem; margin-top: .12rem; }
    .paper-desk-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: .45rem .7rem; margin: .45rem 0 .2rem; }
    #paperLogOnly { margin: 0 0 .9rem; color: var(--muted); font-size: .84rem; }
    #paperLogOnly summary { cursor: pointer; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1 class="brand">ZeroLoss <em>Desk</em></h1>
    <p class="lede">Live desk: <a href="https://2100preet.github.io/stockscanner/" target="_blank" rel="noopener">2100preet.github.io/stockscanner</a>. <strong>0DTE $1K</strong> shows <strong>IN · BUY PUT</strong> / <strong>OUT · SELL PUT</strong> with recommendation-log P&amp;L and ORB15 backtest. Tier-1 flow gate blocks misaligned puts/calls. Also: 0DTE, Power Hour, Lottery, RIP / META, Patterns, weeklies, swing, ML6.</p>
    <div class="toolbar">
      <button class="primary" id="btnScan">Scan focus</button>
      <button id="btnScanWide">Scan liquid universe</button>
      <button id="btnScanMl6">Scan ML6</button>
      <button id="btnRefresh">Reload</button>
      <button type="button" id="btnAlerts" title="Browser alerts for BUY/SELL call &amp; put recommendations">Enable alerts</button>
      <span class="pill" id="session">—</span>
      <span class="pill" id="universePill">—</span>
      <span class="status" id="counts"></span>
      <span class="status" id="updated">Loading…</span>
    </div>
    <div id="todayPnlBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="paperDeskTopBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="levelsBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="mustTradeBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="diamondBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="sniperBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="sniperLiveBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="afternoonBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="lunchBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="expectedMoveBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="confluenceBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="ripV2ShadowBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="newsDeskBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="polymarketBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="extHoursBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="biotechWatchBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="spcxCatalystBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="retestAstroBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="spxTrapEqhBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="gradedPathBanner" class="pulse-banner" aria-live="polite"></div>
    <div id="loadNote" class="loading" style="display:none;margin-bottom:.6rem"></div>
    <div id="alertToasts" aria-live="assertive"></div>

    <nav class="tabs" id="tabs">
      <button class="active" data-tab="nowboard">BUY / SELL NOW</button>
      <button data-tab="overview">Overview</button>
      <button data-tab="odte">0DTE</button>
      <button data-tab="spx">SPX 0DTE</button>
      <button data-tab="odte1k">0DTE $1K</button>
      <button data-tab="powerhour">Power Hour</button>
      <button data-tab="explosive">Lottery</button>
      <button data-tab="rip">RIP / META</button>
      <button data-tab="patterns">Patterns</button>
      <button data-tab="beauty">Beauty 1mo</button>
      <button data-tab="weekly">1 Week</button>
      <button data-tab="swing">Swing 1–3M</button>
      <button data-tab="retestastro">Retest + Astro</button>
      <button data-tab="spxtrapeqh">SPX Trap + EQH</button>
      <button data-tab="gradedpath">Graded Path</button>
      <button data-tab="ml6">ML6 Neocloud</button>
      <button data-tab="echo">Flow Desk</button>
      <button data-tab="challenge">$1k→$100k</button>
      <button data-tab="screener">Screener</button>
      <button data-tab="pnl">P&amp;L</button>
      <button data-tab="journal">Journal</button>
      <button data-tab="scorecard">Scorecard</button>
      <button data-tab="edge">Edge</button>
    </nav>

    <section class="tabpane active" id="tab-nowboard">
      <h2>BUY NOW / SELL NOW — all desks</h2>
      <p class="lede">Live option BUY NOW / SELL NOW across <strong>Gold Setup</strong> (1–2/day · MAX/HIGH/SOLID · gold/amber · GO HUGE sizing), 0DTE, weeklies, swing, <strong>Lottery</strong>, <strong>Lottery v2</strong> (log only), <strong>RIP/META</strong>, <strong>Patterns</strong> (double bottom/top · golden triangle), <strong>Levels</strong>, ML6, Challenge, and 0DTE $1K IN/OUT. <strong>[KOTEGAWA]</strong> and <strong>[MILLION]</strong> paper BUY/SELL fills stay on this board for the day. Lottery, Lottery v2, RIP/META, and Patterns each keep their own heading below even when empty. Hist win ≥80% (n≥5) gates Options BUY NOW. Same losing OCC stays blocked; mega names can still BUY when tape is ripping (see RIP tab). SETUP rows are quality tape without a contract yet — not a buy.</p>
      <h2>Paper desks · Kotegawa &amp; Million <em style="font-size:.8rem">· Webull paper fills (earlier simulated history archived on each tile)</em></h2>
      <div class="paper-desk-grid" id="paperDeskCards"></div>
      <details id="paperLogOnly" hidden>
        <summary>Log-only · not alerts</summary>
        <div id="paperLogOnlyBody"></div>
      </details>
      <div class="metric-row" id="nowBoardMetrics"></div>
      <p class="lede" id="nowBoardNote" style="margin-top:0;font-size:.76rem"></p>
      <div id="nowBoardPinned"></div>
      <h2>BUY NOW</h2>
      <div id="nowBoardBuy" class="empty">—</div>
      <h2>SELL NOW</h2>
      <div id="nowBoardSell" class="empty">—</div>
      <h2>WAIT — chain on board, hist gate blocked</h2>
      <div id="nowBoardWait" class="empty">—</div>
      <h2>SETUP — hist-eligible quality, no option ticket yet</h2>
      <p class="lede" style="margin-top:0;font-size:.76rem">These underlyings cleared quality + hist win. They are <strong>not</strong> BUY NOW until a call/put contract is on the snapshot.</p>
      <div id="nowBoardSetup" class="empty">—</div>
      <div class="panel">
        <h2>All rows</h2>
        <div id="nowBoardTable" class="empty">—</div>
      </div>
    </section>

    <section class="tabpane" id="tab-overview">
      <h2>Paper desks · Kotegawa &amp; Million <em style="font-size:.8rem">· Webull paper fills (earlier simulated history archived on each tile)</em></h2>
      <div class="paper-desk-grid" id="paperDeskCardsOverview"></div>
      <div class="metric-row" id="perfCards"></div>
      <p class="lede" id="insightSummary"></p>
      <p class="lede" id="winLegend" style="font-size:.78rem">
        <strong>Hist win</strong> = % of past quality signals where the underlying finished green over the horizon.
        <strong>n</strong> = sample size (how many of those signals). Small n (e.g. 1–5) means the % is fragile.
        <strong>Strike rate ≥1%</strong> = how often the underlying ripped ≥1% after the signal (better proxy for call payoff than plain win%).
        <strong>BUY NOW gate</strong>: only symbols with hist win ≥80% and n≥5 are promoted (see hist-win gate card).
      </p>
      <div class="metric-row" id="histWinGate"></div>
      <div class="panel" id="redFlagPanel">
        <h2>Red Flag — VolSignals 0DTE framework (proxy)</h2>
        <p class="lede" style="margin-top:0">Customer upside call-hedging / dealer short positioning + charm into the close can cap rallies. Blocks index 0DTE long calls when active.</p>
        <div id="redFlagBody" class="empty">Loading Red Flag…</div>
      </div>
      <div class="panel" id="freeDealerPanel">
        <h2>Free dealer / vol cockpit</h2>
        <p class="lede" style="margin-top:0">Keyless feeds: CBOE SPX GEX, SqueezeMetrics DIX/GEX, VIX term (VIX1D/VIX3M/VVIX/SKEW). Delayed / modeled — not VS3D.</p>
        <div id="freeDealerBody" class="empty">Loading free feeds…</div>
      </div>
      <h2>Top action cards</h2>
      <div class="cards" id="overviewCards"></div>
      <div class="panel">
        <h2>Lottery desk — BUY / SELL now</h2>
        <p class="lede" style="margin-top:0">Convex 0DTE/1DTE tickets gated by tape, liquidity, session timing, and multi-algo quality — not a blind list.</p>
        <div id="explosiveMini" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Live board (options)</h2>
        <p class="lede" id="exitCriteriaNote" style="margin-top:0;font-size:.76rem">
          SELL NOW fires only after a paper ENTRY. Every BUY/WAIT shows an EXIT plan (TP / SL / 15:45 ET clock).
        </p>
        <div id="boardMini" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Dark pool (FINRA ATS) — also on Echo Desk</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">Official weekly ATS volume from FINRA OTC Transparency (~2 week delay). Open <strong>Echo Desk → Darkpool</strong> for venues + levels.</p>
        <div id="darkpoolMini" class="empty">—</div>
      </div>
    </section>

    <section class="tabpane" id="tab-odte">
      <h2>0DTE — same-day / next-session algos</h2>
      <p class="lede">Gap-and-go, breakout, volume thrust, VIX regime. Win% = next session green after quality signal. Strike rate = ≥1% / ≥2% underlying rip rate.
        Paper <strong>BUY NOW / SELL NOW</strong> fills update cash, equity, and P&amp;L on each ENTRY / EXIT.</p>
      <p class="lede" style="font-size:.76rem;margin-top:.35rem">
        <strong>How 0DTE score is calculated:</strong> weighted average (0–100) of algos —
        gap &amp; go / breakout (1.5), volume thrust (1.4), relative strength + VIX (1.2), squeeze (1.1),
        MACD (1.0), RSI (0.9), EMA stack (0.8). A <em>confirm</em> = bullish algo with score ≥65.
        <strong>Quality</strong> (needed for gated BUY NOW) = ensemble ≥72 <em>and</em> ≥3 confirms on 0DTE;
        weeklies use a soft floor (65) so COST-class grinders can clear. Live desk no longer marks scan asks as stale.
        Soft scores ~55–71 can still appear on the chase / convex lane as <em>BUY — bit risky</em>.
      </p>
      <div class="panel" id="redFlagOdtePanel"><div id="redFlagOdte" class="empty">—</div></div>
      <div class="cards" id="cards0dte"></div>
      <div class="panel"><div id="table0dte" class="empty"></div></div>
      <div class="panel">
        <h2>0DTE paper journal — ENTRY / EXIT / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Auto fills from BUY NOW → SELL NOW. Cash before→after and realized P&amp;L on every flip (full ledger on Journal tab).
        </p>
        <div id="odteJournal" class="empty">No 0DTE journal fills yet.</div>
      </div>
      <div class="panel">
        <h2>Recommendation log — 0DTE entry / exit / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          P&amp;L from BUY NOW ask → SELL NOW bid (1 contract). Same logger as Journal, filtered to 0DTE.
        </p>
        <div class="metric-row" id="odteRecLogMetrics"></div>
        <div id="odteRecLog" class="empty">—</div>
      </div>
    </section>

    <section class="tabpane" id="tab-odte1k">
      <h2>0DTE $1K Challenge — IN / OUT · Green Friday ORB15 puts</h2>
      <p class="lede">
        Separate from the swing <strong>$1k→$100k</strong> path. Paper sleeve starts at <strong>$1,000</strong>,
        sizes ~<strong>$850</strong> (~85%), max <strong>2 trades/day</strong>.
        Full focus sleeve: <strong>SPY · QQQ · IWM · TSLA · NVDA · NBIS · AAPL · SLV · SPCX · NOW</strong> + the rest of the focus list.
        Playbook: Green Friday + <strong>break/hold ORB15 Low</strong> (or retest) →
        <strong>IN · BUY PUT</strong> · manage → <strong>OUT · SELL PUT</strong>
        (reclaim / +80% / −45% / 15:45 flatten). Enable alerts for browser BUY/SELL toasts.
      </p>
      <div class="metric-row" id="odte1kMetrics"></div>
      <div class="cards" id="odte1kPrimary"></div>
      <div class="panel">
        <h2>ORB15 levels (09:30–09:45 ET)</h2>
        <div id="odte1kOrb" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>IN · BUY PUT / OUT · SELL PUT / WATCH</h2>
        <div id="odte1kActions" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Sleeve book — cash · equity · 2× progress</h2>
        <div id="odte1kBook" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Backtest — ORB15 put proxy (win rate)</h2>
        <div class="metric-row" id="odte1kBtMetrics"></div>
        <div id="odte1kBacktest" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Recommendation log — IN / OUT / P&amp;L</h2>
        <div class="metric-row" id="odte1kRecLogMetrics"></div>
        <div id="odte1kRecLog" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Playbook rules</h2>
        <div id="odte1kRules" class="empty">—</div>
      </div>
      <p class="lede" id="odte1kDisclaimer" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-powerhour">
      <h2>Power Hour — LONG / SHORT · 15m VWAP</h2>
      <p class="lede">
        Prep <strong>14:30</strong> · Power hour <strong>15:00–16:00 ET</strong>.
        Named playbooks: <strong>NU · NVDA · CAPR · ETON · HTFL · GOOGL · NXPI</strong> (+ <strong>TSLA</strong> and the full focus sleeve).
        Each row shows whether to go <strong>LONG or SHORT</strong>, the 15-minute trigger, and the risk line / stop.
      </p>
      <p class="lede" data-modeled-strategy="power_hour" style="font-size:.76rem"></p>
      <div class="metric-row" id="powerHourMetrics"></div>
      <div class="cards" id="powerHourPrimary"></div>
      <div class="panel">
        <h2>Named playbooks — trigger · risk</h2>
        <div id="powerHourSpecial" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>LONG now</h2>
        <div id="powerHourLong" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>SHORT now</h2>
        <div id="powerHourShort" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>WATCH / WAIT — full sleeve</h2>
        <div id="powerHourWatch" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Rules</h2>
        <div id="powerHourRules" class="empty">—</div>
      </div>
      <p class="lede" id="powerHourDisclaimer" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-explosive">
      <h2>Lottery desk — BUY THIS / SELL THIS now</h2>
      <p class="lede">
        Convexity scan finds cheap 0–1 DTE calls that can multi-bag on a +2–5% rip.
        The playbook then decides <strong>BUY NOW</strong> or <strong>SELL NOW</strong> using tape confirm, liquidity, premium band, anti-chase, session timing, and multi-algo underlying quality — same discipline desks use on parabolic 0DTE tickets.
      </p>
      <div class="metric-row" id="explosiveMetrics"></div>
      <div class="cards" id="lotteryPrimary"></div>
      <div class="panel">
        <h2>Discord-style lottery radar (SPY / QQQ wings)</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Separate lane for cheap near-money 0DTE calls (~$0.15–$2.50) like discretionary Discord alerts.
          <strong>RADAR HOT</strong> ≠ BUY NOW — no hist-win gate, no auto journal fill.
        </p>
        <div class="metric-row" id="radarMetrics"></div>
        <div id="radarHot" class="empty">No RADAR HOT wings yet.</div>
        <div class="status" style="margin:.75rem 0 .4rem">WATCH / COOL</div>
        <div id="radarWatch" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Chase / high-convexity — BUY bit risky</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Far-OTM or already-ripping 0DTE/1DTE calls the main desk skips (anti-chase + hist-win).
          <strong>BUY — BIT RISKY</strong> = discretionary / size small — <em>not</em> gated Options BUY NOW and not auto-journaled.
          Example pattern: MU far wing that 10× after the rip.
        </p>
        <div class="metric-row" id="chaseMetrics"></div>
        <div id="chaseBuyRisky" class="empty">No BUY — BIT RISKY tickets yet.</div>
        <div class="status" style="margin:.75rem 0 .4rem">WATCH CONVEX</div>
        <div id="chaseWatch" class="empty">—</div>
        <p class="lede" id="chaseScoreNote" style="font-size:.72rem;margin-top:.5rem"></p>
      </div>
      <div class="panel">
        <h2>BUY NOW lottery</h2>
        <div id="lotteryBuy" class="empty">No BUY NOW lottery yet — waiting for tape + convexity clears.</div>
      </div>
      <div class="panel">
        <h2>SELL NOW lottery</h2>
        <div id="lotterySell" class="empty">No open lottery exits.</div>
      </div>
      <div class="panel">
        <h2>WAIT / SKIP (gated — not actionable)</h2>
        <div id="lotteryWait" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Recommendation log — entry / exit / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Persistent history of lottery WAIT / BUY NOW / SELL NOW. WAIT shows the recommended ask while gated;
          P&amp;L (1ct) locks when BUY NOW ask → SELL NOW bid both fire.
        </p>
        <div class="metric-row" id="lotteryRecLogMetrics"></div>
        <div id="lotteryRecLog" class="empty">—</div>
      </div>
      <div class="panel" id="lotteryV2Panel">
        <h2>Lottery v2 — LOG ONLY</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Direction of the break: puts below ORB15 and VWAP, calls above both.
          Asks $0.05–$0.40, 0–1 DTE, $25–$50 a ticket, max 3 a day.
          <strong>LOG ONLY</strong> — not a BUY NOW and not sent to Webull.
        </p>
        <p class="lede" data-modeled-strategy="lottery_v2" style="font-size:.76rem"></p>
        <div class="metric-row" id="lotteryV2Metrics"></div>
        <div id="lotteryV2Tickets" class="empty">No lottery v2 tickets this snapshot.</div>
        <div class="status" style="margin:.75rem 0 .4rem">SKIP / no tape</div>
        <div id="lotteryV2Skip" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Convexity candidates (raw scan)</h2>
        <div id="explosiveTable" class="empty">Run a scan to populate explosive tickets.</div>
      </div>
    </section>

    <section class="tabpane" id="tab-rip">
      <h2>RIP / CONTINUATION — META-class megas</h2>
      <p class="lede">
        Liquid megas (<strong>META · GOOGL · AMD · BABA · NVDA · TSLA · …</strong>) when session is ripping and tape confirms.
        Built for the META melt-up pattern: prior loss cooldown is <strong>waived on this lane</strong> when the name is +≥1% with a bounce —
        but the <strong>same losing OCC contract stays blocked</strong>. Not hist-gated; size smaller than Options BUY NOW.
      </p>
      <div class="metric-row" id="ripMetrics"></div>
      <div class="cards" id="ripPrimary"></div>
      <div class="panel">
        <h2>BUY RIP</h2>
        <div id="ripBuy" class="empty">No BUY RIP yet — need mega + session rip + bounce.</div>
      </div>
      <div class="panel">
        <h2>WATCH RIP</h2>
        <div id="ripWatch" class="empty">—</div>
      </div>
      <p class="lede" id="ripRules" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-patterns">
      <h2>CHART PATTERNS — double bottom / top · golden triangle</h2>
      <p class="lede">
        Daily OHLC pattern scan on liquid stocks:
        <strong>double bottom</strong> / <strong>double top</strong>,
        <strong>ascending (golden) triangle</strong>, descending triangle, symmetrical triangle.
        <strong>BUY</strong> on bullish neckline/resist break · <strong>SHORT</strong> on bearish support break ·
        <strong>WATCH</strong> while forming. Board-only Patterns desk (not hist-gated Options BUY NOW).
      </p>
      <p class="lede" data-modeled-strategy="patterns" style="font-size:.76rem"></p>
      <div class="metric-row" id="patternMetrics"></div>
      <div class="cards" id="patternPrimary"></div>
      <div class="panel">
        <h2>BUY PATTERN</h2>
        <div id="patternBuy" class="empty">No BUY PATTERN — waiting for double bottom / golden triangle breakout.</div>
      </div>
      <div class="panel">
        <h2>SHORT PATTERN</h2>
        <div id="patternShort" class="empty">No SHORT PATTERN — waiting for double top / descending triangle breakdown.</div>
      </div>
      <div class="panel">
        <h2>WATCH / COOL</h2>
        <div id="patternWatch" class="empty">—</div>
      </div>
      <p class="lede" id="patternRules" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-beauty">
      <h2>BEAUTY / MONTHLY — AMD · META · MU · SNDK class</h2>
      <p class="lede">
        Sep 2026 lesson: <strong>AMD ~+34%</strong>, <strong>META ~+28%</strong>, <strong>MU ~+12%</strong>, <strong>SNDK ~+15%</strong> month-to-date
        (low→high up to <strong>+40%</strong>). 0DTE/short weeklies missed the multi-bag — this lane prefers
        <strong>~18–45 DTE (~1 month out)</strong> near-ATM calls on liquid mega/semi trends. Target bank <strong>3–5×</strong> premium.
      </p>
      <p class="lede" data-modeled-strategy="beauty" style="font-size:.76rem"></p>
      <div class="metric-row" id="beautyMetrics"></div>
      <p class="lede" id="beautyPace" style="margin-top:0;font-size:.76rem"></p>
      <div class="cards" id="beautyPrimary"></div>
      <div class="panel">
        <h2>BUY BEAUTY</h2>
        <div id="beautyBuy" class="empty">No BUY BEAUTY yet — need monthly DTE ticket on a trending mega/semi.</div>
      </div>
      <div class="panel">
        <h2>WATCH BEAUTY</h2>
        <div id="beautyWatch" class="empty">—</div>
      </div>
      <p class="lede" id="beautyRules" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-weekly">
      <h2>1 Week — swinglet / weekly calls</h2>
      <p class="lede">EMA stack, MACD, RS, pullback entries. Win% ≈ 5-session forward return.</p>
      <div class="cards" id="cardsWeekly"></div>
      <div class="panel"><div id="tableWeekly" class="empty"></div></div>
      <div class="panel">
        <h2>Recommendation log — weekly entry / exit / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Weekly BUY NOW → SELL NOW history with estimated P&amp;L (1 contract).
        </p>
        <div class="metric-row" id="weeklyRecLogMetrics"></div>
        <div id="weeklyRecLog" class="empty">—</div>
      </div>
    </section>

    <section class="tabpane" id="tab-swing">
      <h2>Swing — 1 to 3 months</h2>
      <p class="lede">Stage analysis, trend structure, medium RS, dip buys. Win% / strike rate ≈ 21-session (~1 month) and 42-session (~2mo) forward returns.
        Near-term earnings (today / this week / next week) shared with the challenge desk below.</p>
      <p class="lede" data-modeled-strategy="swing" style="font-size:.76rem"></p>
      <div class="cards" id="cardsSwing"></div>
      <div class="panel">
        <h2>Earnings near you — today / this week / next week</h2>
        <div id="swingEarningsWatch" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Recommendation log — swing entry / exit / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Swing BUY NOW → SELL NOW history with estimated P&amp;L (1 contract).
        </p>
        <div class="metric-row" id="swingRecLogMetrics"></div>
        <div id="swingRecLog" class="empty">—</div>
      </div>
    </section>


    <section class="tabpane" id="tab-retestastro">
      <h2>Retest + Astro <em style="font-size:.8rem">· alert only</em></h2>
      <p class="lede">Weekdays <strong>2:45 PM CT</strong> Telegram alert for SPY double-bottom (DB) and loose retest (F2) swing setups. Uses the live quote as a provisional close. <strong>Never places orders.</strong> Suggested size caps are text only.</p>
      <div class="metric-row" id="retestAstroMetrics"></div>
      <div class="panel" id="retestAstroLatest">
        <h2>Latest evaluation</h2>
        <div id="retestAstroLatestBody" class="empty">Waiting for the next 2:45 PM CT scan.</div>
      </div>
      <div class="panel">
        <h2>Recent log / signal history</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">From <span class="mono">outputs/retest_astro_log.jsonl</span>. Dry-run checks never send Telegram and never write cooldown state as a live alert.</p>
        <div id="retestAstroHistory" class="empty">No retest scans logged yet.</div>
      </div>
      <p class="lede" style="font-size:.76rem">
        <button type="button" id="btnRetestAstroCheck">Dry-run check</button>
        <span id="retestAstroCheckNote" class="loading" style="display:none;margin-left:.5rem"></span>
      </p>
    </section>

    <section class="tabpane" id="tab-spxtrapeqh">
      <h2>SPX Trap + EQH <em style="font-size:.8rem">· ALERT-ONLY</em></h2>
      <p class="lede">Quick SPX call-scalp research: failed breakdown trap, first higher low, and untaken 1-minute equal-highs liquidity. Scans every few minutes during regular hours on trading days. Telegram alerts are labeled <strong>ALERT-ONLY / research</strong>. <strong>Never places orders.</strong> SPX stays alert-only.</p>
      <p class="lede" style="font-size:.78rem">A 5-minute-bar backtest over Dec 2024 to Dec 2026 showed no edge over random entries, but that test could not see 1-minute equal highs, so the strategy is unproven and alert-only.</p>
      <p class="lede" style="font-size:.76rem">Session POC / volume-profile reclaim is not an entry trigger.</p>
      <div class="metric-row" id="spxTrapEqhMetrics"></div>
      <div class="panel" id="spxTrapEqhLatest">
        <h2>Today’s status</h2>
        <div id="spxTrapEqhLatestBody" class="empty">Waiting for the next regular-hours scan.</div>
      </div>
      <div class="panel">
        <h2>EQH levels overhead</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">Untaken equal highs are the liquidity target. Taken pools stay listed so the day’s map is visible after the spike.</p>
        <div id="spxTrapEqhLevels" class="empty">No equal-highs mapped yet.</div>
      </div>
      <div class="panel">
        <h2>Alerts and outcomes today</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">From <span class="mono">outputs/spx_trap_eqh_log.jsonl</span>. Outcomes are target hit, stopped, or 60-minute time exit. Dry-run checks never send Telegram.</p>
        <div id="spxTrapEqhHistory" class="empty">No SPX Trap + EQH alerts logged yet.</div>
      </div>
      <p class="lede" style="font-size:.76rem">
        <button type="button" id="btnSpxTrapEqhCheck">Dry-run check</button>
        <span id="spxTrapEqhCheckNote" class="loading" style="display:none;margin-left:.5rem"></span>
      </p>
    </section>

    <section class="tabpane" id="tab-gradedpath">
      <h2>Graded Path <em style="font-size:.8rem">· ALERT-ONLY / paper</em></h2>
      <p class="lede">0DTE SPX, SPY, and QQQ, calls and puts. Graded A / B+ / B setups with a main contract, a cheaper further-OTM contract, two underlying targets, and a 5-minute-close invalidation. <strong>Never places live orders.</strong></p>
      <p class="lede" id="gradedPathVerdict" style="font-size:.78rem">Backtest verdict loads with the board. Alert-only / paper.</p>
      <div class="metric-row" id="gradedPathMetrics"></div>
      <div class="panel" id="gradedPathLatest">
        <h2>Today’s cards</h2>
        <div id="gradedPathLatestBody" class="empty">Waiting for the next regular-hours scan.</div>
      </div>
      <div class="panel">
        <h2>$1,000 paper challenge</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">Auto-books Grade A and B+ only. One open slot, two trades a day, one contract, at most 25% of equity. Grade B stays an alert.</p>
        <div id="gradedPathChallenge" class="empty">Challenge starts at $1,000 paper.</div>
      </div>
      <div class="panel">
        <h2>Paper ledger</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">Tracked paper marks. Not live fills. Option prices are a live quote when available, otherwise the labeled Black-Scholes model.</p>
        <div id="gradedPathLedger" class="empty">No paper rows yet.</div>
      </div>
      <p class="lede" style="font-size:.76rem">
        <button type="button" id="btnGradedPathCheck">Dry-run check</button>
        <span id="gradedPathCheckNote" class="loading" style="display:none;margin-left:.5rem"></span>
      </p>
    </section>

    <section class="tabpane" id="tab-ml6">
      <h2>ML6 — earnings-catalyst neocloud / AI infra</h2>
      <p class="lede" id="ml6Purpose">
        Beaten-down AI / neocloud / data-center earnings upside (NBIS/CRWV style).
        <strong>Not</strong> the 0DTE technical ensemble. Do <strong>not</strong> auto BUY on the report alone —
        prefer WAIT until confirmed reaction (open/hold above key level, or AH high/VWAP acceptance).
      </p>
      <p class="lede" data-modeled-strategy="ml6" style="font-size:.76rem"></p>
      <div class="panel" id="ml6BottomLine" style="margin-bottom:1rem">
        <h2>Bottom-line rules</h2>
        <div id="ml6Rules" class="empty">Loading ML6 rules…</div>
      </div>
      <div class="metric-row" id="ml6Metrics"></div>
      <div class="cards" id="ml6Primary"></div>
      <div class="panel">
        <h2>BUY NOW — ML6 automation</h2>
        <p class="lede" style="margin-top:0">Reaction-gated only. Paper journal auto-enters when enabled (weekly/swing calls).</p>
        <div id="ml6Buy" class="empty">No ML6 BUY NOW — waiting for post-print acceptance.</div>
      </div>
      <div class="panel">
        <h2>SELL NOW — ML6 automation</h2>
        <div id="ml6Sell" class="empty">No open ML6 exits.</div>
      </div>
      <div class="panel">
        <h2>WAIT / WATCH (gated)</h2>
        <div id="ml6Wait" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>ML6 board</h2>
        <div id="ml6Board" class="empty">Run Scan ML6 to populate.</div>
      </div>
    </section>

    <section class="tabpane" id="tab-challenge">
      <h2>$1,000 → $100,000 challenge</h2>
      <p class="lede">
        Goal: <strong>$1k → $100k by Oct 31, 2026</strong> via quality hist flips + <strong>same-day index sniper</strong>
        (SPY/QQQ/IWM). Paper sleeve starts at <strong>$1,000 real cash</strong>.
        After <strong>3 consecutive losses</strong> auto-enter pauses, then resumes in <strong>quality-only</strong>
        (perfect/elite hist, snipers blocked) so the sleeve cannot freeze near $900 for days.
        Status: <strong>ENTRY · HOLD · EXIT</strong>. After each Paper ENTER/EXIT the sleeve
        <strong>cash &amp; equity balance</strong> updates so you know where you are.
        <em>Hist 100% ≠ guaranteed future wins — options can go to zero.</em>
      </p>
      <div id="challengePauseBanner" class="empty" style="display:none;margin:0 0 .85rem;padding:.75rem 1rem;border-radius:.75rem;border:1px solid rgba(224,179,90,.45);background:linear-gradient(105deg,rgba(224,179,90,.16),rgba(18,28,24,.55))"></div>
      <div class="metric-row" id="challengeMetrics"></div>
      <div class="cards" id="challengePrimary"></div>
      <div class="panel">
        <h2>Earnings near you — today / this week / next week (+ DRAM sleeve)</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Scans hist-eligible names plus DRAM/memory (DRAM, MU, WDC, STX, AMAT…) and focus list.
          Pre-print → WAIT on sprint desk; post-print → prefer continuation.
        </p>
        <div id="challengeEarningsWatch" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Challenge update — ENTRY / HOLD / EXIT</h2>
        <div id="challengeStatus" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Open sleeve &amp; closed flips</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Paper sleeve updates on <strong>Paper ENTER / EXIT</strong>. Each open flip shows strike, expiry,
          target profit %, strike-rates, and exact EXIT rules.
        </p>
        <div id="challengeBook" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>When to ENTER / EXIT</h2>
        <div id="challengePlan" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Compounding path &amp; hold periods</h2>
        <div id="challengePath" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Recommended tickets — side · strike · expiry · hold · status</h2>
        <div id="challengeTickets" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Recommendation log — entry / exit / P&amp;L</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Keeps challenge ENTRY / EXIT history even when a name drops off today’s ticket list.
          P&amp;L (1ct) = EXIT bid − ENTRY ask × 100 when both prices were on the pulse.
        </p>
        <div class="metric-row" id="challengeRecLogMetrics"></div>
        <div id="challengeRecLog" class="empty">—</div>
      </div>
      <p class="lede" id="challengeDisclaimer" style="font-size:.72rem"></p>
    </section>

    <section class="tabpane" id="tab-echo">
      <h2>ZeroLoss Flow — unusual options + GEX + dark pool</h2>
      <p class="lede">
        Tier-1 flow proxy: vol/OI delta vs prior refresh, ranked leaders, and BUY gates (calls need bullish flow / puts bearish).
        Built from Yahoo chain snapshots + <a href="https://www.finra.org/filing-reporting/otc-transparency" target="_blank" rel="noopener" style="color:var(--accent)">FINRA OTC Transparency</a>
        — not OPRA time &amp; sales. Inspired by flow desks like Bullflow; not affiliated.
      </p>
      <div class="metric-row" id="echoMetrics"></div>
      <div class="panel">
        <h2>Flow leaders — top tickers (proxy)</h2>
        <p class="lede" style="margin:0;font-size:.76rem">Ranked by net flow score + premium. Journal auto-enter requires symbol here with matching sentiment when flow gate is on.</p>
        <div id="flowLeaders" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>UW expiry — greek + flow</h2>
        <p class="lede" style="margin:0;font-size:.76rem">
          Unusual Whales <code>greek-exposure/expiry</code> + <code>flow-per-expiry</code> (focus names). Optional contract <code>intraday</code> when configured.
        </p>
        <div id="uwExpiryDesk" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Cortex briefing</h2>
        <p class="lede" id="echoCortex" style="margin:0">—</p>
      </div>
      <div class="echo-grid" style="margin-top:1rem">
        <div class="panel" style="margin:0">
          <h2>Unusual options flow</h2>
          <p class="lede" style="margin-top:0;font-size:.76rem">
            Golden / Unusual / Aggressive from premium, volume, and vol/OI — filter like a flow tape.
          </p>
          <div class="playbook" id="flowFilters" style="margin:.35rem 0 .55rem;flex-wrap:wrap">
            <button type="button" class="tag active" data-flow="all">All</button>
            <button type="button" class="tag" data-flow="golden">Golden</button>
            <button type="button" class="tag" data-flow="unusual">Unusual</button>
            <button type="button" class="tag" data-flow="calls">Calls</button>
            <button type="button" class="tag" data-flow="puts">Puts</button>
            <button type="button" class="tag" data-flow="vol_gt_oi">Vol&gt;OI</button>
            <button type="button" class="tag" data-flow="earnings">Earnings</button>
          </div>
          <div id="echoFlow" class="empty">—</div>
        </div>
        <div class="panel" style="margin:0">
          <h2>DealerEdge (GEX)</h2>
          <p class="lede" style="margin-top:0;font-size:.76rem">Call/put walls, flip, HVL from OI + BS gamma proxy.</p>
          <div id="echoGex" class="empty">—</div>
        </div>
      </div>
      <div class="panel">
        <h2>Dark pool (FINRA ATS)</h2>
        <div id="echoDark" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>AlgoEdge channels</h2>
        <div id="echoAlgo" class="empty">—</div>
      </div>
      <div class="echo-grid">
        <div class="panel" style="margin:0">
          <h2>Pulse — tape + levels</h2>
          <div id="echoPulse" class="empty">—</div>
        </div>
        <div class="panel" style="margin:0">
          <h2>Mirror — paper copy desk</h2>
          <div id="echoMirror" class="empty">—</div>
        </div>
      </div>
      <p class="lede" id="echoDisclaimer" style="font-size:.72rem;margin-top:1rem"></p>
    </section>

    <section class="tabpane" id="tab-screener">
      <h2>Market screener</h2>
      <p class="lede">
        Liquid optionable universe (~200 names) — <strong>not</strong> the full US market (Yahoo rate limits).
        Sort by <strong>earnings</strong>, <strong>volume</strong>, or <strong>score</strong>.
        Earnings cache warms across refreshes until coverage is complete.
        Use <strong>Scan liquid</strong> to refresh scores/hist.
      </p>
      <div class="metric-row" id="marketMetrics"></div>
      <div class="playbook" id="screenerSort" style="margin:.4rem 0 .6rem">
        <button type="button" class="tag active" data-sort="earnings">Earnings</button>
        <button type="button" class="tag" data-sort="volume">Volume</button>
        <button type="button" class="tag" data-sort="score">Score</button>
      </div>
      <div id="screener" class="empty">Loading market board…</div>
    </section>

    <section class="tabpane" id="tab-pnl">
      <h2>Profit &amp; Loss dashboard</h2>
      <p class="lede">
        Daily realized P&amp;L across every sleeve the desk <strong>recommended and auto-took</strong>
        (paper journal · challenge · 0DTE $1K · lottery · ML6 · RIP). Exit day in America/Chicago.
        Each trade shows category, entry/exit premium, and entry/exit time (CST).
      </p>
      <div class="metric-row" id="pnlMetrics"></div>
      <div class="panel">
        <h2>Daily P&amp;L</h2>
        <div id="pnlByDay" class="empty">No closed auto-takes yet.</div>
      </div>
      <div class="panel">
        <h2>By category</h2>
        <div id="pnlByCategory" class="empty">—</div>
      </div>
      <div class="panel">
        <h2>Closed trades — entry / exit</h2>
        <div id="pnlClosed" class="empty">No closed trades yet.</div>
      </div>
      <div class="panel">
        <h2>Open positions</h2>
        <div id="pnlOpen" class="empty">No open positions.</div>
      </div>
      <div class="panel">
        <h2>Recommended but not auto-taken</h2>
        <p class="lede" style="margin-top:0;font-size:.74rem">
          Signal-log pulses that never filled a paper sleeve. Patterns, Beauty, Swing, ML6, Power Hour, Lottery v2, Levels, and Chase are modeled on the Journal tab and are not added to these totals.
        </p>
        <div id="pnlRecommended" class="empty">—</div>
      </div>
    </section>

    <section class="tabpane" id="tab-journal">
      <h2>Journal &amp; insights</h2>
      <p class="lede">
        0DTE / weekly <strong>BUY NOW → SELL NOW</strong> paper fills. After each ENTRY / EXIT the sleeve
        <strong>cash &amp; equity balance</strong> and <strong>P&amp;L %</strong> update — same discipline as the challenge desk.
      </p>
      <div class="panel">
        <h2>Paper journal (auto BUY/SELL NOW fills)</h2>
        <div id="journal" class="empty">No journal trades yet.</div>
      </div>
      <div class="panel">
        <h2>Balance after ENTRY / EXIT (CST)</h2>
        <div id="journalBalanceLog" class="empty">No ENTRY/EXIT yet — balance updates after BUY NOW / SELL NOW fills.</div>
      </div>
      <div class="panel">
        <h2>Modeled strategy record</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Patterns, Beauty 1mo, Swing 1–3M, ML6 Neocloud, Power Hour, Lottery v2, Levels, and Chase.
          <strong>Modeled</strong> marks from each desk's own exit plan. Not Webull paper fills, and not added
          to the paper-journal cash, win rate, or P&amp;L above. ML6 fills the auto journal already took stay in that book.
        </p>
        <div id="strategyRecord" class="empty">No modeled strategy rows yet.</div>
      </div>
      <div class="panel">
        <h2>Webull auto-trade bridge</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Routes Gold Setup cards rendered <strong>gold</strong> (MAX and HIGH). Golden unusual-flow stays on the board.
          Everything else stays on the board and is not sent. Dry-run by default.
          Paper mode uses Webull's sandbox host <code>api.sandbox.webull.com</code>.
          Set sandbox <code>WEBULL_APP_KEY</code> / <code>WEBULL_APP_SECRET</code> / <code>WEBULL_ACCOUNT_ID</code>
          and <code>WEBULL_PAPER_SUBMIT=1</code> to submit to that paper account.
        </p>
        <div class="toolbar" style="margin:.4rem 0">
          <button type="button" class="primary" id="btnWebullSync">Sync → Webull (dry-run / live)</button>
          <a class="pill" id="webullHelp" href="https://developer.webull.com/apis/docs/sdk.md" target="_blank" rel="noopener">OpenAPI docs</a>
        </div>
        <div class="metric-row" id="webullMetrics"></div>
        <div id="webullHowTo" class="lede" style="font-size:.74rem;margin:.35rem 0 .55rem"></div>
        <h3 style="margin:.6rem 0 .35rem;font-size:.9rem">BUY / SELL order history</h3>
        <div id="webullOrders" class="empty">No Webull orders staged yet.</div>
        <h3 style="margin:.6rem 0 .35rem;font-size:.9rem">Exit health &amp; order latency (paper, last 7 days)</h3>
        <div id="exitHealth" class="empty">No exit health yet.</div>
        <p class="lede" id="webullDisclaimer" style="font-size:.72rem;margin-top:.5rem"></p>
      </div>
      <div class="panel">
        <h2>Recommendation logger — all sections</h2>
        <p class="lede" style="margin-top:0;font-size:.76rem">
          Cross-desk <strong>signal history</strong> (lottery · challenge · 0DTE · weekly · swing) —
          not the same as the <strong>paper journal</strong> above.
          <strong>Paper journal realized P&amp;L</strong> is your actual auto-fill portfolio; the signal log
          tracks every BUY/SELL pulse hypothetically (1 contract) and can look much worse if stale exit bids were logged.
          Clock flatten without a live mark is a <em>lapse</em> (not a win/loss).
        </p>
        <div class="metric-row" id="recLogMetrics"></div>
        <div id="recLogAll" class="empty">—</div>
      </div>
    </section>
    <section class="tabpane" id="tab-spx">
      <h2>SPX 0DTE strategy selector</h2>
      <p class="lede" id="spxLede">Levels, volatility regime, and paper structures. Nothing here is routed to Webull.</p>
      <div id="spxStrategy" class="empty">Waiting for the chain…</div>
    </section>
    <!--SCORECARD_SECTION-->
    <!--EDGE_SECTION-->

    <footer>
      Quality gates require score + multiple confirming algos before a signal counts — fewer trades, higher measured win rates.
      Win% is underlying direction, not option P&amp;L. Research only — not affiliated with Signa, Intellectia, or Trade Echo.
    </footer>
  </div>
  <script>
/*SURE_WINNER_CARD_JS*/
    let DATA = {};
    const fmt = (n, d=2) => (n==null || Number.isNaN(Number(n))) ? "—" : Number(n).toFixed(d);
    const pctClass = (n) => (n||0) >= 0 ? "up" : "down";
    /** Format ISO/UTC timestamps in US Central (CST/CDT). */
    function fmtCST(iso, withSeconds=false) {
      if (iso == null || iso === "") return "—";
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) {
        const s = String(iso);
        return s.length >= 16 ? s.slice(0, 16) : s;
      }
      const opts = {
        timeZone: "America/Chicago",
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        hour12: true,
        timeZoneName: "short",
      };
      if (withSeconds) opts.second = "2-digit";
      try {
        return new Intl.DateTimeFormat("en-US", opts).format(d);
      } catch (_) {
        return d.toISOString();
      }
    }
    /** Asked / entry / exit time for BUY·SELL NOW cards (CST). */
    function rowAskedAt(r) {
      if (!r) return "—";
      const cst = r.signaled_at_cst || r.entered_at_cst || r.exited_at_cst || r.recommended_at_cst;
      if (cst) return cst;
      return fmtCST(r.signaled_at || r.entered_at || r.recommended_at || r.exited_at || r.closed_at);
    }
    /** Attach open-position entry times onto matching desk rows (contract first). */
    /** Contracts closed in rec-log/journal — hide stale BUY NOW (not fresh re-enters). */
    function closedAtByContract() {
      const closedAt = {};
      const openOccs = new Set();
      const markClosed = (occ, ts) => {
        if (!occ || !ts) return;
        const prev = closedAt[occ];
        if (!prev || String(ts) > String(prev)) closedAt[occ] = String(ts);
      };
      const pushJournal = (t) => {
        if (!t) return;
        const occ = String(t.contract || "").toUpperCase();
        if (!occ) return;
        const st = String(t.status || "open").toLowerCase();
        if (st === "closed" || st === "lapsed") {
          markClosed(occ, t.exited_at || t.closed_at);
        } else {
          openOccs.add(occ);
        }
      };
      ((DATA.insights || {}).open_positions || []).forEach(pushJournal);
      ((DATA.insights || {}).closed_trades || []).forEach(pushJournal);
      ((DATA.daily_pnl || {}).open || []).forEach(pushJournal);
      ((DATA.daily_pnl || {}).closed || []).forEach(pushJournal);
      const markRec = (rows) => {
        (rows || []).forEach(r => {
          const occ = String((r && r.contract) || "").toUpperCase();
          if (!occ) return;
          const st = String((r && r.status) || "open").toLowerCase();
          if (st === "closed" || st === "lapsed") {
            markClosed(occ, r.closed_at || r.exited_at || r.last_recommended_at);
          } else if (st === "open") {
            openOccs.add(occ);
          }
        });
      };
      const rec = DATA.rec_log || {};
      markRec(rec.open_recs);
      markRec(rec.closed_recs);
      Object.values(rec.by_section || {}).forEach(sec => {
        if (!sec) return;
        markRec(sec.open_recs);
        markRec(sec.closed_recs);
      });
      return { closedAt, openOccs };
    }
    /** True when BUY row is leftover from before the OCC closed (not a fresh re-enter). */
    function isStaleSettledBuy(row, closedAt, openOccs) {
      if (!row) return false;
      const occ = String(row.contract || "").toUpperCase();
      if (!occ) return false;
      if (openOccs && openOccs.has(occ)) return false;
      const closed = closedAt && closedAt[occ];
      if (!closed) return false;
      const sig = row.signaled_at || row.recommended_at || row.entered_at || "";
      if (sig && String(sig) > String(closed)) return false;
      return true;
    }
    /** @deprecated kept name for tests — returns OCCs with a close and no open clone. */
    function settledBuyContractSet() {
      const { closedAt, openOccs } = closedAtByContract();
      const settled = new Set();
      Object.keys(closedAt || {}).forEach(c => {
        if (!openOccs.has(c)) settled.add(c);
      });
      return settled;
    }

    function openPositionTimeIndex() {
      const byOcc = {};
      const bySym = {};
      const push = (t) => {
        if (!t || !t.symbol) return;
        const st = String(t.status || "open").toLowerCase();
        if (st === "closed") return;
        const entered = t.entered_at || t.recommended_at;
        if (!entered) return;
        const row = {
          entered_at: entered,
          entered_at_cst: t.entered_at_cst || null,
        };
        const occ = String(t.contract || "");
        if (occ) byOcc[occ] = row;
        const key = String(t.symbol).toUpperCase() + "|" + String(t.right || "C").toUpperCase();
        if (!bySym[key]) bySym[key] = row;
      };
      const chBook = ((DATA.challenge || {}).book || {}).trades || [];
      chBook.forEach(push);
      ((DATA.insights || {}).open_positions || []).forEach(push);
      ((DATA.daily_pnl || {}).open || []).forEach(push);
      const jBook = ((DATA.ledger || {}).trades || []);
      jBook.forEach(push);
      return { byOcc, bySym };
    }
    function withOpenEntryTime(row, idx) {
      if (!row) return row;
      if (row.entered_at || row.entered_at_cst) return row;
      const occ = String(row.contract || "");
      const hit = (occ && idx.byOcc[occ])
        || idx.bySym[String(row.symbol || "").toUpperCase() + "|" + String(row.right || "C").toUpperCase()];
      if (!hit) return row;
      return Object.assign({}, row, {
        entered_at: hit.entered_at,
        entered_at_cst: hit.entered_at_cst,
      });
    }

      document.querySelectorAll("#tabs button").forEach(btn => {
      btn.onclick = () => {
        document.querySelectorAll("#tabs button").forEach(b => b.classList.remove("active"));
        document.querySelectorAll(".tabpane").forEach(p => p.classList.remove("active"));
        btn.classList.add("active");
        const pane = document.getElementById("tab-" + btn.dataset.tab);
        if (pane) pane.classList.add("active");
      };
    });
    const retestCheckBtn = document.getElementById("btnRetestAstroCheck");
    if (retestCheckBtn) retestCheckBtn.onclick = () => { runRetestAstroCheck(); };
    const spxTrapEqhCheckBtn = document.getElementById("btnSpxTrapEqhCheck");
    if (spxTrapEqhCheckBtn) spxTrapEqhCheckBtn.onclick = () => { runSpxTrapEqhCheck(); };
    const gradedPathCheckBtn = document.getElementById("btnGradedPathCheck");
    if (gradedPathCheckBtn) gradedPathCheckBtn.onclick = () => { runGradedPathCheck(); };

    function winLookup(symbol, hz) {
      const table = DATA.win_rates || {};
      const row = (table.symbols || {})[String(symbol||"").toUpperCase()] || {};
      let key = String(hz || "0dte").toLowerCase();
      // Alias challenge / UI labels onto win-rate buckets (1 month ≈ monthly / leap)
      if (key === "1w" || key === "week" || key === "1wk") key = "weekly";
      if (["1m","1mo","1-month","1_month","month","monthly","leap"].includes(key)) key = "monthly";
      if (key.includes("swing")) key = "swing";
      if (key.includes("week")) key = "weekly";
      let s = row[key] || {};
      // Older caches: monthly falls back to swing strike-rate
      if ((!s || s.hit_1pct == null) && key === "monthly") s = row.swing || s;
      if ((!s || s.hit_1pct == null) && key === "swing") s = row.monthly || s;
      return { pct: s.win_pct, n: s.trades || 0, hit1: s.hit_1pct, hit2: s.hit_2pct, hz: key };
    }

    function wallLookup(symbol) {
      const m = (DATA.walls_by_symbol || {})[String(symbol || "").toUpperCase()] || {};
      return m;
    }
    function spotLookup(symbol, row) {
      const r = row || {};
      const direct = r.spot ?? r.live_last ?? r.live_spot ?? r.entry_spot ?? r.last_price ?? r.entry;
      if (direct != null && direct !== "" && !Number.isNaN(Number(direct))) return Number(direct);
      const sym = String(symbol || r.symbol || "").toUpperCase();
      if (!sym) return null;
      const sc = (DATA.scores || []).find(s => String(s.symbol || "").toUpperCase() === sym);
      if (sc) {
        const v = sc.last_price ?? sc.entry;
        if (v != null && !Number.isNaN(Number(v))) return Number(v);
      }
      const q = ((DATA.watch || {}).quotes || {})[sym] || {};
      if (q.last != null && !Number.isNaN(Number(q.last))) return Number(q.last);
      // Challenge / market boards sometimes carry spot under aliases
      for (const bucket of ["entry", "hold", "exit", "tickets"]) {
        const rows = ((DATA.challenge || {})[bucket]) || [];
        const hit = rows.find(x => String(x.symbol || "").toUpperCase() === sym && x.spot != null);
        if (hit) return Number(hit.spot);
      }
      return null;
    }
    /** Spot (scan) + call/put walls + soft EXIT — always shown on recommend tiles. */
    function levelsMeta(t) {
      const row = t || {};
      const sym = String(row.symbol || "").toUpperCase();
      const walls = wallLookup(sym);
      const callW = row.call_wall ?? walls.call_wall;
      const putW = row.put_wall ?? walls.put_wall;
      let soft = row.soft_exit ?? walls.soft_exit;
      if (soft == null && callW != null && !Number.isNaN(Number(callW))) {
        soft = Number(callW) - Number(row.wall_buffer_usd ?? walls.wall_buffer_usd ?? 0.10);
      }
      const spot = spotLookup(sym, row) ?? row.spot;
      const support = row.support;
      const breakout = row.breakout;
      const tgts = Array.isArray(row.targets) ? row.targets.slice(0, 3) : [];
      const ta = (support != null || breakout != null)
        ? `<div>Support<strong class="down">${support==null?"—":"$"+fmt(support,2)}</strong></div>
          <div>Breakout<strong class="up">${breakout==null?"—":"$"+fmt(breakout,2)}</strong></div>
          <div>Targets<strong>${tgts.length?tgts.map(x=>"$"+fmt(x,2)).join(" → "):"—"}</strong></div>`
        : "";
      return `
          <div>Spot (scan)<strong>${spot==null?"—":"$"+fmt(spot,2)}</strong></div>
          <div title="Max call OI ≥ spot">Call wall<strong class="up">${callW==null?"—":fmt(callW,2)}</strong></div>
          <div title="Max put OI ≤ spot">Put wall<strong class="down">${putW==null?"—":fmt(putW,2)}</strong></div>
          <div title="Take profit on underlying before OI wall">Soft EXIT<strong class="up">${soft==null?"—":"$"+fmt(soft,2)}</strong></div>
          ${ta}`;
    }

    function allTickets() {
      const rec = DATA.rec_log || {};
      const out = [];
      const push = (rows) => { (rows || []).forEach(r => { if (r) out.push(r); }); };
      push(rec.open_recs); push(rec.closed_recs);
      const by = rec.by_section || {};
      Object.keys(by).forEach(k => { push(by[k].open_recs); push(by[k].closed_recs); });
      const ins = DATA.insights || {};
      (ins.open_trades || []).forEach(t => out.push({
        symbol: t.symbol, contract: t.contract, strike: t.strike, expiry: t.expiry,
        entry_price: t.entry_ask, exit_price: t.exit_bid, pnl_usd: t.pnl_usd,
        profit_pct: t.profit_pct, status: t.status || "open",
        headline: t.entry_reason, reason: t.exit_reason, section: "journal",
        recommended_at: t.entered_at, closed_at: t.exited_at, right: t.right,
      }));
      (ins.closed_trades || []).forEach(t => out.push({
        symbol: t.symbol, contract: t.contract, strike: t.strike, expiry: t.expiry,
        entry_price: t.entry_ask, exit_price: t.exit_bid, pnl_usd: t.pnl_usd,
        profit_pct: t.profit_pct, status: t.status || "closed",
        headline: t.entry_reason, reason: t.exit_reason, section: "journal",
        recommended_at: t.entered_at, closed_at: t.exited_at, right: t.right,
      }));
      return out;
    }

    function ticketFor(sym, contract) {
      const u = String(sym || "").toUpperCase();
      const c = String(contract || "");
      const rows = allTickets();
      let hit = c ? rows.find(r => String(r.symbol||"").toUpperCase()===u && String(r.contract||"")===c) : null;
      if (!hit) hit = rows.find(r => String(r.symbol||"").toUpperCase()===u);
      return hit || {};
    }

    function ticketLines(sym, row) {
      const t = ticketFor(sym, row && row.contract);
      const entry = t.entry_price ?? row?.ask ?? row?.entry_ask ?? row?.entry;
      const exitPx = t.exit_price ?? row?.bid ?? row?.exit_bid;
      const planIn = row?.enter_plan || t.headline || t.reason || (entry != null ? `BUY ask $${fmt(entry,2)}` : "No fill yet");
      const planOut = row?.exit_plan || t.reason || t.close_reason || "TP / SL / 15:45 ET clock — no live EXIT until an ENTRY exists";
      const pnl = t.pnl_usd;
      const pct = t.profit_pct;
      const st = t.status || (entry != null && exitPx == null ? "open" : (pnl != null ? "closed" : "unfilled"));
      return { entry, exitPx, planIn, planOut, pnl, pct, status: st, recommended_at: t.recommended_at || t.entered_at };
    }

    function ticketHtml(sym, row) {
      const t = ticketLines(sym, row || {});
      const w = winLookup(sym, row?.dte_bucket || row?.horizon || "0dte");
      const enterAt = row?.signaled_at_cst || fmtCST(row?.signaled_at || row?.recommended_at || t.recommended_at);
      const sr = w.hit1==null ? "—" : `${fmt(w.hit1,0)}% ≥1%` + (w.hit2==null?"":` / ${fmt(w.hit2,0)}% ≥2%`);
      const pnlTxt = t.pnl==null && t.pct==null ? "unfilled" : `${t.pct==null?"—":fmt(t.pct,1)+"%"}${t.pnl==null?"":" · $"+fmt(t.pnl,2)}`;
      return `<div class="ac-meta" style="margin-top:.4rem">
        <div>ENTER<strong>${t.entry==null?"—":"$"+fmt(t.entry,2)}</strong></div>
        <div>EXIT mark<strong>${t.exitPx==null?"—":"$"+fmt(t.exitPx,2)}</strong></div>
        <div>P&amp;L (1ct)<strong class="${t.pnl==null&&t.pct==null?"":pctClass(t.pct??t.pnl)}">${pnlTxt}</strong></div>
        <div>Status<strong>${t.status}</strong></div>
        <div>Strike rate<strong>${sr}</strong></div>
        <div>ENTER time (CST)<strong>${enterAt}</strong></div>
      </div>
      <p class="pc-why"><strong>ENTER:</strong> ${t.planIn}</p>
      <p class="pc-why"><strong>EXIT:</strong> ${t.planOut}</p>`;
    }

    const PINNED_DESKS = ["Lottery", "Lottery v2", "RIP/META", "Patterns"];
    // Customer-facing desk name. "Sure Winner" stays an internal identifier
    // (row.desk, NOW_DESK_ORDER keys); the page always shows "Gold Setup".
    function deskLabel(d) {
      const text = String(d == null ? "" : d);
      return /^\s*sure[\s_-]*winners?\s*$/i.test(text) ? "Gold Setup" : text;
    }
    const NOW_DESK_ORDER = ["Sure Winner", "[KOTEGAWA]", "[MILLION]", "0DTE", "1 Week", "Swing 1–3M", "Levels", "Lottery", "Lottery v2", "ML6", "Challenge", "0DTE $1K", "Options", "Beauty 1mo", "RIP/META", "Patterns"];

    function horizonDesk(row, fallback) {
      const b = String(row.dte_bucket || row.horizon || row.hold_style || row.style || "").toLowerCase();
      const dte = row.dte == null ? null : Number(row.dte);
      if (b.includes("0dte") || b === "0d") return "0DTE";
      if (b.includes("week") || b === "1w" || b === "1wk") return "1 Week";
      if (b.includes("month") || b.includes("leap") || b.includes("swing") || b === "1m") return "Swing 1–3M";
      if (dte != null && !Number.isNaN(dte)) {
        if (dte <= 1) return "0DTE";
        if (dte <= 10) return "1 Week";
        return "Swing 1–3M";
      }
      return fallback || "Options";
    }

    function collectNowBoard() {
      const buys = [];
      const sells = [];
      const waits = [];
      const setups = [];
      const logs = [];
      const seen = new Set();
      const openIdx = openPositionTimeIndex();
      const { closedAt, openOccs } = closedAtByContract();
      const add = (row, side, desk) => {
        if (!row || !row.symbol) return;
        if (side === "BUY" && !row.paper && isStaleSettledBuy(row, closedAt, openOccs)) return;
        row = withOpenEntryTime(row, openIdx);
        const key = [
          side,
          desk,
          String(row.symbol).toUpperCase(),
          row.contract || "",
          row.expiry || "",
          row.strike ?? "",
          row.right || "",
        ].join("|");
        if (seen.has(key)) return;
        seen.add(key);
        const item = Object.assign({}, row, { _desk: desk, _side: side });
        if (side === "BUY") buys.push(item);
        else if (side === "SELL") sells.push(item);
        else if (side === "WAIT") waits.push(item);
        else if (side === "LOG") logs.push(item);
        else setups.push(item);
      };
      const acts = DATA.actions || {};
      const sure = DATA.sure_winners || DATA.sure || {};
      (sure.winners || sure.buy_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "SURE_WINNER", sure_winner: true }), "BUY", "Sure Winner"));
      (acts.buy_now || []).forEach(r => add(r, "BUY", horizonDesk(r, "Options")));
      (acts.sell_now || []).forEach(r => add(r, "SELL", horizonDesk(r, "Options")));
      (acts.wait || []).slice(0, 16).forEach(r => add(r, "WAIT", horizonDesk(r, "Options")));
      const lot = DATA.lottery || {};
      (lot.buy_now || []).forEach(r => add(r, "BUY", "Lottery"));
      (lot.sell_now || []).forEach(r => add(r, "SELL", "Lottery"));
      (lot.wait || []).slice(0, 8).forEach(r => add(r, "WAIT", "Lottery"));
      (lot.skip || []).slice(0, 6).forEach(r => add(r, "WAIT", "Lottery"));
      const v2 = DATA.lottery_v2 || {};
      (v2.tickets || v2.log || []).forEach(r => add(Object.assign({}, r, { action: "LOG" }), "LOG", "Lottery v2"));
      (v2.skip || []).slice(0, 6).forEach(r => add(r, "WAIT", "Lottery v2"));
      const rip = DATA.rip_radar || DATA.rip || {};
      (rip.buy_rip || rip.buy_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "BUY_RIP" }), "BUY", "RIP/META"));
      (rip.watch || []).slice(0, 8).forEach(r => add(Object.assign({}, r, { action: r.action || "WAIT" }), "WAIT", "RIP/META"));
      (rip.cool || []).slice(0, 6).forEach(r => add(Object.assign({}, r, { action: r.action || "RIP_COOL" }), "WAIT", "RIP/META"));
      const beauty = DATA.beauty_monthly || DATA.beauty || {};
      (beauty.buy_beauty || beauty.buy_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "BUY_BEAUTY" }), "BUY", "Beauty 1mo"));
      (beauty.watch || []).slice(0, 8).forEach(r => add(Object.assign({}, r, { action: r.action || "WAIT" }), "WAIT", "Beauty 1mo"));
      const levels = DATA.level_watch || DATA.levels || {};
      (levels.buy_level || levels.buy_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "BUY_LEVEL" }), "BUY", "Levels"));
      (levels.watch || []).slice(0, 12).forEach(r => add(Object.assign({}, r, { action: r.action || "WAIT" }), "WAIT", "Levels"));
      (levels.cool || []).slice(0, 4).forEach(r => add(Object.assign({}, r, { action: r.action || "SETUP" }), "SETUP", "Levels"));
      const patterns = DATA.chart_patterns || DATA.patterns || {};
      (patterns.buy_pattern || patterns.buy_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "BUY_PATTERN" }), "BUY", "Patterns"));
      (patterns.short_pattern || patterns.sell_now || []).forEach(r => add(Object.assign({}, r, { action: r.action || "SHORT_PATTERN" }), "SELL", "Patterns"));
      (patterns.watch || []).slice(0, 12).forEach(r => add(Object.assign({}, r, { action: r.action || "WAIT" }), "WAIT", "Patterns"));
      (patterns.cool || []).slice(0, 4).forEach(r => add(Object.assign({}, r, { action: r.action || "SETUP" }), "SETUP", "Patterns"));
      const ml = (DATA.ml6 && DATA.ml6.actions) || {};
      (ml.buy_now || []).forEach(r => add(r, "BUY", "ML6"));
      (ml.sell_now || []).forEach(r => add(r, "SELL", "ML6"));
      (ml.wait || []).forEach(r => add(r, "WAIT", "ML6"));
      const ch = DATA.challenge || {};
      (ch.entry || []).forEach(r => add(Object.assign({}, r, { action: r.action || "BUY_NOW" }), "BUY", "Challenge"));
      (ch.exit || []).forEach(r => add(Object.assign({}, r, { action: r.action || "SELL_NOW" }), "SELL", "Challenge"));
      (ch.hold || []).forEach(r => add(Object.assign({}, r, { action: r.action || "WAIT" }), "WAIT", "Challenge"));
      const k1 = DATA.odte_1k || {};
      (k1.put_now || k1.entry || k1.in || []).forEach(r => add(Object.assign({}, r, { action: r.alert_action || "BUY_NOW", right: r.right || "P" }), "BUY", "0DTE $1K"));
      (k1.exit_now || k1.exit || k1.out || []).forEach(r => add(Object.assign({}, r, { action: r.alert_action || "SELL_NOW" }), "SELL", "0DTE $1K"));
      const paperPortal = DATA.paper_portal || {};
      (paperPortal.alerts || []).forEach(r => {
        if (!r || r.log_only) return;
        const side = String(r.side || r.action || "").toUpperCase() === "SELL" ? "SELL" : "BUY";
        // A Kotegawa / Million row is a fill on that desk's own paper ledger,
        // not a live BUY NOW: show "Filled @ $x" and no ask/bid.
        const filled = side === "BUY" ? (r.entry ?? r.ask) : (r.exit ?? r.bid);
        add(Object.assign({}, r, {
          action: side === "BUY" ? "BUY_NOW" : "SELL_NOW",
          paper: true,
          ask: null,
          bid: null,
          display_price: filled,
          display_price_label: filled == null ? "" : "Filled @",
          detail: r.detail || r.message || "",
        }), side, r.label || r.desk || "Paper");
      });
      const ac = DATA.action_cards || {};
      const histOk = (sym, hz) => {
        const w = winLookup(sym, hz);
        return w.pct != null && w.pct >= 80 && (w.n || 0) >= 5;
      };
      [
        ["0dte_quality", "0dte", "0DTE"],
        ["weekly_quality", "weekly", "1 Week"],
        ["swing_quality", "swing", "Swing 1–3M"],
      ].forEach(([key, hz, desk]) => {
        (ac[key] || []).forEach(t => {
          if (!t || !t.quality || !histOk(t.symbol, t.horizon || hz)) return;
          add(Object.assign({}, t, {
            action: "SETUP",
            dte_bucket: t.horizon || hz,
            detail: t.detail || "Quality underlying with hist win ≥80% — no option contract on this snapshot, so not BUY NOW.",
          }), "SETUP", desk);
        });
      });
      return { buys, sells, waits, setups, logs };
    }

    function nowBoardCard(r) {
      const buy = r._side === "BUY";
      const wait = r._side === "WAIT";
      const setup = r._side === "SETUP";
      const log = r._side === "LOG";
      const rawRight = r.right == null || String(r.right).trim() === "" ? "" : String(r.right).trim().toUpperCase();
      const right = rawRight === "P" ? "PUT" : (rawRight ? "CALL" : (r.paper ? "SHARES" : "CALL"));
      const win = Number(r.win_pct ?? r.hist_win_pct);
      const n = Number(r.win_samples ?? r.hist_samples);
      const gated = buy && win >= 80 && (Number.isNaN(n) || n >= 3);
      const isRip = buy && String(r.action || "").includes("RIP");
      const isBeauty = buy && String(r.action || "").includes("BEAUTY");
      const isLevel = buy && String(r.action || "").includes("LEVEL");
      const sureCls = sureWinnerCardClass(r);
      const isSure = !!sureCls;
      const sureTier = String(r.confidence_tier || "").toUpperCase();
      const cls = buy
        ? (sureCls || (isRip || isBeauty || isLevel ? "long" : (gated ? "enter-now" : "long")))
        : ((wait || setup || log) ? "wait" : "short");
      const label = log
        ? "LOG ONLY"
        : r.paper
        ? (buy ? "PAPER BUY · FILLED" : "PAPER SELL · FILLED")
        : (buy
        ? (isSure
          ? `${sureTier || "GOLD"} · ${r.size_label || (r.go_huge ? "GO HUGE" : "SIZE UP")}`
          : (isLevel ? "BUY LEVEL" : (isBeauty ? "BUY BEAUTY" : (isRip ? "BUY RIP" : (gated ? "ENTER NOW" : "BUY NOW")))))
        : (setup ? "SETUP · not BUY" : (wait ? "WAIT" : "SELL NOW")));
      const strike = r.strike == null
        ? (r.paper && r.shares ? `${r.shares} sh` : (r.paper && r.contract ? r.contract : "—"))
        : `${fmt(r.strike, Number(r.strike) % 1 ? 2 : 0)}${right === "PUT" ? "p" : "c"}`;
      const px = (buy || log) ? (r.ask ?? r.entry_ask) : (r.bid ?? r.mark ?? r.ask ?? r.exit_bid);
      const orderLine = orderPriceText(r.display_price_label, r.display_price);
      const when = rowAskedAt(r);
      const entryWhen = r.entered_at_cst || (r.entered_at ? fmtCST(r.entered_at) : "");
      const showEntry = entryWhen && entryWhen !== "—" && entryWhen !== when;
      const w = winLookup(r.symbol, r.dte_bucket || r.horizon || "0dte");
      const sr = w.hit1 == null ? "—" : `${fmt(w.hit1,0)}% ≥1%` + (w.hit2 == null ? "" : ` / ${fmt(w.hit2,0)}% ≥2%`);
      const confLine = isSure
        ? ` · conf ${r.confidence_pct != null ? fmt(r.confidence_pct,0)+"%" : "—"} · size ×${r.size_mult != null ? fmt(r.size_mult,1) : "—"}`
        : "";
      return `<article class="action-card ${cls}">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol} <span class="tag">${deskLabel(r._desk)}</span>${r.paper ? ` <span class="tag">paper</span>` : ""}${isSure ? ` <span class="badge ${sureCls}">${sureTier || "GOLD"}</span>` : ""}${r.hold_style ? ` <span class="tag">${r.hold_style}</span>` : ""} <span class="tag">${right}</span></div>
          <div class="ac-dir ${isSure ? sureCls : (buy && gated ? "" : (buy ? "long" : (wait || setup ? "wait" : "short")))}">${label}</div>
        </div>
        <div class="ac-conf">${deskLabel(r._desk)} · ${when && when !== "—" ? when : "time —"}${confLine}${showEntry ? ` · entered ${entryWhen}` : ""}</div>
        <div class="ac-meta">
          <div>Strike / expiry<strong>${strike} · ${r.expiry || "—"}${r.dte != null ? ` (${r.dte}DTE)` : ""}</strong></div>
          <div>${orderLine ? "Bid / Ask" : (buy ? "Ask" : "Bid")}<strong>${orderLine ? quoteText(r) : (px == null ? "—" : "$" + fmt(px, 2))}</strong>${orderLine ? `<div class="why">${orderLine}</div>` : ""}</div>
          <div>Hist win<strong>${Number.isNaN(win) ? "—" : fmt(win, 0) + "%"}</strong></div>
          <div>Strike rate ≥1%<strong>${sr}</strong></div>
          ${isSure ? `<div>Size plan<strong>${r.size_label || "—"} (×${r.size_mult != null ? fmt(r.size_mult,1) : "—"})</strong></div><div>Certainty<strong>${r.certainty_tier || "—"}</strong></div>` : ""}
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.45rem 0 0">${r.detail || r.headline || r.exit_plan || r.recommend_reason || ""}${isSure && r.size_hint ? ` · <strong>${r.size_hint}</strong>` : ""}</p>
        ${ticketHtml(r.symbol, r)}
      </article>`;
    }

    function renderPinnedDesks(groups) {
      const el = document.getElementById("nowBoardPinned");
      if (!el) return;
      const all = [...(groups.buys || []), ...(groups.sells || []), ...(groups.waits || []), ...(groups.setups || []), ...(groups.logs || [])];
      const hint = { "Lottery": "Lottery", "Lottery v2": "Lottery", "RIP/META": "RIP / META", "Patterns": "Patterns" };
      el.innerHTML = PINNED_DESKS.map(desk => {
        const rows = all.filter(r => r._desk === desk);
        const body = rows.length
          ? `<div class="cards">${rows.map(nowBoardCard).join("")}</div>`
          : `<div class="empty">No ${desk} rows on this snapshot. This heading stays up so another desk cannot take its place. Open the <strong>${hint[desk] || desk}</strong> tab for the full lane.</div>`;
        return `<section class="pinned-desk"><h2>${desk} <span class="status">${rows.length}</span></h2>${body}</section>`;
      }).join("");
    }

    function renderNowGroups(el, rows, emptyMsg) {
      if (!el) return;
      const visible = (rows || []).filter(r => !PINNED_DESKS.includes(r._desk));
      if (!visible.length) {
        el.innerHTML = `<div class="empty">${emptyMsg}</div>`;
        return;
      }
      const g = {};
      visible.forEach(r => {
        const d = r._desk || "Options";
        (g[d] = g[d] || []).push(r);
      });
      const order = NOW_DESK_ORDER.filter(d => g[d]).concat(Object.keys(g).filter(d => !NOW_DESK_ORDER.includes(d)));
      el.innerHTML = order.map(desk => `
        <div class="now-desk">${deskLabel(desk)} <span class="status">${g[desk].length}</span></div>
        <div class="cards">${g[desk].map(nowBoardCard).join("")}</div>
      `).join("");
    }

    function renderNowBoard() {
      let buys = [], sells = [], waits = [], setups = [], logs = [];
      try {
        ({ buys, sells, waits, setups, logs } = collectNowBoard());
      } catch (err) {
        const note = document.getElementById("nowBoardNote");
        if (note) note.textContent = "BUY/SELL board failed to render: " + (err && err.message ? err.message : err);
        return;
      }
      const m = (k, v, cls = "") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const metrics = document.getElementById("nowBoardMetrics");
      const byDesk = {};
      [...buys, ...sells, ...waits, ...setups, ...logs].forEach(r => { byDesk[r._desk] = (byDesk[r._desk] || 0) + 1; });
      if (metrics) {
        metrics.innerHTML = [
          m("BUY NOW", buys.length, buys.length ? "up" : ""),
          m("SELL NOW", sells.length, sells.length ? "down" : ""),
          m("WAIT", waits.length),
          m("SETUP", setups.length),
          ...PINNED_DESKS.map(d => m(d, byDesk[d] || 0)),
          ...NOW_DESK_ORDER.filter(d => byDesk[d] && !PINNED_DESKS.includes(d)).map(d => m(deskLabel(d), byDesk[d])),
        ].join("");
      }
      const note = document.getElementById("nowBoardNote");
      if (note) {
        if (!buys.length && !sells.length) {
          note.textContent = waits.length
            ? `No BUY NOW this snapshot (need hist ≥80% and score in the buy band). ${waits.length} WAIT ticket(s) with contracts are listed below.`
            : "No option BUY NOW / SELL NOW on this snapshot. Pages only pulls a few quality chains. SETUP below is hist-eligible tape, not a buy ticket.";
        } else {
          note.textContent = "";
        }
      }
      renderPinnedDesks({ buys, sells, waits, setups, logs });
      renderNowGroups(document.getElementById("nowBoardBuy"), buys, "No BUY NOW — need an option contract plus hist win ≥80% (n≥5).");
      renderNowGroups(document.getElementById("nowBoardSell"), sells, "No SELL NOW across desks this snapshot.");
      renderNowGroups(document.getElementById("nowBoardWait"), waits, "No WAIT tickets. These appear when a chain exists but hist win / tape has not cleared BUY NOW.");
      renderNowGroups(document.getElementById("nowBoardSetup"), setups, "No hist-eligible quality underlyings in this snapshot.");
      const table = document.getElementById("nowBoardTable");
      if (table) {
        const all = [...buys, ...sells, ...waits, ...setups, ...logs];
        if (!all.length) table.innerHTML = `<div class="empty">Empty board — wait for the next Actions publish, or run a live Flask scan with option chains.</div>`;
        else table.innerHTML = `<table class="zl-tape"><thead><tr>
          <th>Side</th><th>Desk</th><th>Symbol</th><th>Asked (CST)</th><th>Contract</th><th>Px</th><th>Hist win</th><th>Strike rate</th><th>Why</th>
        </tr></thead><tbody>${all.map(r => {
          const buy = r._side === "BUY";
          const side = r._side === "BUY" ? "BUY NOW" : (r._side === "SELL" ? "SELL NOW" : (r._side === "LOG" ? "LOG ONLY" : r._side));
          const badge = buy ? "buy" : (r._side === "SELL" ? "sell" : "wait");
          const right = String(r.right || "C").toUpperCase() === "P" ? "p" : "c";
          const px = (buy || r._side === "LOG") ? (r.ask ?? r.entry_ask) : (r.bid ?? r.mark ?? r.ask);
          const w = winLookup(r.symbol, r.dte_bucket || r.horizon || "0dte");
          const sr = w.hit1 == null ? "—" : `${fmt(w.hit1,0)}%`;
          const win = r.win_pct ?? r.hist_win_pct ?? w.pct;
          return `<tr>
            <td><span class="badge ${badge}">${side}</span></td>
            <td><span class="tag">${deskLabel(r._desk)}</span>${r.paper ? ' <span class="tag">paper</span>' : ''}</td>
            <td><strong>${r.symbol}</strong></td>
            <td class="mono">${rowAskedAt(r)}</td>
            <td class="mono">${r.strike == null ? (r.paper ? (r.shares ? r.shares + " sh" : (r.contract || "—")) : "—") : fmt(r.strike, 2) + right} ${r.expiry || ""}</td>
            <td class="mono">${px == null ? "—" : "$" + fmt(px, 2)}</td>
            <td class="mono">${win == null ? "—" : fmt(win, 0) + "%"}</td>
            <td class="mono">${sr}</td>
            <td class="why">${r.detail || r.headline || r.exit_plan || ""}</td>
          </tr>`;
        }).join("")}</tbody></table>`;
      }
    }

    function wallMeta(t) {
      // Back-compat alias — prefer levelsMeta on recommend tiles
      return levelsMeta(t);
    }
    function cardHTML(t, hz) {
      const long = t.quality || (t.ensemble_score||0) >= 70;
      const conf = Math.round(t.ensemble_score||0);
      const w = winLookup(t.symbol, hz);
      const walls = wallLookup(t.symbol);
      const dir = long ? "LONG" : "WAIT";
      const winLabel = w.pct==null ? "—" : `${fmt(w.pct,0)}%`;
      const nLabel = w.pct==null ? "—" : `${w.n} samples`;
      const strikeRate = w.hit1==null ? "—" : `${fmt(w.hit1,0)}% ≥1%` + (w.hit2==null?"":` / ${fmt(w.hit2,0)}% ≥2%`);
      const softHint = walls.exit_hint || walls.wall_exit_hint || "";
      return `<article class="action-card ${long?"long":"wait"}">
        <div class="ac-top">
          <div class="ac-sym">${t.symbol}</div>
          <div class="ac-dir ${long?"long":"wait"}">${dir}</div>
        </div>
        <div class="ac-conf">Confidence ${conf}% · ${t.confirms||0} confirms${t.quality?" · quality":""}</div>
        <div class="bar"><i style="width:${Math.min(100,conf)}%"></i></div>
        <div class="ac-meta">
          <div>Entry<strong>${fmt(t.entry||t.last_price,2)}</strong></div>
          <div>Stop<strong>${fmt(t.stop,2)}</strong></div>
          <div>Target<strong>${fmt(t.target,2)}</strong></div>
          <div>R:R<strong>${t.risk_reward==null?"—":fmt(t.risk_reward,1)+":1"}</strong></div>
          <div>Hist win<strong>${winLabel}</strong></div>
          <div title="Sample size: number of historical quality signals">${w.n < 8 && w.pct!=null ? "n (low)" : "n"}<strong>${nLabel}</strong></div>
          <div title="How often underlying ripped after signal">Strike rate<strong>${strikeRate}</strong></div>
          <div>Exp move<strong>${fmt(t.expected_move_pct,1)}%</strong></div>
          ${levelsMeta({...t, ...walls})}
        </div>
        <p class="why" style="margin:.55rem 0 0">${(t.reasons||[]).filter(r=>!r.includes("/")).slice(0,4).join(" · ")||"—"}</p>
        ${softHint?`<p class="why" style="margin:.35rem 0 0"><strong>Wall EXIT:</strong> ${softHint}</p>`:""}
      </article>`;
    }

    function renderCards(elId, list, hz) {
      const el = document.getElementById(elId);
      const rows = (list||[]).slice(0, 12);
      if (!rows.length) { el.innerHTML = `<div class="empty">No quality setups yet — run a scan.</div>`; return; }
      el.innerHTML = rows.map(t => cardHTML(t, hz)).join("");
    }

    function renderOptionTable(elId, rows) {
      const el = document.getElementById(elId);
      if (!rows || !rows.length) { el.innerHTML = `<div class="empty">No listed calls in this bucket.</div>`; return; }
      el.innerHTML = `<table><thead><tr>
        <th>Action</th><th>Symbol</th><th>Asked (CST)</th><th>Side</th><th>Strike</th><th>Expiry</th><th>Bid/Ask</th><th>Score</th><th>Hist win</th><th>n</th><th>Strike rate</th><th>Why / EXIT plan</th>
      </tr></thead><tbody>${rows.map(r=>{
        const a=(r.action||"WAIT").replace("_"," ");
        const cls=(r.action||"WAIT").toLowerCase().split("_")[0];
        const side=(r.right||"C")==="P"?"PUT":"CALL";
        const win=r.win_pct==null?"—":`${fmt(r.win_pct,0)}%`;
        const n=r.win_pct==null?"—":`${r.win_samples||0}`;
        const sr=r.hit_1pct==null?"—":`${fmt(r.hit_1pct,0)}% ≥1%`+(r.hit_2pct==null?"":` · ${fmt(r.hit_2pct,0)}% ≥2%`);
        const when = (r.action==="BUY_NOW"||r.action==="SELL_NOW")
          ? (r.signaled_at_cst || fmtCST(r.signaled_at) || "—")
          : "—";
        const why=[r.detail||"", r.exit_plan||""].filter(Boolean).join(" · ");
        return `<tr>
          <td><span class="badge ${cls}">${a}</span></td>
          <td><strong>${r.symbol}</strong></td>
          <td class="mono">${when}</td>
          <td class="mono">${side}</td>
          <td class="mono">${r.strike==null?"—":fmt(r.strike,2)}${(r.right||"C")==="P"?"p":"c"}</td>
          <td class="mono">${r.expiry||"—"} <span class="status">DTE ${r.dte??"—"}</span></td>
          <td class="mono">${fmt(r.bid,2)} / ${fmt(r.ask,2)}</td>
          <td class="mono">${fmt(r.score,0)}</td>
          <td class="mono">${win}</td>
          <td class="mono" title="Historical sample size">${n}</td>
          <td class="mono" title="Underlying rip frequency after signal">${sr}</td>
          <td class="why">${why}</td>
        </tr>`;
      }).join("")}</tbody></table>`;
    }

    function lotteryCard(r) {
      const act = (r.action||"WAIT");
      const kind = act.startsWith("BUY") ? "long" : act.startsWith("SELL") ? "short" : "wait";
      const tags = (r.playbook||[]).slice(0,6).map(p => `<span class="tag">${p}</span>`).join("");
      return `<article class="action-card ${kind}">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol}</div>
          <div class="ac-dir ${kind}">${act.replaceAll("_"," ")}</div>
        </div>
        <div class="ac-conf">Strength ${fmt(r.strength,0)} · ${r.confirms||0} confirms${r.best_mult!=null?` · ~${fmt(r.best_mult,0)}× upside`:""}${(r.action==="BUY_NOW"||r.action==="SELL_NOW")?` · asked ${r.signaled_at_cst||fmtCST(r.signaled_at)||"—"}`:""}</div>
        <div class="bar"><i style="width:${Math.min(100,r.strength||0)}%"></i></div>
        <div class="ac-meta">
          <div>Strike<strong>${r.strike==null?"—":fmt(r.strike,2)+"c"}</strong></div>
          <div>Ask / Bid<strong>${fmt(r.ask,2)} / ${fmt(r.bid,2)}</strong></div>
          <div>@+3% / +5%<strong>${fmt(r.mult_at_3pct,1)}× / ${fmt(r.mult_at_5pct,1)}×</strong></div>
          <div>Lottery score<strong>${fmt(r.lottery_score,0)}</strong></div>
          <div>Tape 5m / 15m<strong>${r.mom_5m_pct==null?"—":fmt(r.mom_5m_pct,2)+"%"} / ${r.mom_15m_pct==null?"—":fmt(r.mom_15m_pct,2)+"%"}</strong></div>
          <div>Unreal%<strong>${r.option_unrealized_pct==null?"—":fmt(r.option_unrealized_pct,0)+"%"}</strong></div>
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.55rem 0 0">${r.detail||r.headline||"—"}</p>
        <div class="playbook">${tags}</div>
      </article>`;
    }

    function lotteryActionRows(rows) {
      if (!rows || !rows.length) return `<div class="empty">None right now.</div>`;
      return `<table><thead><tr>
        <th>Action</th><th>Symbol</th><th>Asked (CST)</th><th>Contract</th><th>Ask/Bid</th><th>@+3%</th><th>Strength</th><th>Why</th>
      </tr></thead><tbody>${rows.map(r=>{
        const a=(r.action||"WAIT").replaceAll("_"," ");
        const cls=(r.action||"WAIT").toLowerCase().split("_")[0];
        const when = (r.action==="BUY_NOW"||r.action==="SELL_NOW")
          ? (r.signaled_at_cst || fmtCST(r.signaled_at) || "—")
          : "—";
        return `<tr>
          <td><span class="badge ${cls}">${a}</span></td>
          <td><strong>${r.symbol}</strong></td>
          <td class="mono">${when}</td>
          <td class="mono">${r.strike==null?"—":fmt(r.strike,2)+"c"} ${r.expiry||""} <span class="status">DTE ${r.dte??"—"}</span></td>
          <td class="mono">${fmt(r.ask,2)} / ${fmt(r.bid,2)}</td>
          <td class="mono up">${fmt(r.mult_at_3pct,1)}×</td>
          <td class="mono">${fmt(r.strength,0)}</td>
          <td class="why">${r.detail||""}${(r.vetoes&&r.vetoes.length)?` · veto: ${r.vetoes.slice(0,2).join("; ")}`:""}</td>
        </tr>`;
      }).join("")}</tbody></table>`;
    }

    function radarCard(r) {
      const act = r.action || "RADAR_WATCH";
      const cls = act === "RADAR_HOT" ? "long" : (act === "RADAR_COOL" ? "short" : "wait");
      const tag = act.replace("RADAR_", "");
      return `<article class="action-card ${cls}">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol} <span class="tag">radar</span></div>
          <div class="ac-dir ${cls}">${tag}</div>
        </div>
        <div class="ac-meta">
          <div>Strike / expiry<strong>${r.strike==null?"—":fmt(r.strike,2)} · ${r.expiry||"—"}</strong></div>
          <div>Ask / spot<strong>$${fmt(r.ask,2)} · $${fmt(r.spot,2)}</strong></div>
          <div>OTM %<strong>${r.moneyness_pct==null?"—":fmt(r.moneyness_pct,2)+"%"}</strong></div>
          <div>~1% / 2% mult<strong>${r.mult_at_1pct==null?"—":fmt(r.mult_at_1pct,1)+"×"} / ${r.mult_at_2pct==null?"—":fmt(r.mult_at_2pct,1)+"×"}</strong></div>
          <div>Confirms<strong>${r.confirms??0}</strong></div>
          <div>Contract<strong class="mono" style="font-size:.72rem">${r.contract||"—"}</strong></div>
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.45rem 0 0">${r.detail||r.headline||""}</p>
      </article>`;
    }

    function chaseCard(r) {
      const risky = (r.action||"") === "BUY_RISKY";
      const watch = (r.action||"") === "WATCH_CONVEX";
      const cls = risky ? "short" : "wait";
      const dir = risky ? "BUY — BIT RISKY" : ((r.action||"CHASE").replaceAll("_"," "));
      return `<article class="action-card ${cls}">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol} <span class="tag">${r.risk_tag||"chase"}</span></div>
          <div class="ac-dir ${cls}">${dir}</div>
        </div>
        <div class="ac-meta">
          <div>Strike / expiry<strong>${r.strike==null?"—":fmt(r.strike,2)+"c"} · ${r.expiry||"—"}</strong></div>
          <div>Ask / spot<strong>$${fmt(r.ask,2)} · $${fmt(r.spot,2)}</strong></div>
          <div>OTM %<strong>${r.moneyness_pct==null?"—":fmt(r.moneyness_pct,2)+"%"}</strong></div>
          <div>Live / 5m<strong>${r.live_change_pct==null?"—":fmt(r.live_change_pct,2)+"%"}${r.mom_5m_pct==null?"":" · "+fmt(r.mom_5m_pct,2)+"%"}</strong></div>
          <div>Mult +3% / +5%<strong>${fmt(r.mult_at_3pct,1)}× / ${fmt(r.mult_at_5pct,1)}×</strong></div>
          <div>0DTE score<strong>${r.ensemble_score==null?"—":fmt(r.ensemble_score,0)}</strong></div>
          <div>Confirms<strong>${r.confirms??0}</strong></div>
          <div>Contract<strong class="mono" style="font-size:.72rem">${r.contract||"—"}</strong></div>
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.45rem 0 0">${r.detail||r.headline||""}</p>
        ${risky?`<p class="why" style="margin:.25rem 0 0"><strong>Risk:</strong> Not hist-gated BUY NOW — size small; premium can go to zero.</p>`:""}
      </article>`;
    }


    function renderFreeDealer(fd) {
      const el = document.getElementById("freeDealerBody");
      if (!el) return;
      if (!fd || !fd.ok) {
        el.innerHTML = `<div class="empty">Free feeds unavailable.</div>`;
        return;
      }
      const spx = fd.spx_gex || {};
      const sm = fd.squeezemetrics || {};
      const vol = (fd.vol_term || {}).levels || {};
      const lvl = (k) => (vol[k] && vol[k].last != null) ? fmt(vol[k].last, 2) : "—";
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const summary = (fd.summary || []).map(s => `<li>${s}</li>`).join("");
      el.innerHTML = `
        <div class="metric-row">
          ${m("SPX GEX", spx.regime||"—", spx.regime==="SHORT_GAMMA"?"down":"up")}
          ${m("Call wall", spx.call_wall??"—")}
          ${m("Flip", spx.zero_gamma_flip??"—")}
          ${m("DIX", sm.dix??"—", sm.bias==="SUPPORTIVE"?"up":"")}
          ${m("SM GEX $B", sm.gex_billions??"—")}
          ${m("VIX", lvl("VIX"))}
          ${m("VIX1D", lvl("VIX1D"))}
          ${m("SKEW", lvl("SKEW"))}
        </div>
        <ul class="why" style="padding-left:1.1rem;margin:.6rem 0">${summary}</ul>
        <p class="why" style="font-size:.72rem;color:var(--muted)">${fd.disclaimer||""}</p>
      `;
    }

    function renderRedFlag(rf) {
      const body = document.getElementById("redFlagBody");
      const odte = document.getElementById("redFlagOdte");
      if (!rf) {
        const empty = `<div class="empty">Red Flag unavailable — run a scan.</div>`;
        if (body) body.innerHTML = empty;
        if (odte) odte.innerHTML = empty;
        return;
      }
      const st = rf.state || "NEUTRAL";
      const cls = st === "RED_FLAG" ? "down" : (st === "SUPPORTIVE" ? "up" : "");
      const badgeCls = st === "RED_FLAG" ? "sell" : (st === "SUPPORTIVE" ? "buy" : "hold");
      const strikes = (rf.resistance_strikes||[]).slice(0,4).map(s =>
        `<span class="tag">$${s.strike} · OI ${s.open_interest}</span>`
      ).join(" ");
      const rules = (rf.bottom_line_rules||[]).map(r =>
        `<li><strong>${r.ticker}</strong> (${r.when}): ${r.text}</li>`
      ).join("");
      const html = `<article class="action-card ${st==="RED_FLAG"?"wait":"long"}">
        <div class="ac-top">
          <div class="ac-sym">${rf.symbol||"SPY"}</div>
          <div class="ac-dir ${cls||"wait"}"><span class="badge ${badgeCls}">${st.replace(/_/g," ")}</span></div>
        </div>
        <div class="ac-conf">Score ${fmt(rf.score,1)} · charm ${rf.charm_pressure||"—"} · expiry ${rf.expiry||"—"} · spot $${fmt(rf.spot,2)}</div>
        <div class="bar"><i style="width:${Math.min(100, rf.score||50)}%"></i></div>
        <p class="why" style="max-width:none">${(rf.reasons||[]).slice(0,5).join(" · ")||"—"}</p>
        <p class="why" style="max-width:none;margin-top:.4rem"><strong>Equilibrium / call-wall:</strong> ${rf.equilibrium_strike?`$${rf.equilibrium_strike}`:"—"} ${strikes}</p>
        <p class="why" style="max-width:none;margin-top:.4rem">${rf.strategy_hint||""}</p>
        ${rf.cboe_gex && rf.cboe_gex.ok ? `<p class="why" style="max-width:none;margin-top:.4rem"><strong>CBOE SPX GEX:</strong> ${rf.cboe_gex.regime} · net ${fmt(rf.cboe_gex.net_gex/1e9,2)}B · call wall ${rf.cboe_gex.call_wall??"—"} · flip ${rf.cboe_gex.zero_gamma_flip??"—"} · contracts ${rf.cboe_gex.contracts_used??"—"}</p>` : ""}
        <p class="why" style="max-width:none;margin-top:.4rem;font-size:.72rem;color:var(--muted)">${rf.volsignals_note||""}</p>
        ${rf.block_0dte_long_calls ? `<p class="why down" style="margin-top:.5rem"><strong>Gate active:</strong> index 0DTE long calls blocked until Red Flag clears.</p>` : ""}
        <div class="panel" style="margin-top:.8rem">
          <h2 style="font-size:1rem;margin-bottom:.4rem">Bottom-line earnings watch (ML6)</h2>
          <ul class="why" style="padding-left:1.1rem;margin:0">${rules}</ul>
        </div>
      </article>`;
      if (body) body.innerHTML = html;
      if (odte) odte.innerHTML = html;
    }

    function renderMl6(ml6) {
      const rulesEl = document.getElementById("ml6Rules");
      const boardEl = document.getElementById("ml6Board");
      const metricsEl = document.getElementById("ml6Metrics");
      const purpose = document.getElementById("ml6Purpose");
      const buyEl = document.getElementById("ml6Buy");
      const sellEl = document.getElementById("ml6Sell");
      const waitEl = document.getElementById("ml6Wait");
      const primaryEl = document.getElementById("ml6Primary");
      if (!ml6 || (!ml6.watchlist && !ml6.bottom_line_rules)) {
        if (rulesEl) rulesEl.innerHTML = `<div class="empty">No ML6 data — click Scan ML6.</div>`;
        if (boardEl) boardEl.innerHTML = `<div class="empty">No ML6 board yet.</div>`;
        return;
      }
      if (purpose && ml6.purpose) purpose.textContent = ml6.purpose;
      const rules = ml6.bottom_line_rules || [];
      if (rulesEl) {
        rulesEl.innerHTML = rules.length ? rules.map(r => {
          const st = (r.status||"WATCH").replace(/_/g," ");
          const cls = r.status==="WAIT_FOR_CONFIRMATION" ? "wait" : (r.status==="BUY_ONLY_IF_ACCEPTED" ? "long" : "wait");
          return `<article class="action-card ${cls}" style="margin-bottom:.55rem">
            <div class="ac-top">
              <div class="ac-sym">${r.ticker}</div>
              <div class="ac-dir ${cls}">${st}</div>
            </div>
            <div class="ac-conf">${r.headline||""}</div>
            <p class="why" style="max-width:none;margin:.35rem 0 0">${r.rule||""}</p>
          </article>`;
        }).join("") : `<div class="empty">No bottom-line rules.</div>`;
      }

      const acts = ml6.actions || {};
      const c = Object.assign({}, ml6.counts || {}, acts.counts || {});
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metricsEl) {
        metricsEl.innerHTML = [
          m("BUY NOW", c.buy_now??0, (c.buy_now||0)>0?"up":""),
          m("SELL NOW", c.sell_now??0, (c.sell_now||0)>0?"down":""),
          m("WAIT", c.wait??0),
          m("WATCH", c.watch??0),
          m("Names", c.names??(ml6.watchlist||[]).length),
          m("Liquid OK", c.liquidity_ok??0),
        ].join("");
      }

      const actionRows = (rows) => {
        if (!rows || !rows.length) return `<div class="empty">None right now.</div>`;
        return `<table><thead><tr>
          <th>Action</th><th>Symbol</th><th>Asked (CST)</th><th>Contract</th><th>Ask/Bid</th><th>Strength</th><th>Why</th>
        </tr></thead><tbody>${rows.map(r=>{
          const a=(r.action||"WAIT").replaceAll("_"," ");
          const cls=(r.action||"WAIT").toLowerCase().split("_")[0];
          const when = r.signaled_at_cst || fmtCST(r.signaled_at) || "—";
          return `<tr>
            <td><span class="badge ${cls}">${a}</span></td>
            <td><strong>${r.symbol}</strong></td>
            <td class="mono">${when}</td>
            <td class="mono">${r.strike==null?"—":fmt(r.strike,2)+"c"} ${r.expiry||""} <span class="status">DTE ${r.dte??"—"}</span></td>
            <td class="mono">${fmt(r.ask,2)} / ${fmt(r.bid,2)}</td>
            <td class="mono">${fmt(r.strength,0)}</td>
            <td class="why">${r.detail||""}</td>
          </tr>`;
        }).join("")}</tbody></table>`;
      };

      const actionable = [...(acts.sell_now||[]), ...(acts.buy_now||[])].slice(0,4);
      if (primaryEl) {
        primaryEl.innerHTML = actionable.length
          ? actionable.map(r => {
              const kind = (r.action||"").startsWith("BUY") ? "long" : "wait";
              const when = r.signaled_at_cst || fmtCST(r.signaled_at);
              return `<article class="action-card ${kind}">
                <div class="ac-top"><div class="ac-sym">${r.symbol}</div>
                <div class="ac-dir ${kind}">${(r.action||"").replaceAll("_"," ")}</div></div>
                <div class="ac-conf">Strength ${fmt(r.strength,0)} · score ${fmt(r.score,0)} · asked ${when||"—"}</div>
                <p class="why" style="max-width:none">${r.detail||r.headline||""}</p>
              </article>`;
            }).join("")
          : `<div class="empty">${acts.note||"No ML6 BUY/SELL cleared — reaction gate still on."}</div>`;
      }
      if (buyEl) buyEl.innerHTML = actionRows(acts.buy_now||[]);
      if (sellEl) sellEl.innerHTML = actionRows(acts.sell_now||[]);
      if (waitEl) waitEl.innerHTML = actionRows([...(acts.wait||[]), ...(acts.watch||[]).slice(0,8)]);

      const rows = ml6.watchlist || [];
      if (!boardEl) return;
      if (!rows.length) {
        boardEl.innerHTML = `<div class="empty">Empty ML6 watchlist.</div>`;
        return;
      }
      const statusBadge = (st) => {
        const s = st||"WATCH";
        const cls = s.includes("SELL") ? "sell" : (s.includes("BUY") ? "buy" : (s.includes("WAIT") ? "wait" : "hold"));
        return `<span class="badge ${cls}">${String(s).replace(/_/g," ")}</span>`;
      };
      boardEl.innerHTML = `<table><thead><tr>
        <th>Ticker</th><th>Earnings</th><th>Theme</th><th>Score</th><th>Gate</th><th>Trade</th><th>Asked (CST)</th><th>DD%</th><th>Last</th><th>Detail</th>
      </tr></thead><tbody>${rows.map(r => `<tr>
        <td><strong>${r.symbol}</strong></td>
        <td class="mono">${r.earnings_label||r.earnings_date||"—"}</td>
        <td><span class="tag">${(r.theme||"").split(",")[0]||"—"}</span></td>
        <td class="mono">${fmt(r.ensemble_score||r.score,1)}</td>
        <td>${statusBadge(r.status)}</td>
        <td>${statusBadge(r.trade_action||"—")}</td>
        <td class="mono">${r.buy_now_at_cst || ((r.trade_action||"").includes("BUY") ? fmtCST(r.buy_now_at) : "—")}</td>
        <td class="mono">${r.drawdown_pct==null?"—":fmt(r.drawdown_pct,1)+"%"}</td>
        <td class="mono">${r.last_price==null?"—":fmt(r.last_price,2)}</td>
        <td class="why">${r.trade_detail||r.gate||r.action||""}</td>
      </tr>`).join("")}</tbody></table>`;
    }

    function renderRadar(radar) {
      const metrics = document.getElementById("radarMetrics");
      const hotEl = document.getElementById("radarHot");
      const watchEl = document.getElementById("radarWatch");
      const rad = radar || {};
      const c = rad.counts || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("RADAR HOT", c.hot||0, (c.hot||0)>0?"up":""),
          m("WATCH", c.watch||0),
          m("COOL", c.cool||0),
          m("Wings scanned", c.tickets||(rad.tickets||[]).length||0),
        ].join("");
      }
      if (hotEl) {
        const hot = rad.hot || [];
        hotEl.innerHTML = hot.length
          ? `<div class="cards">${hot.map(radarCard).join("")}</div>`
          : `<div class="empty">No RADAR HOT wings — waiting for cheap SPY/QQQ near-money tape/reclaim.</div>`;
      }
      if (watchEl) {
        const gated = [...(rad.watch||[]), ...(rad.cool||[]).slice(0,4)];
        watchEl.innerHTML = gated.length
          ? `<div class="cards">${gated.map(radarCard).join("")}</div><p class="lede" style="margin-top:.5rem;font-size:.76rem">${rad.note||""}</p>`
          : `<div class="empty">${rad.note||"Radar idle."}</div>`;
      }
    }

    function renderChaseRadar(chase) {
      const metrics = document.getElementById("chaseMetrics");
      const buyEl = document.getElementById("chaseBuyRisky");
      const watchEl = document.getElementById("chaseWatch");
      const noteEl = document.getElementById("chaseScoreNote");
      const ch = chase || {};
      const c = ch.counts || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("BUY — BIT RISKY", c.buy_risky||0, (c.buy_risky||0)>0?"down":""),
          m("WATCH CONVEX", c.watch||0),
          m("COOL", c.cool||0),
          m("Wings scanned", c.all||(ch.tickets||[]).length||0),
        ].join("");
      }
      if (buyEl) {
        const rows = ch.buy_risky || [];
        buyEl.innerHTML = rows.length
          ? `<div class="cards">${rows.map(chaseCard).join("")}</div>`
          : `<div class="empty">No BUY — BIT RISKY tickets — waiting for ripping tape + convex wings.</div>`;
      }
      if (watchEl) {
        const gated = [...(ch.watch||[]), ...(ch.cool||[]).slice(0,4)];
        watchEl.innerHTML = gated.length
          ? `<div class="cards">${gated.map(chaseCard).join("")}</div><p class="lede" style="margin-top:.5rem;font-size:.76rem">${ch.note||""}</p>`
          : `<div class="empty">${ch.note||"Chase lane idle."}</div>`;
      }
      if (noteEl) noteEl.textContent = ch.score_note || "";
    }

    function ripCard(r) {
      const act = String(r.action || "");
      const buy = act.includes("BUY");
      const cls = buy ? "long" : "wait";
      const label = buy ? "BUY RIP" : (act.includes("WATCH") ? "WATCH RIP" : "RIP COOL");
      const when = rowAskedAt(r);
      return `<div class="action-card ${cls}">
        <div class="ac-top"><span class="badge ${buy?"buy":"wait"}">${label}</span>
          <strong>${r.symbol}</strong> <span class="tag">${r.dte_bucket||"—"}</span>
          ${r.cooldown_waived?`<span class="tag">cooldown waived</span>`:""}</div>
        <div class="ac-conf">${r.headline||""}${when && when !== "—" ? ` · ${when}` : ""}</div>
        <div class="ac-meta">
          <div>Ask<strong>${r.ask==null?"—":"$"+fmt(r.ask,2)}</strong></div>
          <div>Session<strong class="${pctClass(r.live_change_pct)}">${r.live_change_pct==null?"—":fmt(r.live_change_pct,2)+"%"}</strong></div>
          <div>5m<strong>${r.mom_5m_pct==null?"—":fmt(r.mom_5m_pct,2)+"%"}</strong></div>
          <div>Strike<strong>${r.strike==null?"—":fmt(r.strike,1)}</strong></div>
        </div>
        <div class="why">${r.detail||""}</div>
      </div>`;
    }

    function renderRipRadar(rip) {
      const metrics = document.getElementById("ripMetrics");
      const buyEl = document.getElementById("ripBuy");
      const watchEl = document.getElementById("ripWatch");
      const primaryEl = document.getElementById("ripPrimary");
      const rulesEl = document.getElementById("ripRules");
      const ch = rip || {};
      const c = ch.counts || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("BUY RIP", c.buy_rip||c.buy_now||0, (c.buy_rip||c.buy_now||0)>0?"up":""),
          m("WATCH", c.watch||0),
          m("COOL", c.cool||0),
          m("Megas tracked", (ch.mega_symbols||[]).length||0),
        ].join("");
      }
      if (primaryEl) {
        const p = ch.primary;
        primaryEl.innerHTML = p
          ? `<div class="cards">${ripCard(p)}</div><p class="lede" style="margin-top:.4rem;font-size:.76rem">${ch.purpose||""}</p>`
          : `<div class="empty">No primary RIP ticket — waiting for META-class session rip.</div>`;
      }
      if (buyEl) {
        const rows = ch.buy_rip || ch.buy_now || [];
        buyEl.innerHTML = rows.length
          ? `<div class="cards">${rows.map(ripCard).join("")}</div>`
          : `<div class="empty">No BUY RIP — need META/GOOGL/AMD/BABA-class mega + session ≥~1% + bounce.</div>`;
      }
      if (watchEl) {
        const gated = [...(ch.watch||[]), ...(ch.cool||[]).slice(0,6)];
        watchEl.innerHTML = gated.length
          ? `<div class="cards">${gated.map(ripCard).join("")}</div>`
          : `<div class="empty">RIP lane idle.</div>`;
      }
      if (rulesEl) {
        const rules = ch.rules || [];
        rulesEl.innerHTML = rules.length ? `<strong>Rules:</strong> ${rules.join(" · ")}` : "";
      }
    }

    function patternCard(r) {
      const act = String(r.action || "");
      const buy = act.includes("BUY");
      const short = act.includes("SHORT");
      const cool = act.includes("COOL");
      const cls = buy ? "long" : (short || cool ? "short" : "wait");
      const label = buy ? "BUY PATTERN" : (short ? "SHORT PATTERN" : (cool ? "PATTERN COOL" : "WATCH PATTERN"));
      const pat = String(r.pattern || "").replace(/_/g, " ");
      return `<div class="action-card ${cls}">
        <div class="ac-top"><span class="badge ${buy?"buy":(short||cool?"sell":"wait")}">${label}</span>
          <strong>${r.symbol}</strong>
          <span class="tag">${pat||"—"}</span>
          ${r.golden?`<span class="tag">golden</span>`:""}
          <span class="tag">${r.right==="P"?"PUT bias":"CALL bias"}</span></div>
        <div class="ac-conf">${r.headline||""}</div>
        <div class="ac-meta">
          <div>Spot<strong>${r.spot==null?"—":"$"+fmt(r.spot,2)}</strong></div>
          <div>Neck/break<strong>${r.neckline==null?"—":"$"+fmt(r.neckline,2)}</strong></div>
          <div>Target<strong>${r.target==null?"—":"$"+fmt(r.target,2)}</strong></div>
          <div>Stop<strong>${r.stop==null?"—":"$"+fmt(r.stop,2)}</strong></div>
          <div>Strength<strong>${r.strength==null?"—":fmt(r.strength,0)}</strong></div>
          <div>Day<strong class="${pctClass(r.live_change_pct)}">${r.live_change_pct==null?"—":fmt(r.live_change_pct,2)+"%"}</strong></div>
        </div>
        <div class="why">${r.detail||""}</div>
      </div>`;
    }

    function renderChartPatterns(board) {
      const metrics = document.getElementById("patternMetrics");
      const buyEl = document.getElementById("patternBuy");
      const shortEl = document.getElementById("patternShort");
      const watchEl = document.getElementById("patternWatch");
      const primaryEl = document.getElementById("patternPrimary");
      const rulesEl = document.getElementById("patternRules");
      const ch = board || {};
      const c = ch.counts || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("BUY", c.buy_pattern||0, (c.buy_pattern||0)>0?"up":""),
          m("SHORT", c.short_pattern||0, (c.short_pattern||0)>0?"down":""),
          m("WATCH", c.watch||0),
          m("Scanned", c.scanned||0),
          m("Hits", c.hits||0),
        ].join("");
      }
      if (primaryEl) {
        const p = ch.primary;
        primaryEl.innerHTML = p
          ? `<div class="cards">${patternCard(p)}</div><p class="lede" style="margin-top:.4rem;font-size:.76rem">${ch.purpose||""}</p>`
          : `<div class="empty">No primary pattern — scanning daily bars for double bottom/top &amp; triangles.</div>`;
      }
      if (buyEl) {
        const rows = ch.buy_pattern || ch.buy_now || [];
        buyEl.innerHTML = rows.length
          ? `<div class="cards">${rows.map(patternCard).join("")}</div>`
          : `<div class="empty">No BUY PATTERN — waiting for double bottom / golden triangle breakout.</div>`;
      }
      if (shortEl) {
        const rows = ch.short_pattern || ch.sell_now || [];
        shortEl.innerHTML = rows.length
          ? `<div class="cards">${rows.map(patternCard).join("")}</div>`
          : `<div class="empty">No SHORT PATTERN — waiting for double top / descending triangle breakdown.</div>`;
      }
      if (watchEl) {
        const gated = [...(ch.watch||[]), ...(ch.cool||[]).slice(0,8)];
        watchEl.innerHTML = gated.length
          ? `<div class="cards">${gated.map(patternCard).join("")}</div>`
          : `<div class="empty">Pattern lane idle.</div>`;
      }
      if (rulesEl) {
        const rules = ch.rules || [];
        rulesEl.innerHTML = rules.length
          ? `<strong>Rules:</strong> ${rules.join(" · ")} <span class="status">${ch.disclaimer||""}</span>`
          : "";
      }
    }

    function beautyCard(r) {
      const act = String(r.action || "");
      const buy = act.includes("BUY");
      const cls = buy ? "long" : "wait";
      const label = buy ? "BUY BEAUTY" : (act.includes("WATCH") ? "WATCH BEAUTY" : "BEAUTY COOL");
      return `<div class="action-card ${cls}">
        <div class="ac-top"><span class="badge ${buy?"buy":"wait"}">${label}</span>
          <strong>${r.symbol}</strong> <span class="tag">DTE ${r.dte==null?"—":r.dte}</span>
          <span class="tag">~1mo</span></div>
        <div class="ac-conf">${r.headline||""}</div>
        <div class="ac-meta">
          <div>Ask<strong>${r.ask==null?"—":"$"+fmt(r.ask,2)}</strong></div>
          <div>Month<strong class="${pctClass(r.month_change_pct)}">${r.month_change_pct==null?"—":fmt(r.month_change_pct,1)+"%"}</strong></div>
          <div>Day<strong class="${pctClass(r.live_change_pct)}">${r.live_change_pct==null?"—":fmt(r.live_change_pct,2)+"%"}</strong></div>
          <div>Strike<strong>${r.strike==null?"—":fmt(r.strike,1)}</strong></div>
          <div>Target<strong>×${fmt(r.target_premium_mult||3,1)}</strong></div>
        </div>
        <div class="why">${r.detail||""}</div>
      </div>`;
    }

    function renderBeautyMonthly(beauty) {
      const metrics = document.getElementById("beautyMetrics");
      const buyEl = document.getElementById("beautyBuy");
      const watchEl = document.getElementById("beautyWatch");
      const primaryEl = document.getElementById("beautyPrimary");
      const rulesEl = document.getElementById("beautyRules");
      const paceEl = document.getElementById("beautyPace");
      const ch = beauty || {};
      const c = ch.counts || {};
      const pace = ch.oct_end_pace || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("BUY BEAUTY", c.buy_beauty||c.buy_now||0, (c.buy_beauty||c.buy_now||0)>0?"up":""),
          m("WATCH", c.watch||0),
          m("COOL", c.cool||0),
          m("Days to Oct-end", pace.days_left!=null?pace.days_left:"—", "up"),
          m("Need / flip", pace.pct_per_flip==null?"—":`+${fmt(pace.pct_per_flip,0)}%`, "up"),
        ].join("");
      }
      if (paceEl) {
        paceEl.innerHTML = `<strong>Lesson:</strong> ${ch.lesson||""}<br/><strong>Pace:</strong> ${pace.note||ch.purpose||""}`;
      }
      if (primaryEl) {
        const p = ch.primary;
        primaryEl.innerHTML = p
          ? `<div class="cards">${beautyCard(p)}</div>`
          : `<div class="empty">No primary beauty ticket — waiting for ~1mo DTE on AMD/META/MU/SNDK-class trend.</div>`;
      }
      if (buyEl) {
        const rows = ch.buy_beauty || ch.buy_now || [];
        buyEl.innerHTML = rows.length
          ? `<div class="cards">${rows.map(beautyCard).join("")}</div>`
          : `<div class="empty">No BUY BEAUTY — need 18–45 DTE call on a trending beauty name.</div>`;
      }
      if (watchEl) {
        const gated = [...(ch.watch||[]), ...(ch.cool||[]).slice(0,8)];
        watchEl.innerHTML = gated.length
          ? `<div class="cards">${gated.map(beautyCard).join("")}</div>`
          : `<div class="empty">Beauty lane idle.</div>`;
      }
      if (rulesEl) {
        const rules = ch.rules || [];
        rulesEl.innerHTML = rules.length ? `<strong>Rules:</strong> ${rules.join(" · ")}` : "";
      }
    }

    function fillRecLogMetrics(metricsId, board) {
      const metrics = document.getElementById(metricsId);
      if (!metrics || !board) return;
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const paper = board.paper_pnl_usd ?? board.journal_pnl_usd;
      const signal = board.board_signal_pnl_usd;
      const rows = [
        m("Paper journal P&L", paper==null?"—":`$${fmt(paper,2)}`, pctClass(paper)),
        m("Signal-log P&L", board.closed_pnl_usd==null?"—":`$${fmt(board.closed_pnl_usd,2)}`, pctClass(board.closed_pnl_usd)),
      ];
      if (signal != null && paper != null && Math.abs(Number(signal) - Number(paper)) > 1) {
        rows.push(m("Board-only signal", `$${fmt(signal,2)}`, pctClass(signal)));
      }
      rows.push(
        m("Open", board.open??0),
        m("Closed", board.closed??0),
        m("Wins", board.wins??0, "up"),
        m("Losses", board.losses??0, "down"),
        m("Scratch/lapse", (board.scratches||0)+(board.lapsed||0)),
      );
      metrics.innerHTML = rows.join("");
    }

    function renderRecLog(elId, board, emptyMsg, metricsId) {
      const el = document.getElementById(elId);
      if (!el) return;
      if (metricsId) fillRecLogMetrics(metricsId, board || {});
      const open = (board && board.open_recs) || [];
      const closed = (board && board.closed_recs) || [];
      if (!open.length && !closed.length) {
        el.innerHTML = `<div class="empty">${emptyMsg||"No recommendations logged yet."}</div>`;
        return;
      }
      const strikeTxt = (r) => {
        if (r.strike == null) return "—";
        const side = (r.right || "C") === "P" ? "p" : "c";
        return `${Number(r.strike).toFixed(Number(r.strike) % 1 ? 2 : 0)}${side}`;
      };
      const pnlTone = (r) => {
        if (r.status === "lapsed" || r.profit_pct == null) return "";
        return r.profit_pct > 0 ? "long" : (r.profit_pct < 0 ? "short" : "");
      };
      const cardOpen = (r) => `<article class="action-card long">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol} <span class="tag">${r.section||""}</span></div>
          <div class="ac-dir long">${r.open_action||"ENTRY"}${r.on_board?"":" · OFF BOARD"}</div>
        </div>
        <div class="ac-meta">
          <div>Strike / expiry<strong>${strikeTxt(r)} · ${r.expiry||"—"}${r.dte!=null?` (${r.dte}DTE)`:""}</strong></div>
          <div>Entry ask<strong>${r.entry_price==null?"—":"$"+fmt(r.entry_price,2)}</strong></div>
          <div>First entry (CST)<strong>${fmtCST(r.recommended_at)}</strong></div>
          <div>Last seen (CST)<strong>${fmtCST(r.last_recommended_at||r.recommended_at)}</strong></div>
          <div>Contract<strong class="mono" style="font-size:.72rem">${r.contract||"—"}</strong></div>
          <div>Status<strong>${r.on_board?"On board":"Off board"}</strong></div>
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.45rem 0 0">${r.headline||r.reason||""}</p>
      </article>`;
      const cardClosed = (r) => {
        const tone = pnlTone(r);
        const dir = r.status === "lapsed" ? "LAPSE" : (r.close_action||"EXIT");
        const pnlLabel = r.status === "lapsed" ? "—" : (r.pnl_usd==null?"—":"$"+fmt(r.pnl_usd,2));
        const pctLabel = r.status === "lapsed" ? "lapse" : (r.profit_pct==null?"—":fmt(r.profit_pct,1)+"%");
        return `<article class="action-card ${tone||""}">
        <div class="ac-top">
          <div class="ac-sym">${r.symbol} <span class="tag">${r.section||""}</span></div>
          <div class="ac-dir ${tone||""}">${dir}</div>
        </div>
        <div class="ac-meta">
          <div>Strike / expiry<strong>${strikeTxt(r)} · ${r.expiry||"—"}</strong></div>
          <div>Entry<strong>${r.entry_price==null?"—":"$"+fmt(r.entry_price,2)}</strong></div>
          <div>Exit<strong>${r.exit_price==null?"—":"$"+fmt(r.exit_price,2)}</strong></div>
          <div>Entry (CST)<strong>${fmtCST(r.recommended_at)}</strong></div>
          <div>Exit (CST)<strong>${fmtCST(r.closed_at)}</strong></div>
          <div>Profit %<strong class="${r.profit_pct==null?"":pctClass(r.profit_pct)}">${pctLabel}</strong></div>
          <div>P&amp;L $<strong class="${r.pnl_usd==null?"":pctClass(r.pnl_usd)}">${pnlLabel}</strong></div>
          <div>Contracts<strong>${r.contracts==null?"—":r.contracts}</strong></div>
          ${levelsMeta(r)}
        </div>
        <p class="why" style="margin:.45rem 0 0">${r.exit_reason||r.reason||r.headline||""}</p>
      </article>`;
      };
      let html = "";
      if (board && board.pnl_note) {
        html += `<p class="lede" style="margin:.1rem 0 .55rem;font-size:.74rem">${board.pnl_note}</p>`;
      }
      if (open.length) {
        html += `<div class="status" style="margin:.2rem 0 .45rem">OPEN / STILL TRACKING (${open.length}) · times in CST</div>
          <div class="cards">${open.map(cardOpen).join("")}</div>`;
      }
      if (closed.length) {
        html += `<div class="status" style="margin:.9rem 0 .45rem">CLOSED / LAPSED — EXIT / P&amp;L (${closed.length}) · times in CST</div>
          <div class="cards">${closed.map(cardClosed).join("")}</div>`;
      }
      el.innerHTML = html;
    }

    function renderRecLogAll(rec) {
      const allEl = document.getElementById("recLogAll");
      if (!rec) {
        if (allEl) allEl.innerHTML = `<div class="empty">Recommendation log empty.</div>`;
        return;
      }
      const ins = (DATA.insights && DATA.insights.performance) || {};
      const merged = {
        ...rec,
        paper_pnl_usd: rec.paper_pnl_usd ?? rec.journal_pnl_usd ?? ins.realized_pnl_usd,
        journal_pnl_usd: rec.journal_pnl_usd ?? ins.realized_pnl_usd,
      };
      fillRecLogMetrics("recLogMetrics", merged);
      const by = rec.by_section || {};
      // Prefer combined all list
      renderRecLog("recLogAll", {
        open_recs: (rec.open_recs || (rec.all||[]).filter(r=>r.status==="open")),
        closed_recs: (rec.closed_recs || (rec.all||[]).filter(r=>r.status==="closed"||r.status==="lapsed")),
        pnl_note: rec.pnl_note,
      }, "No recommendations logged yet — appear after BUY NOW / ENTRY pulses.");
      // Section panels (each desk tab has its own metrics + cards)
      renderRecLog("lotteryRecLog", by.lottery || rec.lottery, "No lottery recommendations logged yet.", "lotteryRecLogMetrics");
      renderRecLog("challengeRecLog", by.challenge || rec.challenge, "No challenge recommendations logged yet.", "challengeRecLogMetrics");
      renderRecLog("odte1kRecLog", by.odte_1k || rec.odte_1k, "No 0DTE $1K IN/OUT recommendations logged yet.", "odte1kRecLogMetrics");
      renderRecLog("odteRecLog", by.odte || rec.odte, "No 0DTE recommendations logged yet.", "odteRecLogMetrics");
      renderRecLog("weeklyRecLog", by.weekly || rec.weekly, "No weekly recommendations logged yet.", "weeklyRecLogMetrics");
      renderRecLog("swingRecLog", by.swing || rec.swing, "No swing recommendations logged yet.", "swingRecLogMetrics");
    }

    function renderExplosive(rows, lottery) {
      const mini = document.getElementById("explosiveMini");
      const table = document.getElementById("explosiveTable");
      const metrics = document.getElementById("explosiveMetrics");
      const primaryEl = document.getElementById("lotteryPrimary");
      const buyEl = document.getElementById("lotteryBuy");
      const sellEl = document.getElementById("lotterySell");
      const waitEl = document.getElementById("lotteryWait");
      const list = rows || [];
      const lot = lottery || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const counts = lot.counts || {};
      metrics.innerHTML = [
        m("BUY NOW", counts.buy_now||0, (counts.buy_now||0)>0?"up":""),
        m("SELL NOW", counts.sell_now||0, (counts.sell_now||0)>0?"down":""),
        m("WAIT", counts.wait||0),
        m("SKIP", counts.skip||0),
        m("Tickets scanned", list.length),
        m("Top mult", list[0] ? `${fmt(list[0].best_mult,0)}×` : "—", "up"),
      ].join("");

      const actionable = [...(lot.sell_now||[]), ...(lot.buy_now||[])].slice(0,4);
      if (primaryEl) {
        primaryEl.innerHTML = actionable.length
          ? actionable.map(lotteryCard).join("")
          : `<div class="empty">No lottery BUY/SELL cleared the playbook — see WAIT/SKIP for why tickets are gated.</div>`;
      }
      if (buyEl) buyEl.innerHTML = lotteryActionRows(lot.buy_now||[]);
      if (sellEl) sellEl.innerHTML = lotteryActionRows(lot.sell_now||[]);
      if (waitEl) {
        const gated = [...(lot.wait||[]), ...(lot.skip||[]).slice(0,8)];
        waitEl.innerHTML = lotteryActionRows(gated);
      }

      if (!list.length) {
        mini.innerHTML = `<div class="empty">No explosive tickets yet — need cheap 0DTE/1DTE calls with ≥3× convexity on a rip.</div>`;
        table.innerHTML = mini.innerHTML;
        return;
      }
      const rowHtml = (r) => `<tr>
        <td><strong>${r.symbol}</strong> <span class="tag">${r.dte<=0?"0DTE":r.dte+"DTE"}</span></td>
        <td class="mono">${fmt(r.strike,2)}c</td>
        <td class="mono">$${fmt(r.ask,2)}</td>
        <td class="mono">${fmt(r.moneyness_pct,2)}%</td>
        <td class="mono up"><strong>${fmt(r.mult_at_2pct,1)}×</strong></td>
        <td class="mono up">${fmt(r.mult_at_3pct,1)}×</td>
        <td class="mono up">${fmt(r.mult_at_5pct,1)}×</td>
        <td class="mono"><strong class="up">+${fmt(r.pct_gain_best,0)}%</strong> on +${fmt(r.best_move_pct,0)}%</td>
        <td class="mono">${fmt(r.lottery_score,0)}</td>
        <td class="why">${r.thesis||""}</td>
      </tr>`;
      const head = `<table><thead><tr>
        <th>Symbol</th><th>Strike</th><th>Ask</th><th>OTM%</th><th>On +2%</th><th>On +3%</th><th>On +5%</th><th>Best upside</th><th>Lottery</th><th>Why</th>
      </tr></thead><tbody>`;
      // Overview: actionable lottery first, else top gated tickets
      if (actionable.length) {
        mini.innerHTML = actionable.slice(0,3).map(lotteryCard).join("");
      } else {
        const topWait = (lot.wait||[]).slice(0,2);
        mini.innerHTML = topWait.length
          ? topWait.map(lotteryCard).join("") + `<p class="lede" style="margin-top:.6rem">${lot.playbook_note||""}</p>`
          : head + list.slice(0,4).map(rowHtml).join("") + "</tbody></table>";
      }
      table.innerHTML = head + list.map(rowHtml).join("") + "</tbody></table>";
      const rec = (DATA.rec_log && DATA.rec_log.by_section && DATA.rec_log.by_section.lottery) || (DATA.rec_log && DATA.rec_log.lottery);
      renderRecLog("lotteryRecLog", rec, "No lottery recommendations logged yet.", "lotteryRecLogMetrics");
    }

    function renderLotteryV2(board) {
      const metrics = document.getElementById("lotteryV2Metrics");
      const ticketsEl = document.getElementById("lotteryV2Tickets");
      const skipEl = document.getElementById("lotteryV2Skip");
      if (!metrics && !ticketsEl) return;
      const ch = board || {};
      const c = ch.counts || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      if (metrics) {
        metrics.innerHTML = [
          m("LOG", c.log || (ch.tickets || []).length, (c.log || (ch.tickets || []).length) ? "up" : ""),
          m("SKIP", c.skip || 0),
          m("Scanned", c.scanned || 0),
          m("Route", ch.routed ? "ON" : "OFF"),
        ].join("");
      }
      const card = (r) => {
        const log = String(r.action || "") === "LOG";
        const right = String(r.right || "C").toUpperCase() === "P" ? "PUT" : "CALL";
        return `<article class="action-card ${log ? "long" : "wait"}">
          <div class="ac-top"><span class="badge ${log ? "buy" : "wait"}">${log ? "LOG ONLY" : "SKIP"}</span>
            <strong>${r.symbol || "—"}</strong> <span class="tag">${right}</span>
            <span class="tag">${r.dte != null ? r.dte + "DTE" : "—"}</span></div>
          <div class="ac-conf">${r.headline || ""}</div>
          <div class="ac-meta">
            <div>Ask<strong>${r.ask == null ? "—" : "$" + fmt(r.ask, 2)}</strong></div>
            <div>Size<strong>${r.size_usd == null ? "—" : "$" + fmt(r.size_usd, 0)}</strong></div>
            <div>Confirms<strong>${r.confirms == null ? "—" : r.confirms}</strong></div>
            <div>Strike<strong>${r.strike == null ? "—" : fmt(r.strike, 2)}</strong></div>
          </div>
          <div class="why">${r.detail || ""}</div>
          ${r.exit_plan ? `<p class="why" style="margin:.35rem 0 0">${r.exit_plan}</p>` : ""}
        </article>`;
      };
      const tickets = ch.tickets || ch.log || [];
      if (ticketsEl) {
        ticketsEl.innerHTML = tickets.length
          ? `<div class="cards">${tickets.map(card).join("")}</div>`
          : `<div class="empty">No lottery v2 LOG tickets. A name needs a held ORB15 + VWAP break, a $0.05–$0.40 ask, and one more confirm. Missing tape stays SKIP — it is not a buy.</div>`;
      }
      if (skipEl) {
        const skips = ch.skip || [];
        skipEl.innerHTML = skips.length
          ? `<div class="cards">${skips.slice(0, 8).map(card).join("")}</div>`
          : `<div class="empty">No skip rows.</div>`;
      }
    }

    function renderChallenge(ch) {
      const metrics = document.getElementById("challengeMetrics");
      const primaryEl = document.getElementById("challengePrimary");
      const pathEl = document.getElementById("challengePath");
      const ticketsEl = document.getElementById("challengeTickets");
      const statusEl = document.getElementById("challengeStatus");
      const bookEl = document.getElementById("challengeBook");
      const planEl = document.getElementById("challengePlan");
      const disc = document.getElementById("challengeDisclaimer");
      const earnWatchEl = document.getElementById("challengeEarningsWatch");
      const swingEarnEl = document.getElementById("swingEarningsWatch");
      if (!ch || !Object.keys(ch).length) {
        if (ticketsEl) ticketsEl.innerHTML = `<div class="empty">Challenge board loading…</div>`;
        return;
      }
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const path = ch.path || {};
      const pace = ch.pace || {};
      const paceM = pace.milestone || {};
      const c = ch.counts || {};
      // Prefer ledger book (always written by API); sync.book is fallback
      const book = (ch.book && (ch.book.trades || ch.book.cash!=null)) ? ch.book
                 : ((ch.sync && ch.sync.book) || {});
      const sync = ch.sync || {};
      const holdLbl = (t) => t.hold_approx_label || (t.hold_ideal_days!=null?`≈${t.hold_ideal_days}d (${t.hold_min_days||"?"}–${t.hold_max_days||"?"}d)`:(t.hold_period_label||"—"));
      const spotBadge = (t) => {
        const src=t.spot_source||"none";
        if (src==="live") return `<span class="badge buy">LIVE</span>`;
        if (src==="cache") return `<span class="badge wait">CACHE</span>`;
        if (src==="scan") return `<span class="badge skip">SCAN</span>`;
        return `<span class="badge sell">NO SPOT</span>`;
      };
      const enterMode = ch.enter_mode || sync.enter_mode || (sync.paused || ch.paused ? "paused" : "ok");
      const pauseBanner = document.getElementById("challengePauseBanner");
      if (pauseBanner) {
        if (enterMode === "paused" || enterMode === "quality_only" || sync.paused || ch.paused) {
          const reason = ch.pause_reason || sync.pause_reason || "Auto-enter gated after consecutive losses";
          const modeTxt = enterMode === "quality_only" ? "QUALITY-ONLY RESUME" : "AUTO-ENTER PAUSED";
          const cls = enterMode === "quality_only" ? "up" : "down";
          pauseBanner.style.display = "block";
          pauseBanner.innerHTML = `<strong class="${cls}">${modeTxt}</strong>
            · Sleeve equity <strong>$${Number(book.equity!=null?book.equity:(book.cash||0)).toLocaleString(undefined,{maximumFractionDigits:0})}</strong>
            · ${reason}
            <div class="why" style="margin:.35rem 0 0">Closed ${book.flips_closed||0} flips (W${book.wins||0}/L${book.losses||0}). ENTRY tickets can still list while paper enter is gated — that is why equity can sit near $900 for days.</div>`;
        } else {
          pauseBanner.style.display = "none";
          pauseBanner.innerHTML = "";
        }
      }
      if (metrics) {
        const tgt = book.target_usd!=null?book.target_usd:(ch.target_usd||100000);
        const startCash = book.starting_cash!=null?book.starting_cash:(ch.start_usd||1000);
        const closedFlips = (book.trades||[]).filter(t=>t.status==="closed");
        const lastClosed = closedFlips.length?closedFlips[closedFlips.length-1]:null;
        const bankPct = book.sniper_bank_pct!=null?book.sniper_bank_pct:20;
        const flatH = book.sniper_flatten_hours!=null?book.sniper_flatten_hours:4;
        const daysLeft = (ch.oct_end_pace&&ch.oct_end_pace.days_left)!=null
          ? ch.oct_end_pace.days_left
          : ((ch.deadline||pace.days)!=null?(pace.days!=null?Math.round(pace.days):"—"):"—");
        metrics.innerHTML = [
          m("Start → target", `$${Number(startCash).toLocaleString(undefined,{maximumFractionDigits:0})} → $${Number(tgt).toLocaleString(undefined,{maximumFractionDigits:0})}`),
          m("Sleeve cash", book.cash!=null?`$${Number(book.cash).toLocaleString(undefined,{maximumFractionDigits:0})}`:"—"),
          m("Sleeve equity", book.equity!=null?`$${Number(book.equity).toLocaleString(undefined,{maximumFractionDigits:0})}`:`$${Number(startCash).toLocaleString()}`, enterMode==="paused"?"down":""),
          m("Enter mode", String(enterMode).replace("_"," ").toUpperCase(), enterMode==="ok"?"up":(enterMode==="quality_only"?"":"down")),
          m("→ $100k", book.progress_pct!=null?`${fmt(book.progress_pct,3)}%`:(book.milestone_100k_pct!=null?`${fmt(book.milestone_100k_pct,3)}%`:"—"), "up"),
          m("Days to Oct 31", daysLeft, "up"),
          m("Same-day bank", `+${fmt(bankPct,0)}% / ${fmt(flatH,0)}h flat`, "up"),
          m("Last flip P&L", lastClosed?(lastClosed.pnl_usd==null?"—":`$${fmt(lastClosed.pnl_usd,2)} (${lastClosed.profit_pct==null?"—":fmt(lastClosed.profit_pct,1)+"%"})`):"—", lastClosed&&(lastClosed.pnl_usd||0)>=0?"up":""),
          m("Need / flip", (ch.oct_end_pace&&ch.oct_end_pace.pct_per_flip)!=null?`+${fmt(ch.oct_end_pace.pct_per_flip,0)}%`:(paceM.pct_per_flip==null?(path.pct_per_flip==null?"—":`+${fmt(path.pct_per_flip,0)}%`):`+${fmt(paceM.pct_per_flip,0)}%`), "up"),
          m("ENTRY / HOLD / EXIT", `${c.entry||0} / ${c.hold||0} / ${c.exit||0}`),
          m("Closed flips", `${book.flips_closed||0} (W${book.wins||0}/L${book.losses||0})`),
          m("Epoch", book.epoch||ch.epoch||"—"),
        ].join("");
      }

      const earnBadge = (t) => {
        const w = t.earnings_window||t.window||"none";
        const b = t.bucket||"";
        let core = `<span class="badge skip">—</span>`;
        if (w==="post_earnings"||b==="post") core = `<span class="badge buy">POST-EARN</span>`;
        else if (w==="earnings_day"||b==="today") core = `<span class="badge sell">TODAY</span>`;
        else if (b==="this_week") core = `<span class="badge wait">THIS WEEK</span>`;
        else if (b==="next_week") core = `<span class="badge wait">NEXT WEEK</span>`;
        else if (w==="pre_earnings") core = `<span class="badge wait">PRE-EARN</span>`;
        else if (w==="earnings_soon"||b==="soon") core = `<span class="badge skip">SOON</span>`;
        const darling = t.darling ? ` <span class="tag">darling</span>` : "";
        const sess = t.earnings_session ? ` <span class="tag">${String(t.earnings_session).toUpperCase()}</span>` : "";
        return core + darling + sess;
      };
      const renderEarnWatch = (el) => {
        if (!el) return;
        const rows = ch.earnings_watch || [];
        if (!rows.length) {
          el.innerHTML = `<div class="empty">No near-term earnings in watch universe yet (cache warming / fetch limit).</div>`;
          return;
        }
        el.innerHTML = `<table><thead><tr>
          <th>When</th><th>Symbol</th><th>IV move</th><th>Days</th><th>Date</th><th>Bias</th><th>Note</th>
        </tr></thead><tbody>${rows.slice(0,40).map(r=>{
          const bias = r.strategy_bias||"—";
          const cls = bias==="prefer_post"?"buy":(bias==="caution_pre"||bias==="avoid_short_premium"?"sell":"wait");
          const days = (r.bucket==="post"||r.window==="post_earnings")
            ? (r.days_since_earnings!=null?r.days_since_earnings+"d since":"—")
            : (r.days_to_earnings!=null?r.days_to_earnings+"d to":(r.days_since_earnings!=null?r.days_since_earnings+"d since":"—"));
          const name = r.company_name ? `<div class="why">${r.company_name}</div>` : "";
          const iv = r.iv_move_pct!=null ? `±${fmt(r.iv_move_pct,1)}%` : "—";
          return `<tr>
            <td>${earnBadge(r)}</td>
            <td><strong>${r.symbol}</strong>${name}</td>
            <td class="mono">${iv}</td>
            <td class="mono">${days}</td>
            <td class="mono">${r.next_earnings||r.last_earnings||"—"}</td>
            <td><span class="badge ${cls}">${bias}</span>${r.prefer_leap?` <span class="tag">LEAP</span>`:""}</td>
            <td class="why">${r.label||""}</td>
          </tr>`;
        }).join("")}</tbody></table>`;
      };
      renderEarnWatch(earnWatchEl);
      renderEarnWatch(swingEarnEl);
      const reasonList = (t) => {
        const rs = t.reasons||[];
        if (!rs.length) return t.recommend_reason||t.thesis||"";
        return `<div class="why"><strong>${t.recommend_reason||""}</strong><ul style="margin:.25rem 0 0;padding-left:1.1rem">${rs.slice(0,7).map(r=>`<li>${r}</li>`).join("")}</ul></div>`;
      };

      const t0 = ch.primary;
      if (primaryEl) {
        if (!t0) primaryEl.innerHTML = `<div class="empty">No sure-shot sprint ticket cleared the hist filter yet — run a scan.</div>`;
        else {
          const tier = t0.certainty_tier||"strong";
          const act = t0.action||"WAIT";
          const kind = act==="EXIT"?"short":(act==="ENTRY"||act==="HOLD"?"long":"wait");
          primaryEl.innerHTML = `<article class="action-card ${kind}">
            <div class="ac-top">
              <div class="ac-sym">${t0.symbol} <span class="tag">${t0.right==="P"?"PUT":"CALL"}</span> <span class="tag">${(t0.market_cap_tier||"").replace("_","/")}</span> ${earnBadge(t0)} ${spotBadge(t0)}${t0.fits_4mo_500k?` <span class="badge buy">OCT $100k</span>`:""}${t0.sniper||t0.certainty_tier==="sniper"?` <span class="badge buy">SAME-DAY</span>`:""}</div>
              <div class="ac-dir ${kind}">${act} · ${tier.toUpperCase()}</div>
            </div>
            <div class="ac-conf">Hist win ${fmt(t0.hist_win_pct,0)}% · n=${t0.hist_samples} · <strong>approx hold ${holdLbl(t0)}</strong></div>
            <div class="bar"><i style="width:${Math.min(100,t0.hist_win_pct||0)}%"></i></div>
            <div class="ac-meta">
              <div>Approx hold<strong>${holdLbl(t0)}</strong></div>
              <div>Strike / expiry<strong>${t0.strike==null?"—":fmt(t0.strike,2)} · ${t0.expiry||"—"}</strong></div>
              <div>Day vol / OI<strong>${t0.volume==null?"—":Number(t0.volume).toLocaleString()} / ${t0.open_interest==null?"—":Number(t0.open_interest).toLocaleString()}</strong></div>
              <div>DTE / contract<strong>${t0.dte??"—"}d · ${t0.contract||"pending"}</strong></div>
              <div>Opt ${t0.mark_source||"price"} → tgt<strong>${(t0.ask??t0.option_last)==null?"—":"$"+fmt(t0.ask??t0.option_last,2)} → ${t0.target_ask==null?"—":"$"+fmt(t0.target_ask,2)}</strong></div>
              <div>Strike rate ≥1%/≥2%<strong>${t0.hit_1pct==null?"—":fmt(t0.hit_1pct,0)+"%"} / ${t0.hit_2pct==null?"—":fmt(t0.hit_2pct,0)+"%"}</strong></div>
              ${levelsMeta(t0)}
            </div>
            <p class="why" style="margin:.55rem 0 0">${t0.status_detail||""}${t0.data_note?` · ${t0.data_note}`:""}</p>
            ${reasonList(t0)}
          </article>`;
        }
      }

      if (statusEl) {
        const rows = [...(ch.exit||[]), ...(ch.hold||[]), ...(ch.entry||[])].slice(0,12);
        statusEl.innerHTML = !rows.length
          ? `<div class="empty">No ENTRY/HOLD/EXIT updates yet.</div>`
          : `<table><thead><tr>
              <th>Status</th><th>Side</th><th>Symbol</th><th>Strike</th><th>Call/Put wall</th><th>Soft EXIT</th><th>Vol/OI</th><th>Opt $</th><th>Hist</th><th>Strike rate</th><th>Hold</th><th>Why</th>
            </tr></thead><tbody>${rows.map(t=>{
              const a=(t.action||"WAIT");
              const cls=a==="EXIT"?"sell":(a==="ENTRY"?"buy":(a==="HOLD"?"hold":"wait"));
              const mark=t.ask??t.option_last;
              const liqBad=(Number(t.volume||0)<=0 && Number(t.open_interest||0)<5000);
              const hz = t.horizon || t.dte_bucket || (t.hold_style) || "swing";
              const w = (t.hit_1pct!=null) ? {hit1:t.hit_1pct, hit2:t.hit_2pct} : winLookup(t.symbol, hz);
              const sr = w.hit1==null ? "—" : `${fmt(w.hit1,0)}% ≥1%` + (w.hit2==null?"":` / ${fmt(w.hit2,0)}% ≥2%`);
              return `<tr>
                <td><span class="badge ${cls}">${a}</span></td>
                <td class="mono">${t.right==="P"?"PUT":"CALL"}</td>
                <td><strong>${t.symbol}</strong> ${spotBadge(t)} ${earnBadge(t)}</td>
                <td class="mono"><strong>${t.strike==null?"—":fmt(t.strike,2)}</strong><div class="why">${t.expiry||""}</div></td>
                <td class="mono"><span class="up">${t.call_wall==null?"—":fmt(t.call_wall,2)}</span> / <span class="down">${t.put_wall==null?"—":fmt(t.put_wall,2)}</span></td>
                <td class="mono up"><strong>${t.soft_exit==null?"—":"$"+fmt(t.soft_exit,2)}</strong><div class="why">${t.primary_wall_side||""} wall${t.wall_buffer_usd!=null?" −$"+fmt(t.wall_buffer_usd,2):""}</div></td>
                <td class="mono ${liqBad?"down":"up"}">${t.volume==null?"—":Number(t.volume).toLocaleString()} / ${t.open_interest==null?"—":Number(t.open_interest).toLocaleString()}</td>
                <td class="mono"><strong>${mark==null?"—":"$"+fmt(mark,2)}</strong><div class="why">${t.mark_source||""}${t.target_ask!=null?" → $"+fmt(t.target_ask,2):""}</div></td>
                <td class="mono up"><strong>${t.hist_win_pct==null?"—":fmt(t.hist_win_pct,0)+"%"}</strong><div class="why">n=${t.hist_samples??"—"}</div></td>
                <td class="mono" title="Underlying ≥1% / ≥2% after signal (~1 month for leap/swing)"><strong>${sr}</strong></td>
                <td class="mono"><strong>${holdLbl(t)}</strong></td>
                <td class="why">${t.recommend_reason||t.status_detail||t.thesis||""}${t.wall_exit_hint?`<div><strong>Wall:</strong> ${t.wall_exit_hint}</div>`:""}</td>
              </tr>`;
            }).join("")}</tbody></table>`;
      }

      if (bookEl) {
        const open=(book.trades||[]).filter(t=>t.status==="open");
        const closed=(book.trades||[]).filter(t=>t.status==="closed").slice(-8).reverse();
        const cash = book.cash!=null?book.cash:(ch.start_usd||1000);
        const equity = book.equity!=null?book.equity:cash;
        const syncNote = (sync.entered&&sync.entered.length)?` · paper entered ${sync.entered.join(", ")}`:"";
        const syncExit = (sync.exited&&sync.exited.length)?` · paper exited ${sync.exited.join(", ")}`:"";
        const modeNote = (enterMode && enterMode!=="ok")
          ? ` · <strong class="${enterMode==="paused"?"down":""}">${String(enterMode).replace("_"," ").toUpperCase()}</strong>${(ch.pause_reason||sync.pause_reason)?` — ${ch.pause_reason||sync.pause_reason}`:""}`
          : "";
        bookEl.innerHTML = `
          <div class="ac-meta" style="margin-bottom:.5rem">
            <div>Start<strong>$${Number(book.starting_cash!=null?book.starting_cash:(ch.start_usd||1000)).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>Target<strong>$${Number(book.target_usd!=null?book.target_usd:(ch.target_usd||100000)).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>Cash<strong>$${Number(cash).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>Equity<strong>$${Number(equity).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>Open flips<strong>${book.open_trades!=null?book.open_trades:open.length}</strong></div>
            <div>Closed flips<strong>${book.flips_closed||0}</strong></div>
            <div>Win/Loss<strong>${book.wins||0}/${book.losses||0}</strong></div>
            <div>Same-day bank<strong>+${fmt(book.sniper_bank_pct!=null?book.sniper_bank_pct:20,0)}% / ${fmt(book.sniper_flatten_hours!=null?book.sniper_flatten_hours:4,0)}h</strong></div>
          </div>
          <p class="why" style="margin:.2rem 0 .55rem">Sleeve ledger · epoch ${book.epoch||"—"} · deadline ${ch.deadline||"2026-10-31"}${syncNote}${syncExit || " · refresh after Paper ENTER"}${modeNote}</p>
          ${open.length?open.map(t=>{
            const tgtPct = t.target_profit_pct!=null?t.target_profit_pct:(t.target_premium_mult!=null?((t.target_premium_mult-1)*100):null);
            const tgtAsk = t.target_ask!=null?t.target_ask:(t.entry_ask!=null&&t.target_premium_mult!=null?t.entry_ask*t.target_premium_mult:null);
            return `<article class="action-card ${t.last_action==="EXIT"?"short":"long"}" style="margin-bottom:.65rem">
              <div class="ac-top">
                <div class="ac-sym">${t.symbol} <span class="tag">${t.right==="P"?"PUT":"CALL"}</span>
                  <span class="badge ${t.last_action==="EXIT"?"sell":"hold"}">${t.last_action||"HOLD"}</span></div>
                <div class="ac-dir ${t.last_action==="EXIT"?"short":"long"}">${t.hold_approx_label||`max ${t.hold_max_days||"—"}d`}</div>
              </div>
              <div class="ac-meta">
                <div>Entered (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
                <div>Strike / expiry<strong>${t.strike==null?"—":fmt(t.strike,2)} · ${t.expiry||"—"}</strong></div>
                <div>Contract / DTE<strong>${t.contract||"—"} · ${t.dte_at_entry??"—"}d</strong></div>
                <div>Entry → mark<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.mark,2)}</strong></div>
                <div>Unrealized / target<strong class="${pctClass(t.unrealized_pct)}">${t.unrealized_pct==null?"—":fmt(t.unrealized_pct,1)+"%"} / ${tgtPct==null?"—":"+"+fmt(tgtPct,0)+"%"}</strong></div>
                <div>Target ask<strong>${tgtAsk==null?"—":"$"+fmt(tgtAsk,2)}</strong></div>
                <div>Strike rate ≥1%/≥2%<strong>${t.hit_1pct==null?"—":fmt(t.hit_1pct,0)+"%"} / ${t.hit_2pct==null?"—":fmt(t.hit_2pct,0)+"%"}</strong></div>
                <div>Hist win<strong>${t.hist_win_pct==null?"—":fmt(t.hist_win_pct,0)+"%"} (n=${t.hist_samples??"—"})</strong></div>
                <div>Held / max<strong>${t.hold_days==null?"0":fmt(t.hold_days,1)}d / ${t.hold_max_days||"—"}d</strong></div>
                <div>Contracts / cost<strong>${t.contracts||1} · $${fmt(t.cost,0)}</strong></div>
                <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
                <div>Balance (equity)<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:book.equity,0)}</strong></div>
                ${levelsMeta(t)}
              </div>
              <p class="why" style="margin:.45rem 0 0"><strong>EXIT plan:</strong> ${t.exit_plan||t.last_action_detail||"—"}</p>
              <p class="why" style="margin:.25rem 0 0"><strong>ENTER was:</strong> ${t.enter_plan||t.entry_reason||"—"}</p>
              ${t.balance_note?`<p class="why" style="margin:.25rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
              <div class="playbook" style="margin-top:.45rem">
                <button type="button" class="tag" data-ch-exit="${t.id}">Paper EXIT now</button>
              </div>
            </article>`;
          }).join(""):`<div class="empty">No open challenge flip — click <strong>Paper ENTER</strong> on an ENTRY ticket below.</div>`}
          ${closed.length?`<div class="status" style="margin-top:.7rem">CLOSED · times in CST</div><div class="cards">${closed.map(t=>`<article class="action-card ${((t.profit_pct||0)>=0)?"long":"short"}">
            <div class="ac-top">
              <div class="ac-sym">${t.symbol} <span class="tag">${t.right==="P"?"PUT":"CALL"}</span></div>
              <div class="ac-dir ${((t.profit_pct||0)>=0)?"long":"short"}">EXIT</div>
            </div>
            <div class="ac-meta">
              <div>Entry (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Exit (CST)<strong>${fmtCST(t.exited_at||t.closed_at)}</strong></div>
              <div>Strike / expiry<strong>${t.strike==null?"—":fmt(t.strike,2)} · ${t.expiry||"—"}</strong></div>
              <div>In → out $<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.exit_bid,2)}</strong></div>
              <div>P&amp;L % / $<strong class="${pctClass(t.profit_pct)}">${t.profit_pct==null?"—":fmt(t.profit_pct,1)+"%"} · ${t.pnl_usd==null?"—":"$"+fmt(t.pnl_usd,2)}</strong></div>
              <div>Held<strong>${t.hold_days==null?"—":fmt(t.hold_days,1)+"d"}</strong></div>
              <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
              <div>Balance after EXIT<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:t.cash_after,0)}</strong></div>
              ${levelsMeta(t)}
            </div>
            <p class="why" style="margin:.45rem 0 0">${t.exit_reason||""}</p>
            ${t.balance_note?`<p class="why" style="margin:.25rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
          </article>`).join("")}</div>`:""}`;
        bookEl.querySelectorAll("[data-ch-exit]").forEach(btn=>{
          btn.addEventListener("click", async ()=>{
            btn.textContent = "Exiting…";
            try {
              const r = await fetch("/api/challenge/exit", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({trade_id: btn.getAttribute("data-ch-exit")})});
              const j = await r.json();
              if (!r.ok) throw new Error(j.error||"exit failed");
              await loadAll();
            } catch(e){ btn.textContent = "EXIT failed"; alert(e.message||e); }
          });
        });
      }

      if (planEl) {
        const focus = ch.primary || (ch.tickets||[])[0];
        if (!focus) planEl.innerHTML = `<div class="empty">No ticket plan yet.</div>`;
        else {
          const mark = focus.ask??focus.option_last;
          planEl.innerHTML = `<div class="ac-meta">
              <div>Symbol / side<strong>${focus.symbol} ${focus.right==="P"?"PUT":"CALL"}</strong></div>
              <div>Status<strong>${focus.action||"—"}</strong></div>
              <div>Strike / expiry<strong>${focus.strike==null?"—":fmt(focus.strike,2)} · ${focus.expiry||"—"} (${focus.dte??"—"}d)</strong></div>
              <div>Opt mark → target<strong>${mark==null?"—":"$"+fmt(mark,2)} → ${focus.target_ask==null?"—":"$"+fmt(focus.target_ask,2)} (+${fmt(focus.target_profit_pct,0)}%)</strong></div>
              <div>Strike rate ≥1%/≥2%<strong>${focus.hit_1pct==null?"—":fmt(focus.hit_1pct,0)+"%"} / ${focus.hit_2pct==null?"—":fmt(focus.hit_2pct,0)+"%"}</strong></div>
              <div>Approx hold<strong>${holdLbl(focus)}</strong></div>
              ${levelsMeta(focus)}
            </div>
            <p class="why" style="margin:.55rem 0 0"><strong>ENTER:</strong> ${focus.enter_plan||"—"}</p>
            <p class="why" style="margin:.35rem 0 0"><strong>EXIT:</strong> ${focus.exit_plan||"—"}</p>
            ${(focus.action==="ENTRY" && focus.ask!=null && focus.contract)?`<div class="playbook" style="margin-top:.55rem"><button type="button" class="tag" id="chEnterPrimary">Paper ENTER this ticket</button></div>`:""}`;
          const ent = document.getElementById("chEnterPrimary");
          if (ent) ent.addEventListener("click", async ()=>{
            ent.textContent = "Entering…";
            try {
              const r = await fetch("/api/challenge/enter", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({symbol: focus.symbol, right: focus.right})});
              const j = await r.json();
              if (!r.ok) throw new Error(j.error||"enter failed");
              await loadAll();
            } catch(e){ ent.textContent = "ENTER failed"; alert(e.message||e); }
          });
        }
      }

      if (pathEl) {
        const paths = ch.paths || [];
        const hp = ch.hold_periods || {};
        const sched = pace.schedule || path.schedule || [];
        const balLog = book.balance_log || [];
        pathEl.innerHTML = `
          <p class="lede" style="margin-top:0"><strong>$1k → $100k by Oct 31 (same-day sniper):</strong> ${pace.note||"—"}</p>
          <p class="lede" style="margin-top:.35rem">${path.note||""}</p>
          <div class="playbook" style="margin-bottom:.55rem">
            ${["sprint","weekly","swing","leap"].map(k=>{
              const h=hp[k]||{};
              return `<span class="tag">${k}: ${h.label||"—"}</span>`;
            }).join("")}
            <span class="tag">Prefer same-day sniper +20% / 4h flatten</span>
          </div>
          <div class="status" style="margin:.2rem 0 .4rem">Oct compound schedule (same-day ~${pace.ideal_hold_days||1}d holds)</div>
          <table><thead><tr><th>Flip</th><th>Days</th><th>Equity</th><th>Milestone</th></tr></thead>
          <tbody>${(sched.slice(0,16)).map(s=>`<tr>
            <td class="mono">${s.flip}</td>
            <td class="mono">${s.months_elapsed==null?"—":fmt((s.months_elapsed||0)*30,0)}</td>
            <td class="mono up"><strong>$${Number(s.equity||0).toLocaleString()}</strong></td>
            <td class="why">${s.hit_target||s.hit_milestone?"$100k":"—"}</td>
          </tr>`).join("")||`<tr><td colspan="4" class="empty">No pace schedule</td></tr>`}</tbody></table>
          <div class="status" style="margin:.75rem 0 .4rem">Classic path flip counts</div>
          <table><thead><tr><th>Flips</th><th>Need / flip</th><th>Multiple / flip</th></tr></thead>
          <tbody>${paths.map(p=>`<tr>
            <td class="mono">${p.flips}</td>
            <td class="mono up"><strong>+${fmt(p.pct_per_flip,0)}%</strong></td>
            <td class="mono">${fmt(p.mult_per_flip,2)}×</td>
          </tr>`).join("")}</tbody></table>
          <div class="status" style="margin:.75rem 0 .4rem">Balance after ENTRY / EXIT (CST)</div>
          ${balLog.length?`<table><thead><tr><th>When</th><th>Action</th><th>Sym</th><th>Cash before</th><th>Cash after</th><th>Equity after</th><th>P&amp;L</th></tr></thead>
            <tbody>${balLog.slice().reverse().slice(0,20).map(e=>`<tr>
              <td class="mono">${fmtCST(e.at)}</td>
              <td><span class="badge ${e.action==="EXIT"?"sell":"buy"}">${e.action}</span></td>
              <td><strong>${e.symbol||"—"}</strong></td>
              <td class="mono">$${fmt(e.cash_before,0)}</td>
              <td class="mono"><strong>$${fmt(e.cash_after,0)}</strong></td>
              <td class="mono up">$${fmt(e.equity_after,0)}</td>
              <td class="mono ${pctClass(e.pnl_usd)}">${e.pnl_usd==null?"—":"$"+fmt(e.pnl_usd,2)}</td>
            </tr>`).join("")}</tbody></table>`:`<div class="empty">No ENTRY/EXIT yet — balance updates after Paper ENTER / EXIT.</div>`}
          <ul class="lede" style="font-size:.76rem">${(ch.rules||[]).map(r=>`<li>${r}</li>`).join("")}</ul>`;
      }

      const tickets = ch.tickets || [];
      if (ticketsEl) {
        if (!tickets.length) ticketsEl.innerHTML = `<div class="empty">No tickets.</div>`;
        else ticketsEl.innerHTML = `<table><thead><tr>
          <th>Status</th><th>Side</th><th>Symbol</th><th>Strike</th><th>Call/Put wall</th><th>Soft EXIT</th><th>Vol / OI</th><th>Opt price</th><th>Hist</th><th>Strike rate</th><th>Hold</th><th>Reason</th>
        </tr></thead><tbody>${tickets.map(t=>{
          const a=t.action||"WAIT";
          const cls=a==="EXIT"?"sell":(a==="ENTRY"?"buy":(a==="HOLD"?"hold":"wait"));
          const mark = t.ask!=null?t.ask:t.option_last;
          const markLbl = t.mark_source==="last"?"last":(t.mark_source==="ask"?"ask":(mark!=null?"mark":"zone"));
          const vol=t.volume, oi=t.open_interest;
          const liqBad = (vol==null && oi==null) || (Number(vol||0)<=0 && Number(oi||0)<5000) || (Number(vol||0)<25 && Number(oi||0)<200);
          const hz = t.horizon || t.dte_bucket || t.hold_style || "swing";
          const w = (t.hit_1pct!=null) ? {hit1:t.hit_1pct, hit2:t.hit_2pct} : winLookup(t.symbol, hz);
          const sr = w.hit1==null ? "—" : `${fmt(w.hit1,0)}% ≥1%` + (w.hit2==null?"":` / ${fmt(w.hit2,0)}% ≥2%`);
          return `<tr>
          <td><span class="badge ${cls}">${a}</span></td>
          <td class="mono">${t.right==="P"?"PUT":"CALL"}</td>
          <td><strong>${t.symbol}</strong> ${spotBadge(t)} ${earnBadge(t)}${t.fits_4mo_500k?` <span class="badge buy">OCT $100k</span>`:""}${t.sniper||t.certainty_tier==="sniper"?` <span class="badge buy">SAME-DAY</span>`:""}${t.pace_style==="sprint"||t.pace_style==="weekly"?` <span class="tag">${t.pace_style} pace</span>`:""}<div class="why">spot ${t.spot==null?"—":"$"+fmt(t.spot,2)}</div></td>
          <td class="mono"><strong>${t.strike==null?"—":fmt(t.strike,2)}</strong><div class="why">${t.expiry||"—"} · ${t.dte==null?"":t.dte+"d"}</div></td>
          <td class="mono"><span class="up">${t.call_wall==null?"—":fmt(t.call_wall,2)}</span> / <span class="down">${t.put_wall==null?"—":fmt(t.put_wall,2)}</span></td>
          <td class="mono up"><strong>${t.soft_exit==null?"—":"$"+fmt(t.soft_exit,2)}</strong><div class="why">${t.wall_exit_hint||""}</div></td>
          <td class="mono ${liqBad?"down":"up"}"><strong>${vol==null?"—":Number(vol).toLocaleString()}</strong><div class="why">OI ${oi==null?"—":Number(oi).toLocaleString()}${liqBad?" · illiquid":""}</div></td>
          <td class="mono"><strong>${mark==null?"—":"$"+fmt(mark,2)}</strong><div class="why">${markLbl}${t.target_ask!=null?" → tgt $"+fmt(t.target_ask,2):""}</div></td>
          <td class="mono up"><strong>${fmt(t.hist_win_pct,0)}%</strong><div class="why">n=${t.hist_samples}</div></td>
          <td class="mono" title="Underlying ≥1% / ≥2% rip rate over ~1 month (leap) or swing window"><strong>${sr}</strong></td>
          <td class="mono"><strong>${holdLbl(t)}</strong></td>
          <td class="why">${t.recommend_reason||t.status_detail||""}
            <div style="margin-top:.2rem"><strong>ENTER:</strong> ${t.enter_plan||"—"}</div>
            <div><strong>EXIT:</strong> ${t.exit_plan||"—"}</div>
            ${(t.action==="ENTRY"&&t.ask!=null&&t.contract)?`<button type="button" class="tag" data-ch-enter="${t.symbol}|${t.right||"C"}">Paper ENTER</button>`:""}
          </td>
        </tr>`;
        }).join("")}</tbody></table>`;
        ticketsEl.querySelectorAll("[data-ch-enter]").forEach(btn=>{
          btn.addEventListener("click", async ()=>{
            const [sym, right] = (btn.getAttribute("data-ch-enter")||"").split("|");
            btn.textContent = "Entering…";
            try {
              const r = await fetch("/api/challenge/enter", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({symbol: sym, right})});
              const j = await r.json();
              if (!r.ok) throw new Error(j.error||"enter failed");
              await loadAll();
            } catch(e){ btn.textContent = "ENTER failed"; alert(e.message||e); }
          });
        });
      }
      if (disc) disc.textContent = ch.disclaimer || "";
      const rec = (DATA.rec_log && DATA.rec_log.by_section && DATA.rec_log.by_section.challenge) || (DATA.rec_log && DATA.rec_log.challenge);
      renderRecLog("challengeRecLog", rec, "No challenge recommendations logged yet.", "challengeRecLogMetrics");
    }

    function renderOdte1k(board) {
      const metrics = document.getElementById("odte1kMetrics");
      const primaryEl = document.getElementById("odte1kPrimary");
      const orbEl = document.getElementById("odte1kOrb");
      const actEl = document.getElementById("odte1kActions");
      const bookEl = document.getElementById("odte1kBook");
      const rulesEl = document.getElementById("odte1kRules");
      const disc = document.getElementById("odte1kDisclaimer");
      const btEl = document.getElementById("odte1kBacktest");
      const btMetrics = document.getElementById("odte1kBtMetrics");
      const b = board || {};
      if (!Object.keys(b).length) {
        if (actEl) actEl.innerHTML = `<div class="empty">0DTE $1K board loading…</div>`;
        return;
      }
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const book = b.book || {};
      const c = b.counts || {};
      const equity = book.equity!=null ? book.equity : b.equity;
      const cash = book.cash!=null ? book.cash : b.cash;
      const inN = c.in??c.put_now??0;
      const outN = c.out??c.exit_now??0;
      if (metrics) metrics.innerHTML = [
        m("Sleeve cash", cash!=null?`$${Number(cash).toLocaleString(undefined,{maximumFractionDigits:0})}`:"—"),
        m("Sleeve equity", equity!=null?`$${Number(equity).toLocaleString(undefined,{maximumFractionDigits:0})}`:"—", (b.doubled||book.doubled)?"up":""),
        m("→ 2× ($2k)", `${fmt(b.progress_2x_pct??book.progress_2x_pct,1)}%`, (b.doubled||book.doubled)?"up":""),
        m("Size / trade", b.position_size_usd!=null?`$${fmt(b.position_size_usd,0)}`:"—"),
        m("Trades today", `${b.trades_today??c.trades_today??0} / ${b.max_trades_per_day??2}`),
        m("IN · BUY PUT", inN, inN>0?"up":""),
        m("OUT · SELL PUT", outN, outN>0?"down":""),
        m("Names", c.names??(b.symbols||[]).length??0),
        m("ORB real", c.orb_real??0),
        m("Green Friday", b.green_friday?"YES":"no", b.green_friday?"up":""),
        m("Call conflict", b.call_safe_zone_conflict?"YES":"no", b.call_safe_zone_conflict?"down":""),
      ].join("");

      const sideLabel = (r) => {
        const side = r.side || (r.action==="PUT_NOW"||r.action==="CALL_NOW"?"IN":(r.action==="EXIT"?"OUT":(r.action==="HOLD"?"HOLD":"WATCH")));
        const desk = r.desk_action || (side==="IN"?"BUY_PUT":(side==="OUT"?"SELL_PUT":side));
        return { side, desk: String(desk).replaceAll("_"," ") };
      };

      const p0 = b.primary;
      if (primaryEl) {
        if (!p0) primaryEl.innerHTML = `<div class="empty">No ORB15 signal yet.</div>`;
        else {
          const sl = sideLabel(p0);
          const act = p0.action||"WAIT";
          const kind = sl.side==="OUT"?"short":(sl.side==="IN"||sl.side==="HOLD"?"long":"wait");
          primaryEl.innerHTML = `<article class="action-card ${kind}">
            <div class="ac-top">
              <div class="ac-sym">${p0.symbol} <span class="tag">PUT</span>
                ${p0.green_friday?`<span class="badge buy">GREEN FRIDAY</span>`:""}
                ${p0.call_safe_zone_conflict?`<span class="badge sell">CALL CONFLICT</span>`:""}
                ${p0.orb_status?`<span class="tag">${p0.orb_status}</span>`:""}
              </div>
              <div class="ac-dir ${kind}">${sl.side} · ${deskLabel(sl.desk)}</div>
            </div>
            <div class="ac-conf">Strength ${fmt(p0.strength,0)} · ORB Low ${p0.orb_low==null?"—":"$"+fmt(p0.orb_low,2)} · High ${p0.orb_high==null?"—":"$"+fmt(p0.orb_high,2)}
              ${p0.signaled_at_cst?` · asked ${p0.signaled_at_cst}`:""}</div>
            <div class="ac-meta">
              <div>Spot<strong>${p0.spot==null?"—":"$"+fmt(p0.spot,2)}</strong></div>
              <div>Strike / expiry<strong>${p0.strike==null?"—":fmt(p0.strike,2)+"p"} · ${p0.expiry||"—"}</strong></div>
              <div>Ask / Bid<strong>${fmt(p0.ask,2)} / ${fmt(p0.bid,2)}</strong></div>
              <div>Size / cts<strong>${p0.position_size_usd==null?"—":"$"+fmt(p0.position_size_usd,0)} · ${p0.contracts??"—"}</strong></div>
              <div>Break / hold<strong>${p0.broke_orb_low?"YES":"—"} / ${p0.holds_below_low?"YES":"—"}</strong></div>
              <div>Retest<strong>${p0.retest_orb_low?"YES":"—"}</strong></div>
            </div>
            <p class="why" style="margin:.55rem 0 0">${p0.detail||p0.headline||""}</p>
            ${(sl.side==="IN" && p0.ask!=null)?`<div class="playbook" style="margin-top:.45rem"><button type="button" class="tag" id="odte1kEnter">Paper IN · BUY PUT</button></div>`:""}
            ${(sl.side==="OUT")?`<div class="playbook" style="margin-top:.45rem"><span class="badge sell">OUT armed — auto SELL PUT / paper EXIT</span></div>`:""}
          </article>`;
          const ent = document.getElementById("odte1kEnter");
          if (ent) ent.addEventListener("click", async ()=>{
            ent.textContent = "Entering…";
            try {
              if (window.SIGNAL_DESK_STATIC) { alert("Paper 0DTE $1K needs a live host"); return; }
              const r = await fetch("/api/odte1k/enter", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({symbol: p0.symbol})});
              const j = await r.json();
              if (!r.ok) throw new Error(j.error||"enter failed");
              await loadAll();
            } catch(e){ ent.textContent = "IN failed"; alert(e.message||e); }
          });
        }
      }

      if (orbEl) {
        const orb = b.orb || {};
        const rows = Object.keys(orb).map(sym => orb[sym]);
        orbEl.innerHTML = !rows.length ? `<div class="empty">No ORB15 levels.</div>` : `<table><thead><tr>
          <th>Symbol</th><th>Status</th><th>ORB High</th><th>ORB Low</th><th>Bars</th><th>Note</th>
        </tr></thead><tbody>${rows.slice(0,40).map(r=>{
          const st=r.status||"—";
          const cls=st==="ready"?"buy":(st==="proxy"?"wait":(st==="forming"?"wait":"skip"));
          return `<tr>
          <td><strong>${r.symbol}</strong></td>
          <td><span class="badge ${cls}">${st}</span>${st==="proxy"?` <span class="tag">no IN</span>`:""}</td>
          <td class="mono up"><strong>${r.high==null?"—":"$"+fmt(r.high,2)}</strong></td>
          <td class="mono down"><strong>${r.low==null?"—":"$"+fmt(r.low,2)}</strong></td>
          <td class="mono">${r.bars??"—"}</td>
          <td class="why">${r.note||""}</td>
        </tr>`;
        }).join("")}</tbody></table>${rows.length>40?`<p class="lede" style="font-size:.72rem">Showing 40 / ${rows.length} names.</p>`:""}`;
      }

      if (actEl) {
        const rows = [...(b.exit_now||b.out||[]), ...(b.put_now||b.in||[]), ...(b.hold||[]), ...(b.watch||[])];
        actEl.innerHTML = !rows.length ? `<div class="empty">No signals.</div>` : `<table><thead><tr>
          <th>Side</th><th>Action</th><th>Symbol</th><th>Asked (CST)</th><th>ORB L/H</th><th>Spot</th><th>Strike</th><th>Ask</th><th>Why</th>
        </tr></thead><tbody>${rows.map(r=>{
          const sl = sideLabel(r);
          const cls=sl.side==="OUT"?"sell":(sl.side==="IN"?"buy":(sl.side==="HOLD"?"hold":"wait"));
          return `<tr>
            <td><span class="badge ${cls}">${sl.side}</span></td>
            <td><span class="badge ${cls}">${deskLabel(sl.desk)}</span>${r.call_safe_zone_conflict?` <span class="badge sell">CALL CONFLICT</span>`:""}</td>
            <td><strong>${r.symbol}</strong>${r.green_friday?` <span class="tag">GF</span>`:""}</td>
            <td class="mono">${r.signaled_at_cst||fmtCST(r.signaled_at)||"—"}</td>
            <td class="mono">${r.orb_low==null?"—":"$"+fmt(r.orb_low,2)} / ${r.orb_high==null?"—":"$"+fmt(r.orb_high,2)}</td>
            <td class="mono">${r.spot==null?"—":"$"+fmt(r.spot,2)}</td>
            <td class="mono">${r.strike==null?"—":fmt(r.strike,2)+"p"}</td>
            <td class="mono">${fmt(r.ask,2)}</td>
            <td class="why">${r.detail||r.headline||""}</td>
          </tr>`;
        }).join("")}</tbody></table>`;
      }

      if (bookEl) {
        const open=(book.trades||[]).filter(t=>t.status==="open");
        const closed=(book.trades||[]).filter(t=>t.status==="closed").slice(-8).reverse();
        bookEl.innerHTML = `
          <div class="ac-meta" style="margin-bottom:.5rem">
            <div>Start<strong>$${Number(b.starting_cash||book.starting_cash||1000).toLocaleString()}</strong></div>
            <div>Cash<strong>$${Number(cash||0).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>Equity<strong>$${Number(equity||0).toLocaleString(undefined,{maximumFractionDigits:0})}</strong></div>
            <div>W/L<strong>${book.wins||0}/${book.losses||0}</strong></div>
            <div>Today<strong>${book.trades_today??b.trades_today??0} / ${b.max_trades_per_day||2}</strong></div>
          </div>
          ${open.length?open.map(t=>`<article class="action-card long" style="margin-bottom:.55rem">
            <div class="ac-top"><div class="ac-sym">${t.symbol} PUT</div><div class="ac-dir long">IN · OPEN</div></div>
            <div class="ac-meta">
              <div>Entered (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Entry → mark<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.mark,2)}</strong></div>
              <div>Unreal%<strong class="${pctClass(t.unrealized_pct)}">${t.unrealized_pct==null?"—":fmt(t.unrealized_pct,1)+"%"}</strong></div>
              <div>ORB Low<strong>${t.orb_low==null?"—":"$"+fmt(t.orb_low,2)}</strong></div>
              <div>Cost<strong>$${fmt(t.cost,0)}</strong></div>
            </div>
            <div class="playbook" style="margin-top:.4rem"><button type="button" class="tag" data-odte1k-exit="${t.id}">Paper OUT · SELL PUT</button></div>
          </article>`).join(""):`<div class="empty">No open 0DTE $1K flip — wait for IN · BUY PUT, then Paper ENTER.</div>`}
          ${closed.length?`<div class="status" style="margin-top:.6rem">OUT · CLOSED</div><div class="cards">${closed.map(t=>`<article class="action-card ${((t.profit_pct||0)>=0)?"long":"short"}">
            <div class="ac-top"><div class="ac-sym">${t.symbol}</div><div class="ac-dir">OUT</div></div>
            <div class="ac-meta">
              <div>P&amp;L<strong class="${pctClass(t.profit_pct)}">${t.profit_pct==null?"—":fmt(t.profit_pct,1)+"%"} · $${fmt(t.pnl_usd,2)}</strong></div>
              <div>In → out<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.exit_bid,2)}</strong></div>
            </div>
          </article>`).join("")}</div>`:""}`;
        bookEl.querySelectorAll("[data-odte1k-exit]").forEach(btn=>{
          btn.addEventListener("click", async ()=>{
            btn.textContent = "Exiting…";
            try {
              if (window.SIGNAL_DESK_STATIC) { alert("Paper 0DTE $1K needs a live host"); return; }
              const r = await fetch("/api/odte1k/exit", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({trade_id: btn.getAttribute("data-odte1k-exit")})});
              const j = await r.json();
              if (!r.ok) throw new Error(j.error||"exit failed");
              await loadAll();
            } catch(e){ btn.textContent = "OUT failed"; alert(e.message||e); }
          });
        });
      }

      const bt = b.backtest || {};
      if (btMetrics) {
        if (!bt || (!bt.trades && !bt.win_pct && !bt.error)) {
          btMetrics.innerHTML = m("Backtest", "pending / offline");
        } else {
          btMetrics.innerHTML = [
            m("Trades", bt.trades??0),
            m("Win %", bt.win_pct!=null?`${fmt(bt.win_pct,1)}%`:"—", (bt.win_pct||0)>=55?"up":""),
            m("Avg put %", bt.avg_put_ret_pct!=null?`${fmt(bt.avg_put_ret_pct,1)}%`:"—"),
            m("Hit +40%", bt.hit_plus_40!=null?`${fmt(bt.hit_plus_40,0)}%`:"—"),
            m("Hit +80%", bt.hit_plus_80!=null?`${fmt(bt.hit_plus_80,0)}%`:"—"),
            m("Names", (bt.symbols||[]).length||Object.keys(bt.by_symbol||{}).length||0),
          ].join("");
        }
      }
      if (btEl) {
        if (bt.error) btEl.innerHTML = `<div class="empty">${bt.error}</div>`;
        else if (!(bt.sample_trades||[]).length && !(bt.by_symbol)) {
          btEl.innerHTML = `<div class="empty">${bt.disclaimer||"Backtest runs when ORB bars are fetched on a live host."}</div>`;
        } else {
          const by = bt.by_symbol || {};
          const symRows = Object.keys(by).map(s => ({symbol:s, ...by[s]}));
          btEl.innerHTML = `
            <p class="lede" style="font-size:.72rem;margin:0 0 .45rem">${bt.disclaimer||""}</p>
            ${symRows.length?`<table><thead><tr><th>Symbol</th><th>Trades</th><th>Win%</th><th>Avg put%</th><th>Sessions</th></tr></thead>
            <tbody>${symRows.slice(0,12).map(r=>`<tr>
              <td><strong>${r.symbol}</strong></td>
              <td class="mono">${r.trades??0}</td>
              <td class="mono ${(r.win_pct||0)>=55?"up":""}">${r.win_pct==null?"—":fmt(r.win_pct,1)+"%"}</td>
              <td class="mono">${r.avg_put_ret_pct==null?"—":fmt(r.avg_put_ret_pct,1)+"%"}</td>
              <td class="mono">${r.sessions??"—"}</td>
            </tr>`).join("")}</tbody></table>`:""}
            ${(bt.sample_trades||[]).length?`<div class="status" style="margin-top:.55rem">Recent proxy trades</div>
            <table><thead><tr><th>Date</th><th>Sym</th><th>Exit</th><th>Under%</th><th>Put%</th></tr></thead>
            <tbody>${(bt.sample_trades||[]).slice(-8).reverse().map(t=>`<tr>
              <td class="mono">${(t.session_date||"").slice(0,10)}</td>
              <td><strong>${t.symbol}</strong></td>
              <td class="why">${t.exit_reason||"—"}</td>
              <td class="mono">${fmt(t.underlying_ret_pct,2)}%</td>
              <td class="mono ${pctClass(t.put_ret_pct)}">${fmt(t.put_ret_pct,1)}%</td>
            </tr>`).join("")}</tbody></table>`:""}`;
        }
      }

      if (rulesEl) {
        rulesEl.innerHTML = `<ul class="lede" style="font-size:.78rem">${(b.playbook||[]).map(r=>`<li>${r}</li>`).join("")}</ul>`;
      }
      if (disc) disc.textContent = b.disclaimer || "";
      const rec = (DATA.rec_log && DATA.rec_log.by_section && DATA.rec_log.by_section.odte_1k) || (DATA.rec_log && DATA.rec_log.odte_1k);
      renderRecLog("odte1kRecLog", rec, "No 0DTE $1K IN/OUT recommendations logged yet.", "odte1kRecLogMetrics");
    }

    function renderPowerHour(board) {
      const metrics = document.getElementById("powerHourMetrics");
      const primaryEl = document.getElementById("powerHourPrimary");
      const specialEl = document.getElementById("powerHourSpecial");
      const longEl = document.getElementById("powerHourLong");
      const shortEl = document.getElementById("powerHourShort");
      const watchEl = document.getElementById("powerHourWatch");
      const rulesEl = document.getElementById("powerHourRules");
      const disc = document.getElementById("powerHourDisclaimer");
      const b = board || {};
      if (!Object.keys(b).length) {
        if (longEl) longEl.innerHTML = `<div class="empty">Power Hour board loading…</div>`;
        return;
      }
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const c = b.counts || {};
      const phase = b.session_phase || "—";
      if (metrics) metrics.innerHTML = [
        m("Phase", String(phase).replace("_"," "), phase==="power_hour"?"up":""),
        m("LONG", c.long??0, (c.long||0)>0?"up":""),
        m("SHORT", c.short??0, (c.short||0)>0?"down":""),
        m("WATCH", c.watch??0),
        m("Names", c.names??0),
        m("QQQ ≥ VWAP", b.qqq_above_vwap===true?"YES":(b.qqq_above_vwap===false?"NO":"—"), b.qqq_above_vwap?"up":""),
      ].join("");

      const sideBadge = (a) => {
        const cls = a==="LONG"?"buy":(a==="SHORT"?"sell":"wait");
        return `<span class="badge ${cls}">${a||"WAIT"}</span>`;
      };
      const rowTable = (rows, emptyMsg) => {
        if (!rows || !rows.length) return `<div class="empty">${emptyMsg}</div>`;
        return `<table><thead><tr>
          <th>Side</th><th>Symbol</th><th>Last</th><th>VWAP</th><th>vs VWAP</th><th>15m%</th><th>Stop</th><th>Trigger</th><th>Risk line</th><th>Asked (CST)</th>
        </tr></thead><tbody>${rows.map(r=>`<tr>
          <td>${sideBadge(r.action)}</td>
          <td><strong>${r.symbol}</strong>${r.special?` <span class="tag">playbook</span>`:""}</td>
          <td class="mono">${r.last==null?"—":"$"+fmt(r.last,2)}</td>
          <td class="mono">${r.vwap==null?"—":"$"+fmt(r.vwap,2)}</td>
          <td class="mono ${pctClass(r.vs_vwap_pct)}">${r.vs_vwap_pct==null?"—":fmt(r.vs_vwap_pct,2)+"%"}</td>
          <td class="mono ${pctClass(r.mom_15m_pct)}">${r.mom_15m_pct==null?"—":fmt(r.mom_15m_pct,2)+"%"}</td>
          <td class="mono">${r.stop==null?"—":"$"+fmt(r.stop,2)}</td>
          <td class="why">${r.trigger||r.detail||""}</td>
          <td class="why">${r.risk_line||""}</td>
          <td class="mono">${r.signaled_at_cst||fmtCST(r.signaled_at)||"—"}</td>
        </tr>`).join("")}</tbody></table>`;
      };

      const p0 = b.primary;
      if (primaryEl) {
        if (!p0) primaryEl.innerHTML = `<div class="empty">No power-hour signal yet.</div>`;
        else {
          const kind = p0.action==="LONG"?"long":(p0.action==="SHORT"?"short":"wait");
          primaryEl.innerHTML = `<article class="action-card ${kind}">
            <div class="ac-top">
              <div class="ac-sym">${p0.symbol} ${sideBadge(p0.action)} ${p0.special?`<span class="tag">named playbook</span>`:""}</div>
              <div class="ac-dir ${kind}">${p0.action||"WAIT"} · ${String(p0.session_phase||"").replace("_"," ")}</div>
            </div>
            <div class="ac-conf">Strength ${fmt(p0.strength,0)} · last ${p0.last==null?"—":"$"+fmt(p0.last,2)} · VWAP ${p0.vwap==null?"—":"$"+fmt(p0.vwap,2)}
              ${p0.signaled_at_cst?` · asked ${p0.signaled_at_cst}`:""}</div>
            <p class="why" style="margin:.55rem 0 0"><strong>Trigger:</strong> ${p0.trigger||""}</p>
            <p class="why" style="margin:.35rem 0 0"><strong>Risk:</strong> ${p0.risk_line||""}</p>
            <p class="why" style="margin:.35rem 0 0">${p0.detail||""}</p>
          </article>`;
        }
      }

      if (specialEl) {
        const rules = b.special_rules || {};
        const specialRows = (b.special||[]).length ? (b.special||[]) : Object.keys(rules).map(sym => ({
          symbol: sym, action: "WAIT", trigger: rules[sym].trigger, risk_line: rules[sym].risk, special: true
        }));
        specialEl.innerHTML = rowTable(specialRows, "No named playbooks.");
      }
      if (longEl) longEl.innerHTML = rowTable(b.long||[], "No LONG setups right now.");
      if (shortEl) shortEl.innerHTML = rowTable(b.short||[], "No SHORT setups right now.");
      if (watchEl) watchEl.innerHTML = rowTable((b.watch||[]).slice(0,40), "Empty watch list.");
      if (rulesEl) rulesEl.innerHTML = `<ul class="lede" style="font-size:.78rem">${(b.playbook||[]).map(r=>`<li>${r}</li>`).join("")}</ul>`;
      if (disc) disc.textContent = b.disclaimer || "";
    }

    function renderDarkpoolMini(echo) {
      const el = document.getElementById("darkpoolMini");
      if (!el) return;
      const dp = (echo && echo.dark_pool) || {};
      if (!dp.available) {
        el.innerHTML = `<div class="empty">${dp.reason || "FINRA ATS not loaded yet — open Echo Desk."}</div>`;
        return;
      }
      const rows = dp.rows || [];
      el.innerHTML = `<div class="status" style="margin-bottom:.35rem">FINRA week <strong>${dp.week_start||"—"}</strong> · ${dp.delay_note||""}</div>
        <table><thead><tr><th>Sym</th><th>ATS shares</th><th>WoW</th><th>Surge</th><th>Top venue</th></tr></thead>
        <tbody>${rows.slice(0,6).map(r=>`<tr>
          <td><strong>${r.symbol}</strong></td>
          <td class="mono">${Number(r.shares||0).toLocaleString()}</td>
          <td class="mono ${pctClass(r.wow_pct)}">${r.wow_pct==null?"—":fmt(r.wow_pct,1)+"%"}</td>
          <td class="mono">${r.surge_ratio==null?"—":fmt(r.surge_ratio,2)+"×"}</td>
          <td class="why">${(r.venues&&r.venues[0]&&r.venues[0].name)||"—"}</td>
        </tr>`).join("")}</tbody></table>`;
    }

    let FLOW_FILTER = "all";
    const EARNINGS_FLOW_SYMS = new Set();

    function renderEcho(echo) {
      const metrics = document.getElementById("echoMetrics");
      const flowEl = document.getElementById("echoFlow");
      const gexEl = document.getElementById("echoGex");
      const darkEl = document.getElementById("echoDark");
      const algoEl = document.getElementById("echoAlgo");
      const pulseEl = document.getElementById("echoPulse");
      const mirrorEl = document.getElementById("echoMirror");
      const cortexEl = document.getElementById("echoCortex");
      const disc = document.getElementById("echoDisclaimer");
      if (!echo || !Object.keys(echo).length) {
        if (metrics) metrics.innerHTML = "";
        if (flowEl) flowEl.innerHTML = `<div class="empty">Flow Desk not loaded — wait for snapshot refresh.</div>`;
        return;
      }
      // Refresh earnings symbol set from market/challenge for Earnings filter
      EARNINGS_FLOW_SYMS.clear();
      ((DATA.market && DATA.market.by_earnings) || []).forEach(r => { if (r.symbol) EARNINGS_FLOW_SYMS.add(r.symbol); });
      ((DATA.challenge && DATA.challenge.earnings_watch) || []).forEach(r => { if (r.symbol) EARNINGS_FLOW_SYMS.add(r.symbol); });

      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const fc = (echo.option_flow && echo.option_flow.counts) || {};
      const prim = (echo.dealer_edge && echo.dealer_edge.primary) || {};
      const dpc = (echo.dark_pool && echo.dark_pool.counts) || {};
      if (metrics) metrics.innerHTML = [
        m("Symbols", (echo.symbols||[]).length),
        m("Golden flow", fc.golden||0, "up"),
        m("Flow leaders", (echo.flow_leaders||[]).length),
        m("DP surges", dpc.surges||0, (dpc.surges||0)>0?"up":""),
        m("Flow bull/bear", `${fc.bullish||0}/${fc.bearish||0}`),
        m("GEX regime", prim.regime ? String(prim.regime).replaceAll("_"," ") : "—"),
        m("ATS week", (echo.dark_pool && echo.dark_pool.week_start) || "—"),
      ].join("");

      const leadersEl = document.getElementById("flowLeaders");
      const leaders = echo.flow_leaders || (DATA.actions && DATA.actions.flow_leaders) || [];
      if (leadersEl) {
        if (!leaders.length) {
          leadersEl.innerHTML = `<div class="empty">No flow leaders yet — ladder cache warms after live refresh.</div>`;
        } else {
          leadersEl.innerHTML = `<table><thead><tr>
            <th>#</th><th>Sym</th><th>Sentiment</th><th>Net score</th><th>Tier</th><th>Call $</th><th>Put $</th><th>ΔVol</th><th>Vol&gt;OI</th>
          </tr></thead><tbody>${leaders.slice(0,12).map(r=>`<tr>
            <td class="mono">${r.rank??"—"}</td>
            <td><strong>${r.symbol}</strong></td>
            <td><span class="badge ${r.sentiment==="bullish"?"buy":(r.sentiment==="bearish"?"sell":"wait")}">${r.sentiment||"—"}</span></td>
            <td class="mono ${(r.net_flow_score||0)>=0?"up":"down"}">${fmt(r.net_flow_score,0)}</td>
            <td><span class="badge ${r.top_tier||"aggressive"}">${(r.top_tier||"").toUpperCase()}</span></td>
            <td class="mono">$${fmt((r.call_premium||0)/1000,1)}k</td>
            <td class="mono">$${fmt((r.put_premium||0)/1000,1)}k</td>
            <td class="mono">${r.delta_volume??"—"}</td>
            <td>${r.vol_gt_oi?"✓":"—"}</td>
          </tr>`).join("")}</tbody></table>`;
        }
      }

      const uwExpEl = document.getElementById("uwExpiryDesk");
      if (uwExpEl) {
        const uw = echo.uw_flow || (DATA.actions && DATA.actions.uw_flow) || {};
        const byT = uw.greek_flow_by_ticker || {};
        const heads = uw.expiry_headlines || [];
        const intra = uw.contract_intraday || {};
        const rows = Object.keys(byT).map(sym => {
          const p = byT[sym] || {};
          const g = p.greek || {};
          const f = p.flow || {};
          return `<tr>
            <td><strong>${sym}</strong></td>
            <td><span class="badge ${f.sentiment==="bullish"?"buy":(f.sentiment==="bearish"?"sell":"wait")}">${f.sentiment||"—"}</span></td>
            <td class="mono ${(f.net_premium||0)>=0?"up":"down"}">${f.net_premium==null?"—":("$"+fmt(f.net_premium/1000,0)+"k")}</td>
            <td class="mono ${(g.net_gex||0)>=0?"up":"down"}">${g.net_gex==null?"—":fmt(g.net_gex/1e6,1)+"M"}</td>
            <td class="mono">${f.expiries_n??g.expiries_n??"—"}</td>
          </tr>`;
        });
        const intraBits = Object.keys(intra).slice(0,4).map(cid => {
          const s = (intra[cid] && intra[cid].summary) || {};
          return `<span class="status">${s.headline || cid}</span>`;
        });
        if (!rows.length && !heads.length) {
          uwExpEl.innerHTML = `<div class="empty">UW expiry pack idle — set UNUSUAL_WHALES_API_KEY (focus AMAT/TSM/…).</div>`;
        } else {
          uwExpEl.innerHTML =
            (heads.length ? `<p class="lede" style="margin:0 0 .45rem;font-size:.76rem">${heads.slice(0,3).join(" · ")}</p>` : "")
            + (rows.length
              ? `<table><thead><tr><th>Sym</th><th>Flow</th><th>Net prem</th><th>Net GEX</th><th>Expiries</th></tr></thead><tbody>${rows.join("")}</tbody></table>`
              : "")
            + (intraBits.length ? `<p class="lede" style="margin:.45rem 0 0;font-size:.74rem">Intraday: ${intraBits.join(" · ")}</p>` : "");
        }
      }

      const cx = echo.cortex || {};
      if (cortexEl) {
        cortexEl.innerHTML = `<strong style="color:var(--ink)">${cx.headline||"Flow briefing"}</strong><br/>`
          + (cx.summary || "")
          + ((cx.bullets||[]).length ? `<br/><span class="status">${cx.bullets.join(" · ")}</span>` : "");
      }

      const filterBar = document.getElementById("flowFilters");
      if (filterBar && !filterBar._wired) {
        filterBar._wired = true;
        filterBar.querySelectorAll("[data-flow]").forEach(btn => {
          btn.addEventListener("click", () => {
            FLOW_FILTER = btn.getAttribute("data-flow") || "all";
            filterBar.querySelectorAll("[data-flow]").forEach(b => b.classList.toggle("active", b === btn));
            renderEcho(DATA.echo || {});
          });
        });
      }

      const printsAll = (echo.option_flow && echo.option_flow.prints) || [];
      const prints = printsAll.filter(p => {
        const flags = p.flags || [];
        if (FLOW_FILTER === "golden") return p.tier === "golden";
        if (FLOW_FILTER === "unusual") return p.tier === "unusual" || p.tier === "golden";
        if (FLOW_FILTER === "calls") return p.right === "C";
        if (FLOW_FILTER === "puts") return p.right === "P";
        if (FLOW_FILTER === "vol_gt_oi") return flags.includes("vol_gt_oi");
        if (FLOW_FILTER === "earnings") return EARNINGS_FLOW_SYMS.has(p.symbol);
        return true;
      });
      if (flowEl) {
        if (!prints.length) {
          flowEl.innerHTML = `<div class="empty">No prints for filter “${FLOW_FILTER}” — try All / Unusual, or wait for chain volume.</div>`;
        } else {
          const flowSrc = (echo.option_flow && echo.option_flow.flow_source) || "yahoo";
          const tapeNote = flowSrc === "bullflow"
            ? "Bullflow live options tape — market prints, not Webull fills."
            : "Yahoo snapshot ≠ OPRA tape.";
          flowEl.innerHTML = `<table><thead><tr>
            <th>Tier</th><th>Sym</th><th>Side</th><th>Type</th><th>Aggressor</th><th>Strike</th><th>Exp</th><th>Vol</th><th>OI</th><th>Vol/OI</th><th>Premium</th><th>Sent</th><th>Flags</th><th>Score</th>
          </tr></thead><tbody>${prints.slice(0,24).map(p=>{
            const flags = (p.flags||[]).filter(f=>f!==p.tier).slice(0,3).join(" · ") || "—";
            const earn = EARNINGS_FLOW_SYMS.has(p.symbol) ? ` <span class="tag">earn</span>` : "";
            const skip = p.edge_skip ? `<div class="why">${String(p.edge_skip).replace(/[&<>]/g, "")}</div>` : "";
            const typ = p.trade_type || p.tradeType || "—";
            const agg = p.side || p.execution_side || "—";
            return `<tr>
              <td><span class="badge ${p.tier||"aggressive"}">${(p.tier||"").toUpperCase()}</span></td>
              <td><strong>${p.symbol}</strong>${earn}${skip}</td>
              <td class="mono">${p.right}</td>
              <td class="mono">${typ}</td>
              <td class="mono">${agg}</td>
              <td class="mono">${fmt(p.strike,2)}</td>
              <td class="mono">${p.expiry||p.dte||"—"}</td>
              <td class="mono">${p.volume??"—"}</td>
              <td class="mono">${p.open_interest??"—"}</td>
              <td class="mono">${p.vol_oi_ratio==null?"—":fmt(p.vol_oi_ratio,2)}</td>
              <td class="mono">$${fmt((p.premium_notional||0)/1000,1)}k</td>
              <td><span class="badge ${p.sentiment==="bullish"?"buy":(p.sentiment==="bearish"?"sell":"wait")}">${p.sentiment||"—"}</span></td>
              <td class="why">${flags}</td>
              <td class="mono ${p.flow_score>=0?"up":"down"}">${fmt(p.flow_score,0)}</td>
            </tr>`;
          }).join("")}</tbody></table>
          <p class="lede" style="font-size:.72rem;margin:.4rem 0 0">${echo.option_flow.note||""} Showing ${Math.min(24, prints.length)} / ${prints.length} filtered · ${tapeNote}</p>`;
        }
      }

      if (gexEl) {
        const profiles = (echo.dealer_edge && echo.dealer_edge.profiles) || [];
        if (!profiles.length) gexEl.innerHTML = `<div class="empty">No GEX profiles yet.</div>`;
        else {
          const p = profiles[0];
          const rows = (p.by_strike||[]).slice(-12);
          const maxAbs = Math.max(1, ...rows.map(r=>Math.abs(r.gex||0)));
          gexEl.innerHTML = `
            <div class="ac-meta" style="margin-bottom:.55rem">
              <div>Symbol<strong>${p.symbol}</strong></div>
              <div>Spot<strong>${fmt(p.spot,2)}</strong></div>
              <div>Flip<strong>${p.flip??"—"}</strong></div>
              <div>HVL<strong>${p.hvl??"—"}</strong></div>
              <div>Call wall<strong class="up">${p.call_wall??"—"}</strong></div>
              <div>Put wall<strong class="down">${p.put_wall??"—"}</strong></div>
            </div>
            <table><thead><tr><th>Strike</th><th>Call OI</th><th>Put OI</th><th>GEX</th><th></th></tr></thead>
            <tbody>${rows.map(r=>{
              const w = Math.min(100, Math.abs(r.gex||0)/maxAbs*100);
              return `<tr>
                <td class="mono">${fmt(r.strike,2)}</td>
                <td class="mono">${r.call_oi}</td>
                <td class="mono">${r.put_oi}</td>
                <td class="mono ${r.gex>=0?"up":"down"}">${fmt(r.gex,0)}</td>
                <td><div class="gex-bar"><i style="width:${w}%;background:${r.gex>=0?"var(--long)":"var(--short)"}"></i></div></td>
              </tr>`;
            }).join("")}</tbody></table>
            <p class="lede" style="font-size:.72rem;margin:.4rem 0 0">${echo.dealer_edge.note||""}</p>`;
        }
      }

      const dp = echo.dark_pool || {};
      if (darkEl) {
        if (dp.available === false) {
          darkEl.innerHTML = `<div class="empty">${dp.reason||"Dark pool unavailable."}${dp.source_url?` · <a href="${dp.source_url}" target="_blank" rel="noopener" style="color:var(--accent)">FINRA OTC Transparency</a>`:""}</div>`;
        } else {
          const rows = dp.rows || [];
          const venues = dp.top_venues || [];
          darkEl.innerHTML = `
            <p class="lede" style="margin-top:0;font-size:.76rem">
              Source: <a href="${dp.source_url||"https://www.finra.org/filing-reporting/otc-transparency"}" target="_blank" rel="noopener" style="color:var(--accent)">FINRA ATS weekly</a>
              · week ${dp.week_start||"—"} · ${dp.delay_note||""}
            </p>
            ${rows.length?`<table><thead><tr>
              <th>Flag</th><th>Sym</th><th>ATS shares</th><th>Trades</th><th>Avg size</th><th>WoW</th><th>Surge</th><th>Levels</th><th>Top venues</th>
            </tr></thead><tbody>${rows.slice(0,12).map(r=>{
              const lv=(r.levels||[]).slice(0,4).map(l=>`${l.tag} ${fmt(l.price,2)}`).join(" · ") || "—";
              const ven=(r.venues||[]).slice(0,3).map(v=>v.name||v.mpid).join(", ") || "—";
              const flagCls = r.flag==="surge"?"up":(r.flag==="drop"?"down":"");
              return `<tr>
                <td><span class="badge ${r.flag==="surge"?"golden":(r.flag==="drop"?"sell":"wait")}">${(r.flag||"").toUpperCase()}</span></td>
                <td><strong>${r.symbol}</strong></td>
                <td class="mono">${r.shares==null?"—":Number(r.shares).toLocaleString()}</td>
                <td class="mono">${r.trades==null?"—":Number(r.trades).toLocaleString()}</td>
                <td class="mono">${fmt(r.avg_trade_size,0)}</td>
                <td class="mono ${pctClass(r.wow_pct)}">${r.wow_pct==null?"—":fmt(r.wow_pct,1)+"%"}</td>
                <td class="mono ${flagCls}">${r.surge_ratio==null?"—":fmt(r.surge_ratio,2)+"×"}</td>
                <td class="why">${lv}</td>
                <td class="why">${ven}</td>
              </tr>`;
            }).join("")}</tbody></table>`:`<div class="empty">No FINRA ATS rows for focus symbols this week.</div>`}
            ${venues.length?`<p class="status" style="margin:.55rem 0 .2rem">Top ATS venues (aggregated)</p>
              <div class="playbook">${venues.slice(0,8).map(v=>`<span class="tag">${v.name}: ${(v.shares||0).toLocaleString()}</span>`).join("")}</div>`:""}
            <p class="lede" style="font-size:.72rem;margin:.45rem 0 0">${dp.levels_note||""}</p>`;
        }
      }

      const algo = echo.algo_edge || {};
      const chans = algo.channels || {};
      if (algoEl) {
        const names = algo.channel_names || Object.keys(chans);
        algoEl.innerHTML = names.map(name=>{
          const rows = chans[name] || [];
          if (!rows.length) return `<div class="status" style="margin:.35rem 0"><span class="tag">${name}</span> —</div>`;
          return `<div style="margin:.45rem 0 .7rem"><span class="tag">${name}</span>
            <table><thead><tr><th>Symbol</th><th>Hz</th><th>Score</th><th>Confirms</th><th>Algos</th></tr></thead>
            <tbody>${rows.slice(0,6).map(r=>`<tr>
              <td><strong>${r.symbol}</strong>${r.quality?` <span class="tag">Q</span>`:""}</td>
              <td class="mono">${r.horizon||"—"}</td>
              <td class="mono">${fmt(r.ensemble_score,0)}</td>
              <td class="mono">${r.confirms??"—"}</td>
              <td class="why">${(r.active_algos||[]).slice(0,4).join(", ")}</td>
            </tr>`).join("")}</tbody></table></div>`;
        }).join("") + `<p class="lede" style="font-size:.72rem">${algo.note||""}</p>`;
      }

      const tape = (echo.pulse && echo.pulse.tape) || [];
      if (pulseEl) {
        pulseEl.innerHTML = !tape.length ? `<div class="empty">No tape.</div>` : `<table><thead><tr>
          <th>Sym</th><th>Last</th><th>Session</th><th>5m</th><th>Entry</th><th>Stop</th><th>Target</th>
        </tr></thead><tbody>${tape.slice(0,12).map(r=>`<tr>
          <td><strong>${r.symbol}</strong></td>
          <td class="mono">${fmt(r.last,2)}</td>
          <td class="mono ${pctClass(r.session_change_pct)}">${r.session_change_pct==null?"—":fmt(r.session_change_pct,2)+"%"}</td>
          <td class="mono ${pctClass(r.mom_5m_pct)}">${r.mom_5m_pct==null?"—":fmt(r.mom_5m_pct,2)+"%"}</td>
          <td class="mono">${fmt(r.entry,2)}</td>
          <td class="mono">${fmt(r.stop,2)}</td>
          <td class="mono">${fmt(r.target,2)}</td>
        </tr>`).join("")}</tbody></table>`;
      }

      const mir = echo.mirror || {};
      if (mirrorEl) {
        const open = mir.open || [];
        const closed = mir.closed || [];
        const perf = mir.performance || {};
        mirrorEl.innerHTML = `
          <div class="ac-meta" style="margin-bottom:.5rem">
            <div>Win rate<strong>${perf.win_rate_pct==null?"—":fmt(perf.win_rate_pct,1)+"%"}</strong></div>
            <div>Open<strong>${open.length}</strong></div>
            <div>Closed<strong>${closed.length}</strong></div>
            <div>Mode<strong>${mir.mode||"paper"}</strong></div>
          </div>
          ${open.length?`<table><thead><tr><th>Sym</th><th>Side</th><th>Entry</th><th>Mark</th><th>Unreal%</th></tr></thead>
          <tbody>${open.slice(0,8).map(t=>`<tr>
            <td><strong>${t.symbol}</strong></td>
            <td class="mono">${t.right||"C"}</td>
            <td class="mono">$${fmt(t.entry_ask,2)}</td>
            <td class="mono">$${fmt(t.mark,2)}</td>
            <td class="mono ${pctClass(t.unrealized_pct)}">${t.unrealized_pct==null?"—":fmt(t.unrealized_pct,1)+"%"}</td>
          </tr>`).join("")}</tbody></table>`:`<div class="empty">No open mirrored paper trades.</div>`}
          ${closed.length?`<div class="status" style="margin:.7rem 0 .35rem">CLOSED / EXIT</div>
          <table><thead><tr><th>Sym</th><th>Side</th><th>Entry</th><th>Exit</th><th>P&amp;L%</th><th>Exit (CST)</th></tr></thead>
          <tbody>${closed.slice(0,8).map(t=>`<tr>
            <td><strong>${t.symbol}</strong></td>
            <td class="mono">${t.right||"C"}</td>
            <td class="mono">$${fmt(t.entry_ask,2)}</td>
            <td class="mono">$${fmt(t.exit_bid,2)}</td>
            <td class="mono ${pctClass(t.profit_pct)}">${t.profit_pct==null?"—":fmt(t.profit_pct,1)+"%"}</td>
            <td class="mono">${fmtCST(t.exited_at||t.closed_at)}</td>
          </tr>`).join("")}</tbody></table>`:""}
          <p class="lede" style="font-size:.72rem;margin:.4rem 0 0">${mir.note||""}</p>`;
      }
      if (disc) disc.textContent = echo.disclaimer || "";
    }

    let SCREENER_SORT = "earnings";
    function renderScreener(horizons, market) {
      const el = document.getElementById("screener");
      const metrics = document.getElementById("marketMetrics");
      const sortEl = document.getElementById("screenerSort");
      const mkt = market || DATA.market || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const c = mkt.counts || {};
      if (metrics) metrics.innerHTML = [
        m("Universe", mkt.universe_size||DATA.liquid_size||"—"),
        m("Earn cached", `${mkt.earnings_classified??"—"} / ${mkt.universe_size||"—"}`),
        m("Vol cached", mkt.volume_cached??"—"),
        m("Today / week / next", `${c.today||0} / ${c.this_week||0} / ${c.next_week||0}`),
        m("Post / soon", `${c.post||0} / ${c.soon||0}`),
      ].join("");
      if (sortEl && !sortEl.dataset.bound) {
        sortEl.dataset.bound = "1";
        sortEl.querySelectorAll("[data-sort]").forEach(btn=>{
          btn.addEventListener("click", ()=>{
            SCREENER_SORT = btn.getAttribute("data-sort")||"earnings";
            sortEl.querySelectorAll("[data-sort]").forEach(b=>b.classList.toggle("active", b===btn));
            renderScreener(DATA.horizons, DATA.market);
          });
        });
      }
      const earnBadge = (t) => {
        const w = t.earnings_window||t.window||"none";
        const b = t.bucket||"";
        let core = `<span class="badge skip">—</span>`;
        if (w==="post_earnings"||b==="post") core = `<span class="badge buy">POST</span>`;
        else if (w==="earnings_day"||b==="today") core = `<span class="badge sell">TODAY</span>`;
        else if (b==="this_week") core = `<span class="badge wait">THIS WK</span>`;
        else if (b==="next_week") core = `<span class="badge wait">NEXT WK</span>`;
        else if (w==="pre_earnings") core = `<span class="badge wait">PRE</span>`;
        else if (w==="earnings_soon"||b==="soon") core = `<span class="badge skip">SOON</span>`;
        const darling = t.darling ? ` <span class="tag">darling</span>` : "";
        const sess = t.earnings_session ? ` <span class="tag">${String(t.earnings_session).toUpperCase()}</span>` : "";
        return core + darling + sess;
      };
      let rows = [];
      if (SCREENER_SORT === "volume") rows = mkt.by_volume || [];
      else if (SCREENER_SORT === "score") rows = mkt.by_score || [];
      else rows = mkt.by_earnings || mkt.earnings_watch || [];
      // Fallback: old score merge if market board empty
      if (!rows.length) {
        const hz = horizons || {};
        const merge = {};
        ["0dte","weekly","swing"].forEach(h => {
          (hz[h]||[]).forEach(t => {
            if (!merge[t.symbol]) merge[t.symbol] = { symbol: t.symbol, last: t.last_price, swing_score: t.ensemble_score, quality: t.quality };
            if (h==="swing") { merge[t.symbol].swing_score = t.ensemble_score; merge[t.symbol].quality = t.quality; }
          });
        });
        rows = Object.values(merge).sort((a,b)=>(b.swing_score||0)-(a.swing_score||0));
      }
      if (!rows.length) {
        el.innerHTML = `<div class="empty">No screener data yet — wait for snapshot / run Scan liquid. ${mkt.note||""}</div>`;
        return;
      }
      el.innerHTML = `<p class="lede" style="margin-top:0;font-size:.72rem">${mkt.note||""} Soft EXIT = $0.10 before call/put OI wall when available.</p>
        <table><thead><tr>
          <th>Earn</th><th>Symbol</th><th>Last</th><th>Day vol</th><th>Rel vol</th><th>Call/Put wall</th><th>Soft EXIT</th><th>Swing</th><th>Bias</th>
        </tr></thead><tbody>${rows.slice(0,80).map(r=>{
          const walls = wallLookup(r.symbol);
          const callW = r.call_wall??walls.call_wall;
          const putW = r.put_wall??walls.put_wall;
          const soft = r.soft_exit??walls.soft_exit;
          const bias = r.strategy_bias||"—";
          const bcls = bias==="prefer_post"?"buy":(bias==="caution_pre"||bias==="avoid_short_premium"?"sell":"wait");
          return `<tr>
            <td>${earnBadge(r)}</td>
            <td><strong>${r.symbol}</strong>${r.in_focus?` <span class="tag">focus</span>`:""}${r.company_name?`<div class="why">${r.company_name}</div>`:""}</td>
            <td class="mono">${r.last==null?"—":fmt(r.last,2)}<div class="why ${pctClass(r.change_pct)}">${r.change_pct==null?"":fmt(r.change_pct,1)+"%"}</div></td>
            <td class="mono">${r.day_volume==null?"—":Number(r.day_volume).toLocaleString()}</td>
            <td class="mono ${Number(r.rel_volume||0)>=1.5?"up":""}">${r.rel_volume==null?"—":fmt(r.rel_volume,2)+"×"}</td>
            <td class="mono"><span class="up">${callW==null?"—":fmt(callW,2)}</span> / <span class="down">${putW==null?"—":fmt(putW,2)}</span></td>
            <td class="mono up"><strong>${soft==null?"—":"$"+fmt(soft,2)}</strong></td>
            <td class="mono ${r.quality?"up":""}">${r.swing_score==null?"—":fmt(r.swing_score,0)}</td>
            <td><span class="badge ${bcls}">${bias}</span><div class="why">${r.wall_exit_hint||walls.exit_hint||r.earnings_label||""}</div></td>
          </tr>`;
        }).join("")}</tbody></table>`;
    }

    function orderPremiumLabel(o) {
      const status = String((o && o.status) || "");
      const money = (n) => (n == null || n === "" || Number.isNaN(Number(n))) ? null : ("$" + fmt(Number(n), 2));
      const fill = money(o && o.fill_price);
      const limit = money(o && o.limit_price);
      if (o && o.premium_label) return o.premium_label;
      if (status === "partial" && fill && limit) return "Filled @ " + fill + " · Limit " + limit + " (working)";
      if ((status === "filled" || status === "partial") && fill) return "Filled @ " + fill;
      if (status === "filled" && limit) return "Filled @ " + limit;
      if (!limit) return "—";
      if (status === "cancelled" || status === "rejected" || status === "skipped") return limit;
      return "Limit " + limit + " (working)";
    }

    function renderExitHealth(health, latency) {
      const el = document.getElementById("exitHealth");
      if (!el) return;
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      if (!health || health.ok === false || !health.checks) {
        el.className = "empty";
        el.textContent = (health && health.error) ? ("Exit health unavailable: " + health.error) : "No exit health yet.";
        return;
      }
      const sec = (v) => v == null ? "—" : (Number(v) >= 90 ? fmt(Number(v) / 60, 1) + "m" : fmt(Number(v), 1) + "s");
      const checks = Object.entries(health.checks).map(([k, c]) =>
        `<span class="pill ${c.ok ? "up" : "down"}">${c.ok ? "✓" : "✗"} ${esc(k.replace(/_/g, " "))}: ${esc(c.value == null ? "—" : c.value)}</span>`
      ).join(" ");
      const flat = health.flatten_time || {};
      const pf = health.profit_factor || {};
      const dd = health.drawdown || {};
      const stops = health.loss_vs_planned_stop || {};
      const lines = [
        `<div class="toolbar" style="flex-wrap:wrap;gap:.3rem">${checks}</div>`,
        `<div class="why">Stuck sells ${esc((health.stuck_sells || {}).n || 0)} · flatten after deadline median ${sec(flat.median_s)} / p90 ${sec(flat.p90_s)} (${esc(flat.within_60s || 0)}/${esc(flat.n || 0)} within 60s) · losses past planned stop ${esc(stops.beyond_stop || 0)}/${esc(stops.losing_lots || 0)} · profit factor ${esc(pf.window == null ? "—" : pf.window)} (incl. ${esc(pf.expired_lots_in_window || 0)} expired) · max drawdown ${Number(dd.max_drawdown_usd || 0) < 0 ? "-" : ""}$${fmt(Math.abs(Number(dd.max_drawdown_usd || 0)), 0)} · sessions ${esc((health.sessions || {}).n || 0)}</div>`,
      ];
      const desks = (latency && latency.desks) || {};
      const stages = (latency && latency.stages) || [];
      const names = Object.keys(desks);
      if (names.length) {
        const head = stages.map((st) => `<th>${esc(st.replace("_s", ""))}</th>`).join("");
        const rows = names.map((d) => `<tr><td>${esc(d)}</td>${stages.map((st) => {
          const v = desks[d][st];
          return `<td class="mono">${v ? sec(v.median) + " / " + sec(v.p90) + ` <span class="why">n=${esc(v.n)}</span>` : "—"}</td>`;
        }).join("")}</tr>`).join("");
        lines.push(`<table><thead><tr><th>desk (median / p90)</th>${head}</tr></thead><tbody>${rows}</tbody></table>`);
      }
      el.className = "";
      el.innerHTML = lines.join("");
    }

    function renderWebull(wb) {
      const metrics = document.getElementById("webullMetrics");
      const ordersEl = document.getElementById("webullOrders");
      const disc = document.getElementById("webullDisclaimer");
      const howEl = document.getElementById("webullHowTo");
      if (!metrics) return;
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      const st = wb.status || wb.broker || {};
      const act = wb.activity || {};
      const counts = act.counts || {};
      metrics.innerHTML = [
        m("Bridge", st.enabled ? (st.dry_run?"DRY-RUN":(st.paper?"PAPER":"LIVE")) : (st.dry_run?"PREVIEW":"OFF"), st.enabled?(st.dry_run?"wait":"up"):"down"),
        m("Route", wb.golden_only===false?"all desks":"golden only", wb.golden_only===false?"":"up"),
        m("Auto sync", wb.auto_sync?"on":"off", wb.auto_sync?"up":""),
        m(st.paper?"Ready paper":"Ready live", (st.paper?st.ready_paper:st.ready_live)?"yes":"no", (st.paper?st.ready_paper:st.ready_live)?"up":""),
        m("SDK", st.sdk_available?"installed":"missing"),
        m("Keys", (st.has_app_key&&st.has_app_secret&&st.has_account_id)?"set":"env needed"),
        m("Perfect gate", wb.require_perfect_hist===false?"off":`${wb.min_hist_win_pct??100}% n≥${wb.min_hist_win_samples??3}`),
        m("BUY / SELL logged", `${counts.buys??0} / ${counts.sells??0}`),
        m("Last sync in", wb.submitted_n??0, "up"),
        m("Last sync skip", wb.skipped_n??0),
      ].join("");
      if (disc) disc.textContent = wb.disclaimer || st.disclaimer || "";
      if (howEl) {
        const steps = act.how_to_verify || wb.how_to_verify || [];
        howEl.innerHTML = steps.length
          ? `<strong>How to verify auto BUY/SELL:</strong><ol style="margin:.25rem 0 0;padding-left:1.1rem">${steps.map(s=>`<li>${String(s).replace(/^\\d+\\.\\s*/, "")}</li>`).join("")}</ol>`
          : "";
      }
      const rows = (act.orders || wb.recent || wb.orders || []);
      if (!rows.length) {
        ordersEl.innerHTML = `<div class="empty">No Webull BUY/SELL history yet. With auto_sync on, refresh the desk after a BUY NOW / SELL NOW pulse — or tap Sync. Paper ENTRY/EXIT is on the Journal cards above / Recommendation logger below.</div>`;
        return;
      }
      ordersEl.innerHTML = `<table><thead><tr>
        <th>When (CST)</th><th>Desk</th><th>Side</th><th>Symbol</th><th>Contract</th><th>Premium</th><th>Hist</th><th>Status</th><th>Broker id</th><th>Webull</th>
      </tr></thead><tbody>
      ${rows.slice(0,40).map(o=>`<tr>
        <td class="mono">${fmtCST(o.updated_at||o.created_at)}</td>
        <td class="tag">${deskLabel(o.desk)||"—"}</td>
        <td class="mono"><strong>${o.action||"—"}</strong></td>
        <td><strong>${o.symbol}</strong> ${o.right||"C"}</td>
        <td class="mono">${o.contract||((o.strike!=null?o.strike:"")+" "+(o.expiry||""))}</td>
        <td class="mono">${orderPremiumLabel(o)}</td>
        <td class="mono">${o.hist_win_pct==null?"—":fmt(o.hist_win_pct,0)+"%"}${(o.hist_samples!=null?` n=${o.hist_samples}`:"")}</td>
        <td><span class="badge ${o.status==="dry_run"||o.status==="submitted"?"buy":(o.status==="skipped"?"wait":"skip")}">${o.status||"—"}</span>
          <div class="why">${(o.meta&&o.meta.reject_reason)?("Webull: "+o.meta.reject_reason+(o.meta.next_step?" · next: "+o.meta.next_step:"")):(o.error||o.reason||(o.meta&&o.meta.note)||"")}</div></td>
        <td class="mono" style="font-size:.72rem">${o.broker_order_id||"—"}</td>
        <td>${o.deep_link?`<a href="${o.deep_link}" target="_blank" rel="noopener">Open</a>`:"—"}</td>
      </tr>`).join("")}
      </tbody></table>`;
    }

    async function syncWebull() {
      const btn = document.getElementById("btnWebullSync");
      if (btn) { btn.disabled = true; btn.textContent = "Syncing…"; }
      try {
        const res = await fetch("/api/webull/sync", { method: "POST" });
        const body = await res.json();
        DATA.webull = body;
        renderWebull(body);
        const note = document.getElementById("loadNote");
        if (note) {
          note.style.display = "block";
          note.textContent = `Webull sync: ${body.submitted_n||0} staged/dry-run, ${body.skipped_n||0} skipped (100% gate)`;
        }
      } catch (e) {
        alert("Webull sync failed: " + (e.message||e));
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = "Sync → Webull (dry-run / live)"; }
      }
    }

    function renderStrategyRecord(board) {
      const el = document.getElementById("strategyRecord");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;"}[c]));
      const money = (n) => (n == null || n === "" || Number.isNaN(Number(n))) ? "—" : ((Number(n) < 0 ? "−$" : "$") + fmt(Math.abs(Number(n)), 2));
      const strategies = (board && board.strategies) || [];
      document.querySelectorAll("[data-modeled-strategy]").forEach((node) => {
        const key = node.getAttribute("data-modeled-strategy");
        const row = strategies.find((item) => item.strategy === key);
        if (!row) {
          node.textContent = "";
          return;
        }
        const record = row.trades
          ? `${row.wins}W/${row.losses}L · ${row.trades} closed · modeled P&L ${money(row.pnl_usd)}`
          : "no closed modeled trades yet";
        node.textContent = `Modeled record (${record}, ${row.open || 0} open). See Journal. Not a Webull fill.`;
      });
      if (!el) return;
      if (board && board.error && !strategies.length) {
        el.className = "empty";
        el.textContent = "Modeled record unavailable: " + board.error;
        return;
      }
      if (!strategies.length) {
        el.className = "empty";
        el.textContent = "No modeled strategy rows yet.";
        return;
      }
      const head = strategies.map((row) => `<tr>
        <td><strong>${esc(row.label)}</strong> <span class="tag">MODELED</span></td>
        <td class="mono">${row.trades || 0}</td>
        <td class="mono">${row.wins || 0}</td>
        <td class="mono">${row.losses || 0}</td>
        <td class="mono">${row.flats || 0}</td>
        <td class="mono">${row.unpriced || 0}</td>
        <td class="mono">${row.open || 0}</td>
        <td class="mono ${pctClass(row.pnl_usd)}">${money(row.pnl_usd)}</td>
      </tr>
      <tr><td colspan="8" class="why">${esc(row.rule)}</td></tr>`).join("");
      const recent = (board.rows || []).slice(0, 12).map((row) => `<tr>
        <td>${esc(row.strategy_label || row.strategy)}</td>
        <td><strong>${esc(row.symbol)}</strong></td>
        <td class="mono">${esc(row.status)}</td>
        <td class="mono">${row.pnl_usd == null ? "—" : money(row.pnl_usd)}</td>
        <td class="why">${esc(row.exit_reason || row.outcome_rule || "")}</td>
      </tr>`).join("");
      el.className = "";
      el.innerHTML = `<table><thead><tr>
        <th>Strategy</th><th>Closed</th><th>Wins</th><th>Losses</th><th>Flat</th><th>Unpriced</th><th>Open</th><th>Modeled P&amp;L</th>
      </tr></thead><tbody>${head}</tbody></table>
      ${recent ? `<div class="status" style="margin:.6rem 0 .35rem">Recent modeled rows</div><table><thead><tr>
        <th>Strategy</th><th>Symbol</th><th>Status</th><th>P&amp;L</th><th>Exit</th>
      </tr></thead><tbody>${recent}</tbody></table>` : ""}
      <p class="why">Already tracked in the paper journal above, and not copied into this table: 0DTE, Weekly, Lottery, Challenge, RIP, 0DTE $1K.</p>`;
    }

    function renderInsights(ins) {
      const cards = document.getElementById("perfCards");
      const sum = document.getElementById("insightSummary");
      const journal = document.getElementById("journal");
      const balEl = document.getElementById("journalBalanceLog");
      if (!ins) {
        if (cards) cards.innerHTML="";
        if (sum) sum.textContent="";
        if (balEl) balEl.innerHTML = `<div class="empty">No ENTRY/EXIT yet.</div>`;
        return;
      }
      const p = ins.performance || {};
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      cards.innerHTML = [
        m("Journal win rate", p.win_rate_pct==null?"—":`${fmt(p.win_rate_pct,1)}%`),
        m("Avg profit%", p.avg_profit_pct==null?"—":`${fmt(p.avg_profit_pct,1)}%`, pctClass(p.avg_profit_pct)),
        m("Realized P&L", p.realized_pnl_usd==null?"—":`$${fmt(p.realized_pnl_usd,2)}`, pctClass(p.realized_pnl_usd)),
        m("Open P&L", p.unrealized_pnl_usd==null?"—":`$${fmt(p.unrealized_pnl_usd,2)}`, pctClass(p.unrealized_pnl_usd)),
        m("Cash", p.cash==null?"—":`$${fmt(p.cash,0)}`),
        m("Equity", p.equity==null?"—":`$${fmt(p.equity,0)}`, pctClass(p.return_pct)),
        m("Account", p.return_pct==null?"—":`${fmt(p.return_pct,2)}%`, pctClass(p.return_pct)),
        m("Open / closed", `${p.open_trades||0} / ${p.closed_trades||0}`),
        m("W / L", `${p.wins||0} / ${p.losses||0}`),
      ].join("");
      sum.textContent = ins.summary || "";
      const open = ins.open_positions||[], closed = ins.closed_trades||[];
      let html="";
      if (open.length) {
        html += `<div class="status" style="margin:.3rem 0 .45rem">OPEN · times in CST</div>
          <div class="cards">${open.map(t=>`<article class="action-card wait">
            <div class="ac-top">
              <div class="ac-sym">${t.symbol} ${t.dte_bucket?`<span class="tag">${t.dte_bucket}</span>`:""}</div>
              <div class="ac-dir wait">OPEN</div>
            </div>
            <div class="ac-meta">
              <div>Entered (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Strike / expiry<strong>${t.strike==null?"—":fmt(t.strike,2)} · ${t.expiry||"—"}</strong></div>
              <div>Entry → mark<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.mark,2)}</strong></div>
              <div>Unreal % / $<strong class="${pctClass(t.unrealized_pct)}">${t.unrealized_pct==null?"—":fmt(t.unrealized_pct,1)+"%"} · ${t.unrealized_pnl_usd==null?"—":"$"+fmt(t.unrealized_pnl_usd,2)}</strong></div>
              <div>Contracts / cost<strong>${t.contracts||1} · $${fmt(t.cost,0)}</strong></div>
              <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
              <div>Balance (equity)<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:p.equity,0)}</strong></div>
              <div>Contract<strong class="mono" style="font-size:.72rem">${t.contract||"—"}</strong></div>
              ${levelsMeta(t)}
            </div>
            <p class="why" style="margin:.45rem 0 0">${t.entry_reason||""}</p>
            ${t.balance_note?`<p class="why" style="margin:.25rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
          </article>`).join("")}</div>`;
      }
      if (closed.length) {
        html += `<div class="status" style="margin:.9rem 0 .45rem">CLOSED · EXIT / P&amp;L · times in CST</div>
          <div class="cards">${closed.map(t=>`<article class="action-card ${((t.profit_pct||0)>=0)?"long":"short"}">
            <div class="ac-top">
              <div class="ac-sym">${t.symbol} ${t.dte_bucket?`<span class="tag">${t.dte_bucket}</span>`:""}</div>
              <div class="ac-dir ${((t.profit_pct||0)>=0)?"long":"short"}">EXIT</div>
            </div>
            <div class="ac-meta">
              <div>Entry (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Exit (CST)<strong>${fmtCST(t.exited_at||t.closed_at)}</strong></div>
              <div>Strike / expiry<strong>${t.strike==null?"—":fmt(t.strike,2)} · ${t.expiry||"—"}</strong></div>
              <div>Entry<strong>$${t.entry_ask==null?"—":fmt(t.entry_ask,2)}</strong></div>
              <div>Exit<strong>$${t.exit_bid==null?"—":fmt(t.exit_bid,2)}</strong></div>
              <div>Profit %<strong class="${pctClass(t.profit_pct)}">${t.profit_pct==null?"—":fmt(t.profit_pct,1)+"%"}</strong></div>
              <div>P&amp;L $<strong class="${pctClass(t.pnl_usd)}">${t.pnl_usd==null?"—":"$"+fmt(t.pnl_usd,2)}</strong></div>
              <div>Contracts<strong>${t.contracts==null?"—":t.contracts}</strong></div>
              <div>Hold<strong>${fmt(t.hold_minutes,0)}m</strong></div>
              <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
              <div>Balance after EXIT<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:t.cash_after,0)}</strong></div>
              <div>Contract<strong class="mono" style="font-size:.72rem">${t.contract||"—"}</strong></div>
              ${levelsMeta(t)}
            </div>
            <p class="why" style="margin:.45rem 0 0">${t.exit_reason||""}</p>
            ${t.balance_note?`<p class="why" style="margin:.25rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
          </article>`).join("")}</div>`;
      }
      journal.innerHTML = html || `<div class="empty">No journal trades yet.</div>`;

      if (balEl) {
        const balLog = ins.balance_log || [];
        balEl.innerHTML = balLog.length
          ? `<table><thead><tr><th>When</th><th>Action</th><th>Sym</th><th>Bucket</th><th>Cash before</th><th>Cash after</th><th>Equity after</th><th>P&amp;L</th></tr></thead>
            <tbody>${balLog.slice().reverse().slice(0,24).map(e=>`<tr>
              <td class="mono">${fmtCST(e.at)}</td>
              <td><span class="badge ${e.action==="EXIT"?"sell":"buy"}">${e.action}</span></td>
              <td><strong>${e.symbol||"—"}</strong></td>
              <td class="mono">${e.dte_bucket||"—"}</td>
              <td class="mono">$${fmt(e.cash_before,0)}</td>
              <td class="mono"><strong>$${fmt(e.cash_after,0)}</strong></td>
              <td class="mono up">$${fmt(e.equity_after,0)}</td>
              <td class="mono ${pctClass(e.pnl_usd)}">${e.pnl_usd==null?"—":"$"+fmt(e.pnl_usd,2)}${e.profit_pct==null?"":" · "+fmt(e.profit_pct,1)+"%"}</td>
            </tr>`).join("")}</tbody></table>`
          : `<div class="empty">No ENTRY/EXIT yet — balance updates after BUY NOW / SELL NOW fills.</div>`;
      }

      const odteJ = document.getElementById("odteJournal");
      if (odteJ) {
        const is0 = (t) => {
          const b = String(t.dte_bucket||"").toLowerCase();
          return !b || b === "0dte" || b === "0" || b === "1dte";
        };
        const oOpen = open.filter(is0);
        const oClosed = closed.filter(is0);
        let ohtml = "";
        if (oOpen.length) {
          ohtml += `<div class="status" style="margin:.2rem 0 .4rem">OPEN 0DTE</div><div class="cards">${oOpen.map(t=>`<article class="action-card wait">
            <div class="ac-top"><div class="ac-sym">${t.symbol}</div><div class="ac-dir wait">ENTRY</div></div>
            <div class="ac-meta">
              <div>Entered (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Strike / expiry<strong>${t.strike==null?"—":fmt(t.strike,2)} · ${t.expiry||"—"}</strong></div>
              <div>Entry → mark<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.mark,2)}</strong></div>
              <div>Unreal % / $<strong class="${pctClass(t.unrealized_pct)}">${t.unrealized_pct==null?"—":fmt(t.unrealized_pct,1)+"%"} · ${t.unrealized_pnl_usd==null?"—":"$"+fmt(t.unrealized_pnl_usd,2)}</strong></div>
              <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
              <div>Balance (equity)<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:p.equity,0)}</strong></div>
              ${levelsMeta(t)}
            </div>
            ${t.balance_note?`<p class="why" style="margin:.35rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
          </article>`).join("")}</div>`;
        }
        if (oClosed.length) {
          ohtml += `<div class="status" style="margin:.75rem 0 .4rem">CLOSED 0DTE · P&amp;L</div><div class="cards">${oClosed.map(t=>`<article class="action-card ${((t.profit_pct||0)>=0)?"long":"short"}">
            <div class="ac-top"><div class="ac-sym">${t.symbol}</div><div class="ac-dir ${((t.profit_pct||0)>=0)?"long":"short"}">EXIT</div></div>
            <div class="ac-meta">
              <div>Entry (CST)<strong>${fmtCST(t.entered_at)}</strong></div>
              <div>Exit (CST)<strong>${fmtCST(t.exited_at||t.closed_at)}</strong></div>
              <div>In → out $<strong>$${fmt(t.entry_ask,2)} → $${fmt(t.exit_bid,2)}</strong></div>
              <div>Profit % / P&amp;L<strong class="${pctClass(t.profit_pct)}">${fmt(t.profit_pct,1)}% · $${fmt(t.pnl_usd,2)}</strong></div>
              <div>Cash before → after<strong>$${fmt(t.cash_before,0)} → $${fmt(t.cash_after,0)}</strong></div>
              <div>Balance after EXIT<strong class="up">$${fmt(t.equity_after!=null?t.equity_after:t.cash_after,0)}</strong></div>
              ${levelsMeta(t)}
            </div>
            ${t.balance_note?`<p class="why" style="margin:.35rem 0 0"><strong>Balance:</strong> ${t.balance_note}</p>`:""}
          </article>`).join("")}</div>`;
        }
        odteJ.innerHTML = ohtml || `<div class="empty">No 0DTE journal fills yet — appear after BUY NOW / SELL NOW.</div>`;
      }
    }

    function renderMustTradeBanner() {
      const el = document.getElementById("mustTradeBanner");
      if (!el) return;
      const acts = DATA.actions || {};
      const lot = DATA.lottery || {};
      const ch = DATA.challenge || {};
      const sureBoard = DATA.sure_winners || DATA.sure || {};
      const must = [];
      const sure = [];
      const exits = [];
      const seenMust = new Set();
      const seenExit = new Set();
      const seenSure = new Set();

      const pushMust = (row, desk) => {
        if (!row) return;
        const sym = String(row.symbol || "").toUpperCase();
        if (!sym) return;
        const strike = row.strike;
        const expiry = row.expiry || "—";
        const key = `${sym}|${strike}|${expiry}|${row.contract || ""}`;
        if (seenMust.has(key)) return;
        seenMust.add(key);
        const win = row.win_pct ?? row.hist_win_pct;
        const n = row.win_samples ?? row.hist_samples;
        const hit1 = row.hit_1pct;
        must.push({
          desk,
          symbol: sym,
          strike,
          expiry,
          dte: row.dte,
          ask: row.ask,
          contract: row.contract,
          win_pct: win,
          win_samples: n,
          hit_1pct: hit1,
          hit_2pct: row.hit_2pct,
          certainty: row.certainty_tier,
          confidence_tier: row.confidence_tier,
          confidence_pct: row.confidence_pct,
          size_mult: row.size_mult,
          size_label: row.size_label,
          size_hint: row.size_hint,
          sure_winner: !!row.sure_winner,
          go_huge: !!row.go_huge,
          score: row.score ?? row.ensemble_score ?? row.lottery_score ?? row.strength,
          detail: row.headline || row.detail || row.recommend_reason || row.thesis || "",
          exit_plan: row.exit_plan || "",
          right: row.right || "C",
          spot: row.spot ?? row.live_last ?? row.live_spot ?? row.entry_spot ?? row.last_price,
          call_wall: row.call_wall,
          put_wall: row.put_wall,
          soft_exit: row.soft_exit,
          wall_buffer_usd: row.wall_buffer_usd,
        });
      };
      const pushSure = (row) => {
        if (!row) return;
        const sym = String(row.symbol || "").toUpperCase();
        if (!sym) return;
        const key = `${sym}|${row.strike}|${row.expiry || ""}|${row.contract || ""}`;
        if (seenSure.has(key)) return;
        seenSure.add(key);
        seenMust.add(key);
        sure.push({
          desk: "Sure Winner",
          symbol: sym,
          strike: row.strike,
          expiry: row.expiry || "—",
          dte: row.dte,
          ask: row.strike_differs ? (row.live_ask != null ? row.live_ask : null) : (row.live_ask != null ? row.live_ask : row.ask),
          bid: row.strike_differs ? (row.live_bid != null ? row.live_bid : null) : (row.live_bid != null ? row.live_bid : row.bid),
          contract: row.traded_contract || row.contract,
          traded_strike: row.traded_strike,
          traded_right: row.traded_right,
          traded_expiry: row.traded_expiry,
          traded_contract: row.traded_contract,
          signal_strike: row.signal_strike,
          strike_differs: row.strike_differs,
          display_price: row.display_price,
          display_price_label: row.display_price_label,
          order_status_label: row.order_status_label,
          exit_fill: row.exit_fill,
          win_pct: row.win_pct ?? row.hist_win_pct,
          win_samples: row.win_samples ?? row.hist_samples,
          hit_1pct: row.hit_1pct,
          hit_2pct: row.hit_2pct,
          certainty: row.certainty_tier,
          confidence_tier: row.confidence_tier,
          confidence_pct: row.confidence_pct,
          size_mult: row.size_mult,
          size_label: row.size_label,
          size_hint: row.size_hint,
          sure_winner: true,
          go_huge: !!row.go_huge,
          score: row.score ?? row.ensemble_score ?? row.strength,
          detail: row.headline || row.detail || "",
          exit_plan: row.exit_plan || "",
          right: row.right || "C",
          spot: row.spot ?? row.live_last,
          call_wall: row.call_wall,
          put_wall: row.put_wall,
          soft_exit: row.soft_exit,
          wall_buffer_usd: row.wall_buffer_usd,
        });
      };
      const pushExit = (row, desk) => {
        if (!row) return;
        const sym = String(row.symbol || "").toUpperCase();
        if (!sym) return;
        const strike = row.strike;
        const expiry = row.expiry || "—";
        const key = `${sym}|${strike}|${expiry}|${row.contract || row.id || ""}`;
        if (seenExit.has(key)) return;
        seenExit.add(key);
        exits.push({
          desk,
          symbol: sym,
          strike,
          expiry,
          dte: row.dte,
          ask: row.bid ?? row.mark ?? row.ask ?? row.exit_bid,
          bid: row.bid ?? row.exit_bid ?? row.mark,
          entry_ask: row.entry_ask ?? row.entry,
          contract: row.contract,
          win_pct: row.win_pct ?? row.hist_win_pct,
          win_samples: row.win_samples ?? row.hist_samples,
          hit_1pct: row.hit_1pct,
          profit_pct: row.profit_pct ?? row.option_unrealized_pct ?? row.unrealized_pct,
          pnl_usd: row.pnl_usd ?? row.unrealized_pnl_usd,
          contracts: row.contracts ?? row.quantity ?? row.qty ?? null,
          exited_at: row.exited_at || row.closed_at,
          entered_at: row.entered_at,
          detail: row.exit_plan || row.wall_exit_hint || row.detail || row.headline || row.last_action_detail || "Exit now",
          right: row.right || "C",
          spot: row.spot ?? row.live_last ?? row.live_spot ?? row.entry_spot ?? row.last_price,
          call_wall: row.call_wall,
          put_wall: row.put_wall,
          soft_exit: row.soft_exit,
          wall_buffer_usd: row.wall_buffer_usd,
        });
      };

      (sureBoard.winners || sureBoard.buy_now || []).forEach(r => pushSure(r));
      (acts.buy_now || []).filter(r => r.headline || r.exit_plan || r.detail).forEach(r => pushMust(r, "Options"));
      (lot.buy_now || []).forEach(r => pushMust(r, "Lottery"));
      const ripBoard = DATA.rip_radar || DATA.rip || {};
      (ripBoard.buy_rip || ripBoard.buy_now || []).forEach(r => pushMust(r, "RIP/META"));
      (ch.entry || []).forEach(r => pushMust(r, "Challenge"));
      // Radar HOT is a separate discretionary pulse — labeled RADAR, not MUST TRADE hist-gated
      const radarHot = ((DATA.radar || {}).hot || []).map(r => ({
        ...r,
        desk: "Radar",
        certainty: "radar",
        win_pct: null,
        win_samples: null,
        detail: r.detail || r.headline || "Discord-style radar HOT",
      }));
      // Prefer perfect/elite hist certainty first
      must.sort((a, b) => {
        const tier = (t) => t === "perfect" ? 0 : t === "elite" ? 1 : 2;
        const tw = (Number(b.win_pct) || 0) - (Number(a.win_pct) || 0);
        if (tier(a.certainty) !== tier(b.certainty)) return tier(a.certainty) - tier(b.certainty);
        if (tw) return tw;
        return (Number(b.hit_1pct) || 0) - (Number(a.hit_1pct) || 0);
      });
      sure.sort((a, b) => {
        const t = (x) => x === "MAX" ? 0 : x === "HIGH" ? 1 : 2;
        return t(String(a.confidence_tier||"").toUpperCase()) - t(String(b.confidence_tier||"").toUpperCase());
      });

      (acts.sell_now || []).forEach(r => pushExit(r, "Options"));
      (acts.just_exited || []).forEach(r => pushExit(r, "Options"));
      (acts.recent_exits || []).forEach(r => pushExit(r, "Options"));
      (lot.sell_now || []).forEach(r => pushExit(r, "Lottery"));
      (ch.exit || []).forEach(r => pushExit(r, "Challenge"));
      (ch.just_exited || []).forEach(r => pushExit(r, "Challenge"));

      const topSure = sure.slice(0, 2);
      const topMust = must.slice(0, 4);
      const topExit = exits.slice(0, 4);
      const topRadar = radarHot.slice(0, 3);
      if (!topSure.length && !topMust.length && !topExit.length && !topRadar.length) {
        el.classList.remove("active", "sure-active");
        el.innerHTML = "";
        return;
      }

      const card = (row, kind) => {
        const sureTier = String(row.confidence_tier || "").toUpperCase();
        const isSure = kind === "sure" || !!row.sure_winner || !!sureWinnerCardClass(row);
        const sureCls = isSure ? (sureWinnerCardClass(row) || "sure-solid") : "";
        const tag = isSure
          ? `${sureTier || "GOLD"} · ${row.size_label || "GO HUGE"}`
          : (kind === "must" ? "MUST TRADE" : (kind === "radar" ? "RADAR HOT" : "EXIT NOW"));
        const view = tradedView(row);
        const strikeTxt = view.strike;
        const dteTxt = row.dte == null ? "" : ` · ${row.dte}DTE`;
        const winTxt = row.win_pct == null ? "—" : `${fmt(row.win_pct, 0)}%`;
        const nTxt = row.win_samples == null ? "" : ` n=${row.win_samples}`;
        const srTxt = row.hit_1pct == null ? "—" : `${fmt(row.hit_1pct, 0)}%`;
        const askTxt = view.price;
        const exitFacts = kind === "exit" ? `
            <div><span>Entry</span><br><strong>${row.entry_ask==null?"—":"$"+fmt(row.entry_ask,2)}</strong></div>
            <div><span>Exit</span><br><strong>${askTxt}</strong></div>
            <div><span>%</span><br><strong class="${pctClass(row.profit_pct)}">${row.profit_pct==null?"—":fmt(row.profit_pct,1)+"%"}</strong></div>
            <div><span>$</span><br><strong class="${pctClass(row.pnl_usd)}">${row.pnl_usd==null?"—":"$"+fmt(row.pnl_usd,2)}</strong></div>
            <div><span>Contracts</span><br><strong>${row.contracts==null?"—":row.contracts}</strong></div>` : "";
        const exitTime = kind === "exit" && row.exited_at
          ? `<div><span>Exited (CST)</span><br><strong>${fmtCST(row.exited_at)}</strong></div>`
          : "";
        const sizeLine = isSure
          ? `<div><span>Size</span><br><strong>${row.size_label || "—"} ×${row.size_mult != null ? fmt(row.size_mult,1) : "—"}</strong></div>
             <div><span>Confidence</span><br><strong>${row.confidence_pct != null ? fmt(row.confidence_pct,0)+"%" : "—"}</strong></div>`
          : "";
        const cardCls = isSure ? sureCls : (kind === "radar" ? "must" : kind);
        const tagCls = isSure ? sureCls : (kind === "radar" ? "must" : kind);
        return `<div class="pulse-card ${cardCls}">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag ${tagCls}">${tag} · ${deskLabel(row.desk)}</div>
          </div>
          <div class="pc-meta">
            <div><span>Strike</span><br><strong>${strikeTxt}</strong>${view.signalNote ? `<div class="why">${view.signalNote}</div>` : ""}${view.status ? `<div class="why">${view.status}</div>` : ""}</div>
            <div><span>Expiry</span><br><strong>${view.expiry || row.expiry || "—"}${dteTxt}</strong></div>
            <div><span>${kind === "radar" ? "OTM %" : "Hist win"}</span><br><strong class="up">${kind === "radar" ? (row.moneyness_pct==null?"—":fmt(row.moneyness_pct,2)+"%") : winTxt}</strong><span>${kind === "radar" ? "" : nTxt}</span></div>
            <div><span>${kind === "radar" ? "~1% mult" : "Strike rate ≥1%"}</span><br><strong>${kind === "radar" ? (row.mult_at_1pct==null?"—":fmt(row.mult_at_1pct,1)+"×") : srTxt}</strong></div>
            <div><span>${kind === "must" || kind === "radar" || isSure ? view.priceLabel : "Exit $"}</span><br><strong>${askTxt}</strong></div>
            <div><span>Contract</span><br><strong class="mono" style="font-size:.72rem">${row.contract || "—"}</strong></div>
            ${sizeLine}
            ${exitFacts}${exitTime}
            ${levelsMeta(row)}
          </div>
          <p class="pc-why">${row.detail || ""}${row.size_hint && isSure ? ` · <strong>${row.size_hint}</strong>` : ""}${row.exit_plan && (kind==="must" || isSure) ? ` · <strong>EXIT:</strong> ${row.exit_plan}` : ""}</p>
        </div>`;
      };

      const grid = [
        ...topSure.map(r => card(r, "sure")),
        ...topMust.map(r => card(r, "must")),
        ...topRadar.map(r => card(r, "radar")),
        ...topExit.map(r => card(r, "exit")),
      ].join("");

      el.classList.add("active");
      if (topSure.length) el.classList.add("sure-active");
      else el.classList.remove("sure-active");
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">${topSure.length ? `Gold Setup <em>${topSure[0].size_label || "GO HUGE"}</em> · 1–2/day` : "Must trade <em>sure-shot</em> + exits"}</h2>
            <div class="pb-sub">${topSure.length
              ? (sureBoard.note || "Gold/amber = capped high-conviction tickets. MAX = GO HUGE (×3), HIGH = SIZE UP (×2). Hist edge ≠ guaranteed profit.")
              : "Hist-gated tickets with strike, strike-rate, and expiry up top. EXIT cards are live positions/tickets the desk says leave now. Hist edge ≠ guaranteed future profit."}</div>
          </div>
          <div class="status">GOLD ${topSure.length} · MUST ${topMust.length} · EXIT ${topExit.length}</div>
        </div>
        <div class="pb-grid">${grid}</div>`;
    }

    function renderDailyPnl(board) {
      const metrics = document.getElementById("pnlMetrics");
      const byDayEl = document.getElementById("pnlByDay");
      const byCatEl = document.getElementById("pnlByCategory");
      const closedEl = document.getElementById("pnlClosed");
      const openEl = document.getElementById("pnlOpen");
      const recEl = document.getElementById("pnlRecommended");
      if (!metrics) return;
      board = board || {};
      const t = board.totals || {};
      const conf = (DATA.data_confidence || {});
      const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
      metrics.innerHTML = [
        m("Realized P&L", t.realized_pnl_usd==null?"—":`$${fmt(t.realized_pnl_usd,2)}`, pctClass(t.realized_pnl_usd)),
        m("Open P&L", t.unrealized_pnl_usd==null?"—":`$${fmt(t.unrealized_pnl_usd,2)}`, pctClass(t.unrealized_pnl_usd)),
        m("Win rate", t.win_rate_pct==null?"—":`${fmt(t.win_rate_pct,0)}%`, (t.win_rate_pct||0)>=50?"up":""),
        m("Closed", `${t.closed_n||0} · W${t.win_n||0}/L${t.loss_n||0}`),
        m("Open", String(t.open_n||0)),
        m("Desk conf", conf.pct==null?"—":`${fmt(conf.pct,0)}%`, conf.pct>=75?"up":""),
        m((DATA.pnl_reconcile||{}).since ? `Webull paper since ${(DATA.pnl_reconcile||{}).since}` : "Webull paper", (DATA.pnl_reconcile||{}).fill_pnl==null?"—":`$${fmt((DATA.pnl_reconcile||{}).fill_pnl,2)}`, (DATA.pnl_reconcile||{}).match?"up":""),
        m("Vs alerts", (DATA.pnl_reconcile||{}).match ? "match" : ((DATA.pnl_reconcile||{}).alert_pnl==null?"—":`$${fmt((DATA.pnl_reconcile||{}).alert_pnl,2)}`), (DATA.pnl_reconcile||{}).match?"up":"down"),
      ].join("");

      const nameLine = (wins, losses) => {
        const w = (wins||[]).length ? `<span class="up">W: ${(wins||[]).join(", ")}</span>` : "";
        const l = (losses||[]).length ? `<span class="down">L: ${(losses||[]).join(", ")}</span>` : "";
        if (!w && !l) return "—";
        return [w,l].filter(Boolean).join(" · ");
      };

      const days = board.by_day || [];
      byDayEl.innerHTML = !days.length
        ? `<div class="empty">No closed auto-takes yet — BUY NOW fills populate daily P&amp;L.</div>`
        : `<table><thead><tr>
            <th>Day (CT)</th><th>Realized</th><th>W / L</th><th>Profit / loss trades</th>
          </tr></thead><tbody>${days.map(d => {
            return `<tr>
              <td class="mono">${d.day||"—"}</td>
              <td class="mono ${pctClass(d.realized_pnl_usd)}"><strong>$${fmt(d.realized_pnl_usd,2)}</strong>
                <div class="why">${d.closed_n||0} closed</div></td>
              <td class="mono">${d.win_n||0} / ${d.loss_n||0}</td>
              <td class="why" style="font-size:.74rem;line-height:1.35">${nameLine(d.winners, d.losers)}</td>
            </tr>`;
          }).join("")}</tbody></table>`;

      const cats = board.by_category || [];
      byCatEl.innerHTML = !cats.length
        ? `<div class="empty">No category totals yet.</div>`
        : `<table><thead><tr>
            <th>Category</th><th>Realized</th><th>W / L</th><th>Profit / loss trades</th>
          </tr></thead><tbody>${cats.map(c => `<tr>
            <td><strong>${c.category}</strong>
              <div class="why">${c.closed_n||0} closed · ${c.open_n||0} open</div></td>
            <td class="mono ${pctClass(c.realized_pnl_usd)}">$${fmt(c.realized_pnl_usd,2)}</td>
            <td class="mono">${c.win_n||0} / ${c.loss_n||0}</td>
            <td class="why" style="font-size:.74rem;line-height:1.35">${nameLine(c.winners, c.losers)}${(c.open_names||[]).length?`<div class="why">Open: ${(c.open_names||[]).join(", ")}</div>`:""}</td>
          </tr>`).join("")}</tbody></table>`;

      const tradeCard = (r, open=false) => {
        const side = (r.right||"C")==="P" ? "PUT" : "CALL";
        const name = r.trade_name || `${r.symbol||"?"} ${r.strike==null?"":fmt(r.strike,2)}${(r.right||"C")==="P"?"P":"C"}`;
        const entryT = r.entered_at_cst || fmtCST(r.entered_at) || "—";
        const exitT = open ? "—" : (r.exited_at_cst || fmtCST(r.exited_at) || "—");
        const pnl = open ? r.unrealized_pnl_usd : r.pnl_usd;
        const pct = open ? r.unrealized_pct : r.profit_pct;
        const mark = open ? (r.mark ?? r.exit_bid) : r.exit_bid;
        const resultTag = open ? "OPEN" : (Number(pnl||0)>0 ? "WIN" : (Number(pnl||0)<0 ? "LOSS" : "FLAT"));
        return `<div class="card ${open?"long":(Number(pnl||0)>=0?"long":"short")}">
          <div class="ac-top">
            <div><span class="sym">${name}</span>
              <span class="tag">${(r.category||"").toUpperCase()}</span>
              <span class="tag">${side}</span>
              <span class="tag">${r.sleeve||""}</span>
              <span class="tag">${resultTag}</span>
              ${r.took?`<span class="tag">TOOK</span>`:`<span class="tag">REC</span>`}
            </div>
            <div class="ac-conf ${pctClass(pnl)}">${pnl==null?"—":((Number(pnl)>=0?"+":"")+"$"+fmt(pnl,2))} · ${r.contracts||1}ct</div>
          </div>
          <div class="grid2" style="margin:.35rem 0">
            <div>Entry ask<strong>$${r.entry_ask==null?"—":fmt(r.entry_ask,2)}</strong></div>
            <div>${open?"Mark":"Exit bid"}<strong>$${mark==null?"—":fmt(mark,2)}</strong></div>
            <div>Entry time<strong style="font-size:.72rem">${entryT}</strong></div>
            <div>Exit time<strong style="font-size:.72rem">${exitT}</strong></div>
            <div>Strike / exp<strong>${r.strike==null?"—":fmt(r.strike,2)} · ${r.expiry||"—"}</strong></div>
            <div>P&amp;L %<strong class="${pctClass(pct)}">${pct==null?"—":fmt(pct,1)+"%"}</strong></div>
          </div>
          ${r.entry_reason?`<p class="why" style="margin:.15rem 0 0"><strong>Entry:</strong> ${r.entry_reason}</p>`:""}
          ${r.exit_reason?`<p class="why" style="margin:.15rem 0 0"><strong>Exit:</strong> ${r.exit_reason}</p>`:""}
          ${r.contract?`<p class="why mono" style="margin:.15rem 0 0;font-size:.7rem">${r.contract}</p>`:""}
        </div>`;
      };

      const closed = board.closed || [];
      closedEl.innerHTML = !closed.length
        ? `<div class="empty">No closed auto-takes yet.</div>`
        : closed.slice(0, 60).map(r => tradeCard(r, false)).join("");

      const opens = board.open || [];
      openEl.innerHTML = !opens.length
        ? `<div class="empty">No open positions.</div>`
        : opens.slice(0, 40).map(r => tradeCard(r, true)).join("");

      const recs = board.recommended_not_taken || [];
      recEl.innerHTML = !recs.length
        ? `<div class="empty">No recommended-only pulses beyond auto-takes.</div>`
        : recs.slice(0, 40).map(r => tradeCard(r, r.status==="open")).join("");

      if (board.note) {
        byDayEl.insertAdjacentHTML("beforeend",
          `<p class="lede" style="margin:.55rem 0 0;font-size:.72rem">${board.note}${conf.pct!=null?` · Desk data confidence ~${fmt(conf.pct,0)}% (${conf.cap_note||"soft cap"}).`:""}</p>`);
      }
    }

/*SCORECARD_FN*/
/*EDGE_FN*/
    function renderSpxStrategy() {
      const el = document.getElementById("spxStrategy");
      if (!el) return;
      const board = DATA.spx_strategy || {};
      const levels = board.levels || {};
      const regime = board.regime || {};
      const pin = levels.pin || {};
      if (!board.ok && !levels.ut3) {
        el.innerHTML = '<div class="empty">' + (board.error || "SPX chain unavailable.") + "</div>";
        return;
      }
      const fmt = (n) => (n == null || n === "" ? "—" : Number(n).toLocaleString(undefined, {maximumFractionDigits: 2}));
      const money = (n) => (n == null ? "—" : "$" + Number(n).toFixed(2));
      const levelRow = ["lt3","lt2","lt1","ut1","ut2","ut3"].map((key) =>
        '<div class="metric"><div class="k">' + key.toUpperCase() + '</div><div class="v">' + fmt(levels[key]) + "</div></div>"
      ).join("");
      const setups = (board.setups || []).map((row) => {
        const px = row.credit != null ? ("credit " + money(row.credit)) : ("debit " + money(row.debit));
        return '<div class="panel" style="margin:.4rem 0;padding:.55rem .7rem"><strong>'
          + (row.action || "") + " · " + (row.strategy || "") + "</strong> "
          + (row.structure || "") + " · " + px
          + " · max loss " + money(row.max_loss)
          + '<div class="why">' + (row.reason || "") + "</div>"
          + '<div class="why">' + (row.exit || "") + " · " + ((row.size || {}).formula || "") + "</div>"
          + "</div>";
      }).join("");
      const book = board.book || {};
      const trades = [].concat(book.open || [], book.closed || []).map((row) =>
        '<div class="why">' + (row.strategy || "") + " " + (row.structure || "")
        + " · " + (row.status || "") + " · pnl " + money(row.pnl)
        + (row.exit_reason ? (" · " + row.exit_reason) : "") + "</div>"
      ).join("");
      const limits = (board.limitations || []).map((line) => "<li>" + line + "</li>").join("");
      el.innerHTML = ''
        + '<div class="metric-row">'
        + '<div class="metric"><div class="k">Spot</div><div class="v">' + fmt(board.spot || levels.spot) + "</div></div>"
        + '<div class="metric"><div class="k">Anchor</div><div class="v">' + fmt(levels.anchor_spot) + "</div></div>"
        + '<div class="metric"><div class="k">Expected move</div><div class="v">' + fmt(levels.em) + "</div></div>"
        + '<div class="metric"><div class="k">Pin</div><div class="v">' + fmt(pin.low) + "–" + fmt(pin.high) + "</div></div>"
        + '<div class="metric"><div class="k">IV</div><div class="v">' + (regime.iv || "—") + "</div></div>"
        + '<div class="metric"><div class="k">Trend</div><div class="v">' + (regime.trend || "—") + "</div></div>"
        + "</div>"
        + '<div class="metric-row">' + levelRow + "</div>"
        + '<p class="why">' + (board.definitions || "") + "</p>"
        + '<p class="why">Regime: ATM IV ' + fmt(regime.atm_iv) + " vs 20-day realized " + fmt(regime.rv20)
        + (regime.iv_ratio != null ? (" (" + fmt(regime.iv_ratio) + "×)") : "")
        + ". Session " + fmt(regime.session_change_pct) + "% · 5m " + fmt(regime.mom_5m_pct)
        + "%. Source " + (board.source || "—") + " · " + (board.symbol || "SPX") + " " + (board.expiry || "")
        + " · phase " + (board.phase || "—") + ".</p>"
        + (setups || '<div class="empty">No setup for this tape.</div>')
        + "<h3>Paper book</h3>"
        + (trades || '<div class="empty">No paper structure yet.</div>')
        + '<p class="why">' + (board.paper_note || "") + "</p>"
        + (limits ? ("<ul>" + limits + "</ul>") : "");
    }
    function chicagoMinutes(now) {
      const parts = new Intl.DateTimeFormat("en-US", {
        timeZone: "America/Chicago",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      }).formatToParts(now || new Date());
      let hour = 0;
      let minute = 0;
      parts.forEach((part) => {
        if (part.type === "hour") hour = Number(part.value);
        if (part.type === "minute") minute = Number(part.value);
      });
      return hour * 60 + minute;
    }
    function openingRangeText(range) {
      if (!range || typeof range !== "object") return "";
      const bits = [];
      ["SPY", "QQQ", "SPX"].forEach((sym) => {
        const row = range[sym];
        if (!row || row.high == null || row.low == null) return;
        bits.push(sym + " " + fmt(row.high, 2) + "–" + fmt(row.low, 2));
      });
      return bits.length ? ("OR " + bits.join(" · ")) : "";
    }
    function deskStatusLine(name, board) {
      const now = chicagoMinutes();
      const open = name === "Sniper" ? (8 * 60 + 45) : (9 * 60);
      const close = 10 * 60 + 30;
      const windowOpen = !!(board && board.window_open);
      let line;
      if (now >= close) line = name === "Sniper" ? "No Sniper today" : "No Diamond today";
      else if (now < open && !windowOpen) {
        line = name === "Sniper"
          ? "Waiting — window opens 8:45 CT"
          : "Waiting — window opens 9:00 CT";
      } else line = "Scanning SPY QQQ … — no trigger yet";
      const levels = openingRangeText(board && board.opening_range);
      return levels ? (line + " · " + levels) : line;
    }
    function quoteText(row) {
      const num = (value) => {
        if (value == null || value === "") return null;
        const n = Number(value);
        return Number.isNaN(n) ? null : n;
      };
      const traded = num(row.traded_strike);
      const signal = num(row.signal_strike != null ? row.signal_strike : row.strike);
      const differs = !!(row.strike_differs || (traded != null && signal != null && Math.abs(traded - signal) > 0.001));
      const bid = num(differs ? row.live_bid : (row.live_bid != null ? row.live_bid : row.bid));
      const ask = num(differs ? row.live_ask : (row.live_ask != null ? row.live_ask : row.ask));
      const money = (n) => n == null ? "—" : ("$" + fmt(n, 2));
      return "Bid " + money(bid) + " / Ask " + money(ask);
    }
    function orderPriceText(label, price) {
      if (price == null || price === "" || Number.isNaN(Number(price)) || !label) return "";
      const money = "$" + fmt(Number(price), 2);
      const low = String(label).toLowerCase();
      if (low.indexOf("filled") >= 0) return "Filled @ " + money;
      if (low.indexOf("limit") >= 0) {
        return low.indexOf("working") >= 0 ? ("Limit " + money + " (working)") : ("Limit " + money);
      }
      return "";
    }
    function tradedView(row) {
      const rightSrc = row.traded_right || row.right || "C";
      const put = String(rightSrc).toUpperCase().startsWith("P");
      const side = put ? "p" : "c";
      const signalPut = String(row.right || rightSrc).toUpperCase().startsWith("P");
      const signalSide = signalPut ? "p" : "c";
      const num = (value) => {
        if (value == null || value === "") return null;
        const n = Number(value);
        return Number.isNaN(n) ? null : n;
      };
      const fmtStrike = (value, suffix) => {
        const n = num(value);
        if (n == null) return "—";
        return n.toFixed(n % 1 ? 2 : 0) + suffix;
      };
      const traded = num(row.traded_strike);
      const signal = num(row.signal_strike != null ? row.signal_strike : row.strike);
      const differs = !!(row.strike_differs || (traded != null && signal != null && Math.abs(traded - signal) > 0.001));
      const show = traded != null ? traded : signal;
      const price = num(row.display_price);
      const exitPx = num(row.exit_display != null ? row.exit_display : row.exit_fill);
      return {
        strike: fmtStrike(show, traded != null ? side : signalSide),
        signalNote: differs ? ("signal " + fmtStrike(signal, signalSide)) : "",
        quote: quoteText(row),
        price: price == null ? "" : ("$" + fmt(price, 2)),
        priceLabel: row.display_price_label || "",
        order: orderPriceText(row.display_price_label, row.display_price),
        status: row.order_status_label || "",
        exit: exitPx,
        exitText: row.exit_status_label === "rejected"
          ? (orderPriceText(row.exit_price_label, exitPx) + " · rejected" + (row.exit_error ? " — " + row.exit_error : ""))
          : orderPriceText(row.exit_price_label, exitPx),
        expiry: row.traded_expiry || row.expiry || "—",
        contract: row.traded_contract || row.contract || "—"
      };
    }
    function renderDiamondBanner() {
      const el = document.getElementById("diamondBanner");
      if (!el) return;
      const board = DATA.diamond || {};
      const rows = (board.signals || []).slice(0, 3);
      el.classList.add("active", "diamond");
      if (!rows.length) {
        const line = deskStatusLine("Diamond", board);
        el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">💎 Diamond <em>calls</em></h2>
            <div class="pb-sub">${board.note || "Up to 3 names. Flat 10:30 CT. Separate from Gold Setup."}</div>
          </div>
          <div class="status">DIAMOND 0</div>
        </div>
        <div class="pb-grid"><div class="pulse-card diamond"><p class="pc-why">${line}</p></div></div>`;
        return;
      }
      const card = (row) => {
        const sent = !!row.send;
        const view = tradedView(row);
        return `<div class="pulse-card diamond">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag diamond">💎 ${sent ? "DIAMOND" : "NOT SENT"}</div>
          </div>
          <div class="pc-meta">
            <div><span>Strike</span><br><strong>${view.strike}</strong>${view.signalNote ? `<div class="why">${view.signalNote}</div>` : ""}${view.status ? `<div class="why">${view.status}</div>` : ""}</div>
            <div><span>Expiry</span><br><strong>${view.expiry}${row.dte == null ? "" : " · " + row.dte + "DTE"}</strong></div>
            <div><span>Signal</span><br><strong>${row.at_ct || "—"} CT</strong>${row.detected_at_ct ? `<div class="why">sent ${row.detected_at_ct} CT</div>` : ""}</div>
            <div><span>Bid / Ask</span><br><strong>${view.quote}</strong>${view.order ? `<div class="why">${view.order}</div>` : ""}${view.exitText ? `<div class="why">exit ${view.exitText}</div>` : ""}</div>
          </div>
          <p class="pc-why">${row.detail || ""} · <strong>${row.exit_plan || ""}</strong></p>
        </div>`;
      };
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">💎 Diamond <em>calls</em></h2>
            <div class="pb-sub">${board.note || "Up to 3 names. Flat 10:30 CT. Separate from Gold Setup."}</div>
          </div>
          <div class="status">DIAMOND ${rows.length}${board.window_open ? "" : " · window closed"}</div>
        </div>
        <div class="pb-grid">${rows.map(card).join("")}</div>`;
    }
    function renderSniperBanner() {
      const el = document.getElementById("sniperBanner");
      if (!el) return;
      const board = DATA.sniper || {};
      const rows = (board.signals || []).slice(0, 3);
      el.classList.add("active", "sniper");
      if (!rows.length) {
        const line = deskStatusLine("Sniper", board);
        el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🎯 Sniper <em>calls and puts</em></h2>
            <div class="pb-sub">${board.note || "Up to 3 names. Flat 10:30 CT. Separate from Diamond and Gold Setup."}</div>
          </div>
          <div class="status">SNIPER 0</div>
        </div>
        <div class="pb-grid"><div class="pulse-card sniper"><p class="pc-why">${line}</p></div></div>`;
        return;
      }
      const card = (row) => {
        const sent = !!row.send;
        const view = tradedView(row);
        return `<div class="pulse-card sniper">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag sniper">🎯 ${sent ? "SNIPER" : "NOT SENT"}</div>
          </div>
          <div class="pc-meta">
            <div><span>Strike</span><br><strong>${view.strike}</strong>${view.signalNote ? `<div class="why">${view.signalNote}</div>` : ""}${view.status ? `<div class="why">${view.status}</div>` : ""}</div>
            <div><span>Expiry</span><br><strong>${view.expiry}${row.dte == null ? "" : " · " + row.dte + "DTE"}</strong></div>
            <div><span>Signal</span><br><strong>${row.at_ct || "—"} CT</strong>${row.detected_at_ct ? `<div class="why">sent ${row.detected_at_ct} CT</div>` : ""}</div>
            <div><span>Bid / Ask</span><br><strong>${view.quote}</strong>${view.order ? `<div class="why">${view.order}</div>` : ""}${view.exitText ? `<div class="why">exit ${view.exitText}</div>` : ""}</div>
          </div>
          <p class="pc-why">${row.detail || ""} · <strong>${row.exit_plan || ""}</strong></p>
        </div>`;
      };
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🎯 Sniper <em>calls and puts</em></h2>
            <div class="pb-sub">${board.note || "Up to 3 names. Flat 10:30 CT. Separate from Diamond and Gold Setup."}</div>
          </div>
          <div class="status">SNIPER ${rows.length}${board.window_open ? "" : " · window closed"}</div>
        </div>
        <div class="pb-grid">${rows.map(card).join("")}</div>`;
    }

    function renderSniperLiveBanner() {
      const el = document.getElementById("sniperLiveBanner");
      if (!el) return;
      const board = DATA.sniper_live || {};
      el.classList.add("active", "sniper-live");
      const money = (n) => {
        if (n == null || Number.isNaN(Number(n))) return "—";
        const v = Number(n);
        const body = "$" + Math.abs(v).toFixed(2);
        if (Math.abs(v) < 0.005) return "$0.00";
        return v > 0 ? ("+" + body) : ("−" + body);
      };
      const status = String(board.status || (board.enabled ? "armed" : "off")).toUpperCase();
      const rows = board.orders || [];
      const card = (row) => {
        const label = row.display_price_label || "";
        return `<div class="pulse-card sniper-live">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol || "—"}</div>
            <div class="pc-tag sniper-live">LIVE ${row.action || ""} ${row.status || ""}</div>
          </div>
          <div class="pc-meta">
            <div><span>Contract</span><br><strong>${row.contract || "—"}</strong></div>
            <div><span>Qty</span><br><strong>1</strong></div>
            <div><span>Premium</span><br><strong>${label || "—"}</strong></div>
          </div>
          <p class="pc-why">${row.reason || ""}</p>
        </div>`;
      };
      const grid = rows.length
        ? rows.slice(0, 6).map(card).join("")
        : `<div class="pulse-card sniper-live"><p class="pc-why">${board.note || "Sniper LIVE is off. Paper Sniper is unchanged."}</p></div>`;
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🎯 Sniper LIVE <em>real money · not paper</em></h2>
            <div class="pb-sub">${board.note || "1 contract per trade, max 3 a day, +25% / −40% / flat 10:30 CT. Separate from the paper Sniper tile."}</div>
          </div>
          <div class="status">LIVE ${status} · today ${money(board.realized_pnl)} realized${board.open_n ? " · open " + board.open_n + " " + money(board.unrealized_pnl) : ""} · ${board.entries_today || 0}/${board.daily_cap || 3}</div>
        </div>
        <div class="pb-grid">${grid}</div>`;
    }

    function afternoonMoney(value) {
      if (value == null || value === "" || Number.isNaN(Number(value))) return "—";
      const n = Number(value);
      const sign = n > 0 ? "+" : (n < 0 ? "−" : "");
      return sign + "$" + Math.abs(n).toFixed(Math.abs(n - Math.round(n)) < 0.005 ? 0 : 2);
    }
    function afternoonPct(value) {
      if (value == null || value === "" || Number.isNaN(Number(value))) return "—";
      const n = Number(value);
      const sign = n > 0 ? "+" : (n < 0 ? "−" : "");
      return sign + Math.abs(n).toFixed(1) + "%";
    }
    function renderAfternoonBanner() {
      const el = document.getElementById("afternoonBanner");
      if (!el) return;
      const board = DATA.afternoon_puts || {};
      const rows = (board.signals || []).slice(0, 2);
      el.classList.add("active", "afternoon");
      const now = chicagoMinutes();
      const open = 10 * 60;
      const close = 14 * 60 + 15;
      let phase = board.phase || "";
      if (!phase) {
        if (now < open) phase = "waiting";
        else if (!rows.length && now < close) phase = "scanning";
        else if (!rows.length) phase = "closed";
        else phase = rows.some(function (row) { return !row.closed; }) ? "triggered" : "closed";
      }
      const shadow = board.shadow || {};
      const shadowTot = shadow.totals || {};
      const shadowNoon = shadow.after_noon || {};
      const shadowLine = (shadow.active || shadowTot.entries)
        ? `<div class="pb-sub afternoon-shadow">Shadow log (not traded): sell all at +150% · ${shadowTot.entries || 0} entries, ${shadowTot.hit_150 || 0} hit +150%, shadow ${afternoonMoney(shadowTot.shadow_pnl_usd)} vs real ${afternoonMoney(shadowTot.real_pnl_usd)} · after 12:00 CT ${shadowNoon.entries || 0} (real ${afternoonMoney(shadowNoon.real_pnl_usd)})${shadow.active ? " · ends " + (shadow.ends_day || "") : " · stopped"}</div>`
        : "";
      const label = phase === "waiting" ? "Waiting — window opens 10:00 CT"
        : phase === "scanning" ? "Scanning SPY QQQ SPX — no trigger yet"
        : phase === "triggered" ? "Triggered"
        : (rows.length ? "Closed" : "No Afternoon Puts today");
      if (!rows.length) {
        el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🌅 Afternoon <em>Puts</em></h2>
            <div class="pb-sub">${board.note || "SPY and QQQ paper. SPX alert only. Flat 2:45 PM CT."}</div>
            ${shadowLine}
          </div>
          <div class="status">${label.toUpperCase()}</div>
        </div>
        <div class="pb-grid"><div class="pulse-card afternoon"><p class="pc-why">${label}</p></div></div>`;
        return;
      }
      const shadowCard = (row) => {
        const sh = ((shadow.today || {})[row.contract || row.occ || ""]) || null;
        if (!sh) return "";
        const out = sh.shadow_done
          ? (sh.shadow_exit_why || "closed") + " · " + afternoonMoney(sh.shadow_pnl_usd)
          : "watching" + (sh.max_bid != null ? " · high bid $" + fmt(sh.max_bid, 2) : "");
        return `<p class="pc-why">Shadow (not traded): sell all at Limit $${fmt(sh.shadow_target, 2)} (+150%) · ${out}${sh.after_noon ? " · after 12:00 CT" : ""}</p>`;
      };
      const card = (row) => {
        const view = tradedView(row);
        const state = row.closed ? "closed" : "triggered";
        const entryPx = row.fill_price != null ? row.fill_price : row.entry_premium;
        const exitPx = row.exit_fill != null ? row.exit_fill : row.exit_premium;
        const contracts = row.contracts || 1;
        let pct = row.option_pct;
        let dollars = row.pnl_usd;
        if (row.fill_price != null && row.exit_fill != null && Number(row.fill_price) > 0) {
          const entry = Number(row.fill_price);
          const exit = Number(row.exit_fill);
          pct = (exit - entry) / entry * 100;
          dollars = (exit - entry) * 100 * contracts;
        }
        return `<div class="pulse-card afternoon">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag afternoon">🌅 ${state.toUpperCase()}</div>
          </div>
          <div class="pc-meta">
            <div><span>Strike</span><br><strong>${view.strike}</strong>${view.status ? `<div class="why">${view.status}</div>` : ""}</div>
            <div><span>Signal</span><br><strong>${row.at_ct || "—"} CT</strong></div>
            <div><span>Bid / Ask</span><br><strong>${view.quote}</strong><div class="why">${view.order || (entryPx == null ? "—" : (row.order_status_label === "filled" ? ("Filled @ $" + fmt(entryPx, 2)) : ("$" + fmt(entryPx, 2))))}</div></div>
            <div><span>Exit</span><br><strong>${view.exitText || (exitPx == null ? "—" : ("Filled @ $" + fmt(exitPx, 2)))}</strong><div class="why">${afternoonPct(pct)} · ${afternoonMoney(dollars)} · ${contracts} contract${contracts === 1 ? "" : "s"}</div></div>
          </div>
          <p class="pc-why">${row.detail || ""} · <strong>${row.exit_plan || ""}</strong></p>
          ${shadowCard(row)}
        </div>`;
      };
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🌅 Afternoon <em>Puts</em></h2>
            <div class="pb-sub">${board.note || "SPY and QQQ paper. SPX alert only. Flat 2:45 PM CT."}</div>
            ${shadowLine}
          </div>
          <div class="status">${label.toUpperCase()} ${rows.length}</div>
        </div>
        <div class="pb-grid">${rows.map(card).join("")}</div>`;
    }

    function renderLunchBanner() {
      const el = document.getElementById("lunchBanner");
      if (!el) return;
      const board = DATA.lunch_credit || {};
      const rows = (board.signals || []).slice(0, 2);
      el.classList.add("active", "lunch");
      const now = chicagoMinutes();
      const open = 10 * 60;
      const noon = 12 * 60;
      const close = 14 * 60 + 15;
      let phase = board.phase || "";
      if (!phase) {
        if (now < open) phase = "waiting";
        else if (now < noon) phase = "tracking";
        else if (!rows.length && now < close) phase = "scanning";
        else if (!rows.length) phase = "closed";
        else phase = rows.some(function (row) { return !row.closed; }) ? "triggered" : "closed";
      }
      const label = phase === "waiting" ? "Waiting — range opens 10:00 CT"
        : phase === "tracking" ? "Tracking the 10:00–12:00 CT range high"
        : phase === "scanning" ? "Scanning SPY QQQ SPX — no break yet"
        : phase === "triggered" ? "Triggered"
        : (rows.length ? "Closed" : "No Lunch-Break Credit today");
      const gexSyms = ((DATA.gex_regime || {}).symbols) || {};
      const gexTxt = ["SPY", "QQQ"].map(function (sym) {
        const r = (gexSyms[sym] || {}).regime || "unknown";
        return sym + " " + (r === "positive" ? "+GEX (positive)" : r === "negative" ? "−GEX (negative)" : "GEX unknown");
      }).join(" · ");
      const shadow = board.gex_shadow || {};
      const gexLine = `<div class="pb-sub lunch-gex">Prior-day GEX ±2%: ${gexTxt} · shadow log (not traded): −GEX days a spread $2 further out, +GEX days the desk spread${shadow.closed ? " · 30d shadow " + shadow.closed + " closed, $" + fmt(shadow.shadow_pnl_usd, 0) : ""}</div>`;
      const leg = (row) => {
        const sell = row.short_strike == null ? "—" : row.short_strike;
        const buy = row.long_strike == null ? "—" : row.long_strike;
        return "SELL " + sell + "P / BUY " + buy + "P";
      };
      const quote = (side) => {
        if (!side) return "Bid — / Ask —";
        const bid = side.bid == null ? "—" : ("$" + fmt(side.bid, 2));
        const ask = side.ask == null ? "—" : ("$" + fmt(side.ask, 2));
        return "Bid " + bid + " / Ask " + ask;
      };
      if (!rows.length) {
        el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🌤️ Lunch-Break <em>Credit</em></h2>
            <div class="pb-sub">${board.note || "SPY and QQQ paper. SPX alert only. Flat 2:45 PM CT."}</div>
            ${gexLine}
          </div>
          <div class="status">${label.toUpperCase()}</div>
        </div>
        <div class="pb-grid"><div class="pulse-card lunch"><p class="pc-why">${label}</p></div></div>`;
        return;
      }
      const card = (row) => {
        const state = row.closed ? "closed" : "triggered";
        const credit = row.fill_price != null ? row.fill_price : row.credit;
        const order = row.order_status_label === "filled" && credit != null
          ? ("Filled @ $" + fmt(credit, 2))
          : (row.limit_price != null ? ("Limit $" + fmt(row.limit_price, 2) + " (working)") : "—");
        const risk = row.max_risk_usd == null ? "—" : ("$" + fmt(row.max_risk_usd, 2));
        return `<div class="pulse-card lunch">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag lunch">🌤️ ${state.toUpperCase()}</div>
          </div>
          <div class="pc-meta">
            <div><span>Spread</span><br><strong>${leg(row)}</strong></div>
            <div><span>Signal</span><br><strong>${row.at_ct || "—"} CT</strong></div>
            <div><span>Short</span><br><strong>${quote(row.short)}</strong></div>
            <div><span>Long</span><br><strong>${quote(row.long)}</strong><div class="why">${order} · max risk ${risk}</div></div>
          </div>
          <p class="pc-why">${row.detail || ""} · <strong>${row.exit_plan || ""}</strong></p>
        </div>`;
      };
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🌤️ Lunch-Break <em>Credit</em></h2>
            <div class="pb-sub">${board.note || "SPY and QQQ paper. SPX alert only. Flat 2:45 PM CT."}</div>
            ${gexLine}
          </div>
          <div class="status">${label.toUpperCase()} ${rows.length}</div>
        </div>
        <div class="pb-grid">${rows.map(card).join("")}</div>`;
    }

    function renderExpectedMove() {
      const el = document.getElementById("expectedMoveBanner");
      if (!el) return;
      const board = DATA.expected_move || {};
      el.classList.add("active", "expected");
      const symbols = board.symbols || [];
      const vix = board.vix;
      const pct = board.pct;
      const head = (vix == null || pct == null)
        ? "Prints around 8:15–8:25 CT, before the 8:30 CT open"
        : ("VIX " + Number(vix).toFixed(1) + " → ±" + Number(pct).toFixed(1) + "%");
      const money = (symbol, points) => {
        if (points == null || Number.isNaN(Number(points))) return "—";
        const n = Number(points);
        if (symbol === "SPX") return "±" + Math.round(n).toLocaleString("en-US") + " pts";
        return "±$" + n.toFixed(1);
      };
      const band = (row) => {
        if (row.low == null || row.high == null) return "";
        const digits = row.symbol === "SPX" ? 0 : 2;
        const fmt = (n) => Number(n).toLocaleString("en-US", {minimumFractionDigits: digits, maximumFractionDigits: digits});
        return " (" + fmt(row.low) + "–" + fmt(row.high) + ")";
      };
      const used = (row) => {
        if (row.move_used_pct == null) return "—";
        return Math.round(Number(row.move_used_pct)) + "% used";
      };
      const cards = symbols.length ? symbols.map((row) => {
        const hot = row.move_used_pct != null && Number(row.move_used_pct) >= 100;
        const range = row.range_used_pct == null ? "high–low —" : ("high–low " + Math.round(Number(row.range_used_pct)) + "% of EM");
        return `<div class="pulse-card expected">
          <div class="pc-top">
            <div class="pc-sym">${row.symbol}</div>
            <div class="pc-tag expected">${hot ? "FULL MOVE" : "1σ"}</div>
          </div>
          <div class="pc-meta">
            <div><span>Expected</span><br><strong>${money(row.symbol, row.display_points != null ? row.display_points : row.points)}${band(row)}</strong></div>
            <div><span>Used</span><br><strong>${used(row)}</strong><div class="why">${range}</div></div>
          </div>
        </div>`;
      }).join("") : `<div class="pulse-card expected"><p class="pc-why">${board.note || "Expected move prints around 8:15 CT."}</p></div>`;
      const extras = [];
      if (board.vix1d != null && board.vix1d_pct != null) extras.push("VIX1D " + Number(board.vix1d).toFixed(1) + " → ±" + Number(board.vix1d_pct).toFixed(1) + "%");
      const straddles = board.straddle || {};
      ["SPY", "QQQ"].forEach((symbol) => {
        const row = straddles[symbol];
        if (row && row.pct != null) extras.push(symbol + " straddle ±" + Number(row.pct).toFixed(1) + "%");
      });
      const status = !board.ok ? "WAITING" : (board.frozen ? "LOCKED" : "PREMARKET");
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🧭 Expected <em>Move</em></h2>
            <div class="pb-sub">${head}${extras.length ? " · " + extras.join(" · ") : ""}</div>
          </div>
          <div class="status">${status}</div>
        </div>
        <div class="pb-grid">${cards}</div>`;
    }

    function renderConfluence() {
      const el = document.getElementById("confluenceBanner");
      if (!el) return;
      const board = DATA.confluence || {};
      el.classList.add("active", "expected");
      const events = (board.events || []).slice().sort((a, b) => (b.score - a.score) || String(a.first_at).localeCompare(String(b.first_at)));
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const money = (n) => n == null ? "—" : ((Number(n) >= 0 ? "+$" : "−$") + Math.abs(Number(n)).toFixed(2));
      const rows = events.map((ev) => {
        const p = ev.paper || {};
        const legs = (ev.setups || []).map((l) => esc(l.setup) + " " + esc(l.at_ct)).join(" + ");
        return `<tr><td><strong>${esc(ev.badge)}</strong></td><td>${esc(ev.symbol)}</td><td>${esc(String(ev.direction || "").toUpperCase())}</td>
          <td>${legs}</td><td>${esc(ev.first_ct)}–${esc(ev.last_ct)}</td><td>${esc(p.contract || ev.contract || "—")}</td>
          <td>${esc(p.quote_label || "—")}</td><td>${esc(p.price_label || "—")} · ${esc(p.status || "—")}</td>
          <td>${money(p.realized_pnl_usd)}</td><td>${ev.em_used_pct == null ? "—" : Math.round(ev.em_used_pct) + "%"}</td></tr>`;
      }).join("");
      const body = events.length
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Score</th><th>Symbol</th><th>Dir</th><th>Setups (CT)</th><th>Window</th><th>Contract</th><th>Bid/Ask</th><th>Paper</th><th>P&amp;L</th><th>EM used</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">${esc(board.note || "No two desks have agreed on a symbol yet today.")}</p></div>`;
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">⚡ <em>Confluence</em></h2>
            <div class="pb-sub">2+ desks, same symbol and direction, within 15 min · display only</div>
          </div>
          <div class="status">${board.ok === false ? "UNAVAILABLE" : (events.length + " EVENTS")}</div>
        </div>
        ${body}`;
    }

    function renderRipV2Shadow() {
      const el = document.getElementById("ripV2ShadowBanner");
      if (!el) return;
      const board = DATA.rip_v2_shadow || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const money = (n) => n == null ? "—" : ((Number(n) >= 0 ? "+$" : "−$") + Math.abs(Number(n)).toFixed(0));
      const pct = (n) => n == null ? "—" : ((Number(n) >= 0 ? "+" : "") + Number(n).toFixed(1) + "%");
      const st = board.stats || {};
      const side = (name, s) => {
        s = s || {};
        const pf = s.profit_factor == null ? "—" : Number(s.profit_factor).toFixed(2);
        const win = s.win_rate_pct == null ? "—" : Math.round(s.win_rate_pct) + "%";
        return `<tr><td><strong>${esc(name)}</strong></td><td>${s.n || 0}</td><td>${win}</td><td>${pct(s.avg_pct)}</td><td>${money(s.pnl_usd)}</td><td>${pf}</td></tr>`;
      };
      const statsTable = `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Since ${esc(board.start_day || "—")}</th><th>Trades</th><th>Win</th><th>Avg</th><th>$ / 1 contract</th><th>Profit factor</th></tr></thead><tbody>${side("Current RIP (paper fills)", st.current)}${side("RIP-v2 (shadow)", st.v2)}</tbody></table></div>`;
      const rows = (board.today || []).map((r) => {
        const v2 = r.status === "no_trade"
          ? `no v2 trade · ${esc(r.reason || "")}`
          : `${esc(r.contract || "—")} · ${esc(r.entry_label || "—")}${r.moneyness_pct == null ? "" : " · " + Math.abs(Number(r.moneyness_pct)).toFixed(1) + (Number(r.moneyness_pct) < 0 ? "% ITM" : "% OTM")}`;
        const out = r.status === "closed"
          ? `${esc(r.exit_reason || "closed")} · ${esc(r.exit_label || "—")} · ${pct(r.pnl_pct)}`
          : (r.status === "open" ? `open · ${esc(r.last_mark_label || "no mark yet")} · ${pct(r.gain_pct)}` : "—");
        return `<tr><td>${esc(r.signaled_ct || "—")}</td><td>${esc(r.symbol)}</td><td>${esc(r.live_contract || "—")} · ${esc(r.live_ask_label || "—")}</td><td>${v2}</td><td>${out}</td></tr>`;
      }).join("");
      const today = rows
        ? `<div style="overflow-x:auto;margin-top:.4rem"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Signal (CT)</th><th>Symbol</th><th>Live RIP contract</th><th>v2 pick</th><th>v2 result</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">No RIP signals logged today.</p></div>`;
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🧪 RIP-v2 <em>Shadow</em></h2>
            <div class="pb-sub">shadow · not traded · ATM to ≤1% OTM · +50% / −35% · trail half of peak · flat 2:45 PM CT</div>
          </div>
          <div class="status">${board.ok === false ? "UNAVAILABLE" : "SHADOW · NOT TRADED"}</div>
        </div>
        ${board.ok === false ? `<div class="pulse-card expected"><p class="pc-why">${esc(board.note || "RIP-v2 shadow unavailable.")}</p></div>` : statsTable + today}`;
    }

    function renderBiotechWatch() {
      const el = document.getElementById("biotechWatchBanner");
      if (!el) return;
      const board = DATA.biotech_watch || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const safeUrl = (u) => /^https?:\/\//i.test(String(u || "")) ? esc(u) : "";
      const rows = (board.events || []).slice(0, 15).map((e) => {
        const link = safeUrl(e.url);
        const text = e.headline || e.label || "";
        const head = link ? `<a href="${link}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : esc(text);
        const dil = e.dilution || {};
        const dilTxt = (dil.status === "warn" ? "⚠️ " : "") + esc(dil.detail || "unknown");
        const status = e.sent ? "sent" : esc(e.why_not_sent || "logged");
        return `<tr><td>${esc(e.published_ct || e.seen_ct || "—")}</td><td><strong>${esc(e.ticker)}</strong></td><td>${esc(e.label)}</td><td>${esc(e.catalyst_date || "—")}</td><td>${head}</td><td>${esc(e.move_label || "—")}</td><td>${dilTxt}</td><td>${status}</td></tr>`;
      }).join("");
      const table = rows
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Time</th><th>Ticker</th><th>Catalyst</th><th>Date</th><th>Headline</th><th>Move</th><th>Dilution</th><th>Alert</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">No biotech catalysts or volume spikes yet today.</p></div>`;
      const upcoming = (board.upcoming || []).slice(0, 12).map((u) => `<div class="pc-why"><strong>${esc(u.ticker)}</strong>: ${esc(u.label)} — expected ${esc(u.date)}</div>`).join("");
      const upcomingBox = upcoming ? `<div class="pulse-card expected" style="margin-top:.4rem"><p class="pc-why"><strong>Upcoming catalysts (calendar, alert only):</strong></p>${upcoming}</div>` : "";
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🧬 Biotech Catalyst Watch <em>· alert only</em></h2>
            <div class="pb-sub">trial readouts · FDA approval / CRL · PDUFA · AdCom · ${esc(board.spike_rule || "volume spikes")} · never places orders</div>
          </div>
          <div class="status">${board.ok === false ? "UNAVAILABLE" : ((board.n_events || 0) + " TODAY · " + (board.sent_today || 0) + " SENT")}</div>
        </div>
        ${board.ok === false ? `<div class="pulse-card expected"><p class="pc-why">${esc(board.note || "Biotech watch unavailable.")}</p></div>` : table + upcomingBox + `<div class="pulse-card expected" style="margin-top:.4rem"><p class="pc-why">${esc(board.note || "")}</p></div>`}`;
    }

    function retestEsc(v) {
      return String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
    }
    function retestYes(v) { return v ? "yes" : "no"; }
    function retestNum(v, d) {
      if (v == null || v === "" || Number.isNaN(Number(v))) return "—";
      return Number(v).toFixed(d == null ? 2 : d);
    }
    function retestTier(board) {
      const latest = (board && board.latest) || {};
      if (board && board.tier_label) return board.tier_label;
      const n = Number(latest.tier || 0);
      if (n >= 2) return "Tier 2 Go Big";
      if (n === 1) return "Tier 1 Standard";
      return "No signal";
    }
    function retestSize(board) {
      const latest = (board && board.latest) || {};
      if (board && board.size_label) return board.size_label;
      if (latest.size_label) return latest.size_label;
      const cap = Number(latest.size_cap || 0.015);
      const pct = cap >= 0.029 ? "3.0%" : "1.5%";
      return latest.below_ema200 ? pct + " · SPY < 200EMA: use 1.5%" : pct;
    }
    function retestHistoryTable(rows) {
      const body = (rows || []).slice(0, 20).map((r) => {
        const setup = [r.DB ? "DB" : "", r.F2 ? "F2" : "", r.F12 && !r.DB && !r.F2 ? "F12 log" : ""].filter(Boolean).join("+") || "—";
        const status = r.alert ? "alert" : (r.cooldown ? "cooldown" : (r.log_only ? "log only" : "no signal"));
        return `<tr><td>${retestEsc(r.date || "—")}</td><td>${retestEsc(setup)}</td><td>${retestEsc(r.tier_label || retestTier({latest:r}))}</td><td>${retestNum(r.close)}</td><td>${retestNum(r.vix)}</td><td>${retestYes(r.JupBenefic)}</td><td>${retestYes(r.StrongBull)}</td><td>${retestEsc(r.size_label || "—")}</td><td>${retestEsc(status)}${r.dry_run ? " · dry-run" : ""}</td></tr>`;
      }).join("");
      return body
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Date</th><th>Setup</th><th>Tier</th><th>SPY</th><th>VIX</th><th>JupBenefic</th><th>StrongBull</th><th>Size</th><th>Status</th></tr></thead><tbody>${body}</tbody></table></div>`
        : `<div class="empty">No retest scans logged yet.</div>`;
    }
    function renderRetestAstro() {
      const board = DATA.retest_astro || {};
      const latest = board.latest || {};
      const banner = document.getElementById("retestAstroBanner");
      if (banner) {
        banner.classList.add("active", "retest-astro");
        const status = board.ok === false ? "UNAVAILABLE" : (latest.alert ? retestTier(board).toUpperCase() : "ALERT ONLY · NO SIGNAL");
        banner.innerHTML = `
          <div class="pb-head">
            <div>
              <h2 class="pb-title">🔁 Retest + Astro <em>· alert only</em></h2>
              <div class="pb-sub">weekdays 2:45 PM CT Telegram · SPY DB / F2 retest · never places orders</div>
            </div>
            <div class="status">${retestEsc(status)}</div>
          </div>
          <div class="pulse-card"><p class="pc-why">${latest.date ? `Last ${retestEsc(latest.date)} · SPY ${retestNum(latest.close)} · VIX ${retestNum(latest.vix)} · ${retestEsc(retestTier(board))} · size ${retestEsc(retestSize(board))}` : "Waiting for the next 2:45 PM CT scan."} Open the <strong>Retest + Astro</strong> tab for the full card.</p></div>`;
      }
      const metrics = document.getElementById("retestAstroMetrics");
      if (metrics) {
        const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
        metrics.innerHTML = [
          m("Mode", "Alert-Only"),
          m("Schedule", "2:45 PM CT"),
          m("Tier", retestEsc(retestTier(board)), latest.tier >= 2 ? "up" : ""),
          m("SPY", retestNum(latest.close)),
          m("VIX", retestNum(latest.vix)),
          m("Size cap", retestEsc(retestSize(board))),
        ].join("");
      }
      const latestEl = document.getElementById("retestAstroLatestBody");
      if (latestEl) {
        if (!latest.date) {
          latestEl.innerHTML = `<div class="empty">Waiting for the next 2:45 PM CT scan. This card is alert-only and never places an order.</div>`;
        } else {
          const db = latest.DB ? "triggered" : "not armed";
          const f2 = latest.F2 ? "triggered" : "not armed";
          const jb = latest.JupBenefic ? `yes${latest.jb_desc ? ": " + retestEsc(latest.jb_desc) : ""}` : "no";
          const sb = latest.StrongBull ? `yes (T+1 ${retestNum(latest.s1)} / T+2 ${retestNum(latest.s2)})` : `no (T+1 ${retestNum(latest.s1)} / T+2 ${retestNum(latest.s2)})`;
          latestEl.innerHTML = `
            <div class="retest-astro-card">
              <p><strong>${retestEsc(latest.date)}</strong> · ${retestEsc(retestTier(board))} · ${latest.alert ? "Telegram alert" : (latest.cooldown ? "cooldown" : "no alert")} · provisional 2:45 PM CT</p>
              <p>SPY ${retestNum(latest.close)} (${latest.chg_pct == null ? "—" : ((Number(latest.chg_pct)>=0?"+":"") + Number(latest.chg_pct).toFixed(2) + "%")}) · VIX ${retestNum(latest.vix)}</p>
              <p>DB retest ${db} · F2 retest ${f2}${latest.setup ? " · " + retestEsc(latest.setup) : ""}</p>
              <p>Retest low L ${retestNum(latest.L)} · invalidation: SPY close &lt; ${retestNum(latest.stop)}</p>
              <p>AstroBoost ${retestYes(latest.AstroBoost)} · JupBenefic ${jb} · StrongBull ${sb}</p>
              <p>Size cap ${retestEsc(retestSize(board))} of strategy bankroll in premium</p>
              <p>Exit plan: ${retestEsc(board.exit_plan || latest.exit_plan || "house-money runner — sell ~75% at +100%, let ~25% ride")}</p>
              <p>${retestEsc(board.note || "Alert only. Never places orders.")}</p>
            </div>`;
        }
      }
      const hist = document.getElementById("retestAstroHistory");
      if (hist) hist.innerHTML = retestHistoryTable(board.history || []);
    }
    async function runRetestAstroCheck() {
      const note = document.getElementById("retestAstroCheckNote");
      if (window.SIGNAL_DESK_STATIC) {
        if (note) { note.style.display = "inline"; note.textContent = "Dry-run check needs a live Flask host. Pages shows the last published snapshot."; }
        return;
      }
      if (note) { note.style.display = "inline"; note.textContent = "Running dry-run check…"; }
      try {
        const res = await fetch("/api/retest_astro/check");
        if (!res.ok) throw new Error("HTTP " + res.status);
        DATA.retest_astro = await res.json();
        renderRetestAstro();
        if (note) note.textContent = (DATA.retest_astro.check && DATA.retest_astro.check.ok === false)
          ? ("Check unavailable: " + (DATA.retest_astro.check.error || "error"))
          : "Dry-run check complete · Telegram not sent · no order placed";
      } catch (err) {
        if (note) note.textContent = "Dry-run check failed: " + err;
      }
    }

    function trapEsc(v) {
      return String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
    }
    function trapNum(v) {
      const n = Number(v);
      return Number.isFinite(n) ? n.toFixed(2) : "—";
    }
    function trapEqhTable(rows) {
      const ranked = (rows || []).slice().sort((a, b) => Number(b.untaken) - Number(a.untaken) || Number(b.significance || 0) - Number(a.significance || 0));
      const body = ranked.slice(0, 12).map((r) => {
        const touches = (r.touch_times || []).join(", ");
        const state = r.untaken ? "untaken" : "taken";
        return `<tr><td>${trapNum(r.level)}</td><td>${trapEsc(r.touches || "—")}</td><td>${trapEsc(touches || "—")}</td><td>${trapNum(r.distance)}</td><td>${trapEsc(state)}${r.in_reach ? " · in reach" : ""}</td></tr>`;
      }).join("");
      return body
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>EQH</th><th>Touches</th><th>Times (CT)</th><th>Distance</th><th>Status</th></tr></thead><tbody>${body}</tbody></table></div>`
        : `<div class="empty">No equal-highs mapped yet.</div>`;
    }
    function trapAlertTable(rows) {
      const body = (rows || []).slice(0, 20).map((r) => {
        const outcome = (r.outcome && r.outcome.status) || r.status || "—";
        return `<tr><td>${trapEsc(r.time_ct || r.ct || "—")}</td><td>${trapEsc(r.kind || "—")}</td><td>${trapNum(r.entry)}</td><td>${trapNum(r.target)}</td><td>${trapNum(r.stop)}</td><td>${trapEsc(outcome)}</td><td>${r.dry_run ? "dry-run" : "alert"}</td></tr>`;
      }).join("");
      return body
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>CT</th><th>Kind</th><th>Entry</th><th>Target</th><th>Stop</th><th>Outcome</th><th>Log</th></tr></thead><tbody>${body}</tbody></table></div>`
        : `<div class="empty">No SPX Trap + EQH alerts logged yet.</div>`;
    }
    function renderSpxTrapEqh() {
      const board = DATA.spx_trap_eqh || {};
      const latest = board.latest || {};
      const trap = latest.trap || {};
      const banner = document.getElementById("spxTrapEqhBanner");
      if (banner) {
        banner.classList.add("active", "spx-trap-eqh");
        const status = board.ok === false ? "UNAVAILABLE" : String(latest.status || "ALERT ONLY").toUpperCase();
        banner.innerHTML = `
          <div class="pb-head">
            <div>
              <h2 class="pb-title">SPX Trap + EQH <em>· ALERT-ONLY</em></h2>
              <div class="pb-sub">intraday Telegram · failed breakdown + untaken equal highs · never places orders</div>
            </div>
            <div class="status">${trapEsc(status)}</div>
          </div>
          <div class="pulse-card"><p class="pc-why">${latest.date ? `SPX ${trapNum(latest.price)} · trap ${trap.detected ? "detected" : "not detected"} · EQH ${trapNum((latest.target_eqh || {}).level)} · entry ${trapNum(latest.entry)}` : "Waiting for the next regular-hours scan."} Open the <strong>SPX Trap + EQH</strong> tab for the full card. ALERT-ONLY / research.</p></div>`;
      }
      const metrics = document.getElementById("spxTrapEqhMetrics");
      if (metrics) {
        const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
        metrics.innerHTML = [
          m("Mode", "Alert-Only"),
          m("SPX", trapNum(latest.price)),
          m("Trap", trap.detected ? "Detected" : "None"),
          m("EQH target", trapNum((latest.target_eqh || {}).level)),
          m("Entry", trapNum(latest.entry)),
          m("Status", trapEsc(latest.status || "watching")),
        ].join("");
      }
      const latestEl = document.getElementById("spxTrapEqhLatestBody");
      if (latestEl) {
        if (!latest.date) {
          latestEl.innerHTML = `<div class="empty">Waiting for the next regular-hours scan. This card is alert-only and never places an order.</div>`;
        } else {
          const hl = latest.first_higher_low || {};
          const hls = (latest.higher_lows || []).map((x) => `${trapNum(x.price)} at ${trapEsc(x.time)}`).join(" · ") || "none yet";
          const hhs = (latest.higher_highs || []).map((x) => `${trapNum(x.price)} at ${trapEsc(x.time)}`).join(" · ") || "none yet";
          const outcome = latest.outcome || {};
          const contract = latest.contract || {};
          latestEl.innerHTML = `
            <div class="spx-trap-eqh-card">
              <p><strong>${trapEsc(latest.date)}</strong> · ${trapEsc(latest.status || "watching")} · ${trapEsc(latest.asof_time || "")} · source ${trapEsc(latest.source || "—")}</p>
              <p>Support/trap: ${trap.detected ? `support ${trapEsc(trap.support_label)} · low ${trapNum(trap.trap_low)} at ${trapEsc(trap.trap_time)} · 5m reclaim ${trapNum(trap.reclaim_close)} at ${trapEsc(trap.reclaim_time)}` : "no failed breakdown yet"}</p>
              <p>Higher lows (minor confluence): ${trapEsc(hls)}</p>
              <p>Higher highs (minor confluence): ${trapEsc(hhs)}</p>
              <p>First higher low: ${hl.price != null ? `${trapNum(hl.price)} at ${trapEsc(hl.time)}${hl.confirmed_time ? " · confirmed " + trapEsc(hl.confirmed_time) + " close " + trapNum(hl.confirm_close) : ""}` : "not confirmed"}</p>
              <p>Entry ${trapNum(latest.entry)} · target ${trapNum(latest.target)} · stop ${trapNum(latest.stop)} · trap invalidation ${trapNum(latest.stop_trap)} · time exit ${trapEsc(latest.time_exit_min || 60)}m</p>
              <p>Outcome: ${trapEsc(outcome.status || "—")}${outcome.exit_time ? " at " + trapEsc(outcome.exit_time) : ""}${outcome.exit_price != null ? " · px " + trapNum(outcome.exit_price) : ""}</p>
              <p>Suggested: ${trapEsc(contract.label || "SPXW 0DTE call near the EQH or ~10 pts OTM")} · no order</p>
              <p>${trapEsc(board.backtest_note || latest.backtest_note || "")}</p>
              <p>${trapEsc(board.poc_note || latest.poc_note || "Session POC is not an entry trigger.")}</p>
              <p>${trapEsc(board.note || "ALERT-ONLY / research. Never places orders.")}</p>
            </div>`;
        }
      }
      const levels = document.getElementById("spxTrapEqhLevels");
      if (levels) levels.innerHTML = trapEqhTable(latest.eqh_clusters || latest.untaken_eqh || []);
      const hist = document.getElementById("spxTrapEqhHistory");
      if (hist) hist.innerHTML = trapAlertTable((board.today_alerts && board.today_alerts.length) ? board.today_alerts : (board.history || []));
    }
    function gradedEsc(v) {
      return String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
    }
    function gradedNum(v) {
      const n = Number(v);
      return Number.isFinite(n) ? n.toFixed(2) : "—";
    }
    function gradedCardHtml(card) {
      if (!card) return "";
      return `<div class="graded-path-card">
        <p><strong>Path ${gradedEsc(card.path)} / Grade ${gradedEsc(card.grade)}</strong> · ${gradedEsc(card.symbol)} ${gradedEsc(card.side === "P" ? "PUT" : "CALL")} · ${gradedEsc(card.time_ct)} CT · spot ${gradedNum(card.spot)}</p>
        <p>${gradedEsc(card.main_label)} · $${gradedNum(card.main_mid)}</p>
        <p>Far in-band: ${gradedEsc(card.far_label)} · $${gradedNum(card.far_mid)}</p>
        <p>Target 🎯 ${gradedNum(card.target_1)} · Target 🎯 ${gradedNum(card.target_2)}</p>
        <p>❌ ${gradedEsc(card.invalidation_rule)}</p>
        <p>VWAP ${gradedNum(card.vwap)} · EMA ${gradedNum(card.ema_fast)}/${gradedNum(card.ema_slow)} · RSI ${card.rsi == null ? "—" : gradedNum(card.rsi)}</p>
        <p>Paper trade · not advice · ALERT-ONLY · pricing ${gradedEsc(card.pricing || "black_scholes_model")}</p>
      </div>`;
    }
    function gradedTable(rows, cols) {
      const body = (rows || []).slice(0, 20).map((r) => `<tr>${cols.map((c) => `<td>${gradedEsc(r[c] == null ? "—" : r[c])}</td>`).join("")}</tr>`).join("");
      return body
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr>${cols.map((c) => `<th>${gradedEsc(c)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div>`
        : `<div class="empty">No rows yet.</div>`;
    }
    function renderGradedPath() {
      const board = DATA.graded_path || {};
      const latest = board.latest || {};
      const cards = latest.cards || [];
      const challenge = board.challenge || latest.challenge || {};
      const ledger = board.ledger || latest.ledger || {};
      const backtest = board.backtest || latest.backtest || {};
      const banner = document.getElementById("gradedPathBanner");
      if (banner) {
        banner.classList.add("active", "graded-path");
        const top = cards[0];
        banner.innerHTML = `
          <div class="pb-head">
            <div>
              <h2 class="pb-title">Graded Path <em>· ALERT-ONLY / paper</em></h2>
              <div class="pb-sub">SPX · SPY · QQQ · calls and puts · never places live orders</div>
            </div>
            <div class="status">${gradedEsc((top && top.grade) || "WATCHING")}</div>
          </div>
          <div class="pulse-card"><p class="pc-why">${top ? `${gradedEsc(top.symbol)} Path ${gradedEsc(top.path)} / Grade ${gradedEsc(top.grade)} · ${gradedEsc(top.main_label)}` : "Waiting for a graded 5-minute setup."} ${gradedEsc(backtest.verdict || "No demonstrated edge. Alert-only / paper.")}</p></div>`;
      }
      const verdict = document.getElementById("gradedPathVerdict");
      if (verdict) verdict.textContent = backtest.note || backtest.verdict || "Backtest verdict unavailable. Alert-only / paper.";
      const metrics = document.getElementById("gradedPathMetrics");
      if (metrics) {
        const five = ((backtest.five_minute || {}).with_profit_lock) || {};
        const m = (k,v) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`;
        metrics.innerHTML = [
          m("Mode", "Alert-Only / paper"),
          m("Cards", String(cards.length)),
          m("Challenge", "$" + gradedNum(challenge.equity || 1000)),
          m("5m trades", five.n == null ? "—" : String(five.n)),
          m("Win rate", five.win_rate == null ? "—" : five.win_rate + "%"),
          m("Expectancy", five.expectancy_usd == null ? "—" : "$" + five.expectancy_usd),
        ].join("");
      }
      const latestEl = document.getElementById("gradedPathLatestBody");
      if (latestEl) {
        latestEl.innerHTML = cards.length
          ? cards.map(gradedCardHtml).join("")
          : `<div class="empty">No graded card yet. Chop filter and closed 5-minute bars still apply. ALERT-ONLY / paper.</div>`;
      }
      const chalEl = document.getElementById("gradedPathChallenge");
      if (chalEl) {
        const open = challenge.open;
        chalEl.innerHTML = `<p>Equity $${gradedNum(challenge.equity || 1000)} from $${gradedNum(challenge.start || 1000)} paper.</p>`
          + (open ? `<p>Open: ${gradedEsc(open.label)} @ $${gradedNum(open.entry_fill)} · mark $${gradedNum(open.mark)} · ${gradedEsc(open.status)}</p>` : `<p>No open challenge slot.</p>`)
          + gradedTable(challenge.closed || [], ["date","symbol","grade","label","entry_fill","exit_fill","pnl_usd","status"]);
      }
      const ledEl = document.getElementById("gradedPathLedger");
      if (ledEl) {
        const rows = [...(ledger.open || []), ...(ledger.closed || [])];
        ledEl.innerHTML = gradedTable(rows, ["date","symbol","grade","path","side","main_label","entry_fill","mark","status","pnl_usd"]);
      }
    }
    async function runGradedPathCheck() {
      const note = document.getElementById("gradedPathCheckNote");
      if (window.SIGNAL_DESK_STATIC) {
        if (note) { note.style.display = "inline"; note.textContent = "Dry-run check needs a live Flask host. Pages shows the last published snapshot."; }
        return;
      }
      if (note) { note.style.display = "inline"; note.textContent = "Running dry-run check…"; }
      try {
        const res = await fetch("/api/graded_path/check");
        if (!res.ok) throw new Error("HTTP " + res.status);
        DATA.graded_path = await res.json();
        renderGradedPath();
        if (note) note.textContent = (DATA.graded_path.check && DATA.graded_path.check.ok === false)
          ? ("Check unavailable: " + (DATA.graded_path.check.error || "error"))
          : "Dry-run check complete · Telegram not sent · no live order placed";
      } catch (err) {
        if (note) note.textContent = "Dry-run check failed: " + err;
      }
    }

    async function runSpxTrapEqhCheck() {
      const note = document.getElementById("spxTrapEqhCheckNote");
      if (window.SIGNAL_DESK_STATIC) {
        if (note) { note.style.display = "inline"; note.textContent = "Dry-run check needs a live Flask host. Pages shows the last published snapshot."; }
        return;
      }
      if (note) { note.style.display = "inline"; note.textContent = "Running dry-run check…"; }
      try {
        const res = await fetch("/api/spx_trap_eqh/check");
        if (!res.ok) throw new Error("HTTP " + res.status);
        DATA.spx_trap_eqh = await res.json();
        renderSpxTrapEqh();
        if (note) note.textContent = (DATA.spx_trap_eqh.check && DATA.spx_trap_eqh.check.ok === false)
          ? ("Check unavailable: " + (DATA.spx_trap_eqh.check.error || "error"))
          : "Dry-run check complete · Telegram not sent · no order placed";
      } catch (err) {
        if (note) note.textContent = "Dry-run check failed: " + err;
      }
    }

    function renderSpcxCatalyst() {
      const el = document.getElementById("spcxCatalystBanner");
      if (!el) return;
      const board = DATA.spcx_catalyst || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const flag = (e) => {
        const bits = [];
        if (e.estimated) bits.push("ESTIMATED");
        if (e.target) bits.push("TARGET");
        return bits.length ? " · " + bits.join(" · ") : "";
      };
      const rows = (board.events || []).map((e) => {
        const supply = e.supply_line ? esc(e.supply_line) : "—";
        const when = esc(e.when_label || "—") + flag(e);
        const resolved = e.when_text && e.when_text !== e.when_label ? `<div class="pc-why">${esc(e.when_text)}</div>` : "";
        return `<tr><td>${when}${resolved}</td><td><strong>${esc(e.title)}</strong><div class="pc-why">${esc(e.detail || "")}</div></td><td>${esc(e.pressure || "—")}</td><td>${esc(e.risk || "—")}</td><td>${supply}</td><td>${esc(e.next_reminder || "—")}</td></tr>`;
      }).join("");
      const table = rows
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Date / window</th><th>Event</th><th>Pressure</th><th>Risk</th><th>Supply</th><th>Reminder (CT)</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">No SPCX catalysts in config.</p></div>`;
      const recent = (board.recent || []).slice(0, 4).map((r) => `${esc(r.title || r.id || "reminder")} · ${esc(r.kind || "")} · ${r.sent ? "sent" : esc(r.why_not_sent || "not sent")}`).join(" · ");
      const recentLine = recent ? `<p class="pc-why">Recent reminders: ${recent}</p>` : "";
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">${esc(board.symbol || "SPCX")} / ${esc(board.company || "SpaceX")} <em>· catalyst timeline · alert only</em></h2>
            <div class="pb-sub">${esc(board.context_line || "")}${board.legend ? " · " + esc(board.legend) : ""} · morning reminder ${esc(board.morning_ct || "6:30 AM CT")} · ${esc(board.lead_days || 3)} days ahead · never places orders</div>
          </div>
          <div class="status">${board.ok === false ? "UNAVAILABLE" : ((board.events || []).length + " CATALYSTS · ALERT ONLY")}</div>
        </div>
        ${board.ok === false ? `<div class="pulse-card expected"><p class="pc-why">${esc(board.note || "SPCX catalyst timeline unavailable.")}</p></div>` : table + `<div class="pulse-card expected" style="margin-top:.4rem">${recentLine}<p class="pc-why">${esc(board.disclaimer || "")}</p></div>`}`;
    }

    function renderPolymarket() {
      const el = document.getElementById("polymarketBanner");
      if (!el) return;
      const pm = DATA.polymarket || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const safeUrl = (u) => /^https:\/\/polymarket\.com\//i.test(String(u || "")) ? esc(u) : "";
      const cents = (p) => p == null ? "—" : (Number(p) * 100).toFixed(1) + "¢";
      const rows = (pm.recent_alerts || []).slice(0, 8).map((a) => {
        const link = safeUrl(a.url);
        const q = link ? `<a href="${link}" target="_blank" rel="noopener noreferrer">${esc(a.question)}</a>` : esc(a.question);
        const size = a.cluster_usd == null ? "—" : "$" + Number(a.cluster_usd).toLocaleString("en-US", {maximumFractionDigits: 0});
        return `<tr><td>${esc(a.ts_ct || "—")}</td><td>${esc(a.tier_label || "")}</td><td><strong>${esc(a.ticker || "—")}</strong></td><td>${q}</td><td>${esc((a.outcome || "").toUpperCase())} ${cents(a.avg_price != null ? a.avg_price : a.mid_now)}</td><td>${size}</td><td>${esc(a.score)}</td><td>${esc((a.reasons || []).slice(0, 3).join(" · "))}</td></tr>`;
      }).join("");
      const table = rows
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Time</th><th>Tier</th><th>Ticker</th><th>Market</th><th>Entry</th><th>USD</th><th>Score</th><th>Why</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">${pm.enabled ? "Watching — no unusual Polymarket flow yet." : "Polymarket monitor off."}</p></div>`;
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🛰️ Polymarket flow <em>· ${esc(pm.label || "Unusual Polymarket flow — review")} · alert only</em></h2>
            <div class="pb-sub">Corporate catalyst markets · fresh-wallet longshots · whales · odds spikes · never places orders${pm.last_error ? " · last error: " + esc(pm.last_error) : ""}</div>
          </div>
          <div class="status">${esc(pm.universe_count || 0)} MARKETS · ${esc(pm.alerts_today || 0)} TODAY${pm.last_poll_ct ? " · " + esc(pm.last_poll_ct) : ""}</div>
        </div>
        ${table}`;
    }

    function renderExtHours() {
      const el = document.getElementById("extHoursBanner");
      if (!el) return;
      const ah = DATA.ah_earnings_shadow || {};
      const ob = DATA.overnight_bias || {};
      const ms = DATA.morning_sweep_shadow || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const usd = (v) => v == null ? "—" : "$" + Number(v).toFixed(2);
      const pc = (v) => v == null ? "—" : (Number(v) * 100 >= 0 ? "+" : "") + (Number(v) * 100).toFixed(1) + "%";
      const todayCt = new Date().toLocaleDateString("en-CA", {timeZone: "America/Chicago"});
      const obToday = (ob.today && ob.today.date === todayCt) ? ob.today : null;
      const obRows = obToday ? (obToday.rows || []).map((r) => `<span class="pill">${esc(r.symbol)} ${(Number(r.range_pos) * 100).toFixed(0)}% of range${r.triggered ? " · 🌙 bottom 25% → " + esc(r.futures) : ""}</span>`).join(" ") : "";
      const obLines = obToday ? (obToday.lines || []).map((l) => `<p class="pc-why">${esc(l)}</p>`).join("") : "";
      const t = ah.season_tally || {};
      const rows = (ah.recent_trades || []).slice(0, 6).map((x) => `<tr><td>${esc(x.entry_date)}</td><td><strong>${esc(x.symbol)}</strong>${x.gold ? " · Gold Setup (shadow)" : ""}</td><td>${esc(x.side)}</td><td>${pc(x.R)}</td><td>Limit ${usd(x.limit)}</td><td>${esc(x.status)}</td><td>${pc(x.ret)}</td></tr>`).join("");
      const table = rows ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Date</th><th>Name</th><th>Side</th><th>AH move</th><th>Entry</th><th>Status</th><th>Open result</th></tr></thead><tbody>${rows}</tbody></table></div>` : `<div class="pulse-card expected"><p class="pc-why">${ah.enabled === false ? "AH earnings shadow off." : "No after-hours earnings setups yet. Checks the 27 names at 5:00 PM CT on report days."}</p></div>`;
      const mt = ms.tally || {};
      const mg = ms.gate || {};
      const msLast = (ms.trades || [])[0];
      const msLastTxt = msLast ? ` · last: ${esc(msLast.date)} ${esc(msLast.ticker)} ${esc(msLast.status)}${msLast.entry_ask != null ? " · Limit " + usd(msLast.entry_ask) : ""}${msLast.ret != null ? " → " + pc(msLast.ret) : ""}` : "";
      const msLine = `<div class="pulse-card expected"><p class="pc-why"><strong>🔎 Mega-cap Morning Sweep (SHADOW, 8:30–9:30 AM CT, 60-min hold):</strong> ${ms.enabled === false ? "off" : `${esc(mt.trades || 0)} trades${mt.win_rate != null ? " · " + Math.round(mt.win_rate * 100) + "% win" : ""}${mt.avg_ret != null ? " · " + pc(mt.avg_ret) + " avg" : ""}${mt.profit_factor != null ? " · PF " + Number(mt.profit_factor).toFixed(2) : ""} · gate ${esc(mg.verdict || "collecting")} (day ${esc(mg.trading_days_elapsed || 0)}/30, need 25+ trades)`}${msLastTxt}</p></div>`;
      const rv = DATA.reversal_shadow || {};
      const rt = rv.tally || {};
      const rg = rv.gate || {};
      const rvLast = (rv.open_positions || [])[0] || (rv.closed || [])[0];
      const rvLastTxt = rvLast ? ` · last: ${esc(rvLast.date)} ${esc(rvLast.ticker)} ${esc(rvLast.side)} ${esc(rvLast.status)}${rvLast.entry_ask != null ? " · Limit " + usd(rvLast.entry_ask) : ""}${rvLast.ret != null ? " → " + pc(rvLast.ret) : ""}` : "";
      const rvLine = `<div class="pulse-card expected"><p class="pc-why"><strong>🔁 Reversal 7–14 DTE (SHADOW, 30-trading-day test, alerts only, no live orders):</strong> ${rv.enabled === false ? "off" : `${esc(rt.trades || 0)} trades${rt.win_rate != null ? " · " + Math.round(rt.win_rate * 100) + "% win" : ""}${rt.avg_ret != null ? " · " + pc(rt.avg_ret) + " avg" : ""} · ${esc((rv.open_positions || []).length)} open · gate ${esc(rg.verdict || "collecting")} (day ${esc(rg.trading_days_elapsed || 0)}/30, need 30+ trades, t ≥ 2.0, no ticker &gt; 50%)`}${rvLastTxt}</p></div>`;
      const mi = DATA.mwf_intraday || {};
      const miRules = Object.entries(mi.rules || {}).map(([k, r]) => {
        const tl = r.tally || {};
        const subset = r.subset ? esc(r.subset) + " · " : "";
        const mode = r.forward_tickers && r.forward_tickers.length
          ? (r.passed_backtest ? "PAPER auto-trade (original) · High-to-Low · Forward test (alert-only) " + esc((r.forward_tickers || []).join(", ")) : "alert only ⚠️ failed backtest")
          : (r.passed_backtest ? "PAPER auto-trade" : "alert only ⚠️ failed backtest");
        return `<span class="pill">${subset}Rule ${esc(k)} ${esc(r.name)} · ${mode} · ${esc(tl.trades || 0)} trades${tl.avg_ret != null ? " · " + pc(tl.avg_ret) + " avg" : ""}</span>`;
      }).join(" ");
      const miLast = (mi.open_positions || [])[0] || (mi.closed || [])[0];
      const miLastTxt = miLast ? ` · last: ${esc(miLast.date)} ${esc(miLast.ticker)} Rule ${esc(miLast.rule)} ${esc(miLast.status)}${miLast.entry_ask != null ? " · Limit " + usd(miLast.entry_ask) : ""}${miLast.ret != null ? " → " + pc(miLast.ret) : ""}` : "";
      const miPaper = mi.paper || {};
      const miBands = Object.entries(mi.em_bands || {}).map(([tk, b]) =>
        `<span class="pill">${esc(tk)} prior close ${usd(b.prev_close)} · VIX1D edges ${usd(b.vix1d_lower)} / ${usd(b.vix1d_upper)} · VIX edges ${usd(b.vix_lower)} / ${usd(b.vix_upper)}</span>`).join(" ");
      const miBandsTxt = miBands ? `<br><span class="muted">Band targets (display only, not an exit rule):</span> ${miBands}` : "";
      const miLine = `<div class="pulse-card expected"><p class="pc-why"><strong>📈 MWF Intraday (shadow, Mon/Wed/Fri 0DTE):</strong> ${mi.enabled === false ? "off" : `${miRules} · paper route ${esc(mi.paper_route || "—")}${mi.paper_enabled === false ? " (paper off)" : ""} · paper book ${esc(miPaper.trades || 0)} trades, ${esc(miPaper.open || 0)} open · never live money`}${miLastTxt}${miBandsTxt}</p></div>`;
      const cal = ah.calendar && ah.calendar.date === todayCt ? (ah.calendar.names || []).join(", ") : "";
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">🌙 Extended hours <em>· SHADOW (alerts only, no order placed)</em></h2>
            <div class="pb-sub">AH earnings drift: 5:00 PM CT alert, exit next 8:30 AM CT open${cal ? " · reporting tonight: " + esc(cal) : ""} · ${esc(ah.warning || "")}</div>
          </div>
          <div class="status">SEASON ${esc(t.season || "")} · ${esc(t.trades || 0)} TRADES · ${esc(t.wins || 0)}W/${esc(t.losses || 0)}L${t.avg_ret != null ? " · " + pc(t.avg_ret) + " AVG" : ""}</div>
        </div>
        <div class="pulse-card expected"><p class="pc-why"><strong>QQQ / IWM overnight bias (context only):</strong> ${obRows || (ob.enabled === false ? "off" : "checks at 2:55 PM CT")}</p>${obLines}</div>
        ${msLine}
        ${rvLine}
        ${miLine}
        ${table}`;
    }

    function renderNewsDesk() {
      const el = document.getElementById("newsDeskBanner");
      if (!el) return;
      const board = DATA.news_desk || {};
      el.classList.add("active", "expected");
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
      const safeUrl = (u) => /^https?:\/\//i.test(String(u || "")) ? esc(u) : "";
      const money = (n) => n == null ? "—" : ((Number(n) >= 0 ? "+$" : "−$") + Math.abs(Number(n)).toFixed(0));
      const pct = (n) => n == null ? "—" : ((Number(n) >= 0 ? "+" : "") + Number(n).toFixed(1) + "%");
      const events = (board.events || []).slice(0, 15);
      const rows = events.map((e) => {
        const link = safeUrl(e.url);
        const head = link ? `<a href="${link}" target="_blank" rel="noopener noreferrer">${esc(e.headline)}</a>` : esc(e.headline);
        const status = e.sent ? "sent" : esc(e.why_not_sent || "logged");
        return `<tr><td>${esc(e.published_ct || "—")}</td><td><strong>${esc(e.ticker || "—")}</strong></td><td>${esc(e.label)}</td><td>${head}</td><td>${esc(e.move_label || "—")}</td><td>${esc(e.note || "—")}</td><td>${status}</td></tr>`;
      }).join("");
      const table = rows
        ? `<div style="overflow-x:auto"><table class="pb-table" style="width:100%;font-size:12px"><thead><tr><th>Time</th><th>Ticker</th><th>Event</th><th>Headline</th><th>Move</th><th>Playbook</th><th>Alert</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="pulse-card expected"><p class="pc-why">No market-moving news yet today.</p></div>`;
      const sh = board.shadow || {};
      const st = sh.stats || {};
      const win = st.win_rate_pct == null ? "—" : Math.round(st.win_rate_pct) + "%";
      const pf = st.profit_factor == null ? "—" : Number(st.profit_factor).toFixed(2);
      const shadowToday = (sh.today || []).map((r) => {
        const res = r.status === "closed" ? `${esc(r.exit_reason || "closed")} · ${esc(r.exit_label || "—")} · ${pct(r.pnl_pct)}`
          : r.status === "open" ? `open · ${esc(r.contract || "—")} · ${esc(r.entry_label || "—")} · ${esc(r.last_mark_label || "no mark yet")}`
          : r.status === "watching" ? `watching for ${esc(r.reaction_day || "—")} 8:45 CT`
          : `no trade · ${esc(r.reason || "")}`;
        return `<div class="pc-why"><strong>${esc(r.ticker)}</strong> · ${res}</div>`;
      }).join("");
      const shadowBox = `<div class="pulse-card expected" style="margin-top:.4rem"><p class="pc-why"><strong>Shadow (not traded):</strong> earnings miss/cut/gap-down −2…−12% → put at 9:45 ET if still under the open · stop on reclaim of the open · flat 10:30 CT · Δ 0.40–0.50 · ≥5 DTE</p><p class="pc-why">${st.trades || 0} trades · win ${win} · avg ${pct(st.avg_pct)} · ${money(st.pnl_usd_per_contract)} / 1 contract · PF ${pf}</p>${shadowToday}</div>`;
      const srcs = Object.entries(board.sources || {}).map(([k, v]) => `${esc(k)} ${v && v.ok ? "✓" : "✗"}`).join(" · ");
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">📰 News Desk <em>· alert only</em></h2>
            <div class="pb-sub">SEC 8-K · PR Newswire · FDA · Nasdaq earnings · never places orders${srcs ? " · " + srcs : ""}</div>
          </div>
          <div class="status">${board.ok === false ? "UNAVAILABLE" : ((board.n_events || 0) + " TODAY · " + (board.sent_today || 0) + " SENT")}</div>
        </div>
        ${board.ok === false ? `<div class="pulse-card expected"><p class="pc-why">${esc(board.note || "News Desk unavailable.")}</p></div>` : table + shadowBox}`;
    }

    function topMoney(n, opts) {
      if (n == null || Number.isNaN(Number(n))) return (opts && opts.na) || "—";
      const v = Number(n);
      const body = "$" + Math.abs(v).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
      if (Math.abs(v) < 0.005) return "$0.00";
      return v > 0 ? '<span class="up">+' + body + "</span>" : '<span class="down">−' + body + "</span>";
    }
    function topEsc(v) {
      return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
    }

    function renderTodayPnl() {
      const el = document.getElementById("todayPnlBanner");
      if (!el) return;
      const b = DATA.today_pnl || null;
      el.classList.add("active", "top-strip");
      if (!b || b.ok === false) {
        el.innerHTML = `<div class="pb-head"><div><h2 class="pb-title">📊 Today's P&amp;L</h2><div class="pb-sub">${topEsc((b && b.error) || "Loads with the live desk.")}</div></div></div>`;
        return;
      }
      const rec = (r) => (r.trades ? `${r.wins || 0}W/${r.losses || 0}L` : "—");
      const openCell = (r) => r.open_n ? `${r.open_n} · ${topMoney(r.unrealized, {na: "mark n/a"})}${r.entries_today ? " · " + r.entries_today + " new today" : ""}` : "—";
      const table = (rows, extra) => `<div style="overflow-x:auto"><table class="pb-table"><thead><tr><th>Desk</th><th class="num">Realized</th><th class="num">Trades</th><th>W/L</th><th>Open · unreal.</th>${extra ? "<th>Note</th>" : ""}<th class="num">Alerts</th></tr></thead><tbody>${rows.map((r) => `<tr><td><strong>${topEsc(r.name === "Lunch-Break Credit" ? "Lunch credit" : r.name)}</strong></td><td class="num">${topMoney(r.realized)}</td><td class="num">${r.trades || 0}</td><td>${rec(r)}</td><td>${openCell(r)}</td>${extra ? `<td>${topEsc(extra(r))}</td>` : ""}<td class="num">${r.alerts || 0}</td></tr>`).join("")}</tbody></table></div>`;
      const total = (t) => `<p class="ts-total"><strong>Total</strong> · realized ${topMoney(t.realized)} · ${t.trades || 0} trades · ${t.wins || 0}W/${t.losses || 0}L${t.open_n ? " · open " + t.open_n + " · unrealized " + topMoney(t.unrealized, {na: "mark n/a"}) : ""}</p>`;
      const web = b.webull || {rows: [], total: {}};
      const inn = b.internal || {rows: [], total: {}};
      const alerts = ((b.alert_only || {}).rows || []).map((r) => {
        let detail = (r.alerts || 0) + " alert(s)";
        if (r.name === "News Desk") detail = `${r.alerts || 0} sent · ${r.events || 0} events`;
        if (r.name === "Squeeze Fire") detail = `${r.signals || 0} signal(s)` + (r.hypothetical != null ? ` · study ${topMoney(r.hypothetical)} hypothetical (1 contract each)` : "");
        if (r.name === "Power Hour") detail = `${r.alerts || 0} alert(s) · board ${r.long || 0} long / ${r.short || 0} short · no paper trades`;
        if (r.name === "SPX plan (modeled)") detail = (r.modeled_realized != null ? `modeled ${topMoney(r.modeled_realized)} · ${r.trades || 0} trade(s) · ` : "") + `${r.alerts || 0} alert(s) · not an order`;
        return `<p class="ts-line"><strong>${topEsc(r.name)}</strong> · ${detail}</p>`;
      }).join("");
      const asOf = b.as_of ? fmtCST(b.as_of) : "";
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">📊 Today's P&amp;L <em>· paper books below · Sniper LIVE is separate</em></h2>
            <div class="pb-sub">${topEsc(b.day || "")} · as of ${topEsc(asOf)} · realized = closed today · unrealized = open at latest mark vs entry · the paper books are never added together · Sniper LIVE is real money and is not in those totals</div>
          </div>
          <div class="status">WEBULL ${topMoney((web.total || {}).realized)} · LEDGERS ${topMoney((inn.total || {}).realized)}</div>
        </div>
        <div class="ts-grid">
          <div class="ts-box"><h3>Webull paper desks <em style="font-weight:400">· Webull paper fills are the source of truth</em></h3>${table(web.rows || [])}${total(web.total || {})}</div>
          <div class="ts-box"><h3>Own-book desks <em style="font-weight:400">· Kotegawa &amp; Million on Webull paper with their own equity · journal sleeves internal · not in the total above</em></h3>${table(inn.rows || [])}${total(inn.total || {})}</div>
          <div class="ts-box"><h3>Alert-only desks <em style="font-weight:400">· no orders</em></h3>${alerts}</div>
          ${(() => {
            const live = b.sniper_live || {};
            const cap = live.max_daily_loss != null ? " · cap " + topMoney(live.max_daily_loss) : "";
            const missing = (live.missing || []).length ? " · need " + live.missing.join(", ") : "";
            return `<div class="ts-box" style="border-color:rgba(248,113,113,.45)"><h3>Sniper LIVE <em style="font-weight:400">· real money · never added to paper totals</em></h3>
              <p class="ts-line"><strong>Today</strong> · realized ${topMoney(live.realized_pnl)} · entries ${live.entries_today || 0}/${live.daily_cap || 3} · ${live.open_n ? "open " + live.open_n + " · unrealized " + topMoney(live.unrealized_pnl, {na: "mark n/a"}) : "no open live position"} · status ${topEsc((live.status || "off").toUpperCase())}${cap}${missing}</p>
              <p class="ts-line">${topEsc(live.note || "Off until SNIPER_LIVE_ENABLED is set.")}</p>
            </div>`;
          })()}
        </div>`;
    }

    function renderPaperDeskTop() {
      const el = document.getElementById("paperDeskTopBanner");
      if (!el) return;
      const portal = DATA.paper_portal || {};
      const cards = portal.cards || [];
      el.classList.add("active", "top-strip");
      const optName = (row) => {
        if (row.strike != null && row.expiry) {
          const e = String(row.expiry);
          return `${row.symbol || ""} ${e.slice(5, 7)}/${e.slice(8, 10)} ${Number(row.strike)}${String(row.right || "C").toUpperCase().slice(0, 1)}`;
        }
        return row.contract || row.symbol || "—";
      };
      const name = (card, row) => card.desk === "kotegawa" ? `${row.symbol || "—"} ${row.shares || "?"} sh` : `${optName(row)} ×${row.contracts || "?"}`;
      const today = new Date().toLocaleDateString("en-CA", {timeZone: "America/Chicago"});
      const dayOf = (iso) => iso ? new Date(iso).toLocaleDateString("en-CA", {timeZone: "America/Chicago"}) : "";
      const box = (card) => {
        const fills = [];
        (card.working || []).forEach((row) => fills.push({at: row.signal_at, html: `BUY ${topEsc(name(card, row))} · ${topEsc(row.order_label || "working")} · Webull paper`}));
        (card.not_filled || []).forEach((row) => fills.push({at: row.signal_at, html: `BUY ${topEsc(name(card, row))} · NOT FILLED · ${topEsc(row.reason || "cancelled")}`}));
        (card.open || []).forEach((row) => fills.push({at: row.entry_at, html: `BUY ${topEsc(name(card, row))} · ${row.status === "closing" && row.order_label ? "SELL " + topEsc(row.order_label) + " · " : ""}Filled @ $${fmt(row.entry, 2)} · open, mark ${row.mark == null ? "—" : "$" + fmt(row.mark, 2)} · ${topMoney(row.unrealized_pnl)}`}));
        (card.closed || []).forEach((row) => {
          fills.push({at: row.entry_at, html: `BUY ${topEsc(name(card, row))} · Filled @ $${fmt(row.entry, 2)}`});
          fills.push({at: row.exit_at, html: `SELL ${topEsc(name(card, row))} · Filled @ $${fmt(row.exit, 2)} · ${topEsc(String(row.exit_reason || "").replace(/_/g, " "))} · ${topMoney(row.pnl)}`});
        });
        fills.sort((a, b) => String(b.at || "").localeCompare(String(a.at || "")));
        const shown = fills.slice(0, 6).map((f) => `<p class="ts-line">${dayOf(f.at) === today ? "<strong>today</strong> " : ""}${f.at ? fmtCST(f.at) : "—"} · ${f.html}</p>`).join("")
          || `<p class="ts-line">No fills yet — waiting for its entry window.</p>`;
        const win = card.strategy && card.strategy.window ? `<p class="ts-line" style="color:var(--muted)">Window: ${topEsc(card.strategy.window)}</p>` : "";
        return `<div class="ts-box">
          <h3>${topEsc(card.label || "")} ${topEsc(card.name || "Paper")} <em style="font-weight:400">· ${card.fills === "webull" ? "Webull paper fills" : (card.fills === "switching" ? "simulated positions finishing · Webull paper next" : "paper ledger · internal, not Webull")}</em></h3>
          <p class="ts-line">Equity <strong>$${fmt(card.equity, 2)}</strong> · today ${topMoney(card.realized_today)} realized · open ${(card.open || []).length} ${(card.open || []).length ? topMoney(card.unrealized_pnl) : ""} · closed ${card.trades || 0} (${card.wins || 0}W/${card.losses || 0}L)${card.entries_halted ? " · entries halted today" : ""}</p>
          ${shown}${win}
        </div>`;
      };
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">📒 Kotegawa &amp; Million <em>· Webull paper</em></h2>
            <div class="pb-sub">Orders go to the Webull paper account; each book records only Webull's fills (own equity and loss limits, separate from the main desks) · earlier simulated fills are archived and labelled · Telegram [KOTEGAWA] / [MILLION] · full tiles in the BUY / SELL NOW tab · not financial advice</div>
          </div>
          <div class="status"><a style="color:#93c5fd" href="#paperDeskCards" onclick="document.querySelector('[data-tab=nowboard]')&&document.querySelector('[data-tab=nowboard]').click()">Full tiles ↓</a></div>
        </div>
        <div class="ts-grid">${cards.length ? cards.map(box).join("") : `<div class="ts-box"><p class="ts-line">Paper desks load with the live desk.</p></div>`}</div>`;
    }

    function renderLevelsCard() {
      const el = document.getElementById("levelsBanner");
      if (!el) return;
      const c = DATA.levels_card || null;
      el.classList.add("active", "top-strip");
      if (!c || !c.ok) {
        el.innerHTML = `<div class="pb-head"><div><h2 class="pb-title">📐 Pre-market levels <em>· info only, not a signal</em></h2><div class="pb-sub">${topEsc((c && (c.error || c.note)) || "Computes once per session from daily closes.")}</div></div></div>`;
        return;
      }
      const n = (v) => v == null ? "—" : Number(v).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
      const rows = (c.symbols || []).filter((r) => r.ok).map((r) => {
        const wk = r.week ? `${n(r.week.low)} – ${n(r.week.high)} <span style="color:var(--muted)">(±${n(r.week.half_width)} from ${topEsc(r.week.anchor_day)} close)</span>` : "—";
        return `<tr><td><strong>${topEsc(r.symbol)}</strong></td><td class="num">${n(r.prior_close)}</td><td>${topEsc(r.vol_name)} ${n(r.vol)}</td><td class="num">±${n(r.em)} (${n(r.em_pct)}%)</td><td>${n(r.band[0])} – ${n(r.band[1])}</td><td>${n(r.shelves[0])} – ${n(r.shelves[1])}</td><td>${wk}</td></tr>`;
      }).join("");
      const statsBy = {};
      (c.symbols || []).filter((r) => r.ok).forEach((r) => { statsBy[r.study_row] = r.stats_line; });
      const stats = Object.entries(statsBy).map(([k, v]) => `<p class="ts-line"><strong>${topEsc(k)}</strong> · ${topEsc(v)}</p>`).join("");
      const ev = c.event ? `⚠️ ${topEsc(c.event.name)} at ${topEsc(c.event.time)}` : "No 8:30 ET release on the calendar";
      const regime = c.regime === "FAST" ? `<span class="down">FAST</span>` : "calm";
      let sessionLabel = c.session || "";
      try { sessionLabel = new Date(c.session + "T12:00:00").toLocaleDateString("en-US", {weekday: "short", month: "short", day: "numeric"}); } catch (e) {}
      el.innerHTML = `
        <div class="pb-head">
          <div>
            <h2 class="pb-title">📐 Pre-market levels · ${topEsc(sessionLabel)} <em>· info only, not a signal</em></h2>
            <div class="pb-sub">Regime ${regime} (prior VIX ${n(c.vix_prior)} vs ${c.fast_threshold}) · ${ev} · EM = prior close × VIX (VXN for QQQ) / 100 / √252 · no orders</div>
          </div>
          <div class="status">${c.regime === "FAST" ? "FAST" : "CALM"}${c.event ? " · EVENT" : ""}</div>
        </div>
        <div class="ts-grid" style="grid-template-columns:1fr">
          <div class="ts-box">
            <div style="overflow-x:auto"><table class="pb-table"><thead><tr><th>Index</th><th class="num">Prior close</th><th>Vol</th><th class="num">EM (1σ)</th><th>Band ±EM</th><th>Shelves ±½EM</th><th>Week corridor ±EM×√5</th></tr></thead><tbody>${rows}</tbody></table></div>
            ${stats}
            <p class="ts-line" style="color:var(--muted)">${topEsc(c.note || "")}</p>
          </div>
        </div>`;
    }

    function renderPaperDeskCards() {
      const hosts = ["paperDeskCards", "paperDeskCardsOverview"].map((id) => document.getElementById(id)).filter(Boolean);
      if (!hosts.length) return;
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
      const money = (n) => {
        if (n == null || Number.isNaN(Number(n))) return "—";
        const v = Number(n);
        const body = "$" + Math.abs(v).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
        if (v > 0) return '<span class="up">+' + body + "</span>";
        if (v < 0) return '<span class="down">−' + body + "</span>";
        return body;
      };
      const plain = (n) => (n == null || Number.isNaN(Number(n))) ? "—" : "$" + Number(n).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
      const pct = (n) => {
        if (n == null || Number.isNaN(Number(n))) return "—";
        const v = Number(n);
        const body = Math.abs(v).toFixed(1) + "%";
        return v > 0 ? '<span class="up">+' + body + "</span>" : (v < 0 ? '<span class="down">−' + body + "</span>" : body);
      };
      const filled = (n) => n == null ? "—" : "Filled @ $" + fmt(n, 2);
      const when = (iso) => iso ? fmtCST(iso) : "—";
      const reason = (r) => String(r || "—").replace(/_/g, " ");
      const rate = (card) => {
        if (card.win_rate == null) return (card.trades || 0) + " · —";
        return (card.trades || 0) + " · " + (Number(card.win_rate) * 100).toFixed(0) + "% · " + (card.wins || 0) + "W/" + (card.losses || 0) + "L";
      };
      const optName = (row) => {
        if (row.strike != null && row.expiry) {
          const e = String(row.expiry);
          const right = String(row.right || "C").toUpperCase().slice(0, 1);
          return `${row.symbol || ""} ${e.slice(5, 7)}/${e.slice(8, 10)} ${Number(row.strike)}${right}`;
        }
        return row.contract || row.symbol || "—";
      };
      const name = (card, row) => card.desk === "kotegawa"
        ? `${row.symbol || "—"} · ${row.shares || "?"} sh`
        : `${optName(row)} ×${row.contracts || "?"}`;
      const portal = DATA.paper_portal || {};
      const cards = (portal.cards && portal.cards.length) ? portal.cards : [
        {desk: "kotegawa", label: "[KOTEGAWA]", name: "Kotegawa", open: [], closed: [], strategy: {}},
        {desk: "million_challenge", label: "[MILLION]", name: "Million", open: [], closed: [], strategy: {}, target_doublings: 10},
      ];
      const rules = (st) => {
        const order = [["instrument", "Trades"], ["universe", "Universe"], ["entry", "Entry"], ["exit", "Exit / stop / target"], ["window", "Window / flat"], ["sizing", "Sizing"], ["risk", "Daily limit"], ["log_only", "Log only"]];
        const rows = order.filter(([k]) => st && st[k]).map(([k, label]) => `<dt>${label}</dt><dd>${esc(st[k])}</dd>`).join("");
        return rows ? `<details class="pd-strategy" open><summary>Strategy</summary><dl class="pd-rules">${rows}</dl></details>` : "";
      };
      const exitPlan = (card, row) => {
        const parts = [];
        if (row.target != null) parts.push("target $" + fmt(row.target, 2));
        if (row.stop != null) parts.push("stop $" + fmt(row.stop, 2));
        if (card.desk === "kotegawa" && row.time_exit) {
          const d = new Date(String(row.time_exit) + "T12:00:00");
          const day = Number.isNaN(d.getTime()) ? esc(row.time_exit) : d.toLocaleDateString("en-US", {weekday: "short", month: "short", day: "numeric"});
          parts.push("else sells at the " + day + " close (3:00 PM CT)");
        }
        if (card.desk !== "kotegawa") {
          if (row.time_stop_at) parts.push("time stop " + when(row.time_stop_at));
          if (row.flatten_ct) parts.push("flat by " + esc(row.flatten_ct) + " CT");
        }
        return parts.join(" · ") || "—";
      };
      const openTable = (card) => {
        const rows = card.open || [];
        if (!rows.length) return "<div class='why'>Flat — no open positions.</div>";
        const body = rows.map((row) => {
          const cost = row.entry == null ? null : Number(row.entry) * (card.desk === "kotegawa" ? Number(row.shares || 0) : 100 * Number(row.contracts || 0));
          const upct = (row.unrealized_pnl == null || !cost) ? null : Number(row.unrealized_pnl) / cost * 100;
          return `<tr><td><strong>${esc(name(card, row))}</strong></td><td>${when(row.entry_at)}</td><td>${filled(row.entry)}</td>`
            + `<td>${row.mark == null ? "—" : "$" + fmt(row.mark, 2)}</td><td>${money(row.unrealized_pnl)} ${pct(upct)}</td><td>${exitPlan(card, row)}</td></tr>`;
        }).join("");
        return `<div class="pd-table-wrap"><table class="pd-table"><thead><tr><th>Position</th><th>Entry (CT)</th><th>Entry</th><th>Live mark</th><th>Unrealized</th><th>Exit plan</th></tr></thead><tbody>${body}</tbody></table></div>`;
      };
      const closedTable = (card) => {
        const rows = card.closed || [];
        if (!rows.length) return "<div class='why'>No closed trades yet.</div>";
        const body = rows.map((row) => `<tr><td><strong>${esc(name(card, row))}</strong></td><td>${when(row.entry_at)}</td><td>${filled(row.entry)}</td>`
          + `<td>${when(row.exit_at)}</td><td>${filled(row.exit)}</td><td>${money(row.pnl)}</td><td>${pct(row.pnl_pct)}</td><td>${esc(reason(row.exit_reason))}</td></tr>`).join("");
        return `<div class="pd-table-wrap"><table class="pd-table"><thead><tr><th>Trade</th><th>Entry (CT)</th><th>Entry</th><th>Exit (CT)</th><th>Exit</th><th>P&amp;L $</th><th>P&amp;L %</th><th>Why</th></tr></thead><tbody>${body}</tbody></table></div>`;
      };
      const workingTable = (card) => {
        const rows = [...(card.working || []), ...(card.not_filled || [])];
        if (!rows.length) return "";
        const body = rows.map((row) => `<tr><td><strong>${esc(name(card, row))}</strong></td><td>${when(row.signal_at)}</td>`
          + `<td>${esc(row.status === "pending" ? (row.order_label || "working") : "NOT FILLED")}</td><td>${esc(row.reason || (row.status === "pending" ? "walking to the ask" : ""))}</td></tr>`).join("");
        return `<h4>Webull orders</h4><div class="pd-table-wrap"><table class="pd-table"><thead><tr><th>Order</th><th>Signal (CT)</th><th>Status</th><th>Note</th></tr></thead><tbody>${body}</tbody></table></div>`;
      };
      const simulatedBlock = (card) => {
        const sim = card.simulated;
        if (!sim) return "";
        const rows = sim.trades || [];
        const body = rows.map((row) => `<tr><td><strong>${esc(name(card, row))}</strong></td><td>${when(row.entry_at)}</td><td>${row.entry == null ? "—" : "$" + fmt(row.entry, 2)}</td>`
          + `<td>${when(row.exit_at)}</td><td>${row.exit == null ? "—" : "$" + fmt(row.exit, 2)}</td><td>${money(row.pnl)}</td><td>${esc(row.audit || reason(row.exit_reason))}</td></tr>`).join("");
        return `<details class="pd-sim"><summary>${esc(sim.label || "Simulated history")} · ${rows.length} trade(s) · ${money(sim.realized_pnl)} · not Webull fills</summary>`
          + `<div class="pd-note">${esc(sim.note || "")}</div>`
          + (rows.length ? `<div class="pd-table-wrap"><table class="pd-table"><thead><tr><th>Trade</th><th>Entry (CT)</th><th>Sim entry</th><th>Exit (CT)</th><th>Sim exit</th><th>Sim P&amp;L</th><th>Note</th></tr></thead><tbody>${body}</tbody></table></div>` : "")
          + `</details>`;
      };
      const html = cards.map((card) => {
        const doubles = card.target_doublings == null ? "" : `<div><div class="k">Doublings</div><div class="v">${card.doublings == null ? "—" : fmt(card.doublings, 2)} of ~${Math.round(Number(card.target_doublings))}</div></div>`;
        const halted = card.entries_halted ? `<div class="pd-note">New entries halted today${card.halt_reason ? " · " + esc(card.halt_reason) : ""} (exits still run).</div>` : "";
        const src = card.source ? ` · ${esc(card.source)}` : "";
        const marked = card.marked_at ? ` · marks ${when(card.marked_at)}` : "";
        return `<article class="paper-desk-card">
          <div class="ac-top">
            <div class="ac-sym">${esc(card.label || "")} ${esc(card.name || "Paper")}</div>
            <span class="tag">${card.fills === "webull" ? "Webull paper fills" : (card.fills === "switching" ? "switching to Webull paper" : "paper ledger · internal, not Webull")}</span>
          </div>
          <div class="pd-note">${card.fills === "webull"
            ? "Orders on the Webull paper account (sandbox). Entries and exits below are Webull fills. Own equity and loss limits, separate from the main desks. Not a trade call"
            : (card.fills === "switching"
              ? "Simulated positions finish on the internal ledger; new entries go to the Webull paper account after they close. Not a trade call"
              : "Simulated fills on this desk's own ledger. Not a trade call and no broker order")}${src}${marked}.</div>
          <div class="paper-desk-metrics">
            <div><div class="k">Equity</div><div class="v">${plain(card.equity)}</div></div>
            <div><div class="k">Cash</div><div class="v">${plain(card.cash)}</div></div>
            <div><div class="k">Running P&amp;L</div><div class="v">${money(card.total_pnl)}</div></div>
            <div><div class="k">Realized</div><div class="v">${money(card.realized_pnl)}</div></div>
            <div><div class="k">Unrealized</div><div class="v">${money(card.unrealized_pnl)}</div></div>
            <div><div class="k">Today</div><div class="v">${money(card.realized_today)}</div></div>
            <div><div class="k">Closed trades</div><div class="v">${rate(card)}</div></div>
            ${doubles}
          </div>
          ${halted}
          ${rules(card.strategy)}
          <h4>Open positions (${(card.open || []).length})</h4>
          ${openTable(card)}
          ${workingTable(card)}
          <h4>Closed trades</h4>
          ${closedTable(card)}
          ${simulatedBlock(card)}
        </article>`;
      }).join("");
      hosts.forEach((host) => { host.innerHTML = html; });
    }

    function renderPaperLogOnly() {
      const box = document.getElementById("paperLogOnly");
      const body = document.getElementById("paperLogOnlyBody");
      if (!box || !body) return;
      const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
      const rows = ((DATA.paper_portal || {}).log_only || []).filter((row) => row && row.log_only !== false);
      if (!rows.length) {
        box.hidden = true;
        body.innerHTML = "";
        return;
      }
      box.hidden = false;
      body.innerHTML = rows.map((row) => {
        const pnl = row.pnl == null || Number.isNaN(Number(row.pnl)) ? "" : " · pnl $" + Number(row.pnl).toFixed(2);
        return `<div class="why">${esc(row.source || "log")} · ${esc(row.symbol || "—")} · ${esc(row.contract || "—")} · ${esc(row.status || "logged")}${pnl}</div>`;
      }).join("");
    }

    function paint() {
      try { renderTodayPnl(); } catch (err) { console.error(err); }
      try { renderPaperDeskTop(); } catch (err) { console.error(err); }
      try { renderLevelsCard(); } catch (err) { console.error(err); }
      try { renderPaperDeskCards(); } catch (err) { console.error(err); }
      try { renderPaperLogOnly(); } catch (err) { console.error(err); }
      try { renderScorecard(); } catch (err) { console.error(err); }
      try { renderEdge(); } catch (err) { console.error(err); }
      try { renderDiamondBanner(); } catch (err) { console.error(err); }
      try { renderSniperBanner(); } catch (err) { console.error(err); }
      try { renderSniperLiveBanner(); } catch (err) { console.error(err); }
      try { renderAfternoonBanner(); } catch (err) { console.error(err); }
      try { renderLunchBanner(); } catch (err) { console.error(err); }
      try { renderExpectedMove(); } catch (err) { console.error(err); }
      try { renderConfluence(); } catch (err) { console.error(err); }
      try { renderRipV2Shadow(); } catch (err) { console.error(err); }
      try { renderNewsDesk(); } catch (err) { console.error(err); }
      try { renderPolymarket(); } catch (err) { console.error(err); }
      try { renderExtHours(); } catch (err) { console.error(err); }
      try { renderBiotechWatch(); } catch (err) { console.error(err); }
      try { renderSpcxCatalyst(); } catch (err) { console.error(err); }
      try { renderRetestAstro(); } catch (err) { console.error(err); }
      try { renderSpxTrapEqh(); } catch (err) { console.error(err); }
      try { renderGradedPath(); } catch (err) { console.error(err); }
      try { renderSpxStrategy(); } catch (err) { console.error(err); }
      renderMustTradeBanner();
      renderNowBoard();
      maybeFireTradeAlerts();
      const ac = DATA.action_cards || {};
      const hz = DATA.horizons || {};
      renderCards("overviewCards", [
        ...(ac["0dte_quality"]||[]).slice(0,4),
        ...(ac.weekly_quality||[]).slice(0,4),
        ...(ac.swing_quality||[]).slice(0,4),
      ].map(t => ({...t, _hz: t.horizon||"0dte"})), "0dte");
      // fix overview cards to use each card's horizon for win%
      const overview = document.getElementById("overviewCards");
      const mix = [
        ...(ac["0dte_quality"]||[]).slice(0,4).map(t=>({t,hz:"0dte"})),
        ...(ac.weekly_quality||[]).slice(0,4).map(t=>({t,hz:"weekly"})),
        ...(ac.swing_quality||[]).slice(0,4).map(t=>({t,hz:"swing"})),
      ];
      overview.innerHTML = mix.length ? mix.map(({t,hz}) => cardHTML(t,hz)).join("") : `<div class="empty">No quality cards — run Scan.</div>`;

      renderCards("cards0dte", ac["0dte_quality"] || (hz["0dte"]||[]).filter(x=>x.quality).slice(0,12), "0dte");
      renderCards("cardsWeekly", ac.weekly_quality || (hz.weekly||[]).filter(x=>x.quality).slice(0,12), "weekly");
      renderCards("cardsSwing", ac.swing_quality || (hz.swing||[]).filter(x=>x.quality).slice(0,12), "swing");

      const acts = DATA.actions || {};
      renderOptionTable("boardMini", (acts.all||[]).slice(0,10));
      renderOptionTable("table0dte", (acts.all||[]).filter(r=>(r.dte_bucket||"0dte")==="0dte" || (r.dte!=null && r.dte<=1)));
      renderOptionTable("tableWeekly", (acts.all||[]).filter(r=>r.dte_bucket==="weekly"));
      const hr = acts.hold_rules || {};
      const exitCrit = document.getElementById("exitCriteriaNote");
      if (exitCrit) {
        const bits = hr.exit_criteria || [];
        exitCrit.innerHTML = bits.length
          ? `<strong>EXIT rules:</strong> ${bits.join(" · ")} <span class="status">${hr.note||""}</span>`
          : (hr.note || "");
      }
      renderExplosive(DATA.explosive || [], DATA.lottery || {});
      renderLotteryV2(DATA.lottery_v2 || {});
      renderRedFlag(DATA.red_flag);
      renderFreeDealer(DATA.free_dealer);
      renderMl6(DATA.ml6 || { watchlist: ((DATA.horizons||{}).ml6||[]), bottom_line_rules: (DATA.ml6&&DATA.ml6.bottom_line_rules)||[] });
      renderRadar(DATA.radar || {});
      renderChaseRadar(DATA.chase_radar || DATA.convex_risk || {});
      renderRipRadar(DATA.rip_radar || DATA.rip || {});
      renderChartPatterns(DATA.chart_patterns || DATA.patterns || {});
      renderBeautyMonthly(DATA.beauty_monthly || DATA.beauty || {});
      renderEcho(DATA.echo || {});
      renderDarkpoolMini(DATA.echo || {});
      renderChallenge(DATA.challenge || {});
      renderOdte1k(DATA.odte_1k || {});
      renderPowerHour(DATA.power_hour || {});
      renderScreener(hz, DATA.market || {});
      renderInsights(DATA.insights);
      renderStrategyRecord(DATA.strategy_record || {});
      renderDailyPnl(DATA.daily_pnl || {});
      renderRecLogAll(DATA.rec_log || {});
      renderWebull(DATA.webull || {});
      try { renderExitHealth(DATA.exit_health, DATA.order_latency); } catch (err) { console.warn("exit health render", err); }
      document.getElementById("session").textContent = (DATA.session||"—") + " · " + (DATA.universe_mode||"focus");
      const uniPill = document.getElementById("universePill");
      if (uniPill) {
        uniPill.textContent = `Scanning ${DATA.universe_size??"—"} tickers` +
          (DATA.focus_size!=null ? ` · focus ${DATA.focus_size}` : "") +
          (DATA.liquid_size!=null ? ` · liquid ${DATA.liquid_size}` : "");
      }
      document.getElementById("updated").textContent = "Updated " + fmtCST(DATA.generated_at, true);
      const c = acts.counts || {};
      const lc = (DATA.lottery && DATA.lottery.counts) || {};
      const rc = (DATA.radar && DATA.radar.counts) || {};
      const sc = (DATA.sure_winners && DATA.sure_winners.counts) || {};
      document.getElementById("counts").textContent =
        `GOLD ${sc.winners||0} · BUY ${c.buy_now||0} · SELL ${c.sell_now||0} · WAIT ${c.wait||0} · RIP ${(DATA.rip_radar&&DATA.rip_radar.counts&&DATA.rip_radar.counts.buy_rip)||0} · LOTTO B/S ${lc.buy_now||0}/${lc.sell_now||0} · ML6 B/S ${(DATA.ml6&&DATA.ml6.actions&&DATA.ml6.actions.counts&&DATA.ml6.actions.counts.buy_now)||0}/${(DATA.ml6&&DATA.ml6.actions&&DATA.ml6.actions.counts&&DATA.ml6.actions.counts.sell_now)||0} · RADAR HOT ${rc.hot||0}`;
      const gate = acts.hist_win_gate || DATA.hist_win_gate || {};
      const gateEl = document.getElementById("histWinGate");
      if (gateEl) {
        const m = (k,v,cls="") => `<div class="metric"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
        const ok = gate.target_met;
        gateEl.innerHTML = [
          m("Hist-win gate", gate.require===false ? "off" : `≥${gate.min_hist_win_pct??80}%`),
          m("Eligible rows", gate.eligible_count??0, (gate.eligible_count||0)>0?"up":""),
          m("Pooled win (eligible)", gate.pooled_win_pct==null?"—":`${fmt(gate.pooled_win_pct,1)}%`, ok?"up":"down"),
          m("Pooled n", gate.pooled_trades??0),
          m("Ungated win", gate.ungated_pooled_win_pct==null?"—":`${fmt(gate.ungated_pooled_win_pct,1)}%`),
        ].join("");
      }
    }

    async function loadAll() {
      const note = document.getElementById("loadNote");
      note.style.display = "block";
      note.textContent = "Refreshing…";
      try {
        const ctrl = new AbortController();
        // Snapshot can take 1–3 min (Yahoo quotes + earnings warm); don't abort early
        const t = setTimeout(() => ctrl.abort(), 180000);
        const res = await fetch("/api/snapshot", { signal: ctrl.signal });
        clearTimeout(t);
        if (!res.ok) throw new Error("HTTP " + res.status);
        DATA = await res.json();
        paint();
        const n = (DATA.scores||[]).length;
        const focus = DATA.focus_size ?? 0;
        if (!n && !focus) {
          note.style.display = "block";
          note.textContent = "No scan yet — tap Scan focus (or Scan liquid) to load data.";
        } else {
          note.style.display = "none";
        }
      } catch (e) {
        const msg = String(e.message||e);
        note.textContent = "Load failed: " + msg +
          (msg.includes("NaN") || msg.includes("JSON")
            ? " — snapshot had invalid numbers; hard-refresh after the next Pages deploy."
            : "");
      }
    }

    async function runScan(mode) {
      const btn = mode==="liquid" ? document.getElementById("btnScanWide")
        : (mode==="ml6" ? document.getElementById("btnScanMl6") : document.getElementById("btnScan"));
      if (!btn) return;
      btn.disabled = true;
      const label = btn.textContent;
      btn.textContent = "Scanning…";
      const note = document.getElementById("loadNote");
      note.style.display = "block";
      try {
        const start = await fetch("/api/scan?mode=" + encodeURIComponent(mode||"focus"), { method: "POST" });
        const body = await start.json().catch(() => ({}));
        if (!start.ok) {
          note.textContent = body.error || ("Scan failed HTTP " + start.status);
          return;
        }
        // Poll until latest scan appears / scan lock frees (liquid can take several minutes)
        const maxWaitMs = mode==="liquid" ? 12*60*1000 : (mode==="ml6" ? 4*60*1000 : 6*60*1000);
        const startedAt = Date.now();
        let ready = false;
        while (Date.now() - startedAt < maxWaitMs) {
          const elapsed = Math.round((Date.now() - startedAt)/1000);
          note.textContent = `Scanning ${mode||"focus"}… ${elapsed}s (Yahoo can be slow)`;
          await new Promise(r => setTimeout(r, 5000));
          try {
            const st = await fetch("/api/scan_status");
            const info = await st.json();
            if (info && info.ready) { ready = true; break; }
            if (info && info.running === false && info.has_scan) { ready = true; break; }
          } catch (_) { /* keep waiting */ }
        }
        if (!ready) note.textContent = "Scan still running — tap Reload in a minute.";
        await loadAll();
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    }

    document.getElementById("btnRefresh").onclick = loadAll;
    document.getElementById("btnScan").onclick = () => runScan("focus");
    document.getElementById("btnScanWide").onclick = () => runScan("liquid");
    const btnMl6 = document.getElementById("btnScanMl6");
    if (btnMl6) btnMl6.onclick = () => runScan("ml6");
    const btnWb = document.getElementById("btnWebullSync");
    if (btnWb) btnWb.onclick = syncWebull;

    // --- Browser BUY/SELL alerts (calls & puts) ---
    const ALERT_KEY = "signalDeskAlertsOn";
    const ALERT_SEEN = "signalDeskAlertSeen";
    let alertsEnabled = localStorage.getItem(ALERT_KEY) === "1";
    let alertSeen = new Set();
    try {
      const raw = sessionStorage.getItem(ALERT_SEEN);
      if (raw) JSON.parse(raw).forEach(k => alertSeen.add(k));
    } catch (_) {}
    let alertPrimed = alertSeen.size > 0;

    function saveAlertSeen() {
      try {
        sessionStorage.setItem(ALERT_SEEN, JSON.stringify([...alertSeen].slice(-200)));
      } catch (_) {}
    }

    function syncAlertButton() {
      const btn = document.getElementById("btnAlerts");
      if (!btn) return;
      const perm = (typeof Notification !== "undefined") ? Notification.permission : "unsupported";
      if (alertsEnabled && perm === "granted") {
        btn.textContent = "Alerts on";
        btn.classList.add("alerts-on");
      } else if (alertsEnabled && perm === "denied") {
        btn.textContent = "Alerts blocked";
        btn.classList.remove("alerts-on");
      } else {
        btn.textContent = "Enable alerts";
        btn.classList.remove("alerts-on");
      }
    }

    async function enableTradeAlerts() {
      if (typeof Notification === "undefined") {
        window.alert("This browser does not support notifications. Keep the desk tab open for on-page toasts only.");
        alertsEnabled = true;
        localStorage.setItem(ALERT_KEY, "1");
        syncAlertButton();
        return;
      }
      if (Notification.permission === "denied") {
        window.alert("Notifications are blocked for this site. Allow them in browser settings, then click Enable alerts again.");
        syncAlertButton();
        return;
      }
      if (Notification.permission !== "granted") {
        const p = await Notification.requestPermission();
        if (p !== "granted") {
          window.alert("Permission not granted — on-page toasts will still show while this tab is open.");
        }
      }
      alertsEnabled = true;
      localStorage.setItem(ALERT_KEY, "1");
      syncAlertButton();
      // Seed current board so only *new* recommendations alert after enable
      collectTradeAlerts().forEach(a => alertSeen.add(a.key));
      alertPrimed = true;
      saveAlertSeen();
      pushToast({
        kind: "buy",
        title: "Alerts armed",
        body: "Browser + on-page alerts for BUY/SELL call & put recommendations. Keep this tab open (or allow notifications).",
      });
    }

    function disableTradeAlerts() {
      alertsEnabled = false;
      localStorage.setItem(ALERT_KEY, "0");
      syncAlertButton();
    }

    function collectTradeAlerts() {
      const out = [];
      const push = (row, side, desk) => {
        if (!row || !row.symbol) return;
        const act = String(row.alert_action || row.desk_action || row.action || side || "").toUpperCase();
        const isBuy = /BUY|ENTRY|PUT_NOW|CALL_NOW|IN\b/.test(act) || side === "BUY" || row.side === "IN";
        const isSell = /SELL|EXIT|OUT\b/.test(act) || side === "SELL" || row.side === "OUT";
        if (!isBuy && !isSell) return;
        const rawRight = row.right == null || String(row.right).trim() === "" ? "" : String(row.right).trim().toUpperCase();
        const right = rawRight === "P" ? "PUT" : (rawRight ? "CALL" : (row.paper ? "SHARES" : "CALL"));
        const key = [
          isBuy ? "BUY" : "SELL",
          desk,
          String(row.symbol).toUpperCase(),
          right,
          row.contract || "",
          row.expiry || "",
          row.strike ?? "",
        ].join("|");
        const px = isBuy ? (row.ask ?? row.entry_ask) : (row.bid ?? row.mark ?? row.ask ?? row.exit_bid);
        out.push({
          key,
          desk,
          kind: isBuy ? "buy" : "sell",
          title: `${isBuy ? "BUY" : "SELL"} ${row.symbol} ${right}`,
          body: [
            desk,
            isBuy ? "IN" : "OUT",
            row.expiry || null,
            row.strike != null ? `${Number(row.strike)}${right === "PUT" ? "p" : "c"}` : null,
            px != null ? `@ $${Number(px).toFixed(2)}` : null,
            row.dte != null ? `${row.dte}DTE` : (row.dte_bucket || null),
            row.detail || row.headline || row.exit_plan || "",
          ].filter(Boolean).join(" · "),
        });
      };
      const acts = DATA.actions || {};
      const sure = DATA.sure_winners || DATA.sure || {};
      (sure.winners || sure.buy_now || []).forEach(r => {
        const tier = String(r.confidence_tier || "SURE").toUpperCase();
        const size = r.size_label || (r.go_huge ? "GO HUGE" : "SIZE UP");
        const right = String(r.right || "C").toUpperCase() === "P" ? "PUT" : "CALL";
        const key = ["SURE", tier, String(r.symbol||"").toUpperCase(), right, r.contract||"", r.expiry||"", r.strike??""].join("|");
        out.push({
          key,
          desk: "Gold Setup",
          kind: "sure",
          title: `${tier} · ${size} ${r.symbol} ${right}`,
          body: [
            "Gold Setup",
            r.source_desk || null,
            r.expiry || null,
            r.strike != null ? `${Number(r.strike)}${right === "PUT" ? "p" : "c"}` : null,
            r.ask != null ? `@ $${Number(r.ask).toFixed(2)}` : null,
            r.confidence_pct != null ? `conf ${Number(r.confidence_pct).toFixed(0)}%` : null,
            r.size_hint || r.detail || r.headline || "",
          ].filter(Boolean).join(" · "),
        });
      });
      (acts.buy_now || []).forEach(r => push(r, "BUY", "Options"));
      (acts.sell_now || []).forEach(r => push(r, "SELL", "Options"));
      (acts.just_exited || []).forEach(r => push({...r, action: "SELL_NOW"}, "SELL", "Options"));
      (acts.recent_exits || []).forEach(r => push({...r, action: "SELL_NOW"}, "SELL", "Options"));
      const lot = DATA.lottery || {};
      (lot.buy_now || []).forEach(r => push(r, "BUY", "Lottery"));
      (lot.sell_now || []).forEach(r => push(r, "SELL", "Lottery"));
      const ripAlerts = DATA.rip_radar || DATA.rip || {};
      (ripAlerts.buy_rip || ripAlerts.buy_now || []).forEach(r => push({...r, action: r.action || "BUY_RIP"}, "BUY", "RIP/META"));
      const ch = DATA.challenge || {};
      (ch.entry || []).forEach(r => push({...r, action: "ENTRY"}, "BUY", "Challenge"));
      (ch.exit || []).forEach(r => push({...r, action: "EXIT"}, "SELL", "Challenge"));
      (ch.just_exited || []).forEach(r => push({...r, action: "EXIT"}, "SELL", "Challenge"));
      // 0DTE $1K — IN · BUY PUT / OUT · SELL PUT (was missing → toast-only other desks)
      const o1k = DATA.odte_1k || {};
      (o1k.put_now || o1k.entry || o1k.in || []).forEach(r => push({...r, action: r.alert_action || "BUY_NOW", side: "IN"}, "BUY", "0DTE $1K"));
      (o1k.exit_now || o1k.exit || o1k.out || []).forEach(r => push({...r, action: r.alert_action || "SELL_NOW", side: "OUT"}, "SELL", "0DTE $1K"));
      const paperPortal = DATA.paper_portal || {};
      (paperPortal.alerts || []).forEach(r => {
        if (!r || r.log_only) return;
        const side = String(r.side || r.action || "").toUpperCase() === "SELL" ? "SELL" : "BUY";
        push(Object.assign({}, r, { action: side, paper: true, detail: r.detail || r.message || "" }), side, r.label || r.desk || "Paper");
      });
      return out;
    }

    function pushToast(alert) {
      const host = document.getElementById("alertToasts");
      if (!host) return;
      const el = document.createElement("div");
      el.className = `alert-toast ${alert.kind === "sure" ? "sure" : (alert.kind || "buy")}`;
      el.innerHTML = `<strong>${alert.title}</strong><div>${alert.body || ""}</div><div class="at-meta">Signal Desk · keep tab open for alerts</div>`;
      host.prepend(el);
      setTimeout(() => el.remove(), 12000);
    }

    function beepAlert(kind) {
      try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        const ctx = new Ctx();
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = "sine";
        o.frequency.value = kind === "sell" ? 440 : (kind === "sure" ? 880 : 660);
        g.gain.value = 0.04;
        o.connect(g); g.connect(ctx.destination);
        o.start();
        setTimeout(() => { o.stop(); ctx.close(); }, 180);
      } catch (_) {}
    }

    function fireBrowserNotification(alert) {
      if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
      try {
        const n = new Notification(alert.title, {
          body: alert.body,
          tag: alert.key.slice(0, 100),
          renotify: true,
        });
        setTimeout(() => n.close(), 12000);
      } catch (_) {}
    }

    function maybeFireTradeAlerts() {
      const alerts = collectTradeAlerts();
      if (!alertPrimed) {
        // First paint: remember current set, don't spam
        alerts.forEach(a => alertSeen.add(a.key));
        alertPrimed = true;
        saveAlertSeen();
        return;
      }
      if (!alertsEnabled) {
        alerts.forEach(a => alertSeen.add(a.key));
        saveAlertSeen();
        return;
      }
      const fresh = alerts.filter(a => !alertSeen.has(a.key));
      fresh.slice(0, 6).forEach(a => {
        alertSeen.add(a.key);
        pushToast(a);
        beepAlert(a.kind);
        fireBrowserNotification(a);
      });
      alerts.forEach(a => alertSeen.add(a.key));
      saveAlertSeen();
    }

    const btnAlerts = document.getElementById("btnAlerts");
    if (btnAlerts) {
      syncAlertButton();
      btnAlerts.onclick = () => {
        if (alertsEnabled) disableTradeAlerts();
        else enableTradeAlerts();
      };
    }

    let _loading = false;
    const _origLoad = loadAll;
    loadAll = async function() {
      if (_loading) return;
      _loading = true;
      try { await _origLoad(); } finally { _loading = false; }
    };
    loadAll();
    // Live host: poll often so BUY/SELL updates as soon as the background scan finishes.
    // Pages static: slower (file only changes on Actions deploy).
    setInterval(loadAll, window.SIGNAL_DESK_STATIC ? 180000 : 5000);
  </script>
</body>
</html>
"""

from odte_scanner.edge.page import EDGE_JS, EDGE_SECTION
from odte_scanner.scorecard.page import CLIENT_JS, SECTION_HTML
from odte_scanner.trading.golden import SURE_WINNER_CARD_JS

PAGE = PAGE.replace("/*SURE_WINNER_CARD_JS*/", SURE_WINNER_CARD_JS)
PAGE = PAGE.replace("<!--SCORECARD_SECTION-->", SECTION_HTML)
PAGE = PAGE.replace("<!--EDGE_SECTION-->", EDGE_SECTION)
PAGE = PAGE.replace("/*SCORECARD_FN*/", CLIENT_JS)
PAGE = PAGE.replace("/*EDGE_FN*/", EDGE_JS)


def _read_json(path: Path) -> dict | list | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return None


def _free_desk_disk() -> None:
    """Drop regenerable outputs so a full volume can still save ledgers.

    Stamped scans, watch dumps, option-chain caches, and ladder caches are
    rebuilt by the desk. Ledgers, the latest scan, and the single ``.corrupt``
    backup of a torn file stay on disk.
    """
    out = ROOT / "outputs"
    if not out.is_dir():
        return
    patterns = (
        "scan_*.json",
        "ml6_scan_*.json",
        "watch/watch_[0-9]*.json",
        "option_chain_cache/*.json",
        "option_chain_cache/**/*.json",
        "echo_ladders/*.json",
        "echo_ladders/**/*.json",
        "*.corrupt-*",
        "watch/*.corrupt-*",
    )
    for pattern in patterns:
        for path in out.glob(pattern):
            if not path.is_file():
                continue
            if path.name in {"watch_state.json", "latest_watch.json"}:
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("disk cleanup skipped %s: %s", path.name, exc)


def _snapshot_offline() -> bool:
    """Disk-only snapshot for GitHub Pages export (no live Yahoo fan-out)."""
    if os.environ.get("SIGNAL_DESK_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    try:
        return str(request.args.get("offline") or "").strip().lower() in {"1", "true", "yes", "on"}
    except RuntimeError:
        return False


def _tradier_live_ok() -> bool:
    """True when TRADIER_ACCESS_TOKEN is set — Pages can still pull live marks/bars."""
    try:
        from odte_scanner.data.tradier import access_token_from_env

        return bool(access_token_from_env())
    except Exception:  # noqa: BLE001
        return False


def _prioritize_action_board_rows(
    deduped: list[dict],
    win_table: dict | None,
    *,
    limit: int = 24,
) -> list[dict]:
    """Prefer hist-eligible CALL contracts so BUY NOW can clear the ≥80% gate."""
    from odte_scanner.backtest.win_rates import lookup_win_stats

    def _elig_call(c: dict) -> bool:
        if str(c.get("right") or "C").upper() == "P":
            return False
        st = lookup_win_stats(win_table, str(c.get("symbol") or ""), c.get("dte_bucket") or "0dte")
        return float(st.get("win_pct") or 0) >= 80.0 and int(st.get("trades") or 0) >= 5

    elig = [c for c in deduped if _elig_call(c)]
    elig.sort(key=lambda c: float(c.get("score") or 0), reverse=True)
    rest = [c for c in deduped if c not in elig]
    rest.sort(key=lambda c: float(c.get("score") or 0), reverse=True)
    out: list[dict] = []
    seen: set[str] = set()
    for c in elig + rest:
        key = str(
            c.get("contract")
            or f"{c.get('symbol')}-{c.get('right')}-{c.get('expiry')}-{c.get('strike')}"
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= limit:
            break
    return out


def _public_snapshot_error(exc: BaseException) -> str:
    """Short error for the client. Query secrets are not echoed."""
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(
        r"(?i)((?:api[_-]?key|secret|token|password|authorization)(['\"]?\s*[:=]\s*['\"]?))([^\s,'\"]+)",
        r"\1***",
        text,
    )
    return text[:240]


def _partial_snapshot(note: str) -> dict:
    """A board the UI can paint when the rebuild failed and nothing is cached."""
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "host": "live",
        "offline": False,
        "scores": [],
        "actions": {
            "all": [],
            "buy_now": [],
            "sell_now": [],
            "hold": [],
            "wait": [],
            "counts": {},
            "hold_rules": {},
        },
        "sure_winners": {"winners": [], "buy_now": [], "counts": {}},
        "lottery": {"buy_now": [], "sell_now": [], "counts": {}},
        "challenge": {"tickets": [], "entry": [], "exit": []},
        "horizons": {},
        "action_cards": {},
        "webull": {},
        "snapshot_degraded": True,
        "snapshot_error": (note or "snapshot unavailable")[:240],
    }


def _edge_report(scorecard: dict | None) -> dict:
    from odte_scanner.edge.view import build_edge_report

    try:
        return build_edge_report(scorecard=scorecard if isinstance(scorecard, dict) else {})
    except Exception as exc:  # noqa: BLE001
        return {
            "verdict": "Edge report failed",
            "route": [],
            "alert_desks": [],
            "kept": [],
            "muted": [],
            "option_sources": [],
            "underlying": [],
            "slices": [],
            "study": [],
            "limitations": [str(exc)[:200]],
            "error": str(exc)[:200],
        }


def _confluence_block() -> dict:
    """⚡ Confluence table. Display only. A failure is an ok:false block."""
    try:
        from odte_scanner.signals.confluence import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "events": [], "n": 0, "error": str(exc)[:200], "note": "Confluence unavailable."}


def _rip_v2_shadow_block() -> dict:
    """RIP-v2 shadow stats. Shadow only. A failure is an ok:false block."""
    try:
        from odte_scanner.signals.rip_v2_shadow import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "today": [], "shadow_only": True, "error": str(exc)[:200], "note": "RIP-v2 shadow unavailable."}


def _news_desk_block() -> dict:
    """📰 News Desk tile from disk. Alert only. A failure is an ok:false block."""
    try:
        from odte_scanner.news.desk import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "events": [], "alert_only": True, "error": str(exc)[:200], "note": "News Desk unavailable."}


def _biotech_watch_block() -> dict:
    """🧬 Biotech Catalyst Watch tile from disk. Alert only. A failure is an ok:false block."""
    try:
        from odte_scanner.news.biotech_watch import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "events": [], "alert_only": True, "error": str(exc)[:200],
                "note": "Biotech Catalyst Watch unavailable."}


def _spcx_catalyst_block() -> dict:
    """SPCX / SpaceX catalyst timeline. Alert only. A failure is an ok:false block."""
    try:
        from odte_scanner.news.spcx_catalyst import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "events": [], "alert_only": True, "orders": False, "error": str(exc)[:200],
                "note": "SPCX catalyst timeline unavailable."}


def _retest_astro_block() -> dict:
    """Retest + Astro swing scanner tile from disk. Alert only. Never an order."""
    try:
        from odte_scanner.signals.retest_astro import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "alert_only": True, "orders": False, "latest": {}, "history": [],
                "error": str(exc)[:200], "note": "Retest + Astro unavailable."}


def _spx_trap_eqh_block() -> dict:
    """SPX Trap + EQH scalp tile from disk. Alert only. Never an order."""
    try:
        from odte_scanner.signals.spx_trap_eqh import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "alert_only": True, "orders": False, "latest": {}, "history": [],
                "error": str(exc)[:200], "note": "SPX Trap + EQH unavailable."}


def _graded_path_block() -> dict:
    """Graded Path tile from disk. Alert-only / paper. Never a live order."""
    try:
        from odte_scanner.signals.graded_path_board import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "alert_only": True, "orders": False, "latest": {}, "history": [],
                "error": str(exc)[:200], "note": "Graded Path unavailable."}


def _squeeze_fire_block() -> dict:
    """Squeeze Fire study from disk. Alert only. A failure is an ok:false block."""
    try:
        from odte_scanner.signals.squeeze_fire import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "today": [], "alert_only": True, "error": str(exc)[:200]}


def _levels_card_block() -> dict:
    """Pre-market levels card (info only). One Yahoo fetch per session."""
    try:
        from odte_scanner.market.levels import public_block

        return public_block()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "info_only": True, "symbols": [], "error": str(exc)[:200]}


def _expected_move_block() -> dict:
    """Morning expected-move board from disk. The fast loop overlays a fresher one."""
    try:
        from odte_scanner.signals.expected_move import load_public_board

        board = load_public_board()
        if isinstance(board, dict):
            return board
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "symbols": [],
            "error": str(exc)[:200],
            "note": "Expected move unavailable.",
        }
    return {"ok": False, "symbols": [], "note": "Expected move prints around 8:15 CT."}


def _bullflow_block() -> dict:
    """Live Bullflow health for snapshot / scan_status. Never includes the key."""
    try:
        from odte_scanner.signals.bullflow import public_block

        block = public_block()
        if isinstance(block, dict):
            return block
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "configured": False,
            "flow_source": "yahoo",
            "connected": False,
            "last_heartbeat": None,
            "events_today": 0,
            "last_error": str(exc)[:200],
            "alert_only": True,
        }
    return {
        "ok": False,
        "configured": False,
        "flow_source": "yahoo",
        "connected": False,
        "last_heartbeat": None,
        "events_today": 0,
        "last_error": None,
        "alert_only": True,
    }


def _attach_bullflow(body: dict | None, health: dict | None = None) -> dict | None:
    """Stamp live tape health onto a snapshot without leaking credentials.

    When Bullflow is configured, replace any cached Yahoo option_flow with the
    live/backfill tape so a stale snapshot cannot be labeled bullflow.
    """
    if not isinstance(body, dict):
        return body
    info = health if isinstance(health, dict) else _bullflow_block()
    out = dict(body)
    out["bullflow"] = info
    out["flow_source"] = info.get("flow_source") or "yahoo"
    echo = out.get("echo")
    if isinstance(echo, dict):
        echo = dict(echo)
        if info.get("configured"):
            try:
                from odte_scanner.echo.flow import build_flow_leaders
                from odte_scanner.signals.bullflow import option_flow_from_tape

                tape_flow = option_flow_from_tape()
            except Exception as exc:  # noqa: BLE001
                logger.warning("bullflow live board overlay failed: %s", exc)
                tape_flow = None
            if isinstance(tape_flow, dict):
                echo["option_flow"] = tape_flow
                try:
                    echo["flow_leaders"] = build_flow_leaders(tape_flow.get("prints") or [], top_n=20)
                except Exception:  # noqa: BLE001
                    pass
            else:
                flow = echo.get("option_flow") if isinstance(echo.get("option_flow"), dict) else {}
                flow = dict(flow)
                flow["flow_source"] = out["flow_source"]
                flow["bullflow"] = info
                echo["option_flow"] = flow
        else:
            flow = echo.get("option_flow") if isinstance(echo.get("option_flow"), dict) else {}
            flow = dict(flow)
            flow.setdefault("flow_source", "yahoo")
            flow["bullflow"] = info
            echo["option_flow"] = flow
        out["echo"] = echo
    return out


def _gex_regime_block() -> dict:
    """Prior-day EOD GEX regime (cache read only; never fetches in a request)."""
    try:
        from odte_scanner.signals.gex_regime import regime_block

        return regime_block()
    except Exception as exc:  # noqa: BLE001
        return {"symbols": {}, "error": str(exc)[:200]}


def _polymarket_block() -> dict:
    """Polymarket unusual-flow monitor health for snapshot / scan_status. Alert only."""
    try:
        from odte_scanner.polymarket.monitor import public_block

        block = public_block()
        if isinstance(block, dict):
            return block
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "enabled": False, "alert_only": True, "last_error": str(exc)[:200], "recent_alerts": []}
    return {"ok": False, "enabled": False, "alert_only": True, "last_error": None, "recent_alerts": []}


def _ext_hours_blocks() -> dict:
    """AH earnings shadow + overnight bias views. Alerts/context only, no secrets."""
    out: dict = {}
    try:
        from odte_scanner.ext_hours.worker import ah_block, bias_block, gap_block

        out["ah_earnings_shadow"] = ah_block()
        out["overnight_bias"] = bias_block()
        out["earnings_gap"] = gap_block()
    except Exception as exc:  # noqa: BLE001
        out["ah_earnings_shadow"] = {"ok": False, "shadow": True, "orders_placed": 0, "last_error": type(exc).__name__}
        out["overnight_bias"] = {"ok": False, "context_only": True, "orders_placed": 0, "last_error": type(exc).__name__}
    try:
        from odte_scanner.signals.morning_sweep_shadow import block as morning_sweep_block

        out["morning_sweep_shadow"] = morning_sweep_block()
    except Exception as exc:  # noqa: BLE001
        out["morning_sweep_shadow"] = {"ok": False, "shadow_only": True, "orders_placed": 0, "last_error": type(exc).__name__}
    try:
        from odte_scanner.signals.reversal_shadow import block as reversal_shadow_block

        out["reversal_shadow"] = reversal_shadow_block()
    except Exception as exc:  # noqa: BLE001
        out["reversal_shadow"] = {"ok": False, "shadow_only": True, "orders_enabled": False, "orders_placed": 0,
                                  "last_error": type(exc).__name__}
    try:
        from odte_scanner.signals.mwf_reversal_shadow import block as mwf_reversal_block

        out["mwf_reversal_shadow"] = mwf_reversal_block()
    except Exception as exc:  # noqa: BLE001
        out["mwf_reversal_shadow"] = {"ok": False, "shadow_only": True, "orders_enabled": False, "orders_placed": 0,
                                      "last_error": type(exc).__name__}
    try:
        from odte_scanner.signals.mwf_intraday import block as mwf_intraday_block

        out["mwf_intraday"] = mwf_intraday_block()
    except Exception as exc:  # noqa: BLE001
        out["mwf_intraday"] = {"ok": False, "live_orders": False, "orders_placed": 0, "last_error": type(exc).__name__}
    return out


def _with_ext_hours(body):
    """Copy of the snapshot with the extended-hours shadow blocks attached."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    out.update(_ext_hours_blocks())
    return out


def _overlay_live(body: dict | None) -> dict | None:
    """Merge the fast-loop boards and the paper ledger into a cached snapshot."""
    if not isinstance(body, dict):
        return body
    overlaid = body
    try:
        from odte_scanner.hot_state import apply_hot_overlay

        overlaid = apply_hot_overlay(body)
    except Exception as exc:  # noqa: BLE001
        logger.warning("hot overlay failed: %s", exc)
        overlaid = body
    try:
        overlaid = _attach_bullflow(overlaid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bullflow overlay failed: %s", exc)
    overlaid = _with_ext_hours(overlaid)
    if isinstance(overlaid, dict):
        overlaid = dict(overlaid)
        overlaid["polymarket"] = _polymarket_block()
        overlaid["gex_regime"] = _gex_regime_block()
        overlaid["spcx_catalyst"] = _spcx_catalyst_block()
    return overlaid


def _annotate_snapshot(body: dict, note: str | None) -> dict:
    if not note:
        return body
    out = dict(body)
    out["snapshot_degraded"] = True
    out["snapshot_error"] = note[:240]
    return out


def create_app(config_path: str | None = None) -> Flask:
    cfg_path = str(config_path or ROOT / "config.yaml")
    cfg = load_config(cfg_path)
    try:
        from odte_scanner.trading.log_redact import install_webull_log_redaction

        install_webull_log_redaction()
    except Exception as exc:  # noqa: BLE001
        logger.warning("log redaction not installed: %s", exc)
    app = Flask(__name__)
    scan_lock = threading.Lock()
    actions_cfg = cfg.get("actions") or {}
    risk = cfg.get("risk") or {}
    # Single-flight + short TTL — UI polls ~15s; a 60s snapshot must not pile up.
    _snap_gate = threading.Lock()
    app.snap_gate = _snap_gate
    _snap_memo: dict = {"body": None, "t": 0.0}

    @app.get("/")
    def index():
        return render_template_string(PAGE)

    def _scorecard_payload() -> dict:
        from odte_scanner.scorecard.service import public_view

        view = public_view()
        if not isinstance(view, dict):
            return {}
        view = dict(view)
        try:
            from odte_scanner.desks.service import scorecard_rows

            view["paper_desks"] = scorecard_rows(cfg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper desk scorecard rows failed: %s", exc)
            view.setdefault("paper_desks", [])
        return view

    @app.get("/scorecard")
    @app.get("/scorecard.html")
    def scorecard_page():
        from odte_scanner.scorecard.page import render_scorecard_page

        return render_scorecard_page(live=True, initial=_scorecard_payload())

    @app.get("/api/scorecard")
    def scorecard_api():
        return jsonify(_scorecard_payload())

    @app.get("/api/scorecard/daily_pnl")
    def scorecard_daily_pnl_api():
        from odte_scanner.scorecard.daily_pnl import build_scorecard_daily_pnl

        return jsonify(build_scorecard_daily_pnl())

    @app.get("/api/edge")
    def edge_api():
        from odte_scanner.scorecard.service import public_view

        return jsonify(_edge_report(public_view()))

    @app.get("/scorecard/ledger.jsonl")
    def scorecard_ledger():
        from flask import Response

        from odte_scanner.scorecard.service import ledger_text

        return Response(ledger_text(), mimetype="text/plain; charset=utf-8")

    @app.get("/api/snapshot")
    def snapshot():
        import time

        # Serve stale snapshot immediately when a rebuild is slow/locked — otherwise the
        # UI paints blank while LIVE_DESK_LOOP + win-rate work holds the GIL for minutes.
        ttl = float(os.environ.get("SNAPSHOT_CACHE_SEC") or "90")
        soft_ttl = float(os.environ.get("SNAPSHOT_STALE_SEC") or "900")
        force = str(request.args.get("fresh") or "").strip().lower() in {"1", "true", "yes", "on"}
        cached = _snap_memo.get("body")
        cached_t = float(_snap_memo.get("t") or 0.0)
        if cached is None:
            disk = _read_json(ROOT / "outputs" / "last_api_snapshot.json")
            if isinstance(disk, dict) and (
                disk.get("scores") or disk.get("actions") or disk.get("sure_winners") is not None
            ):
                cached = disk
                # Age from payload time — do not stamp time.time() or a Pages seed
                # looks fresh for SNAPSHOT_CACHE_SEC after every machine restart.
                cached_t = 0.0
                try:
                    from datetime import datetime as _dt

                    ga = str(disk.get("generated_at") or "").strip()
                    if ga:
                        cached_t = _dt.fromisoformat(ga.replace("Z", "+00:00")).timestamp()
                except Exception:  # noqa: BLE001
                    cached_t = 0.0
                _snap_memo["body"] = disk
                _snap_memo["t"] = cached_t
        age = (time.time() - cached_t) if cached is not None and cached_t else 1e9
        # Never TTL-serve a pre-sure-winner / Pages-seed board on the live Fly host
        stale_shape = isinstance(cached, dict) and (
            "sure_winners" not in cached or cached.get("host") == "github-pages"
        )
        if (not force) and cached is not None and age < ttl and not stale_shape:
            return jsonify(_overlay_live(cached))

        wait_sec = float(os.environ.get("SNAPSHOT_LOCK_WAIT_SEC") or "8")
        got_lock = _snap_gate.acquire(blocking=False)
        if not got_lock:
            # Never block the browser — return last good board (even if a bit stale).
            # A Pages-shaped or older board is still better than HTTP 503.
            if cached is not None and age < soft_ttl:
                return jsonify(_overlay_live(cached))
            got_lock = _snap_gate.acquire(timeout=max(0.0, wait_sec))
            if not got_lock:
                fresh = _snap_memo.get("body")
                if isinstance(fresh, dict):
                    return jsonify(_overlay_live(fresh))
                if isinstance(cached, dict):
                    return jsonify(_overlay_live(cached))
                return jsonify(_overlay_live(_partial_snapshot("snapshot busy")))
        # True once a background rebuild owns _snap_gate; that thread releases it.
        handed_off = False
        try:
            cached = _snap_memo.get("body")
            cached_t = float(_snap_memo.get("t") or 0.0)
            age = (time.time() - cached_t) if cached is not None and cached_t else 1e9
            stale_shape = isinstance(cached, dict) and (
                "sure_winners" not in cached or cached.get("host") == "github-pages"
            )
            if (not force) and cached is not None and age < ttl and not stale_shape:
                return jsonify(_overlay_live(cached))

            def _build_snapshot_payload():
                _free_desk_disk()
                from odte_scanner.calendars import resolve_yahoo_symbol
                from odte_scanner.data.live_quotes import fetch_live_quote
                from odte_scanner.options.live_chain import refresh_candidate_quote

                offline = _snapshot_offline()
                tradier_live = _tradier_live_ok()
                # Pages sets offline=1 to skip Yahoo fan-out; Tradier still supplies live marks/bars.
                # Outside RTH, skip live quote fan-out — scan marks paint the board in seconds.
                tape_ok = (not offline) or tradier_live
                try:
                    from odte_scanner.live_desk import _in_rth_window

                    if tape_ok and not _in_rth_window(extended=True):
                        tape_ok = False
                except Exception:  # noqa: BLE001
                    pass
                # Option-chain fan-out stays on ?fresh=1 so a normal poll stays fast.
                # Equity tape for every ~60+ board name runs on every RTH rebuild,
                # including the alert pulse (offline=1 with Tradier configured).
                live_marks = bool(tape_ok and force)
                scan = _read_json(ROOT / "outputs" / "latest_scan.json") or {}
                watch = _read_json(ROOT / "outputs" / "watch" / "latest_watch.json")
                ledger_path = Path(cfg.get("paper_trading", {}).get("ledger_path", "outputs/paper_ledger.json"))
                if not ledger_path.is_absolute():
                    ledger_path = ROOT / ledger_path
                ledger = _read_json(ledger_path)
                quotes = dict((watch or {}).get("quotes") or {})

                merged: list[dict] = []
                for key in (
                    "option_candidates",
                    "call_candidates_0dte",
                    "call_candidates_weekly",
                    "call_candidates",
                    "put_candidates_0dte",
                    "put_candidates_weekly",
                    "put_candidates",
                ):
                    for c in scan.get(key) or []:
                        merged.append(dict(c))
                deduped: list[dict] = []
                seen: set[str] = set()
                for item in merged:
                    key = item.get("contract") or f"{item.get('symbol')}-{item.get('right')}-{item.get('expiry')}-{item.get('strike')}"
                    if key in seen:
                        continue
                    seen.add(key)
                    deduped.append(item)

                win_table = scan.get("win_rates") or load_win_rate_table()
                # Merge full cache so challenge can see mid/small hist beyond this scan slice
                try:
                    cached_wr = load_win_rate_table()
                    if cached_wr and isinstance(win_table, dict):
                        merged_syms = dict(cached_wr.get("symbols") or {})
                        merged_syms.update(win_table.get("symbols") or {})
                        win_table = {**cached_wr, **win_table, "symbols": merged_syms}
                    elif cached_wr and not win_table:
                        win_table = cached_wr
                except Exception:  # noqa: BLE001
                    pass
                # Prefer scan/disk win rates — rebuilding here blocks the UI for minutes
                if not win_table:
                    try:
                        win_table = load_win_rate_table() or {}
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("win rates unavailable: %s", exc)
                        win_table = {}

                board_rows = _prioritize_action_board_rows(deduped, win_table, limit=24)
                syms = sorted({str(c.get("symbol")) for c in board_rows if c.get("symbol")})
                # Also include action-card symbols for win rates
                for bucket in (scan.get("action_cards") or {}).values():
                    for t in bucket or []:
                        if t.get("symbol"):
                            syms.append(str(t["symbol"]))
                syms = sorted(set(syms))
                aliases = {s: resolve_yahoo_symbol(s, cfg) for s in syms}

                # Challenge hist coverage is filled by live desk scans / boot warm — never here.
                # ensure_challenge_win_table() rebuilds Yahoo hist and used to block this endpoint
                # for minutes on cold Fly hosts (keys valid, board still blank).

                # Challenge-eligible + DRAM/memory sleeve need live/cache quotes (often outside focus)
                challenge_syms: list[str] = []
                dram_syms: list[str] = []
                try:
                    from odte_scanner.challenge.million import _eligible_rows
                    from odte_scanner.data.universe import challenge_hist_universe, dram_memory_universe, liquid_universe

                    # Only pull challenge/DRAM live quotes when we already have scan scores —
                    # otherwise empty first paint waits minutes on Yahoo and the UI aborts.
                    has_scan_scores = bool(scan.get("scores"))
                    # Cap live quote fan-out — full challenge/DRAM sleeves make snapshot >3 min
                    if has_scan_scores:
                        challenge_syms = [
                            str(r["symbol"])
                            for r in _eligible_rows(win_table if isinstance(win_table, dict) else None)[
                                : max(12, int(actions_cfg.get("challenge_max_tickets", 8)) + 4)
                            ]
                        ]
                        if len(challenge_syms) < 4:
                            challenge_syms = sorted(
                                set(challenge_syms) | set(challenge_hist_universe()[:12])
                            )
                    dram_syms = dram_memory_universe()[:4] if has_scan_scores else []
                    # Aliases for full liquid universe (earnings/volume board — no extra quotes)
                    for s in liquid_universe():
                        aliases.setdefault(s, resolve_yahoo_symbol(s, cfg))
                except Exception:  # noqa: BLE001
                    challenge_syms = []
                    dram_syms = []
                from odte_scanner.data.live_quotes import board_quote_symbols

                quote_floor = float(actions_cfg.get("live_quote_min_score", 60))
                quote_cap = int(actions_cfg.get("live_quote_max", 40))
                quote_syms = (
                    []
                    if not tape_ok
                    else board_quote_symbols(
                        deduped,
                        extra=[*challenge_syms[:12], *dram_syms],
                        min_score=quote_floor,
                        limit=quote_cap,
                    )
                )
                # Always refresh CORE mega tape — even when default polls skip option fan-out.
                # ORCL Oct 13 miss: +4.4% session but quotes empty → RIP_COOL / no chain fallback.
                try:
                    from odte_scanner.signals.rip_radar import MEGA_RIP_SYMBOLS

                    mega_on_board = {
                        str(c.get("symbol") or "").upper()
                        for c in board_rows
                        if str(c.get("symbol") or "").upper() in MEGA_RIP_SYMBOLS
                    }
                    mega_on_board |= {
                        str(s.get("symbol") or "").upper()
                        for s in (scan.get("scores") or [])
                        if str(s.get("symbol") or "").upper() in MEGA_RIP_SYMBOLS
                    }
                    # Cap mega quote fan-out (full MEGA set is ~30 names)
                    mega_cap = int(actions_cfg.get("mega_quote_max", 24))
                    quote_syms = sorted(set(quote_syms) | set(sorted(mega_on_board)[:mega_cap]))
                except Exception:  # noqa: BLE001
                    pass
                # Earnings gappers (all of today's reporters, not just board names scoring >= 60)
                # always get live quotes — Dec 2 2026: GTLB/CRDO sat on yesterday's close.
                if tape_ok:
                    try:
                        from odte_scanner.ext_hours.worker import gap_quote_symbols

                        quote_syms = sorted(set(quote_syms) | set(gap_quote_symbols(40)))
                    except Exception:  # noqa: BLE001
                        pass
                if quote_syms and actions_cfg.get("rip_min_market_pct") is not None:
                    # RIP market tailwind gate reads QQQ's session change.
                    quote_syms = sorted(set(quote_syms) | {"QQQ"})
                for s in quote_syms:
                    aliases.setdefault(s, resolve_yahoo_symbol(s, cfg))

                if quote_syms:
                    from odte_scanner.data.live_quotes import fetch_live_quotes

                    for sym, q in fetch_live_quotes(
                        quote_syms,
                        aliases=aliases,
                        attach_momentum=True,
                    ).items():
                        quotes[sym] = q.to_dict()

                refreshed: list[dict] = []

                def _apply_equity_tape(out: dict, sym: str) -> None:
                    q = quotes.get(sym)
                    if not q:
                        return
                    out["live_change_pct"] = q.get("session_change_pct")
                    if out["live_change_pct"] is None:
                        out["live_change_pct"] = q.get("change_pct")
                    out["live_last"] = q.get("last")
                    if q.get("mom_5m_pct") is not None:
                        out["mom_5m_pct"] = q.get("mom_5m_pct")
                    if q.get("mom_15m_pct") is not None:
                        out["mom_15m_pct"] = q.get("mom_15m_pct")

                def _refresh(item: dict) -> dict:
                    # Equity tape always overlays; when Tradier is live also refresh option marks
                    # so BUY NOW / WAIT see real bid/ask (scan-time Yahoo asks go stale on Pages).
                    out = dict(item)
                    ask = item.get("ask")
                    has_mark = ask is not None and float(ask or 0) > 0
                    contract = item.get("contract")
                    synthetic = bool(item.get("synthetic")) or (
                        isinstance(contract, str) and contract.endswith("_SYN")
                    )
                    out["quote_stale"] = synthetic or not has_mark
                    sym = str(item.get("symbol"))
                    _apply_equity_tape(out, sym)
                    if live_marks and item.get("expiry") and item.get("strike") is not None:
                        try:
                            refreshed_opt = refresh_candidate_quote(
                                out,
                                yahoo_symbol=aliases.get(sym),
                            )
                            out.update(refreshed_opt)
                            if float(out.get("ask") or 0) > 0:
                                out["quote_stale"] = False
                                out["synthetic"] = False
                        except Exception:  # noqa: BLE001
                            pass
                    return out

                # Cap live option fan-out — Tradier OCC quotes are fast but still N calls
                refresh_cap = 16 if live_marks else len(board_rows)
                with ThreadPoolExecutor(max_workers=6) as pool:
                    futs = [pool.submit(_refresh, item) for item in board_rows[:refresh_cap]]
                    for fut in as_completed(futs):
                        refreshed.append(fut.result())
                # Keep remaining board rows without live option refresh
                if refresh_cap < len(board_rows):
                    for item in board_rows[refresh_cap:]:
                        out = dict(item)
                        ask = item.get("ask")
                        has_mark = ask is not None and float(ask or 0) > 0
                        contract = item.get("contract")
                        synthetic = bool(item.get("synthetic")) or (
                            isinstance(contract, str) and contract.endswith("_SYN")
                        )
                        out["quote_stale"] = synthetic or not has_mark
                        sym = str(item.get("symbol"))
                        _apply_equity_tape(out, sym)
                        refreshed.append(out)

                refreshed.sort(key=lambda c: float(c.get("score") or 0), reverse=True)

                # Mega 0–1 DTE prefer: Options board was attaching fat monthlies (META/MSFT
                # Nov $15–$28 asks) while 1DTE near-money existed — replace when DTE>1 or ask fat.
                if bool(actions_cfg.get("mega_prefer_short_dte", True)):
                    try:
                        from odte_scanner.signals.rip_radar import (
                            MEGA_RIP_SYMBOLS,
                            pick_rip_continuation_call,
                        )

                        max_mega_fetch = int(actions_cfg.get("mega_short_dte_max_fetch", 6))
                        max_ask_mega = float(actions_cfg.get("mega_short_dte_max_ask", 8.0))
                        fetched_m = 0
                        by_sym: dict[str, int] = {}
                        for i, row in enumerate(refreshed):
                            sym = str(row.get("symbol") or "").upper()
                            if sym not in MEGA_RIP_SYMBOLS:
                                continue
                            if str(row.get("right") or "C").upper() == "P":
                                continue
                            dte_i = int(row.get("dte") if row.get("dte") is not None else 99)
                            ask_i = float(row.get("ask") or 0)
                            bucket = str(row.get("dte_bucket") or "").lower()
                            needs = (
                                dte_i > 1
                                or ask_i <= 0
                                or ask_i > max_ask_mega
                                or bucket in {"monthly", "swing"}
                            )
                            if not needs:
                                continue
                            if fetched_m >= max_mega_fetch:
                                break
                            if sym in by_sym:
                                continue
                            q = quotes.get(sym) or {}
                            spot = float(q.get("last") or row.get("spot") or row.get("live_last") or 0)
                            if spot <= 0:
                                for srow in scan.get("scores") or []:
                                    if str(srow.get("symbol") or "").upper() == sym:
                                        spot = float(srow.get("last_price") or srow.get("entry") or 0)
                                        break
                            if spot <= 0:
                                continue
                            aliases.setdefault(sym, resolve_yahoo_symbol(sym, cfg))
                            picked = pick_rip_continuation_call(
                                sym,
                                spot,
                                yahoo_symbol=aliases.get(sym),
                                max_weekly_dte=int(actions_cfg.get("mega_short_dte_max_weekly", 7)),
                                min_ask=float(actions_cfg.get("sure_winners_min_ask", 0.15)),
                                max_ask=max_ask_mega,
                                max_otm_pct=float(actions_cfg.get("rip_max_otm_pct", 5.5)),
                                prefer_otm=bool(actions_cfg.get("rip_prefer_otm", True)),
                                max_itm_pct=float(actions_cfg.get("rip_max_itm_pct", 0.35)),
                            )
                            if not picked or not picked.get("ask"):
                                continue
                            picked_dte = int(
                                picked.get("dte") if picked.get("dte") is not None else 99
                            )
                            # Never stamp mega_short_dte onto another monthly
                            if picked_dte > int(actions_cfg.get("mega_short_dte_max_weekly", 7)):
                                continue
                            if picked_dte >= dte_i and ask_i > 0 and ask_i <= max_ask_mega:
                                continue
                            refreshed[i] = {
                                **row,
                                **picked,
                                "score": row.get("score") or row.get("ensemble_score"),
                                "live_change_pct": row.get("live_change_pct")
                                or q.get("session_change_pct")
                                or q.get("change_pct"),
                                "spot": spot,
                                "mega_short_dte": True,
                            }
                            by_sym[sym] = i
                            fetched_m += 1
                        # Also inject megas that have scores but no board row yet
                        have = {str(r.get("symbol") or "").upper() for r in refreshed}
                        for srow in scan.get("scores") or []:
                            if fetched_m >= max_mega_fetch:
                                break
                            sym = str(srow.get("symbol") or "").upper()
                            if sym not in MEGA_RIP_SYMBOLS or sym in have or sym in by_sym:
                                continue
                            ens = float(srow.get("ensemble_score") or 0)
                            if ens < float(actions_cfg.get("wait_score", 62)):
                                continue
                            q = quotes.get(sym) or {}
                            spot = float(q.get("last") or srow.get("last_price") or srow.get("entry") or 0)
                            if spot <= 0:
                                continue
                            aliases.setdefault(sym, resolve_yahoo_symbol(sym, cfg))
                            picked = pick_rip_continuation_call(
                                sym,
                                spot,
                                yahoo_symbol=aliases.get(sym),
                                max_weekly_dte=int(actions_cfg.get("mega_short_dte_max_weekly", 7)),
                                min_ask=float(actions_cfg.get("sure_winners_min_ask", 0.15)),
                                max_ask=max_ask_mega,
                                max_otm_pct=float(actions_cfg.get("rip_max_otm_pct", 5.5)),
                                prefer_otm=bool(actions_cfg.get("rip_prefer_otm", True)),
                                max_itm_pct=float(actions_cfg.get("rip_max_itm_pct", 0.35)),
                            )
                            if not picked or not picked.get("ask"):
                                continue
                            refreshed.append(
                                {
                                    **picked,
                                    "score": ens,
                                    "ensemble_score": ens,
                                    "live_change_pct": q.get("session_change_pct") or q.get("change_pct"),
                                    "spot": spot,
                                    "mega_short_dte": True,
                                    "right": "C",
                                }
                            )
                            have.add(sym)
                            fetched_m += 1
                        if fetched_m:
                            refreshed.sort(
                                key=lambda c: float(c.get("score") or 0), reverse=True
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("mega short-DTE prefer skipped: %s", exc)

                jcfg = cfg.get("journal") or {}
                insights = None
                journal_sync = None
                journal = None
                journal_opens: list[dict] = []
                marks: dict[str, float] = {}
                if jcfg.get("enabled", True):
                    from odte_scanner.options.live_chain import fetch_live_option_quote
                    from odte_scanner.trading.journal import SignalJournal

                    jpath = Path(jcfg.get("path", "outputs/signal_journal.json"))
                    if not jpath.is_absolute():
                        jpath = ROOT / jpath
                    journal = SignalJournal(
                        jpath, starting_cash=float(jcfg.get("starting_cash", 5000))
                    )
                    # Always create an empty journal file so Pages export can copy it
                    if not jpath.exists():
                        journal.save()
                    else:
                        # One-shot: closed trades that cited live ask but booked exit=entry ($0 P&L)
                        journal.reprice_flat_exits_from_reasons()
                    # Mark open journal calls FIRST so TP/SL / SELL NOW see live premium
                    open_syms_for_quotes: list[str] = []
                    if live_marks:
                        for t in journal.book.trades:
                            if t.status != "open":
                                continue
                            open_syms_for_quotes.append(t.symbol)
                            aliases.setdefault(t.symbol, resolve_yahoo_symbol(t.symbol, cfg))
                            if t.expiry and t.strike is not None:
                                opt_right = "put" if str(getattr(t, "right", "C") or "C").upper() == "P" else "call"
                                q = fetch_live_option_quote(
                                    t.symbol,
                                    t.expiry,
                                    float(t.strike),
                                    yahoo_symbol=aliases.get(t.symbol) or resolve_yahoo_symbol(t.symbol, cfg),
                                    right=opt_right,
                                )
                                if q:
                                    if q.bid > 0 and q.ask > 0:
                                        marks[t.contract] = (q.bid + q.ask) / 2
                                    elif q.bid > 0:
                                        marks[t.contract] = q.bid
                                    elif q.ask > 0:
                                        marks[t.contract] = q.ask
                        # Underlying tape for open positions (exit on dumps / soft wall)
                        for sym in sorted(set(open_syms_for_quotes)):
                            if sym in quotes:
                                continue
                            try:
                                lq = fetch_live_quote(sym, yahoo_symbol=aliases.get(sym))
                                if lq:
                                    quotes[sym] = lq.to_dict()
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        # Pages offline without Tradier: mark from matching board asks so open P&L is not blank
                        by_contract = {
                            str(c.get("contract") or ""): c for c in refreshed if c.get("contract")
                        }
                        for t in journal.book.trades:
                            if t.status != "open":
                                continue
                            c = by_contract.get(t.contract) or {}
                            px = None
                            for key in ("bid", "ask", "mid", "mark"):
                                if c.get(key) is not None and float(c.get(key) or 0) > 0:
                                    px = float(c[key])
                                    break
                            if px is None and t.mark and float(t.mark) > 0:
                                px = float(t.mark)
                            if px is None and t.entry_ask and float(t.entry_ask) > 0:
                                px = float(t.entry_ask)
                            if px is not None:
                                marks[t.contract] = px
                    if marks:
                        journal.mark_open(marks)
                    # Enrich open rows with bid=mark for decide_exit premium P&L
                    journal_opens = []
                    for t in journal.book.trades:
                        if t.status != "open":
                            continue
                        row = t.to_dict()
                        if row.get("mark") is not None:
                            row["bid"] = row.get("bid") or row["mark"]
                            row["entry"] = row.get("entry_ask")
                        journal_opens.append(row)

                red_flag_snapshot = scan.get("red_flag")
                rf_cfg = cfg.get("red_flag") or {}
                if rf_cfg.get("enabled", True) and not offline:
                    try:
                        from odte_scanner.signals.red_flag import analyze_red_flag

                        rf_sym = str(rf_cfg.get("symbol") or (cfg.get("regime") or {}).get("spy") or "SPY")
                        red_flag_snapshot = analyze_red_flag(
                            rf_sym,
                            yahoo_symbol=rf_cfg.get("yahoo_symbol")
                            or resolve_yahoo_symbol(rf_sym, cfg),
                            otm_min_pct=float(rf_cfg.get("otm_min_pct", 0.15)),
                            otm_max_pct=float(rf_cfg.get("otm_max_pct", 2.5)),
                            min_oi=int(rf_cfg.get("min_oi", 500)),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Red Flag live refresh failed: %s", exc)

                free_dealer = None
                if not offline:
                    try:
                        from odte_scanner.signals.free_feeds import build_free_dealer_cockpit

                        free_dealer = build_free_dealer_cockpit()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Free dealer cockpit failed: %s", exc)
                        free_dealer = {"ok": False, "error": str(exc)}
                else:
                    free_dealer = scan.get("free_dealer") or {"ok": False, "error": "offline"}

                # Pages snapshot has no 5m tape. buy_score 72 left hist-gated names in WAIT.
                pages_buy_score = float(
                    actions_cfg.get("wait_score", 62) if offline else actions_cfg.get("buy_score", 70)
                )
                weekly_buy_score = float(
                    actions_cfg.get(
                        "weekly_buy_score",
                        actions_cfg.get("wait_score", 62) if offline else 65,
                    )
                )
                rsi_soft_buy_score = float(
                    actions_cfg.get("rsi_soft_buy_score", 69)
                )

                from odte_scanner.echo.flow_snapshot import flow_leaders_from_cache
                from odte_scanner.signals.unusual_whales import (
                    api_key_from_env,
                    build_uw_desk_context,
                    merge_flow_leaders,
                )

                flow_top_n = int(actions_cfg.get("flow_leaders_top_n", 12))
                flow_leaders = flow_leaders_from_cache(top_n=max(flow_top_n, 20))
                # Unusual Whales desk pack — flow + market tide + dark pool (even on Pages offline)
                uw_flow: dict = {"ok": False, "configured": bool(api_key_from_env()), "skipped": True}
                market_tide: dict = {}
                darkpool_symbols: list[str] = []
                try:
                    if api_key_from_env():
                        # Cap expiry/intraday enrich — greek-by-expiry + flow-per-expiry per ticker
                        uw_focus = [
                            str(s).upper()
                            for s in (actions_cfg.get("uw_focus_tickers") or [])
                            if s
                        ]
                        if not uw_focus:
                            # Prefer sticky level-watch + a few mega RIP names for desk context
                            uw_focus = ["AMAT", "AMD", "TSM", "NVDA"]
                        uw_contracts = [
                            str(c).upper()
                            for c in (actions_cfg.get("uw_focus_contracts") or [])
                            if c
                        ]
                        uw_flow = build_uw_desk_context(
                            flow_limit=int(actions_cfg.get("uw_flow_limit", 100)),
                            min_premium=float(actions_cfg.get("uw_min_premium", 50_000)),
                            timeout=float(actions_cfg.get("uw_timeout_sec", 18)),
                            focus_tickers=uw_focus[: int(actions_cfg.get("uw_max_focus_tickers", 4))],
                            focus_contracts=uw_contracts[: int(actions_cfg.get("uw_max_focus_contracts", 2))],
                            max_focus_tickers=int(actions_cfg.get("uw_max_focus_tickers", 4)),
                            max_focus_contracts=int(actions_cfg.get("uw_max_focus_contracts", 2)),
                        )
                        market_tide = uw_flow.get("market_tide") or {}
                        darkpool_symbols = list((uw_flow.get("darkpool") or {}).get("symbols") or [])
                        if uw_flow.get("ok"):
                            flow_leaders = merge_flow_leaders(flow_leaders, uw_flow, prefer_uw=True)
                            logger.info(
                                "UW desk ok alerts=%s bullish=%s bearish=%s tide=%s dp=%s",
                                uw_flow.get("alerts_n"),
                                len(uw_flow.get("bullish_calls") or []),
                                len(uw_flow.get("bearish_puts") or []),
                                market_tide.get("sentiment"),
                                len(darkpool_symbols),
                            )
                        else:
                            logger.warning(
                                "UW desk not active configured=%s err=%s",
                                uw_flow.get("configured"),
                                uw_flow.get("error"),
                            )
                    else:
                        logger.warning("UW flow skipped — UNUSUAL_WHALES_API_KEY not set")
                        uw_flow = {
                            "ok": False,
                            "configured": False,
                            "skipped": True,
                            "error": "UNUSUAL_WHALES_API_KEY not set",
                            "source": "unusual_whales",
                        }
                except Exception as exc:  # noqa: BLE001
                    logger.warning("unusual_whales desk failed: %s", exc)
                    uw_flow = {
                        "ok": False,
                        "configured": bool(api_key_from_env()),
                        "error": str(exc),
                        "source": "unusual_whales",
                    }
                # When UW is live, always enforce flow confirm on BUY NOW
                require_flow = bool(actions_cfg.get("require_flow_confirm", False)) or bool(
                    uw_flow.get("ok")
                )
                flow_board_kw = dict(
                    flow_leaders=flow_leaders,
                    require_flow_confirm=require_flow,
                    flow_leaders_top_n=max(flow_top_n, 20) if uw_flow.get("ok") else flow_top_n,
                    flow_min_net_score=float(actions_cfg.get("flow_min_net_score", 8.0)),
                    flow_min_tier=str(actions_cfg.get("flow_min_tier", "aggressive")),
                    flow_require_vol_gt_oi=bool(actions_cfg.get("flow_require_vol_gt_oi", False)),
                    market_tide=market_tide if market_tide.get("ok") else None,
                )
                flow_gate_journal = bool(jcfg.get("require_flow_gate", False)) and require_flow

                def _uw_annotate_board(
                    board: dict,
                    *,
                    keys: tuple[str, ...] = ("buy_now",),
                    hard_block: bool = True,
                    right_default: str = "C",
                ) -> dict:
                    """Stamp Unusual Whales confirm/veto onto desk lane rows."""
                    if not isinstance(board, dict) or not uw_flow.get("ok"):
                        return board
                    from odte_scanner.signals.flow_gate import annotate_dict_with_uw

                    for key in keys:
                        rows = board.get(key)
                        if not isinstance(rows, list):
                            continue
                        board[key] = [
                            annotate_dict_with_uw(
                                r,
                                flow_leaders=flow_board_kw.get("flow_leaders"),
                                market_tide=flow_board_kw.get("market_tide"),
                                darkpool_symbols=darkpool_symbols,
                                hard_block=hard_block,
                                right_default=right_default,
                            )
                            if isinstance(r, dict)
                            else r
                            for r in rows
                        ]
                    board["uw_annotated"] = True
                    return board

                # Shared loss cooldown for Options BUY NOW (journal + rec-log + challenge).
                # Challenge-only cooldown left META weekly losers reappearing on BUY NOW.
                from odte_scanner.signals.loss_cooldown import (
                    collect_loss_blocks,
                    loss_rows_from_journal_trades,
                    loss_rows_from_rec_log,
                )

                loss_cd_days = float(
                    actions_cfg.get(
                        "buy_now_loss_cooldown_days",
                        actions_cfg.get("challenge_loss_cooldown_days", 5),
                    )
                )
                loss_ct_days = float(actions_cfg.get("buy_now_contract_cooldown_days", 45))
                loss_rows: list[dict] = []
                if journal is not None:
                    loss_rows.extend(
                        loss_rows_from_journal_trades([t.to_dict() for t in journal.book.trades])
                    )
                # One RecommendationLog per rebuild: the loss-cooldown read and the
                # history sync below share it instead of loading the file twice.
                rlog_shared = None
                try:
                    from odte_scanner.trading.rec_log import RecommendationLog

                    rec_path_early = Path(actions_cfg.get("rec_log_path", "outputs/recommendation_log.json"))
                    if not rec_path_early.is_absolute():
                        rec_path_early = ROOT / rec_path_early
                    if rec_path_early.exists():
                        rlog_early = RecommendationLog(rec_path_early)
                        rlog_shared = rlog_early
                        loss_rows.extend(loss_rows_from_rec_log(rlog_early.board(limit=200)))
                        by_sec = {}
                        for sec in ("lottery", "weekly", "odte", "swing", "challenge", "odte_1k"):
                            by_sec[sec] = rlog_early.board(section=sec, limit=80)
                        loss_rows.extend(loss_rows_from_rec_log({"by_section": by_sec}))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("loss cooldown rec-log load failed: %s", exc)
                try:
                    ch_path = Path(actions_cfg.get("challenge_ledger_path", "outputs/challenge_ledger.json"))
                    if not ch_path.is_absolute():
                        ch_path = ROOT / ch_path
                    ch_raw = _read_json(ch_path) or {}
                    loss_rows.extend(loss_rows_from_journal_trades(ch_raw.get("trades") or []))
                except Exception:  # noqa: BLE001
                    pass
                loss_cooldown_syms, loss_cooldown_cts = collect_loss_blocks(
                    loss_rows,
                    cooldown_days=loss_cd_days,
                    contract_cooldown_days=loss_ct_days,
                )
                loss_board_kw = dict(
                    loss_cooldown_symbols=loss_cooldown_syms,
                    loss_cooldown_contracts=loss_cooldown_cts,
                )

                from odte_scanner.signals.exit_rules import challenge_uses_tp100, load_exit_rules

                _exit_rules = load_exit_rules((cfg.get("live_trading") or {}).get("exits"))
                actions = build_action_board(
                    candidates=refreshed,
                    scores=scan.get("scores") or [],
                    quotes=quotes,
                    ledger=ledger if isinstance(ledger, dict) else None,
                    journal_opens=journal_opens,
                    buy_score=pages_buy_score,
                    wait_score=float(actions_cfg.get("wait_score", 62)),
                    weekly_buy_score=weekly_buy_score,
                    rsi_soft_buy_score=rsi_soft_buy_score,
                    sell_score=float(actions_cfg.get("sell_score", 48)),
                    stop_loss_pct=float(risk.get("stop_loss_pct", 50)),
                    take_profit_pct=float(risk.get("take_profit_pct", 80)),
                    exit_rules=_exit_rules,
                    max_chase_pct=float(actions_cfg.get("max_chase_pct", 2.5)),
                    win_rate_table=win_table,
                    min_hist_win_pct=float(actions_cfg.get("min_hist_win_pct", 80)),
                    min_hist_win_samples=int(actions_cfg.get("min_hist_win_samples", 5)),
                    require_hist_win=bool(actions_cfg.get("require_hist_win", True)),
                    mega_min_hist_win_pct=(
                        float(actions_cfg["mega_min_hist_win_pct"])
                        if actions_cfg.get("mega_min_hist_win_pct") is not None
                        else 50.0
                    ),
                    mega_rip_live_pct=float(actions_cfg.get("mega_rip_live_pct", 1.0)),
                    weekly_max_hold_days=int(actions_cfg.get("weekly_max_hold_days", 7)),
                    odte_flatten_et=str(actions_cfg.get("odte_flatten_et") or "15:45"),
                    # Pages offline has no live tape — still allow gated BUY so journal/exits can run
                    require_live_confirm=not offline,
                    red_flag=red_flag_snapshot,
                    **flow_board_kw,
                    **loss_board_kw,
                )

                if journal is not None:
                    from odte_scanner.trading.insights import build_insights

                    journal_sync = journal.sync_from_actions(
                        actions,
                        max_risk_usd=float(jcfg.get("max_risk_per_trade_usd", 250)),
                        auto_enter=bool(jcfg.get("auto_enter", True)),
                        auto_exit=bool(jcfg.get("auto_exit", True)),
                        require_flow_gate=flow_gate_journal,
                        rth_only=bool(jcfg.get("rth_entries_only", True)),
                    )
                    # If we just opened fills, rebuild SELL NOW (TP/SL/clock) against new opens
                    if journal_sync and journal_sync.get("entered"):
                        journal_opens = []
                        for t in journal.book.trades:
                            if t.status != "open":
                                continue
                            row = t.to_dict()
                            if row.get("mark") is not None:
                                row["bid"] = row.get("bid") or row["mark"]
                                row["entry"] = row.get("entry_ask")
                            journal_opens.append(row)
                        actions = build_action_board(
                            candidates=refreshed,
                            scores=scan.get("scores") or [],
                            quotes=quotes,
                            ledger=ledger if isinstance(ledger, dict) else None,
                            journal_opens=journal_opens,
                            buy_score=pages_buy_score,
                            wait_score=float(actions_cfg.get("wait_score", 62)),
                            weekly_buy_score=weekly_buy_score,
                            rsi_soft_buy_score=rsi_soft_buy_score,
                            sell_score=float(actions_cfg.get("sell_score", 48)),
                            stop_loss_pct=float(risk.get("stop_loss_pct", 50)),
                            take_profit_pct=float(risk.get("take_profit_pct", 80)),
                            max_chase_pct=float(actions_cfg.get("max_chase_pct", 2.5)),
                            win_rate_table=win_table,
                            min_hist_win_pct=float(actions_cfg.get("min_hist_win_pct", 80)),
                            min_hist_win_samples=int(actions_cfg.get("min_hist_win_samples", 5)),
                            require_hist_win=bool(actions_cfg.get("require_hist_win", True)),
                            mega_min_hist_win_pct=(
                                float(actions_cfg["mega_min_hist_win_pct"])
                                if actions_cfg.get("mega_min_hist_win_pct") is not None
                                else 50.0
                            ),
                            mega_rip_live_pct=float(actions_cfg.get("mega_rip_live_pct", 1.0)),
                            weekly_max_hold_days=int(actions_cfg.get("weekly_max_hold_days", 7)),
                            odte_flatten_et=str(actions_cfg.get("odte_flatten_et") or "15:45"),
                            require_live_confirm=not offline,
                            red_flag=red_flag_snapshot,
                            **flow_board_kw,
                            **loss_board_kw,
                        )
                        more = journal.sync_from_actions(
                            actions,
                            max_risk_usd=float(jcfg.get("max_risk_per_trade_usd", 250)),
                            auto_enter=False,
                            auto_exit=bool(jcfg.get("auto_exit", True)),
                        )
                        if more.get("exited"):
                            journal_sync = dict(journal_sync)
                            journal_sync["exited"] = list(journal_sync.get("exited") or []) + list(more["exited"])
                            journal_sync["performance"] = more.get("performance") or journal_sync.get("performance")
                    # Re-mark after exits so open MTM / equity stay current
                    if marks:
                        still = {t.contract: marks[t.contract] for t in journal.book.trades if t.status == "open" and t.contract in marks}
                        if still:
                            journal.mark_open(still)
                    insights = build_insights(journal=journal, actions=actions, win_rates=win_table)
                    # Attach just-closed exits onto actions so UI shows EXIT + P&L this cycle
                    if journal_sync and journal_sync.get("exited"):
                        actions = dict(actions)
                        actions["just_exited"] = journal_sync["exited"]
                        actions["counts"] = dict(actions.get("counts") or {})
                        actions["counts"]["just_exited"] = len(journal_sync["exited"])
                    else:
                        # Keep closed history visible even when this cycle had no new exits
                        closed = (insights or {}).get("closed_trades") or []
                        if closed and not (actions.get("just_exited")):
                            actions = dict(actions)
                            actions["recent_exits"] = closed[:8]

                from odte_scanner.options.explosive import build_explosive_board, build_radar_wing_board
                from odte_scanner.signals.lottery import build_lottery_board
                from odte_scanner.signals.radar import build_radar_board

                # Lottery / parabolic 0DTE–1DTE tickets (e.g. cheap calls that can 3×–100× on a rip)
                explosive = build_explosive_board(
                    refreshed,
                    scores=scan.get("scores") or [],
                    quotes=quotes,
                    aliases=aliases,
                    enrich_live=False,  # live option enrich is too slow for interactive snapshot
                    per_symbol=2,
                    max_total=24,
                )

                open_lottery_trades: list[dict] = []
                if journal is not None:
                    open_lottery_trades.extend(
                        [t.to_dict() for t in journal.book.trades if t.status == "open"]
                    )
                elif insights and isinstance(insights, dict):
                    open_lottery_trades.extend(insights.get("open_positions") or [])
                # Also fold paper ledger opens (0DTE-style) for SELL NOW
                if isinstance(ledger, dict):
                    seen_c = {str(t.get("contract")) for t in open_lottery_trades if t.get("contract")}
                    for t in ledger.get("trades") or []:
                        if t.get("status") == "open" and str(t.get("contract") or "") not in seen_c:
                            open_lottery_trades.append(t)

                lottery = build_lottery_board(
                    explosive,
                    quotes=quotes,
                    scores=scan.get("scores") or [],
                    open_trades=open_lottery_trades,
                    min_lottery_score=float(actions_cfg.get("lottery_min_score", 62)),
                    min_confirms=int(actions_cfg.get("lottery_min_confirms", 4)),
                    flow_leaders=flow_board_kw.get("flow_leaders"),
                    require_flow_confirm=bool(flow_board_kw.get("require_flow_confirm")),
                    flow_leaders_top_n=int(flow_board_kw.get("flow_leaders_top_n") or 20),
                    flow_min_net_score=float(flow_board_kw.get("flow_min_net_score") or 8.0),
                    market_tide=flow_board_kw.get("market_tide"),
                )

                # Paper journal also follows lottery BUY/SELL NOW
                if journal is not None and jcfg.get("enabled", True):
                    try:
                        from odte_scanner.trading.insights import build_insights as _build_insights

                        lot_sync = journal.sync_from_actions(
                            {"buy_now": [], "sell_now": [], "buy_now_0dte": [], "buy_now_weekly": []},
                            max_risk_usd=float(jcfg.get("max_risk_per_trade_usd", 250)),
                            auto_enter=bool(jcfg.get("auto_enter", True)),
                            auto_exit=bool(jcfg.get("auto_exit", True)),
                            lottery=lottery,
                            rth_only=bool(jcfg.get("rth_entries_only", True)),
                        )
                        if journal_sync is None:
                            journal_sync = lot_sync
                        else:
                            journal_sync = dict(journal_sync)
                            journal_sync["entered"] = list(journal_sync.get("entered") or []) + list(
                                lot_sync.get("entered") or []
                            )
                            journal_sync["exited"] = list(journal_sync.get("exited") or []) + list(
                                lot_sync.get("exited") or []
                            )
                            journal_sync["performance"] = lot_sync.get("performance") or journal_sync.get(
                                "performance"
                            )
                        if lot_sync.get("exited"):
                            actions = dict(actions)
                            actions["just_exited"] = list(actions.get("just_exited") or []) + list(
                                lot_sync["exited"]
                            )
                            actions["counts"] = dict(actions.get("counts") or {})
                            actions["counts"]["just_exited"] = len(actions["just_exited"])
                        insights = _build_insights(journal=journal, actions=actions, win_rates=win_table)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("lottery journal sync skipped: %s", exc)

                # Discord-style radar — cheap index wings; does NOT feed BUY NOW / journal
                radar: dict = {"hot": [], "watch": [], "cool": [], "tickets": [], "counts": {}, "note": ""}
                if actions_cfg.get("radar_enabled", True):
                    try:
                        focus = list(actions_cfg.get("radar_focus") or ["SPY", "QQQ", "IWM", "DIA"])
                        radar_tickets = build_radar_wing_board(
                            scores=scan.get("scores") or [],
                            quotes=quotes,
                            aliases=aliases,
                            focus_symbols=focus,
                            candidates=refreshed,
                            min_ask=float(actions_cfg.get("radar_min_ask", 0.15)),
                            max_ask=float(actions_cfg.get("radar_max_ask", 2.50)),
                            otm_pct_max=float(actions_cfg.get("radar_otm_pct_max", 1.50)),
                            enrich_live=bool(actions_cfg.get("radar_enrich_live", True)),
                            per_symbol=3,
                            max_total=18,
                        )
                        radar = build_radar_board(
                            radar_tickets,
                            quotes=quotes,
                            scores=scan.get("scores") or [],
                            min_ask=float(actions_cfg.get("radar_min_ask", 0.15)),
                            max_ask=float(actions_cfg.get("radar_max_ask", 2.50)),
                            max_otm_pct=float(actions_cfg.get("radar_otm_pct_max", 1.50)),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("radar board unavailable: %s", exc)
                        radar = {
                            "error": str(exc),
                            "hot": [],
                            "watch": [],
                            "cool": [],
                            "tickets": [],
                            "counts": {},
                            "note": "Radar temporarily unavailable.",
                        }

                # Chase / high-convexity lane — BUY_RISKY / WATCH_CONVEX (not hist-gated BUY NOW)
                chase_radar: dict = {
                    "buy_risky": [],
                    "watch": [],
                    "cool": [],
                    "tickets": [],
                    "counts": {},
                    "note": "",
                    "score_note": "",
                }
                if actions_cfg.get("chase_radar_enabled", True):
                    try:
                        from odte_scanner.options.explosive import build_chase_wing_board
                        from odte_scanner.signals.chase_radar import build_chase_board

                        chase_tickets = build_chase_wing_board(
                            scores=scan.get("scores") or [],
                            quotes=quotes,
                            aliases=aliases,
                            candidates=refreshed,
                            min_ask=float(actions_cfg.get("chase_min_ask", 0.20)),
                            max_ask=float(actions_cfg.get("chase_max_ask", 12.0)),
                            otm_pct_max=float(actions_cfg.get("chase_otm_pct_max", 8.0)),
                            enrich_live=bool(actions_cfg.get("chase_enrich_live", True)),
                            max_live_symbols=int(actions_cfg.get("chase_max_live_symbols", 8)),
                            per_symbol=2,
                            max_total=16,
                        )
                        chase_radar = build_chase_board(
                            chase_tickets,
                            quotes=quotes,
                            scores=scan.get("scores") or [],
                            min_ask=float(actions_cfg.get("chase_min_ask", 0.20)),
                            max_ask=float(actions_cfg.get("chase_max_ask", 12.0)),
                            max_otm_pct=float(actions_cfg.get("chase_otm_pct_max", 8.0)),
                            min_mult_at_3pct=float(actions_cfg.get("chase_min_mult_at_3pct", 3.5)),
                            min_mom_5m=float(actions_cfg.get("chase_min_mom_5m", 0.08)),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chase radar unavailable: %s", exc)
                        chase_radar = {
                            "error": str(exc),
                            "buy_risky": [],
                            "watch": [],
                            "cool": [],
                            "tickets": [],
                            "counts": {},
                            "note": "Chase / convex lane temporarily unavailable.",
                            "score_note": "",
                        }

                # META-class RIP / CONTINUATION (megas ripping — symbol cooldown waived)
                rip_radar: dict = {
                    "buy_rip": [],
                    "buy_now": [],
                    "watch": [],
                    "cool": [],
                    "counts": {},
                    "mega_symbols": [],
                    "rules": [],
                }
                try:
                    from odte_scanner.signals.rip_radar import build_rip_board, is_mega_rip_symbol

                    score_rows = scan.get("scores") or []
                    mega_cands = list(refreshed)
                    seen_syms = {str(c.get("symbol") or "").upper() for c in mega_cands}
                    for s in score_rows:
                        sym = str(s.get("symbol") or "").upper()
                        if not is_mega_rip_symbol(sym) or sym in seen_syms:
                            continue
                        seen_syms.add(sym)
                        q = quotes.get(sym) or {}
                        mega_cands.append(
                            {
                                "symbol": sym,
                                "score": s.get("ensemble_score"),
                                "right": "C",
                                "live_change_pct": q.get("session_change_pct") or q.get("change_pct"),
                            }
                        )
                    for sym in ("BABA", "GOOGL", "AMD", "META"):
                        if sym in seen_syms:
                            continue
                        seen_syms.add(sym)
                        q = quotes.get(sym) or {}
                        mega_cands.append(
                            {
                                "symbol": sym,
                                "score": 0,
                                "right": "C",
                                "live_change_pct": q.get("session_change_pct") or q.get("change_pct"),
                            }
                        )
                    rip_radar = build_rip_board(
                        candidates=mega_cands,
                        scores=score_rows,
                        quotes=quotes,
                        loss_cooldown_contracts=loss_cooldown_cts,
                        min_live_pct=float(actions_cfg.get("rip_min_live_pct", 1.0)),
                        min_mom5=float(actions_cfg.get("rip_min_mom_5m", 0.05)),
                        max_otm_pct=float(actions_cfg.get("rip_board_max_otm_pct", actions_cfg.get("rip_max_otm_pct", 5.5))),
                        max_itm_pct=float(actions_cfg.get("rip_max_itm_pct", 0.35)),
                        prefer_otm=bool(actions_cfg.get("rip_prefer_otm", True)),
                        max_weekly_dte=int(actions_cfg.get("rip_max_weekly_dte", 14)),
                        allow_chain_fallback=bool(
                            actions_cfg.get("rip_allow_chain_fallback", True)
                        ),
                        max_tickets=int(actions_cfg.get("rip_max_tickets", 12)),
                        win_rate_table=win_table if isinstance(win_table, dict) else None,
                        min_market_pct=(
                            float(actions_cfg["rip_min_market_pct"])
                            if actions_cfg.get("rip_min_market_pct") is not None
                            else None
                        ),
                    )
                    rip_radar = _uw_annotate_board(
                        rip_radar, keys=("buy_rip", "buy_now", "watch"), hard_block=False
                    )
                    # Push RIP 0–1 DTE (or weekly fallback) onto Options board so META/MSFT
                    # are not stuck on fat beauty monthlies after RIP already found a short ask.
                    try:
                        rip_tickets = (
                            list(rip_radar.get("buy_rip") or [])
                            + list(rip_radar.get("watch") or [])
                            + list(rip_radar.get("cool") or [])
                            + list(rip_radar.get("all") or [])
                        )
                        short_by_sym: dict[str, dict] = {}
                        for t in rip_tickets:
                            if not isinstance(t, dict):
                                continue
                            sym = str(t.get("symbol") or "").upper()
                            if not sym or not t.get("ask") or not t.get("strike"):
                                continue
                            dte_t = int(t.get("dte") if t.get("dte") is not None else 99)
                            if dte_t > 14:
                                continue
                            prev = short_by_sym.get(sym)
                            if prev is None or dte_t < int(
                                prev.get("dte") if prev.get("dte") is not None else 99
                            ):
                                short_by_sym[sym] = t
                        if short_by_sym:
                            replaced = 0
                            for i, row in enumerate(refreshed):
                                sym = str(row.get("symbol") or "").upper()
                                t = short_by_sym.get(sym)
                                if not t:
                                    continue
                                dte_row = int(
                                    row.get("dte") if row.get("dte") is not None else 99
                                )
                                ask_row = float(row.get("ask") or 0)
                                if dte_row <= 1 and 0 < ask_row <= float(
                                    actions_cfg.get("mega_short_dte_max_ask", 8.0)
                                ):
                                    continue
                                refreshed[i] = {
                                    **row,
                                    "strike": t.get("strike"),
                                    "expiry": t.get("expiry"),
                                    "dte": t.get("dte"),
                                    "dte_bucket": t.get("dte_bucket")
                                    or ("0dte" if int(t.get("dte") or 99) <= 1 else "weekly"),
                                    "ask": t.get("ask"),
                                    "bid": t.get("bid"),
                                    "contract": t.get("contract"),
                                    "moneyness_pct": t.get("moneyness_pct"),
                                    "volume": t.get("volume"),
                                    "open_interest": t.get("open_interest"),
                                    "spot": t.get("spot") or row.get("spot"),
                                    "live_change_pct": t.get("live_change_pct")
                                    or row.get("live_change_pct"),
                                    "right": "C",
                                    "mega_short_dte": True,
                                    "from_rip": True,
                                }
                                replaced += 1
                            have = {str(r.get("symbol") or "").upper() for r in refreshed}
                            for sym, t in short_by_sym.items():
                                if sym in have:
                                    continue
                                refreshed.append(
                                    {
                                        "symbol": sym,
                                        "strike": t.get("strike"),
                                        "expiry": t.get("expiry"),
                                        "dte": t.get("dte"),
                                        "dte_bucket": t.get("dte_bucket")
                                        or ("0dte" if int(t.get("dte") or 99) <= 1 else "weekly"),
                                        "ask": t.get("ask"),
                                        "bid": t.get("bid"),
                                        "contract": t.get("contract"),
                                        "moneyness_pct": t.get("moneyness_pct"),
                                        "score": t.get("ensemble_score") or t.get("score"),
                                        "live_change_pct": t.get("live_change_pct"),
                                        "spot": t.get("spot"),
                                        "right": "C",
                                        "mega_short_dte": True,
                                        "from_rip": True,
                                    }
                                )
                                replaced += 1
                            if replaced:
                                refreshed.sort(
                                    key=lambda c: float(c.get("score") or 0), reverse=True
                                )
                                actions = build_action_board(
                                    candidates=refreshed,
                                    scores=scan.get("scores") or [],
                                    quotes=quotes,
                                    ledger=ledger if isinstance(ledger, dict) else None,
                                    journal_opens=journal_opens,
                                    buy_score=pages_buy_score,
                                    wait_score=float(actions_cfg.get("wait_score", 62)),
                                    weekly_buy_score=weekly_buy_score,
                                    rsi_soft_buy_score=rsi_soft_buy_score,
                                    sell_score=float(actions_cfg.get("sell_score", 48)),
                                    stop_loss_pct=float(risk.get("stop_loss_pct", 50)),
                                    take_profit_pct=float(risk.get("take_profit_pct", 80)),
                                    max_chase_pct=float(actions_cfg.get("max_chase_pct", 2.5)),
                                    win_rate_table=win_table,
                                    min_hist_win_pct=float(
                                        actions_cfg.get("min_hist_win_pct", 80)
                                    ),
                                    min_hist_win_samples=int(
                                        actions_cfg.get("min_hist_win_samples", 5)
                                    ),
                                    require_hist_win=bool(
                                        actions_cfg.get("require_hist_win", True)
                                    ),
                                    mega_min_hist_win_pct=(
                                        float(actions_cfg["mega_min_hist_win_pct"])
                                        if actions_cfg.get("mega_min_hist_win_pct") is not None
                                        else 50.0
                                    ),
                                    mega_rip_live_pct=float(
                                        actions_cfg.get("mega_rip_live_pct", 1.0)
                                    ),
                                    weekly_max_hold_days=int(
                                        actions_cfg.get("weekly_max_hold_days", 7)
                                    ),
                                    odte_flatten_et=str(
                                        actions_cfg.get("odte_flatten_et") or "15:45"
                                    ),
                                    require_live_confirm=not offline,
                                    red_flag=red_flag_snapshot,
                                    **flow_board_kw,
                                    **loss_board_kw,
                                    market_tide=market_tide
                                    if isinstance(market_tide, dict)
                                    else None,
                                )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("rip→options short-DTE overlay skipped: %s", exc)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("rip radar unavailable: %s", exc)
                    rip_radar = {
                        "error": str(exc),
                        "buy_rip": [],
                        "buy_now": [],
                        "watch": [],
                        "cool": [],
                        "counts": {},
                        "note": "RIP radar temporarily unavailable.",
                    }

                # RIP-v2 shadow: logs a hypothetical v2 trade per RIP signal. Never
                # changes the live RIP alerts or paper orders and places no order.
                try:
                    if not offline and bool(actions_cfg.get("rip_v2_shadow_enabled", True)):
                        from odte_scanner.signals.rip_v2_shadow import run_shadow_cycle_async

                        run_shadow_cycle_async(
                            rip_radar=rip_radar if isinstance(rip_radar, dict) else None,
                            loss_cooldown_contracts=loss_cooldown_cts,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("rip v2 shadow skipped: %s", exc)

                # Beauty / monthly lane — AMD META MU SNDK class (~1mo DTE)
                beauty_monthly: dict = {
                    "buy_beauty": [],
                    "buy_now": [],
                    "watch": [],
                    "cool": [],
                    "counts": {},
                    "beauty_symbols": [],
                    "rules": [],
                }
                if actions_cfg.get("beauty_enabled", True):
                    try:
                        from odte_scanner.signals.beauty_monthly import (
                            build_beauty_board,
                            is_beauty_symbol,
                            oct_end_pace_note,
                            overlay_monthly_contract,
                            resolve_underlying_spot,
                        )

                        score_rows = scan.get("scores") or []
                        beauty_cands = [
                            c for c in refreshed if is_beauty_symbol(str(c.get("symbol") or ""))
                        ]
                        seen_b = {str(c.get("symbol") or "").upper() for c in beauty_cands}
                        for s in score_rows:
                            sym = str(s.get("symbol") or "").upper()
                            if not is_beauty_symbol(sym) or sym in seen_b:
                                continue
                            seen_b.add(sym)
                            q = quotes.get(sym) or {}
                            beauty_cands.append(
                                {
                                    "symbol": sym,
                                    "score": s.get("ensemble_score"),
                                    "right": "C",
                                    "live_change_pct": q.get("session_change_pct") or q.get("change_pct"),
                                    "month_change_pct": q.get("month_change_pct") or q.get("1m_change_pct"),
                                }
                            )
                        for sym in ("AMD", "META", "MU", "SNDK", "BABA", "GOOGL", "NVDA"):
                            if sym in seen_b:
                                continue
                            seen_b.add(sym)
                            q = quotes.get(sym) or {}
                            beauty_cands.append(
                                {
                                    "symbol": sym,
                                    "score": 0,
                                    "right": "C",
                                    "live_change_pct": q.get("session_change_pct") or q.get("change_pct"),
                                    "month_change_pct": q.get("month_change_pct") or q.get("1m_change_pct"),
                                }
                            )
                        # Pull ~1mo contracts for top beauty names (capped)
                        if bool(actions_cfg.get("beauty_fetch_contracts", True)):
                            try:
                                from odte_scanner.options.yahoo_session import pick_challenge_contract

                                fetch_n = int(actions_cfg.get("beauty_max_live_symbols", 6))
                                prefer = int(actions_cfg.get("beauty_prefer_dte", 30))
                                min_d = int(actions_cfg.get("beauty_min_dte", 18))
                                max_d = int(actions_cfg.get("beauty_max_dte", 45))
                                fetched = 0
                                overlaid: set[str] = set()
                                score_by_sym = {
                                    str(s.get("symbol") or "").upper(): s
                                    for s in score_rows
                                    if isinstance(s, dict)
                                }
                                for row in beauty_cands:
                                    if fetched >= fetch_n:
                                        break
                                    sym = str(row.get("symbol") or "").upper()
                                    if not sym or sym in overlaid:
                                        continue
                                    if row.get("ask") and row.get("dte") and min_d <= int(row["dte"]) <= max_d:
                                        overlaid.add(sym)
                                        continue
                                    # Ensemble score is not a price. A missing quote must not
                                    # fall back to it or the strike is picked around ~60–70.
                                    spot = resolve_underlying_spot(
                                        row,
                                        quotes.get(sym) if isinstance(quotes.get(sym), dict) else None,
                                        score_by_sym.get(sym),
                                    )
                                    if spot is None:
                                        continue
                                    aliases.setdefault(sym, resolve_yahoo_symbol(sym, cfg))
                                    picked = pick_challenge_contract(
                                        sym,
                                        spot,
                                        right="C",
                                        min_dte=min_d,
                                        max_dte=max_d,
                                        prefer_dte=prefer,
                                        yahoo_symbol=aliases.get(sym),
                                    )
                                    if not picked or not picked.get("ask"):
                                        continue
                                    overlay_monthly_contract(row, picked, spot)
                                    overlaid.add(sym)
                                    fetched += 1
                            except Exception as exc:  # noqa: BLE001
                                logger.debug("beauty contract fetch skipped: %s", exc)

                        beauty_monthly = build_beauty_board(
                            candidates=beauty_cands,
                            scores=score_rows,
                            quotes=quotes,
                            loss_cooldown_contracts=loss_cooldown_cts,
                            min_dte=int(actions_cfg.get("beauty_min_dte", 18)),
                            max_dte=int(actions_cfg.get("beauty_max_dte", 45)),
                            prefer_dte=int(actions_cfg.get("beauty_prefer_dte", 30)),
                            min_month_pct=float(actions_cfg.get("beauty_min_month_pct", 5.0)),
                            max_tickets=int(actions_cfg.get("beauty_max_tickets", 12)),
                        )
                        beauty_monthly = _uw_annotate_board(
                            beauty_monthly, keys=("buy_beauty", "buy_now", "watch"), hard_block=True
                        )
                        beauty_monthly["oct_end_pace"] = oct_end_pace_note(
                            equity=1000.0,
                            target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
                            deadline=actions_cfg.get("challenge_deadline") or None,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("beauty monthly unavailable: %s", exc)
                        beauty_monthly = {
                            "error": str(exc),
                            "buy_beauty": [],
                            "buy_now": [],
                            "watch": [],
                            "cool": [],
                            "counts": {},
                            "note": "Beauty monthly temporarily unavailable.",
                        }

                # Sticky TA level-watch — ALAB/AMAT/AMD/AXTI/BE/BMNR/CAT/DELL/FPS
                level_watch: dict = {
                    "buy_level": [],
                    "buy_now": [],
                    "watch": [],
                    "cool": [],
                    "counts": {},
                    "level_symbols": [],
                }
                if actions_cfg.get("level_watch_enabled", True):
                    try:
                        from odte_scanner.signals.level_watch import build_level_board

                        level_watch = build_level_board(
                            quotes=quotes,
                            scores=scan.get("scores") or [],
                            candidates=refreshed,
                            near_breakout_pct=float(actions_cfg.get("level_near_breakout_pct", 1.5)),
                        )
                        level_watch = _uw_annotate_board(
                            level_watch, keys=("buy_level", "buy_now", "watch"), hard_block=True
                        )
                        level_watch["generated_at"] = datetime.now(timezone.utc).isoformat()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("level watch unavailable: %s", exc)
                        level_watch = {
                            "error": str(exc),
                            "buy_level": [],
                            "buy_now": [],
                            "watch": [],
                            "cool": [],
                            "counts": {},
                            "note": "Level watch temporarily unavailable.",
                        }

                # Classic chart patterns — double bottom/top + golden/asc/desc/sym triangles
                chart_patterns: dict = {
                    "buy_pattern": [],
                    "buy_now": [],
                    "short_pattern": [],
                    "sell_now": [],
                    "watch": [],
                    "cool": [],
                    "counts": {},
                }
                if actions_cfg.get("chart_patterns_enabled", True):
                    try:
                        from odte_scanner.signals.chart_patterns import build_pattern_board

                        # Prefer focus / scored names; fall back to quote keys
                        pat_syms = []
                        seen_pat: set[str] = set()
                        for src in (
                            scan.get("tickers") or [],
                            [r.get("symbol") for r in (scan.get("scores") or [])],
                            list(quotes.keys()),
                        ):
                            for s in src:
                                sym = str(s or "").upper()
                                if not sym or sym in seen_pat:
                                    continue
                                seen_pat.add(sym)
                                pat_syms.append(sym)
                        chart_patterns = build_pattern_board(
                            symbols=pat_syms,
                            quotes=quotes,
                            scores=scan.get("scores") or [],
                            aliases=aliases,
                            fetch_bars=bool(actions_cfg.get("chart_patterns_fetch_bars", True))
                            and ((not offline) or bool(actions_cfg.get("chart_patterns_fetch_bars_offline", True))),
                            max_symbols=int(actions_cfg.get("chart_patterns_max_symbols", 36)),
                            period=str(actions_cfg.get("chart_patterns_period") or "6mo"),
                            near_break_pct=float(actions_cfg.get("chart_patterns_near_break_pct", 1.0)),
                            double_tol_pct=float(actions_cfg.get("chart_patterns_double_tol_pct", 1.8)),
                        )
                        chart_patterns = _uw_annotate_board(
                            chart_patterns,
                            keys=("buy_pattern", "buy_now", "short_pattern", "sell_now", "watch"),
                            hard_block=False,
                        )
                        chart_patterns["generated_at"] = datetime.now(timezone.utc).isoformat()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chart patterns unavailable: %s", exc)
                        chart_patterns = {
                            "error": str(exc),
                            "buy_pattern": [],
                            "buy_now": [],
                            "short_pattern": [],
                            "sell_now": [],
                            "watch": [],
                            "cool": [],
                            "counts": {},
                            "note": "Chart patterns temporarily unavailable.",
                        }

                from odte_scanner.challenge import build_challenge_board
                from odte_scanner.data.universe import liquid_universe
                from odte_scanner.echo import build_echo_board

                focus_size = scan.get("focus_size") or len(scan.get("tickers") or [])
                liquid_size = len(liquid_universe())

                echo = {}
                try:
                    echo = build_echo_board(
                        scores=scan.get("scores") or [],
                        candidates=refreshed,
                        quotes=quotes,
                        aliases=aliases,
                        insights=insights if isinstance(insights, dict) else None,
                        journal_sync=journal_sync if isinstance(journal_sync, dict) else None,
                        actions=actions,
                        lottery=lottery,
                        max_symbols=int(actions_cfg.get("echo_max_symbols", 12)),
                        max_dte=int(actions_cfg.get("echo_max_dte") or 45),
                        max_expiries=int(actions_cfg.get("echo_max_expiries") or 3),
                        anchor_symbols=list(
                            actions_cfg.get("echo_anchor_symbols") or ["SPY", "QQQ", "IWM", "NVDA"]
                        ),
                        fetch_ladders=bool(actions_cfg.get("echo_fetch_ladders", True)) and not offline,
                    )
                    if echo.get("flow_leaders"):
                        # Keep UW leaders on top of Yahoo echo flow
                        from odte_scanner.signals.unusual_whales import merge_flow_leaders

                        flow_board_kw["flow_leaders"] = merge_flow_leaders(
                            echo.get("flow_leaders") or [],
                            uw_flow if isinstance(uw_flow, dict) else None,
                            prefer_uw=True,
                        )
                        actions = build_action_board(
                            candidates=refreshed,
                            scores=scan.get("scores") or [],
                            quotes=quotes,
                            ledger=ledger if isinstance(ledger, dict) else None,
                            journal_opens=journal_opens,
                            buy_score=pages_buy_score,
                            wait_score=float(actions_cfg.get("wait_score", 62)),
                            weekly_buy_score=weekly_buy_score,
                            rsi_soft_buy_score=rsi_soft_buy_score,
                            sell_score=float(actions_cfg.get("sell_score", 48)),
                            stop_loss_pct=float(risk.get("stop_loss_pct", 50)),
                            take_profit_pct=float(risk.get("take_profit_pct", 80)),
                            max_chase_pct=float(actions_cfg.get("max_chase_pct", 2.5)),
                            win_rate_table=win_table,
                            min_hist_win_pct=float(actions_cfg.get("min_hist_win_pct", 80)),
                            min_hist_win_samples=int(actions_cfg.get("min_hist_win_samples", 5)),
                            require_hist_win=bool(actions_cfg.get("require_hist_win", True)),
                            mega_min_hist_win_pct=(
                                float(actions_cfg["mega_min_hist_win_pct"])
                                if actions_cfg.get("mega_min_hist_win_pct") is not None
                                else 50.0
                            ),
                            mega_rip_live_pct=float(actions_cfg.get("mega_rip_live_pct", 1.0)),
                            weekly_max_hold_days=int(actions_cfg.get("weekly_max_hold_days", 7)),
                            odte_flatten_et=str(actions_cfg.get("odte_flatten_et") or "15:45"),
                            require_live_confirm=not offline,
                            red_flag=red_flag_snapshot,
                            **flow_board_kw,
                            **loss_board_kw,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("echo board unavailable: %s", exc)
                    echo = {
                        "error": str(exc),
                        "dark_pool": {"available": False, "reason": "echo board failed to build"},
                        "disclaimer": "Echo Desk temporarily unavailable.",
                    }

                challenge = {}
                try:
                    from odte_scanner.challenge.tracker import ChallengeTracker

                    ch_path = Path(actions_cfg.get("challenge_ledger_path", "outputs/challenge_ledger.json"))
                    if not ch_path.is_absolute():
                        ch_path = ROOT / ch_path
                    tracker = ChallengeTracker(
                        ch_path,
                        starting_cash=float(actions_cfg.get("challenge_start_usd", 1000)),
                        epoch=str(actions_cfg.get("challenge_epoch") or ""),
                        rebuild_seed_usd=(
                            float(actions_cfg["challenge_rebuild_seed_usd"])
                            if actions_cfg.get("challenge_rebuild_seed_usd") is not None
                            else None
                        ),
                        rebuild_reason=str(actions_cfg.get("challenge_rebuild_reason") or "") or None,
                        target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
                        exit_rule="tp100" if challenge_uses_tp100(_exit_rules) else "",
                    )
                    # Live option marks BEFORE evaluate/EXIT — otherwise exits book at entry ($0 P&L)
                    fetch_ch_contracts = bool(actions_cfg.get("challenge_fetch_contracts", True)) and (
                        (not offline) or bool(actions_cfg.get("challenge_fetch_contracts_offline", True))
                    )
                    ch_live_marks: dict = {}
                    if fetch_ch_contracts and tracker.open_trades():
                        for t in tracker.open_trades():
                            aliases.setdefault(t.symbol, resolve_yahoo_symbol(t.symbol, cfg))
                        ch_live_marks = tracker.refresh_open_marks(aliases=aliases)
                    # Pre-evaluate opens so board sees HOLD/EXIT
                    for t in tracker.open_trades():
                        mark = ch_live_marks.get(t.id) or ch_live_marks.get(t.contract) or t.mark
                        tracker.evaluate_open(t, mark=mark, quote=quotes.get(t.symbol))
                    tracker.save()

                    # Seed walls from Echo DealerEdge profiles (already fetched ladders)
                    echo_walls: dict[str, dict] = {}
                    try:
                        from odte_scanner.options.walls import wall_exit_levels

                        for p in ((echo.get("dealer_edge") or {}).get("profiles") or []):
                            sym = str(p.get("symbol") or "").upper()
                            if not sym:
                                continue
                            echo_walls[sym] = {
                                **wall_exit_levels(
                                    right="C",
                                    spot=p.get("spot"),
                                    call_wall=p.get("call_wall"),
                                    put_wall=p.get("put_wall"),
                                    buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                                ),
                                "flip": p.get("flip"),
                                "regime": p.get("regime"),
                                "expiry": p.get("expiry"),
                                "dte": p.get("dte"),
                                "source": "echo_gex",
                            }
                    except Exception:  # noqa: BLE001
                        echo_walls = {}

                    # $1k→$100k sleeve needs listed asks to flip ENTRY; Pages was stuck
                    # because fetch_contracts was hard-disabled and auto_enter was false.
                    loss_cd_days = int(actions_cfg.get("challenge_loss_cooldown_days", 5))
                    loss_cooldown_syms = tracker.recent_loss_symbols(cooldown_days=loss_cd_days)
                    from odte_scanner.signals.beauty_monthly import oct_end_pace_note

                    from odte_scanner.trading.challenge_paper import pace_months_for_deadline

                    deadline_raw = actions_cfg.get("challenge_deadline")
                    deadline = str(deadline_raw).strip() if deadline_raw else ""
                    if deadline.lower() in {"none", "null", "off"}:
                        deadline = ""
                    pace_months = pace_months_for_deadline(
                        deadline or None,
                        configured=float(actions_cfg.get("challenge_pace_months", 1.0)),
                    )
                    # Reuse UW board already fetched for BUY/SELL NOW (do not double-hit API)
                    if not isinstance(uw_flow, dict):
                        uw_flow = {"ok": False, "configured": False, "skipped": True}
                    challenge = build_challenge_board(
                        win_table=win_table if isinstance(win_table, dict) else None,
                        scores=scan.get("scores") or [],
                        quotes=quotes,
                        aliases=aliases,
                        open_trades=[t.to_dict() for t in tracker.book.trades],
                        start_usd=float(actions_cfg.get("challenge_start_usd", 1000)),
                        target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
                        flips=int(actions_cfg.get("challenge_flips", 15)),
                        max_tickets=int(actions_cfg.get("challenge_max_tickets", 10)),
                        fetch_contracts=fetch_ch_contracts,
                        fetch_earnings=bool(actions_cfg.get("challenge_fetch_earnings", True)) and not offline,
                        earnings_max_fetch=int(actions_cfg.get("challenge_earnings_max_fetch", 36)),
                        fetch_walls=bool(actions_cfg.get("challenge_fetch_walls", True)) and not offline,
                        wall_buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                        walls_map=echo_walls,
                        sprint_desk=bool(actions_cfg.get("challenge_sprint_desk", True)),
                        min_dte=int(actions_cfg.get("challenge_min_dte", 1)),
                        max_dte=int(actions_cfg.get("challenge_max_dte", 5)),
                        prefer_dte=int(actions_cfg.get("challenge_prefer_dte", 2)),
                        target_premium_min=float(actions_cfg.get("challenge_target_premium_min", 1.5)),
                        target_premium_max=float(actions_cfg.get("challenge_target_premium_max", 2.0)),
                        min_option_volume=int(actions_cfg.get("challenge_min_option_volume", 100)),
                        min_option_oi=int(actions_cfg.get("challenge_min_option_oi", 200)),
                        allow_zero_volume_if_oi=int(actions_cfg.get("challenge_allow_zero_volume_if_oi", 0)),
                        max_ask=float(actions_cfg.get("challenge_max_ask", 2.50)),
                        loss_cooldown_symbols=loss_cooldown_syms,
                        pace_months=pace_months,
                        pace_milestone_usd=float(actions_cfg.get("challenge_pace_milestone_usd", 100_000)),
                        prefer_weekly_pace=bool(actions_cfg.get("challenge_prefer_weekly_pace", True)),
                        current_equity=float(tracker.book.equity or tracker.book.cash or 1000),
                        uw_flow=uw_flow,
                        require_uw_flow=bool(actions_cfg.get("challenge_require_uw_flow", False)),
                    )
                    live_contracts = {
                        (str(t.get("symbol")), str(t.get("right") or "C")): t
                        for t in (challenge.get("tickets") or [])
                        if t.get("ask") is not None or t.get("contract") or t.get("call_wall") is not None
                    }
                    # Refresh marks again right before EXIT sync (board may have open bid)
                    if fetch_ch_contracts and tracker.open_trades():
                        ch_live_marks = {**ch_live_marks, **tracker.refresh_open_marks(aliases=aliases)}
                    # Feed RIP megas + index RADAR HOT (SPY/QQQ sniper) into challenge auto-enter
                    ch_tickets = list(challenge.get("tickets") or [])
                    seen_occ = {
                        str(t.get("contract") or "")
                        for t in ch_tickets
                        if t.get("contract")
                    }
                    try:
                        rip_buys = list((rip_radar or {}).get("buy_rip") or (rip_radar or {}).get("buy_now") or [])
                        for r in rip_buys[:6]:
                            occ = str(r.get("contract") or "")
                            if not occ or occ in seen_occ or not r.get("ask"):
                                continue
                            seen_occ.add(occ)
                            ch_tickets.append(
                                {
                                    **r,
                                    "action": "BUY_RIP",
                                    "right": str(r.get("right") or "C").upper(),
                                    "hold_style": "sprint",
                                    "horizon": "sprint",
                                    "hold_min_days": 0,
                                    "hold_max_days": 1,
                                    "hold_ideal_days": 1,
                                    "target_premium_mult": float(r.get("target_premium_mult") or 1.5),
                                    "ensemble_score": float(r.get("ensemble_score") or r.get("strength") or 70),
                                    "thesis": r.get("detail") or r.get("headline") or "BUY_RIP → challenge",
                                }
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("rip→challenge bridge skipped: %s", exc)
                    # Index sniper: RADAR HOT SPY/QQQ/IWM wings → challenge (SPX via SPY)
                    if bool(actions_cfg.get("challenge_sniper_enabled", True)):
                        try:
                            sniper_syms = {
                                str(s).upper()
                                for s in (
                                    actions_cfg.get("challenge_sniper_symbols")
                                    or ["SPY", "QQQ", "IWM"]
                                )
                            }
                            sniper_syms |= {"SPY", "QQQ", "IWM"}  # always keep core trio
                            hot = list((radar or {}).get("hot") or [])
                            # Prefer cheapest liquid wing per symbol
                            by_sym: dict[str, dict] = {}
                            for r in hot:
                                sym = str(r.get("symbol") or "").upper()
                                if sym == "SPX":
                                    sym = "SPY"
                                if sym not in sniper_syms:
                                    continue
                                occ = str(r.get("contract") or "")
                                ask = r.get("ask")
                                if not occ or ask in (None, 0) or occ in seen_occ:
                                    continue
                                prev = by_sym.get(sym)
                                if prev is None or float(ask) < float(prev.get("ask") or 1e9):
                                    by_sym[sym] = dict(r, symbol=sym)
                            for sym in ("SPY", "QQQ", "IWM"):
                                r = by_sym.get(sym)
                                if not r:
                                    continue
                                occ = str(r.get("contract") or "")
                                seen_occ.add(occ)
                                right = str(r.get("right") or "").upper()
                                if right not in {"C", "P"}:
                                    right = occ[-9] if len(occ) >= 15 and occ[-9] in {"C", "P"} else "C"
                                ch_tickets.insert(
                                    0,
                                    {
                                        **r,
                                        "symbol": sym,
                                        "action": "RADAR_HOT",
                                        "right": right,
                                        "sniper": True,
                                        "from_radar": True,
                                        "hold_style": "sprint",
                                        "horizon": "sprint",
                                        "hold_min_days": 0,
                                        "hold_max_days": 1,
                                        "hold_ideal_days": 0,
                                        "target_premium_mult": float(
                                            actions_cfg.get("challenge_sniper_target_mult", 1.2)
                                        ),
                                        "stop_loss_pct": float(
                                            actions_cfg.get("challenge_sniper_stop_pct", 20)
                                        ),
                                        "thesis": r.get("detail")
                                        or r.get("headline")
                                        or f"INDEX SNIPER {sym} RADAR HOT same-day → challenge",
                                    },
                                )
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("radar→challenge sniper bridge skipped: %s", exc)
                    sync = tracker.sync_from_tickets(
                        ch_tickets,
                        quotes=quotes,
                        auto_enter=bool(actions_cfg.get("challenge_auto_enter", True)),
                        auto_exit=bool(actions_cfg.get("challenge_auto_exit", True)),
                        max_open=int(actions_cfg.get("challenge_max_open", 1)),
                        sprint_desk=bool(actions_cfg.get("challenge_sprint_desk", True)),
                        live_marks=ch_live_marks,
                        loss_cooldown_days=int(actions_cfg.get("challenge_loss_cooldown_days", 7)),
                        max_cash_frac=float(actions_cfg.get("challenge_max_cash_frac", 0.30)),
                        max_contracts=int(actions_cfg.get("challenge_max_contracts", 2)),
                        prefer_calls=bool(actions_cfg.get("challenge_prefer_calls", True)),
                        prefer_core_megas=bool(actions_cfg.get("challenge_prefer_core_megas", True)),
                        min_ensemble=float(actions_cfg.get("challenge_min_ensemble", 60)),
                        mega_min_ensemble=(
                            float(actions_cfg["challenge_mega_min_ensemble"])
                            if actions_cfg.get("challenge_mega_min_ensemble") is not None
                            else 55.0
                        ),
                        min_ask=float(actions_cfg.get("challenge_min_ask", 0.20)),
                        max_ask=(
                            float(actions_cfg["challenge_max_ask"])
                            if actions_cfg.get("challenge_max_ask") is not None
                            else 2.50
                        ),
                        max_consecutive_losses=int(actions_cfg.get("challenge_max_consecutive_losses", 3)),
                        pause_resume_days=float(actions_cfg.get("challenge_pause_resume_days", 2)),
                    )
                    challenge["sync"] = sync
                    challenge["book"] = sync.get("book") or tracker.book.to_dict()
                    challenge["paused"] = bool(sync.get("paused"))
                    challenge["enter_mode"] = sync.get("enter_mode") or ("paused" if sync.get("paused") else "ok")
                    challenge["pause_reason"] = sync.get("pause_reason")
                    challenge["deadline"] = deadline
                    challenge["oct_end_pace"] = oct_end_pace_note(
                        equity=float(tracker.book.equity or tracker.book.cash or 1000),
                        target_usd=float(actions_cfg.get("challenge_pace_milestone_usd", 100_000)),
                        deadline=deadline,
                        ideal_hold_days=1.0,
                    )
                    if isinstance(beauty_monthly, dict):
                        beauty_monthly["oct_end_pace"] = challenge["oct_end_pace"]
                    # Rebuild statuses after sync; keep prior contract fields when present
                    challenge = build_challenge_board(
                        win_table=win_table if isinstance(win_table, dict) else None,
                        scores=scan.get("scores") or [],
                        quotes=quotes,
                        aliases=aliases,
                        open_trades=[t.to_dict() for t in tracker.book.trades],
                        start_usd=float(actions_cfg.get("challenge_start_usd", 1000)),
                        target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
                        flips=int(actions_cfg.get("challenge_flips", 15)),
                        max_tickets=int(actions_cfg.get("challenge_max_tickets", 10)),
                        fetch_contracts=False,
                        fetch_earnings=False,
                        earnings_max_fetch=int(actions_cfg.get("challenge_earnings_max_fetch", 36)),
                        fetch_walls=False,
                        wall_buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                        walls_map=challenge.get("walls_map") or echo_walls,
                        sprint_desk=bool(actions_cfg.get("challenge_sprint_desk", True)),
                        min_dte=int(actions_cfg.get("challenge_min_dte", 1)),
                        max_dte=int(actions_cfg.get("challenge_max_dte", 5)),
                        prefer_dte=int(actions_cfg.get("challenge_prefer_dte", 2)),
                        target_premium_min=float(actions_cfg.get("challenge_target_premium_min", 1.5)),
                        target_premium_max=float(actions_cfg.get("challenge_target_premium_max", 2.0)),
                        min_option_volume=int(actions_cfg.get("challenge_min_option_volume", 100)),
                        min_option_oi=int(actions_cfg.get("challenge_min_option_oi", 200)),
                        allow_zero_volume_if_oi=int(actions_cfg.get("challenge_allow_zero_volume_if_oi", 0)),
                        max_ask=float(actions_cfg.get("challenge_max_ask", 2.50)),
                        loss_cooldown_symbols=loss_cooldown_syms,
                        pace_months=pace_months,
                        pace_milestone_usd=float(actions_cfg.get("challenge_pace_milestone_usd", 100_000)),
                        prefer_weekly_pace=bool(actions_cfg.get("challenge_prefer_weekly_pace", True)),
                        current_equity=float(tracker.book.equity or tracker.book.cash or 1000),
                        uw_flow=uw_flow,
                        require_uw_flow=bool(actions_cfg.get("challenge_require_uw_flow", False)),
                    )
                    challenge["sync"] = sync
                    challenge["book"] = sync.get("book") or tracker.book.to_dict()
                    challenge["deadline"] = deadline
                    challenge["oct_end_pace"] = oct_end_pace_note(
                        equity=float(tracker.book.equity or tracker.book.cash or 1000),
                        target_usd=float(actions_cfg.get("challenge_pace_milestone_usd", 100_000)),
                        deadline=deadline,
                        ideal_hold_days=1.0,
                    )
                    if isinstance(beauty_monthly, dict):
                        beauty_monthly["oct_end_pace"] = challenge["oct_end_pace"]
                    # Keep index sniper / RIP bridge tickets visible on the board after rebuild
                    try:
                        board_tickets = list(challenge.get("tickets") or [])
                        board_occ = {str(t.get("contract") or "") for t in board_tickets if t.get("contract")}
                        sniper_extra = [
                            t
                            for t in ch_tickets
                            if t.get("from_radar") or t.get("sniper") or str(t.get("action") or "") == "RADAR_HOT"
                        ]
                        for t in sniper_extra:
                            occ = str(t.get("contract") or "")
                            if not occ or occ in board_occ:
                                continue
                            board_occ.add(occ)
                            board_tickets.insert(
                                0,
                                {
                                    **t,
                                    "action": "ENTRY",
                                    "pace_style": "sprint",
                                    "certainty_tier": "sniper",
                                    "recommend_reason": t.get("thesis") or "INDEX SNIPER RADAR HOT",
                                },
                            )
                        challenge["tickets"] = board_tickets
                        challenge["entry"] = [t for t in board_tickets if t.get("action") == "ENTRY"]
                        if board_tickets and (
                            not challenge.get("primary")
                            or str((challenge.get("primary") or {}).get("action")) == "WAIT"
                        ):
                            challenge["primary"] = next(
                                (t for t in board_tickets if t.get("action") == "ENTRY"),
                                board_tickets[0],
                            )
                        counts = dict(challenge.get("counts") or {})
                        counts["entry"] = sum(1 for t in board_tickets if t.get("action") == "ENTRY")
                        counts["tickets"] = len(board_tickets)
                        counts["sniper"] = sum(
                            1 for t in board_tickets if t.get("sniper") or t.get("certainty_tier") == "sniper"
                        )
                        challenge["counts"] = counts
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("sniper board merge skipped: %s", exc)
                    for t in challenge.get("tickets") or []:
                        prev = live_contracts.get((str(t.get("symbol")), str(t.get("right") or "C")))
                        if not prev:
                            continue
                        for key in (
                            "call_wall",
                            "put_wall",
                            "call_wall_oi",
                            "put_wall_oi",
                            "primary_wall",
                            "primary_wall_side",
                            "soft_exit",
                            "wall_buffer_usd",
                            "wall_exit_hint",
                            "gex_flip",
                            "gex_regime",
                            "exit_plan",
                            "reasons",
                            "spot",
                            "spot_source",
                            "live_ok",
                            "data_note",
                        ):
                            if t.get(key) in (None, "", "zone") and prev.get(key) not in (None, ""):
                                t[key] = prev.get(key)
                        # A zone label may adopt the previous live contract only as a
                        # whole. Copying the ask alone prices the new strike with the
                        # old contract.
                        from odte_scanner.options.quote_sanity import merge_prior_quote, quote_bundle_ok

                        merge_prior_quote(t, prev)
                        # Second pass rebuilds without chains and demotes ENTRY→WAIT — restore action
                        prev_action = str(prev.get("action") or "")
                        if prev_action in {"ENTRY", "HOLD", "EXIT"} and t.get("action") == "WAIT":
                            if quote_bundle_ok(t):
                                t["action"] = prev_action
                                for k in (
                                    "status_detail",
                                    "enter_plan",
                                    "exit_plan",
                                    "recommend_reason",
                                    "thesis",
                                    "target_ask",
                                    "debit_usd",
                                    "contracts_for_bankroll",
                                ):
                                    if prev.get(k) not in (None, ""):
                                        t[k] = prev.get(k)
                    # Refresh counts after merge
                    tickets = challenge.get("tickets") or []
                    challenge["counts"] = {
                        **(challenge.get("counts") or {}),
                        "live_ask": sum(1 for t in tickets if t.get("ask") is not None and t.get("mark_source") != "zone"),
                        "live_spot": sum(1 for t in tickets if t.get("spot_source") == "live"),
                        "cache_spot": sum(1 for t in tickets if t.get("spot_source") == "cache"),
                        "entry": sum(1 for t in tickets if t.get("action") == "ENTRY"),
                        "hold": sum(1 for t in tickets if t.get("action") == "HOLD"),
                        "exit": sum(1 for t in tickets if t.get("action") == "EXIT"),
                    }
                    challenge["entry"] = [t for t in tickets if t.get("action") == "ENTRY"]
                    challenge["hold"] = [t for t in tickets if t.get("action") == "HOLD"]
                    challenge["exit"] = [t for t in tickets if t.get("action") == "EXIT"]
                    # Keep just-closed flips visible this cycle (rebuild drops them from open_map)
                    just_closed = [
                        t.to_dict()
                        for t in tracker.book.trades
                        if t.status == "closed" and t.id in set(sync.get("exited") or [])
                    ]
                    if just_closed:
                        challenge["just_exited"] = just_closed
                        # Surface as EXIT cards with P&L so the desk isn't ENTER-only after auto-exit
                        for t in just_closed:
                            challenge["exit"].append(
                                {
                                    "symbol": t.get("symbol"),
                                    "right": t.get("right") or "C",
                                    "action": "EXIT",
                                    "strike": t.get("strike"),
                                    "expiry": t.get("expiry"),
                                    "contract": t.get("contract"),
                                    "ask": t.get("entry_ask"),
                                    "bid": t.get("exit_bid"),
                                    "mark": t.get("exit_bid"),
                                    "entered_at": t.get("entered_at"),
                                    "exited_at": t.get("exited_at"),
                                    "closed_at": t.get("exited_at"),
                                    "profit_pct": t.get("profit_pct"),
                                    "pnl_usd": t.get("pnl_usd"),
                                    "cash_after": t.get("cash_after"),
                                    "equity_after": t.get("equity_after"),
                                    "balance_note": t.get("balance_note"),
                                    "exit_plan": t.get("exit_reason") or t.get("last_action_detail"),
                                    "recommend_reason": t.get("exit_reason") or "Auto EXIT",
                                    "reasons": [t.get("exit_reason") or t.get("last_action_detail") or "EXIT"],
                                }
                            )
                        challenge["counts"] = {
                            **(challenge.get("counts") or {}),
                            "exit": len(challenge["exit"]),
                            "just_exited": len(just_closed),
                        }
                    challenge["sync"] = sync
                    challenge["book"] = tracker.book.to_dict()
                    from odte_scanner.trading.challenge_paper import apply_challenge_paper_board

                    apply_challenge_paper_board(
                        challenge,
                        [t.to_dict() for t in tracker.open_trades()],
                        cfg.get("live_trading") or {},
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("challenge board unavailable: %s", exc)
                    challenge = {"error": str(exc), "tickets": [], "disclaimer": "Challenge board unavailable."}

                odte_1k: dict = {}
                try:
                    if bool(actions_cfg.get("odte_1k_enabled", True)):
                        from odte_scanner.challenge.odte_1k import build_odte_1k_board, resolve_odte_1k_symbols
                        from odte_scanner.challenge.odte_1k_tracker import Odte1kTracker

                        o1k_path = Path(actions_cfg.get("odte_1k_ledger_path", "outputs/odte_1k_ledger.json"))
                        if not o1k_path.is_absolute():
                            o1k_path = ROOT / o1k_path
                        o1k_tracker = Odte1kTracker(
                            o1k_path,
                            starting_cash=float(actions_cfg.get("odte_1k_start_usd", 1000)),
                            max_trades_per_day=int(actions_cfg.get("odte_1k_max_trades_per_day", 2)),
                            default_size_usd=float(actions_cfg.get("odte_1k_position_size_usd", 850)),
                        )
                        o1k_syms = resolve_odte_1k_symbols(
                            actions_cfg.get("odte_1k_symbols"),
                            config=cfg,
                        )
                        max_q = int(actions_cfg.get("odte_1k_max_quote_fetch", 48))
                        # Ensure quotes for ORB symbols (capped — full focus sleeve is large)
                        if live_marks:
                            for s in o1k_syms[:max_q]:
                                if s not in quotes:
                                    aliases.setdefault(s, resolve_yahoo_symbol(s, cfg))
                                    try:
                                        q = fetch_live_quote(s, yahoo_symbol=aliases.get(s))
                                        if q:
                                            quotes[s] = q.to_dict()
                                    except Exception:  # noqa: BLE001
                                        pass
                        odte_1k = build_odte_1k_board(
                            quotes=quotes,
                            red_flag=red_flag_snapshot if isinstance(red_flag_snapshot, dict) else None,
                            actions=actions if isinstance(actions, dict) else None,
                            symbols=o1k_syms,
                            config=cfg,
                            open_trades=[t.to_dict() for t in o1k_tracker.open_trades()],
                            book=o1k_tracker.book.to_dict(),
                            starting_cash=float(actions_cfg.get("odte_1k_start_usd", 1000)),
                            position_size_usd=float(actions_cfg.get("odte_1k_position_size_usd", 850)),
                            position_pct=float(actions_cfg.get("odte_1k_position_pct", 0.85)),
                            max_trades_per_day=int(actions_cfg.get("odte_1k_max_trades_per_day", 2)),
                            max_orb_fetch=int(actions_cfg.get("odte_1k_max_orb_fetch", 20)),
                            max_contract_fetch=int(actions_cfg.get("odte_1k_max_contract_fetch", 8)),
                            fetch_bars=bool(actions_cfg.get("odte_1k_fetch_bars", True)) and live_marks,
                            fetch_contracts=bool(actions_cfg.get("odte_1k_fetch_contracts", True)) and live_marks,
                            flatten_et=str(actions_cfg.get("odte_flatten_et", "15:45")),
                            aliases=aliases,
                            include_backtest=bool(actions_cfg.get("odte_1k_include_backtest", True)) and not offline,
                        )
                        odte_1k = _uw_annotate_board(
                            odte_1k,
                            keys=("put_now", "call_now", "entry", "in"),
                            hard_block=True,
                            right_default="P",
                        )
                        # Auto IN on PUT_NOW when armed (zone ask is enough for paper)
                        if bool(actions_cfg.get("odte_1k_auto_enter", True)):
                            for sig in odte_1k.get("put_now") or []:
                                if str(sig.get("action") or sig.get("alert_action") or "").upper() in {
                                    "WAIT",
                                    "WATCH",
                                }:
                                    continue
                                if not sig.get("ask"):
                                    continue
                                if any(t.symbol == str(sig.get("symbol") or "").upper() for t in o1k_tracker.open_trades()):
                                    continue
                                o1k_tracker.enter(sig)
                        # Auto OUT when board says EXIT
                        if bool(actions_cfg.get("odte_1k_auto_exit", True)):
                            for sig in odte_1k.get("exit_now") or []:
                                sym = str(sig.get("symbol") or "")
                                for t in list(o1k_tracker.open_trades()):
                                    if t.symbol != sym:
                                        continue
                                    mark = float(sig.get("bid") or sig.get("ask") or t.mark or t.entry_ask or 0)
                                    o1k_tracker.exit_trade(t.id, exit_bid=mark, reason=str(sig.get("detail") or "AUTO OUT · SELL PUT"))
                        # Refresh book + re-decide open names after auto fills
                        if bool(actions_cfg.get("odte_1k_auto_enter", True)) or bool(actions_cfg.get("odte_1k_auto_exit", True)):
                            odte_1k["book"] = o1k_tracker.book.to_dict()
                            odte_1k["cash"] = odte_1k["book"].get("cash")
                            odte_1k["equity"] = odte_1k["book"].get("equity")
                            odte_1k["doubled"] = odte_1k["book"].get("doubled")
                            odte_1k["progress_2x_pct"] = odte_1k["book"].get("progress_2x_pct")
                            odte_1k["trades_today"] = odte_1k["book"].get("trades_today")
                            # Rebuild signals with updated open trades so OUT/HOLD cards match ledger
                            saved_orb = odte_1k.get("orb") or {}
                            saved_bt = odte_1k.get("backtest")
                            odte_1k = build_odte_1k_board(
                                quotes=quotes,
                                red_flag=red_flag_snapshot if isinstance(red_flag_snapshot, dict) else None,
                                actions=actions if isinstance(actions, dict) else None,
                                symbols=o1k_syms,
                                config=cfg,
                                orb_map=saved_orb,
                                open_trades=[t.to_dict() for t in o1k_tracker.open_trades()],
                                book=o1k_tracker.book.to_dict(),
                                starting_cash=float(actions_cfg.get("odte_1k_start_usd", 1000)),
                                position_size_usd=float(actions_cfg.get("odte_1k_position_size_usd", 850)),
                                position_pct=float(actions_cfg.get("odte_1k_position_pct", 0.85)),
                                max_trades_per_day=int(actions_cfg.get("odte_1k_max_trades_per_day", 2)),
                                max_orb_fetch=int(actions_cfg.get("odte_1k_max_orb_fetch", 20)),
                                max_contract_fetch=0,
                                fetch_bars=False,
                                fetch_contracts=False,
                                flatten_et=str(actions_cfg.get("odte_flatten_et", "15:45")),
                                aliases=aliases,
                                include_backtest=False,
                                backtest=saved_bt,
                            )
                            odte_1k["book"] = o1k_tracker.book.to_dict()
                            odte_1k["cash"] = odte_1k["book"].get("cash")
                            odte_1k["equity"] = odte_1k["book"].get("equity")
                            odte_1k["doubled"] = odte_1k["book"].get("doubled")
                            odte_1k["progress_2x_pct"] = odte_1k["book"].get("progress_2x_pct")
                            odte_1k["trades_today"] = odte_1k["book"].get("trades_today")
                        else:
                            odte_1k["book"] = o1k_tracker.book.to_dict()
                            odte_1k["cash"] = odte_1k["book"].get("cash")
                            odte_1k["equity"] = odte_1k["book"].get("equity")
                            odte_1k["doubled"] = odte_1k["book"].get("doubled")
                            odte_1k["progress_2x_pct"] = odte_1k["book"].get("progress_2x_pct")
                            odte_1k["trades_today"] = odte_1k["book"].get("trades_today")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("odte_1k board unavailable: %s", exc)
                    odte_1k = {"error": str(exc), "put_now": [], "disclaimer": "0DTE $1K board unavailable."}

                power_hour: dict = {}
                try:
                    if bool(actions_cfg.get("power_hour_enabled", True)):
                        from odte_scanner.signals.power_hour import (
                            build_power_hour_board,
                            power_hour_quote_order,
                            resolve_power_hour_symbols,
                            resolve_priority_symbols,
                            with_priority_names,
                        )

                        ph_syms = resolve_power_hour_symbols(
                            actions_cfg.get("power_hour_symbols"),
                            config=cfg,
                        )
                        max_q = int(actions_cfg.get("power_hour_max_quote_fetch", 48))
                        ph_priority = resolve_priority_symbols(cfg)
                        # Priority names outside the focus list (MARA, RIOT, LUNR) join the
                        # Power Hour board only. Display only; the scan universe is unchanged.
                        ph_syms = with_priority_names(ph_syms, ph_priority)
                        if live_marks:
                            for s in power_hour_quote_order(ph_syms, priority=ph_priority, cap=max_q):
                                if s not in quotes:
                                    aliases.setdefault(s, resolve_yahoo_symbol(s, cfg))
                                    try:
                                        q = fetch_live_quote(s, yahoo_symbol=aliases.get(s))
                                        if q:
                                            quotes[s] = q.to_dict()
                                    except Exception:  # noqa: BLE001
                                        pass
                        power_hour = build_power_hour_board(
                            quotes=quotes,
                            symbols=ph_syms,
                            config=cfg,
                            fetch_bars=bool(actions_cfg.get("power_hour_fetch_bars", True)) and live_marks,
                            max_bar_fetch=int(actions_cfg.get("power_hour_max_bar_fetch", 16)),
                            aliases=aliases,
                            priority=ph_priority,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("power hour board unavailable: %s", exc)
                    power_hour = {"error": str(exc), "long": [], "short": [], "disclaimer": "Power Hour board unavailable."}

                market = {}
                try:
                    from odte_scanner.market import build_market_board

                    market = build_market_board(
                        scores=scan.get("scores") or [],
                        quotes=quotes,
                        aliases=aliases,
                        # Earnings cache only — live Yahoo warm on every snapshot starves the UI
                        fetch_earnings=False,
                        earnings_max_fetch=int(
                            actions_cfg.get(
                                "market_board_earnings_max_fetch",
                                actions_cfg.get("challenge_earnings_max_fetch", 60),
                            )
                        ),
                        win_table=win_table if isinstance(win_table, dict) else None,
                    )
                    # Keep challenge earnings watch at least as broad as market board
                    if market.get("earnings_watch") and (
                        len(market.get("earnings_watch") or [])
                        >= len(challenge.get("earnings_watch") or [])
                    ):
                        challenge["earnings_watch"] = market.get("earnings_watch")
                        challenge["earnings_watch_buckets"] = {
                            "today": (market.get("counts") or {}).get("today", 0),
                            "this_week": (market.get("counts") or {}).get("this_week", 0),
                            "next_week": (market.get("counts") or {}).get("next_week", 0),
                            "post": (market.get("counts") or {}).get("post", 0),
                            "soon": (market.get("counts") or {}).get("soon", 0),
                        }
                        challenge["counts"] = {
                            **(challenge.get("counts") or {}),
                            "earn_today": challenge["earnings_watch_buckets"]["today"],
                            "earn_this_week": challenge["earnings_watch_buckets"]["this_week"],
                            "earn_next_week": challenge["earnings_watch_buckets"]["next_week"],
                        }
                except Exception as exc:  # noqa: BLE001
                    logger.warning("market board unavailable: %s", exc)
                    market = {"error": str(exc), "by_earnings": [], "by_volume": [], "by_score": []}

                lottery_v2: dict = {
                    "desk": "lottery_v2",
                    "title": "Lottery v2 — LOG ONLY",
                    "log_only": True,
                    "routed": False,
                    "tickets": [],
                    "log": [],
                    "skip": [],
                    "counts": {"log": 0, "skip": 0, "scanned": 0},
                    "note": "Lottery v2 log-only lane unavailable.",
                }
                try:
                    if bool(actions_cfg.get("lottery_v2_enabled", True)):
                        from odte_scanner.signals.lottery_v2 import (
                            append_lottery_v2_log,
                            build_lottery_v2_board,
                            harvest_live_inputs,
                            rules_from_config,
                        )

                        v2_rules = rules_from_config(actions_cfg)
                        harvested = harvest_live_inputs(
                            quotes=quotes,
                            explosive=explosive if isinstance(explosive, list) else [],
                            radar=radar if isinstance(radar, dict) else {},
                            chase=chase_radar if isinstance(chase_radar, dict) else {},
                            rip=rip_radar if isinstance(rip_radar, dict) else {},
                            odte_1k=odte_1k if isinstance(odte_1k, dict) else {},
                            power_hour=power_hour if isinstance(power_hour, dict) else {},
                            free_dealer=free_dealer if isinstance(free_dealer, dict) else {},
                            flow_leaders=flow_leaders if isinstance(flow_leaders, list) else [],
                            focus_names=list(actions_cfg.get("lottery_v2_focus") or []),
                        )
                        lottery_v2 = build_lottery_v2_board(
                            harvested["candidates"],
                            tape_by_symbol=harvested["tape_by_symbol"],
                            rules=v2_rules,
                            vix=harvested["vix"],
                            vix_rising=harvested["vix_rising"],
                            gex=harvested["gex"],
                            gex_regime=harvested["gex_regime"],
                            flow_by_symbol=harvested["flow_by_symbol"],
                        )
                        # Log file only. Do not pass this board to the journal or Webull.
                        if v2_rules.log_path and lottery_v2.get("tickets"):
                            v2_path = Path(v2_rules.log_path)
                            if not v2_path.is_absolute():
                                v2_path = ROOT / v2_path
                            append_lottery_v2_log(lottery_v2, v2_path)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("lottery v2 unavailable: %s", exc)
                    lottery_v2 = {**lottery_v2, "error": str(exc)}

                # Unified walls map for all recommended surfaces (challenge + echo + action cards)
                walls_by_symbol: dict[str, dict] = {}
                try:
                    from odte_scanner.options.walls import wall_exit_levels

                    for p in ((echo.get("dealer_edge") or {}).get("profiles") or []):
                        sym = str(p.get("symbol") or "").upper()
                        if not sym:
                            continue
                        walls_by_symbol[sym] = {
                            **wall_exit_levels(
                                right="C",
                                spot=p.get("spot"),
                                call_wall=p.get("call_wall"),
                                put_wall=p.get("put_wall"),
                                buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                            ),
                            "flip": p.get("flip"),
                            "regime": p.get("regime"),
                            "exit_hint": None,
                            "source": "echo_gex",
                        }
                        walls_by_symbol[sym]["exit_hint"] = walls_by_symbol[sym].get("exit_hint")
                    for t in (challenge.get("tickets") or []):
                        sym = str(t.get("symbol") or "").upper()
                        if not sym or t.get("call_wall") is None and t.get("put_wall") is None:
                            continue
                        right = str(t.get("right") or "C").upper()
                        refreshed_w = wall_exit_levels(
                            right=right,
                            spot=t.get("spot") or t.get("live_last"),
                            call_wall=t.get("call_wall"),
                            put_wall=t.get("put_wall"),
                            buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                        )
                        walls_by_symbol[sym] = {
                            "call_wall": t.get("call_wall"),
                            "put_wall": t.get("put_wall"),
                            "call_wall_oi": t.get("call_wall_oi"),
                            "put_wall_oi": t.get("put_wall_oi"),
                            "primary_wall": t.get("primary_wall"),
                            "primary_wall_side": t.get("primary_wall_side"),
                            "soft_exit": refreshed_w.get("soft_exit") or t.get("soft_exit"),
                            "wall_buffer_usd": t.get("wall_buffer_usd"),
                            "exit_hint": refreshed_w.get("exit_hint") or t.get("wall_exit_hint"),
                            "wall_exit_hint": refreshed_w.get("exit_hint") or t.get("wall_exit_hint"),
                            "flip": t.get("gex_flip"),
                            "regime": t.get("gex_regime"),
                            "right": right,
                            "source": "challenge",
                        }
                    # Soft-exit hint for long bias on action-card names using call wall
                    for sym, w in list(walls_by_symbol.items()):
                        if w.get("soft_exit") is None and w.get("call_wall") is not None:
                            refreshed_w = wall_exit_levels(
                                right="C",
                                spot=None,
                                call_wall=w.get("call_wall"),
                                put_wall=w.get("put_wall"),
                                call_wall_oi=w.get("call_wall_oi"),
                                put_wall_oi=w.get("put_wall_oi"),
                                buffer_usd=float(actions_cfg.get("wall_exit_buffer_usd", 0.10)),
                            )
                            walls_by_symbol[sym] = {**w, **refreshed_w, "exit_hint": refreshed_w.get("exit_hint")}
                    # Attach walls onto market board rows for Screener
                    for key in ("by_earnings", "by_volume", "by_score"):
                        for row in market.get(key) or []:
                            w = walls_by_symbol.get(str(row.get("symbol") or "").upper())
                            if not w:
                                continue
                            row["call_wall"] = w.get("call_wall")
                            row["put_wall"] = w.get("put_wall")
                            row["soft_exit"] = w.get("soft_exit")
                            row["wall_exit_hint"] = w.get("exit_hint") or w.get("wall_exit_hint")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("walls_by_symbol merge failed: %s", exc)
                    walls_by_symbol = {}

                # Persist recommendation history (lottery / challenge / 0DTE / weekly / swing)
                rec_log_payload: dict = {}
                try:
                    from odte_scanner.trading.rec_log import RecommendationLog

                    rec_path = Path(actions_cfg.get("rec_log_path", "outputs/recommendation_log.json"))
                    if not rec_path.is_absolute():
                        rec_path = ROOT / rec_path
                    if rlog_shared is not None and Path(rlog_shared.path) == Path(rec_path):
                        rlog = rlog_shared
                    else:
                        rlog = RecommendationLog(rec_path)
                    rlog_shared = None
                    rlog.sync_all(
                        lottery=lottery,
                        challenge=challenge,
                        actions=actions,
                        action_cards=scan.get("action_cards") or {},
                        radar=radar,
                        journal=journal,
                        odte_1k=odte_1k,
                    )
                    by_section = {
                        "lottery": rlog.board(section="lottery", limit=30),
                        "challenge": rlog.board(section="challenge", limit=30),
                        "odte_1k": rlog.board(section="odte_1k", limit=30),
                        "odte": rlog.board(section="odte", limit=30),
                        "weekly": rlog.board(section="weekly", limit=30),
                        "swing": rlog.board(section="swing", limit=30),
                        "radar": rlog.board(section="radar", limit=30),
                    }
                    rec_log_payload = {
                        **rlog.board(limit=50),
                        "by_section": by_section,
                        "lottery": by_section["lottery"],
                        "challenge": by_section["challenge"],
                        "odte_1k": by_section["odte_1k"],
                        "odte": by_section["odte"],
                        "weekly": by_section["weekly"],
                        "swing": by_section["swing"],
                        "radar": by_section["radar"],
                    }
                    if insights and isinstance(insights, dict):
                        perf = (insights.get("performance") or {})
                        if perf.get("realized_pnl_usd") is not None:
                            rec_log_payload["paper_pnl_usd"] = perf["realized_pnl_usd"]
                            rec_log_payload["journal_pnl_usd"] = perf["realized_pnl_usd"]
                except Exception as exc:  # noqa: BLE001
                    logger.warning("recommendation log unavailable: %s", exc)
                    rec_log_payload = {"error": str(exc), "open_recs": [], "closed_recs": [], "by_section": {}}

                # BUY/SELL NOW board: hide stale BUY rows after close; allow fresh re-entry
                # stamps (signaled_at > closed_at). Loss cooldowns remain separate.
                try:
                    from odte_scanner.signals.now_board_filter import apply_settled_contract_filter

                    apply_settled_contract_filter(
                        journal=journal,
                        rec_log=rec_log_payload if isinstance(rec_log_payload, dict) else None,
                        actions=actions if isinstance(actions, dict) else None,
                        lottery=lottery if isinstance(lottery, dict) else None,
                        rip_radar=rip_radar if isinstance(rip_radar, dict) else None,
                        beauty_monthly=beauty_monthly if isinstance(beauty_monthly, dict) else None,
                        level_watch=level_watch if isinstance(level_watch, dict) else None,
                        challenge=challenge if isinstance(challenge, dict) else None,
                        odte_1k=odte_1k if isinstance(odte_1k, dict) else None,
                    )
                    if journal is not None and isinstance(actions, dict):
                        from odte_scanner.trading.insights import build_insights as _insights_after_filter

                        insights = _insights_after_filter(
                            journal=journal, actions=actions, win_rates=win_table
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("settled-contract BUY filter skipped: %s", exc)

                ml6 = scan.get("ml6")
                if not ml6:
                    ml6 = _read_json(ROOT / "outputs" / "latest_ml6.json")
                if not ml6 and not offline:
                    try:
                        from odte_scanner.ml6.board import build_ml6_board

                        ml6 = build_ml6_board()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("ML6 snapshot fallback failed: %s", exc)
                        ml6 = {}
                ml6 = ml6 or {}

                # Refresh ML6 BUY/SELL automation with live quotes + open journal trades
                if live_marks:
                    try:
                        from odte_scanner.data.fetcher import fetch_many as _fetch_many
                        from odte_scanner.data.live_quotes import fetch_live_quote as _flq
                        from odte_scanner.ml6.board import build_ml6_board as _bml6
                        from odte_scanner.ml6.watchlist import ml6_tickers as _ml6t

                        ml6_syms = _ml6t()
                        for s in ml6_syms:
                            aliases.setdefault(s, resolve_yahoo_symbol(s, cfg))
                        ml6_quotes: dict = {}
                        for sym in ml6_syms:
                            qq = quotes.get(sym)
                            if not qq:
                                lq = _flq(sym, yahoo_symbol=aliases.get(sym))
                                if lq:
                                    qq = lq.to_dict() if hasattr(lq, "to_dict") else dict(lq)
                            if qq:
                                ml6_quotes[sym] = qq
                                quotes[sym] = qq
                        open_ml6 = []
                        if journal is not None:
                            open_ml6 = [t.to_dict() for t in journal.book.trades if t.status == "open"]
                        elif isinstance(ledger, dict):
                            open_ml6 = [t for t in (ledger.get("trades") or []) if t.get("status") == "open"]
                        hist = _fetch_many(ml6_syms, period="1y", aliases=aliases)
                        ml6 = _bml6(
                            hist,
                            quotes=ml6_quotes,
                            symbols=ml6_syms,
                            open_trades=open_ml6,
                            min_buy_score=float((cfg.get("ml6") or {}).get("min_buy_score", 70)),
                            attach_calls=bool((cfg.get("ml6") or {}).get("attach_calls", True)),
                        )
                        # Paper sync ML6 BUY/SELL like lottery desk
                        if journal is not None and jcfg.get("enabled", True) and bool((cfg.get("ml6") or {}).get("auto_trade", True)):
                            from odte_scanner.trading.insights import build_insights as _bi2

                            ml6_sync = journal.sync_from_actions(
                                {"buy_now": [], "sell_now": [], "buy_now_0dte": [], "buy_now_weekly": []},
                                max_risk_usd=float(jcfg.get("max_risk_per_trade_usd", 250)),
                                auto_enter=bool(jcfg.get("auto_enter", True)),
                                auto_exit=bool(jcfg.get("auto_exit", True)),
                                ml6=ml6.get("actions"),
                            )
                            if journal_sync is None:
                                journal_sync = ml6_sync
                            else:
                                journal_sync = dict(journal_sync)
                                journal_sync["entered"] = list(journal_sync.get("entered") or []) + list(
                                    ml6_sync.get("entered") or []
                                )
                                journal_sync["exited"] = list(journal_sync.get("exited") or []) + list(
                                    ml6_sync.get("exited") or []
                                )
                            if ml6_sync.get("exited") or ml6_sync.get("entered"):
                                insights = _bi2(journal=journal, actions=actions, win_rates=win_table)
                            ml6["journal_sync"] = {
                                "entered": len(ml6_sync.get("entered") or []),
                                "exited": len(ml6_sync.get("exited") or []),
                            }
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("ML6 live action refresh failed: %s", exc)

                # Persist boards so /api/webull/sync + auto_sync see the same ENTER/EXIT set
                if isinstance(actions, dict):
                    # Compact expiry / intraday pack for Echo desk (no raw minute ticks)
                    greek_flow_sum: dict = {}
                    for sym, pack in ((uw_flow or {}).get("greek_flow_by_ticker") or {}).items():
                        if not isinstance(pack, dict):
                            continue
                        greek_flow_sum[str(sym).upper()] = {
                            "ok": bool(pack.get("ok")),
                            "greek": pack.get("greek_by_expiry") or {},
                            "flow": pack.get("flow_per_expiry") or {},
                        }
                    contract_intra_sum: dict = {}
                    for cid, pack in ((uw_flow or {}).get("contract_intraday") or {}).items():
                        if not isinstance(pack, dict):
                            continue
                        contract_intra_sum[str(cid).upper()] = {
                            "ok": bool(pack.get("ok")),
                            "summary": pack.get("summary") or {},
                            "bars_n": pack.get("bars_n"),
                        }
                    uw_summary = {
                        "ok": bool((uw_flow or {}).get("ok")),
                        "configured": bool((uw_flow or {}).get("configured")),
                        "alerts_n": (uw_flow or {}).get("alerts_n"),
                        "bullish_calls": list((uw_flow or {}).get("bullish_calls") or [])[:24],
                        "bearish_puts": list((uw_flow or {}).get("bearish_puts") or [])[:24],
                        "error": (uw_flow or {}).get("error"),
                        "source": "unusual_whales",
                        "market_tide": (uw_flow or {}).get("market_tide") or market_tide or {},
                        "darkpool_leaders": list(
                            ((uw_flow or {}).get("darkpool") or {}).get("leaders") or []
                        )[:12],
                        "greek_flow_by_ticker": greek_flow_sum,
                        "contract_intraday": contract_intra_sum,
                        "expiry_headlines": list((uw_flow or {}).get("expiry_headlines") or [])[:8],
                        "drives": [
                            "BUY_NOW",
                            "SELL_NOW",
                            "lottery",
                            "rip",
                            "beauty",
                            "level_watch",
                            "chart_patterns",
                            "odte_1k",
                            "challenge_ENTRY",
                        ],
                    }
                    actions["uw_flow"] = uw_summary
                    fg = dict(actions.get("flow_gate") or {})
                    fg["unusual_whales"] = uw_summary.get("ok")
                    fg["uw_configured"] = uw_summary.get("configured")
                    fg["market_tide"] = (uw_summary.get("market_tide") or {}).get("sentiment")
                    actions["flow_gate"] = fg
                    if isinstance(echo, dict):
                        echo["uw_flow"] = uw_summary
                        if flow_board_kw.get("flow_leaders"):
                            echo["flow_leaders"] = flow_board_kw["flow_leaders"][:20]
                        if (uw_flow or {}).get("darkpool"):
                            echo["uw_darkpool"] = (uw_flow or {}).get("darkpool")
                    if isinstance(lottery, dict):
                        lottery["uw_flow"] = {
                            "ok": uw_summary.get("ok"),
                            "market_tide": (uw_summary.get("market_tide") or {}).get("sentiment"),
                        }
                # Tradier full market pack (quotes/chains/expirations/timesales/clock)
                tradier_status: dict = {"configured": False, "ok": False, "source": "tradier"}
                try:
                    from odte_scanner.data.tradier import probe as tradier_probe

                    tradier_status = tradier_probe()
                    if tradier_status.get("configured"):
                        logger.info(
                            "Tradier marks configured=%s ok=%s sandbox=%s clock=%s endpoints=%s",
                            tradier_status.get("configured"),
                            tradier_status.get("ok"),
                            tradier_status.get("sandbox"),
                            (tradier_status.get("clock") or {}).get("state"),
                            tradier_status.get("endpoints"),
                        )
                    else:
                        logger.warning("Tradier marks skipped — TRADIER_ACCESS_TOKEN not set")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("tradier status failed: %s", exc)
                    tradier_status = {
                        "configured": False,
                        "ok": False,
                        "error": str(exc),
                        "source": "tradier",
                    }
                # Polygon / Massive backup marks
                polygon_status: dict = {"configured": False, "ok": False, "source": "polygon"}
                try:
                    from odte_scanner.data.polygon import probe as polygon_probe

                    polygon_status = polygon_probe()
                    if polygon_status.get("configured"):
                        logger.info(
                            "Polygon/Massive configured=%s ok=%s source=%s",
                            polygon_status.get("configured"),
                            polygon_status.get("ok"),
                            polygon_status.get("source"),
                        )
                    else:
                        logger.info("Polygon/Massive skipped — POLYGON_API_KEY not set")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("polygon status failed: %s", exc)
                    polygon_status = {
                        "configured": False,
                        "ok": False,
                        "error": str(exc),
                        "source": "polygon",
                    }
                if isinstance(actions, dict):
                    actions["tradier"] = tradier_status
                    actions["polygon"] = polygon_status
                    # Desk confidence: Yahoo≈58; +UW≈70; +Tradier≈80; +Polygon≈85; ORATS later ≈90
                    uw_ok = bool((actions.get("uw_flow") or {}).get("ok"))
                    tr_ok = bool(tradier_status.get("ok"))
                    poly_ok = bool(polygon_status.get("ok"))
                    conf = 58
                    if uw_ok:
                        conf += 12
                    if tr_ok:
                        conf += 10
                    if uw_ok and tr_ok:
                        conf += 3
                    if tradier_live and offline:
                        conf += 2
                    if poly_ok:
                        conf += 5  # backup marks / denser snapshots
                    soft_cap = 88 if poly_ok else 80
                    actions["data_confidence"] = {
                        "pct": min(soft_cap, conf),
                        "cap_note": (
                            "Soft cap ~88% with Polygon backup; ORATS IV filter can push ~90"
                            if poly_ok
                            else "Hard cap ~80% without Polygon/ORATS"
                        ),
                        "unusual_whales": uw_ok,
                        "tradier": tr_ok,
                        "polygon": poly_ok,
                        "tradier_live_on_pages": bool(tradier_live and offline),
                        "quotes_landed": len(quotes),
                        "mark_source_priority": ["tradier", "polygon", "yahoo", "cache"],
                        "feeds": {
                            "uw": "flow+tide+darkpool" if uw_ok else "off",
                            "tradier": (
                                "quotes+chains+expirations+timesales+clock"
                                if tr_ok
                                else ("configured-fail" if tradier_status.get("configured") else "off")
                            ),
                            "polygon": (
                                "equity+option snapshots"
                                if poly_ok
                                else ("configured-fail" if polygon_status.get("configured") else "off")
                            ),
                        },
                    }
                    # Soft haircut when Pages claimed live Tradier but no quotes landed
                    if offline and tradier_live and len(quotes) == 0 and not poly_ok:
                        actions["data_confidence"]["pct"] = max(55, int(actions["data_confidence"]["pct"]) - 8)
                        actions["data_confidence"]["note"] = "Tradier token set but no equity quotes in snapshot"

                # Sure-winner desk — cap 1–2/day high-conviction tickets (GO HUGE / SIZE UP)
                sure_winners: dict = {
                    "winners": [],
                    "buy_now": [],
                    "counts": {},
                    "note": "Gold Setup desk off or unavailable.",
                }
                if bool(actions_cfg.get("sure_winners_enabled", True)):
                    try:
                        from odte_scanner.signals.exit_rules import load_exit_rules
                        from odte_scanner.signals.sure_winners import build_sure_winner_board

                        _gold_rule = load_exit_rules((cfg.get("live_trading") or {}).get("exits")).get(
                            "sure_winner"
                        )

                        sw_path = Path(
                            actions_cfg.get("sure_winners_store_path") or "outputs/sure_winners_day.json"
                        )
                        if not sw_path.is_absolute():
                            sw_path = ROOT / sw_path
                        sure_board = build_sure_winner_board(
                            actions=actions if isinstance(actions, dict) else None,
                            challenge=challenge if isinstance(challenge, dict) else None,
                            rip_radar=rip_radar if isinstance(rip_radar, dict) else None,
                            max_per_day=int(actions_cfg.get("sure_winners_max_per_day", 2)),
                            min_ask=float(actions_cfg.get("sure_winners_min_ask", 0.15)),
                            max_ask=float(actions_cfg.get("sure_winners_max_ask", 10.0)),
                            mega_max_ask=float(
                                actions_cfg.get(
                                    "sure_winners_mega_max_ask",
                                    actions_cfg.get("sure_winners_max_ask", 12.0),
                                )
                            ),
                            allow_solid=bool(actions_cfg.get("sure_winners_allow_solid", True)),
                            store_path=sw_path,
                            red_flag=red_flag_snapshot if isinstance(red_flag_snapshot, dict) else None,
                            respect_gex=bool(actions_cfg.get("sure_winners_respect_gex", True)),
                            gold_exit=None if _gold_rule is None else _gold_rule.gold,
                        )
                        # Re-bind annotated source desks so color flags land on BUY NOW cards
                        if isinstance(sure_board.get("actions"), dict):
                            actions = sure_board["actions"]
                        if isinstance(sure_board.get("challenge"), dict):
                            challenge = sure_board["challenge"]
                        sure_winners = {
                            k: v
                            for k, v in sure_board.items()
                            if k not in {"actions", "challenge", "store"}
                        }
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("sure winners unavailable: %s", exc)
                        sure_winners = {
                            "error": str(exc),
                            "winners": [],
                            "buy_now": [],
                            "counts": {},
                            "note": "Gold Setup desk temporarily unavailable.",
                        }

                diamond_board: dict = {"signals": [], "qualified": [], "note": "Diamond board unavailable."}
                try:
                    from odte_scanner.signals.diamond_board import load_diamond_board

                    diamond_board = load_diamond_board()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("diamond board failed: %s", exc)
                    diamond_board = {
                        "ok": False,
                        "error": str(exc)[:200],
                        "signals": [],
                        "qualified": [],
                        "note": "Diamond board temporarily unavailable.",
                    }
                sniper_board: dict = {"signals": [], "qualified": [], "note": "Sniper board unavailable."}
                try:
                    from odte_scanner.signals.sniper_board import load_sniper_board

                    sniper_board = load_sniper_board()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("sniper board failed: %s", exc)
                    sniper_board = {
                        "ok": False,
                        "error": str(exc)[:200],
                        "signals": [],
                        "qualified": [],
                        "note": "Sniper board temporarily unavailable.",
                    }

                cache_path = ROOT / "outputs" / "ui_snapshot_cache.json"
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(
                        cache_path,
                        dumps_strict(
                            {
                                "generated_at": datetime.now(timezone.utc).isoformat(),
                                "actions": actions,
                                "lottery": lottery,
                                "lottery_v2": lottery_v2,
                                "challenge": challenge,
                                "odte_1k": odte_1k,
                                "radar": radar,
                                "chase_radar": chase_radar,
                                "rip_radar": rip_radar,
                                "beauty_monthly": beauty_monthly,
                                "level_watch": level_watch,
                                "chart_patterns": chart_patterns,
                                "sure_winners": sure_winners,
                                "diamond": diamond_board,
                                "sniper": sniper_board,
                                "option_flow": (echo.get("option_flow") if isinstance(echo, dict) else None),
                            },
                            indent=2,
                            default=str,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("ui snapshot cache write failed: %s", exc)

                webull_payload = _webull_status_payload()
                lt_cfg = cfg.get("live_trading") or {}
                # Auto-stage BUY/SELL into Webull ledger (preview/dry-run by default).
                # Also run offline so Pages export captures history after a scan.
                if bool(lt_cfg.get("auto_sync", True)):
                    try:
                        webull_payload = _run_webull_sync(
                            actions=actions,
                            lottery=lottery,
                            challenge=challenge,
                            sure_winners=sure_winners if isinstance(sure_winners, dict) else None,
                            diamond=diamond_board if isinstance(diamond_board, dict) else None,
                            sniper=sniper_board if isinstance(sniper_board, dict) else None,
                            option_flow=(echo.get("option_flow") if isinstance(echo, dict) else None),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("webull auto_sync failed: %s", exc)
                        webull_payload = {**(webull_payload or {}), "auto_sync_error": str(exc)}

                daily_pnl: dict = {}
                try:
                    from odte_scanner.trading.daily_pnl import build_daily_pnl

                    journal_book = None
                    if journal is not None:
                        try:
                            journal_book = journal.book.to_dict()
                        except Exception:  # noqa: BLE001
                            journal_book = None
                    daily_pnl = build_daily_pnl(
                        insights=insights if isinstance(insights, dict) else None,
                        journal_book=journal_book,
                        challenge=challenge if isinstance(challenge, dict) else None,
                        odte_1k=odte_1k if isinstance(odte_1k, dict) else None,
                        rec_log=rec_log_payload if isinstance(rec_log_payload, dict) else None,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("daily_pnl build failed: %s", exc)
                    daily_pnl = {"error": str(exc), "totals": {}, "by_day": [], "closed": [], "open": []}

                spx_strategy: dict = {}
                try:
                    from odte_scanner.signals.spx_strategy import build_spx_desk

                    spx_strategy = build_spx_desk(cfg=cfg, quotes=quotes)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("spx strategy failed: %s", exc)
                    spx_strategy = {
                        "ok": False,
                        "error": str(exc)[:200],
                        "setups": [],
                        "book": {"open": [], "closed": []},
                    }

                scorecard_public: dict = {}
                try:
                    from odte_scanner.scorecard.service import observe_snapshot

                    scorecard_public = observe_snapshot(
                        sure_winners=sure_winners if isinstance(sure_winners, dict) else None,
                        option_flow=(echo.get("option_flow") if isinstance(echo, dict) else None),
                        diamond=diamond_board if isinstance(diamond_board, dict) else None,
                        sniper=sniper_board if isinstance(sniper_board, dict) else None,
                        scores=scan.get("scores") or [],
                        spx_board=spx_strategy,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("scorecard observe failed: %s", exc)
                    scorecard_public = {
                        "error": str(exc),
                        "rows": [],
                        "summary": {},
                        "chain": {"ok": False, "error": str(exc)},
                    }

                paper_desk_view: dict = {"kotegawa": {}, "million_challenge": {}, "rows": [], "portal": {}}
                try:
                    from odte_scanner.desks.service import portal_view

                    paper_desk_view = portal_view(
                        cfg,
                        challenge=challenge if isinstance(challenge, dict) else None,
                        quotes=quotes if isinstance(quotes, dict) else None,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("paper desks failed: %s", exc)
                from odte_scanner.desks.portal_feed import snapshot_fields

                paper_fields = snapshot_fields(paper_desk_view)
                if isinstance(scorecard_public, dict):
                    scorecard_public = dict(scorecard_public)
                    scorecard_public["paper_desks"] = list(paper_fields["paper_desks"])

                strategy_record: dict = {"strategies": [], "rows": [], "kind": "modeled"}
                try:
                    from odte_scanner.trading.strategy_record import observe_snapshot as _observe_strategies

                    strategy_record = _observe_strategies(
                        {
                            "chart_patterns": chart_patterns if isinstance(chart_patterns, dict) else {},
                            "beauty_monthly": beauty_monthly if isinstance(beauty_monthly, dict) else {},
                            "level_watch": level_watch if isinstance(level_watch, dict) else {},
                            "power_hour": power_hour if isinstance(power_hour, dict) else {},
                            "lottery_v2": lottery_v2 if isinstance(lottery_v2, dict) else {},
                            "ml6": ml6 if isinstance(ml6, dict) else {},
                            "chase_radar": chase_radar if isinstance(chase_radar, dict) else {},
                            "action_cards": (scan.get("action_cards") if isinstance(scan, dict) else {}) or {},
                            "horizons": (scan.get("horizons") if isinstance(scan, dict) else {}) or {},
                            "quotes": quotes if isinstance(quotes, dict) else {},
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("strategy record skipped: %s", exc)
                    strategy_record = {"error": str(exc), "strategies": [], "rows": [], "kind": "modeled"}

                return sanitize_for_json(
                        {
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                        "offline": offline,
                        "host": "github-pages" if offline else "live",
                        "session": scan.get("session_weekday"),
                        "universe_mode": scan.get("universe_mode"),
                        "universe_size": scan.get("universe_size"),
                        "focus_size": focus_size,
                        "liquid_size": liquid_size,
                        "scores": scan.get("scores") or [],
                        "horizons": scan.get("horizons") or {},
                        "action_cards": scan.get("action_cards") or {},
                        "quality_gates": scan.get("quality_gates") or {},
                        "call_candidates": refreshed,
                        "explosive": explosive,
                        "lottery": lottery,
                        "lottery_v2": lottery_v2,
                        "ml6": ml6,
                        "red_flag": red_flag_snapshot,
                        "free_dealer": free_dealer,
                        "radar": radar,
                        "chase_radar": chase_radar,
                        "rip_radar": rip_radar,
                        "beauty_monthly": beauty_monthly,
                        "level_watch": level_watch,
                        "chart_patterns": chart_patterns,
                        "sure_winners": sure_winners,
                        "diamond": diamond_board,
                        "sniper": sniper_board,
                        "echo": echo,
                        "flow_source": (echo.get("option_flow") or {}).get("flow_source")
                        if isinstance(echo, dict)
                        else "yahoo",
                        "bullflow": (echo.get("option_flow") or {}).get("bullflow")
                        if isinstance(echo, dict)
                        else None,
                        "challenge": challenge,
                        "tradier": tradier_status,
                        "polygon": polygon_status,
                        "data_confidence": (actions.get("data_confidence") if isinstance(actions, dict) else None),
                        "odte_1k": odte_1k,
                        "power_hour": power_hour,
                        "market": market,
                        "walls_by_symbol": walls_by_symbol,
                        "watch": {"quotes": quotes},
                        "ledger": ledger,
                        "actions": actions,
                        "hist_win_gate": actions.get("hist_win_gate"),
                        "insights": insights,
                        "journal_sync": journal_sync,
                        "daily_pnl": daily_pnl,
                        "win_rates": win_table,
                        "rec_log": rec_log_payload,
                        "strategy_record": strategy_record,
                        "webull": webull_payload,
                        "scorecard": scorecard_public,
                        "kotegawa": paper_fields["kotegawa"],
                        "million_challenge": paper_fields["million_challenge"],
                        "paper_desks": paper_fields["paper_desks"],
                        "paper_portal": paper_fields["paper_portal"],
                        "edge": _edge_report(scorecard_public),
                        "spx_strategy": spx_strategy,
                        "expected_move": _expected_move_block(),
                        "confluence": _confluence_block(),
                        "rip_v2_shadow": _rip_v2_shadow_block(),
                        "news_desk": _news_desk_block(),
                        "biotech_watch": _biotech_watch_block(),
                        "spcx_catalyst": _spcx_catalyst_block(),
                        "squeeze_fire": _squeeze_fire_block(),
                        "retest_astro": _retest_astro_block(),
                        "spx_trap_eqh": _spx_trap_eqh_block(),
                        "graded_path": _graded_path_block(),
                        "levels_card": _levels_card_block(),
                        }
                    )

            def _store_snapshot(payload):
                _snap_memo["body"] = payload
                _snap_memo["t"] = time.time()
                try:
                    outp = ROOT / "outputs" / "last_api_snapshot.json"
                    outp.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(outp, dumps_strict(payload, indent=2, default=str))
                except Exception:
                    pass

            # Stale-while-revalidate: a stale-but-usable board (younger than
            # SNAPSHOT_STALE_SEC) is served now and rebuilt on a background
            # thread, so no request waits the 60s+ build. ?fresh=1, offline /
            # Pages builds, a pre-sure-winner shape and SNAPSHOT_SWR=0 keep the
            # old synchronous path.
            swr_on = str(os.environ.get("SNAPSHOT_SWR", "1")).strip().lower() not in {"0", "false", "no", "off"}
            if (
                swr_on
                and not force
                and isinstance(cached, dict)
                and age < soft_ttl
                and not stale_shape
                and not _snapshot_offline()
            ):
                def _background_rebuild():
                    try:
                        try:
                            fresh_payload = sanitize_for_json(_build_snapshot_payload())
                        except Exception:  # noqa: BLE001
                            logger.exception("background snapshot build failed; keeping last board")
                            return
                        if isinstance(fresh_payload, dict):
                            _store_snapshot(fresh_payload)
                    finally:
                        _snap_gate.release()

                worker = threading.Thread(target=_background_rebuild, name="snapshot-swr", daemon=True)
                try:
                    worker.start()
                    handed_off = True
                except Exception:  # noqa: BLE001
                    logger.exception("could not start background snapshot build; building inline")
                if handed_off:
                    return jsonify(_overlay_live(cached))

            try:
                payload = sanitize_for_json(_build_snapshot_payload())
            except Exception as exc:  # noqa: BLE001
                logger.exception("snapshot build failed")
                note = _public_snapshot_error(exc)
                fresh = _snap_memo.get("body")
                if isinstance(fresh, dict):
                    return jsonify(_overlay_live(_annotate_snapshot(fresh, note)))
                return jsonify(_overlay_live(_partial_snapshot(note)))
            if not isinstance(payload, dict):
                payload = _partial_snapshot("snapshot payload was not an object")
            _store_snapshot(payload)
            try:
                return jsonify(_overlay_live(payload))
            except Exception as exc:  # noqa: BLE001
                logger.exception("snapshot encode failed")
                return jsonify(_overlay_live(_partial_snapshot(_public_snapshot_error(exc))))
        finally:
            if not handed_off:
                _snap_gate.release()

    def _challenge_tracker():
        from odte_scanner.challenge.tracker import ChallengeTracker

        ch_path = Path(actions_cfg.get("challenge_ledger_path", "outputs/challenge_ledger.json"))
        if not ch_path.is_absolute():
            ch_path = ROOT / ch_path
        from odte_scanner.signals.exit_rules import challenge_uses_tp100, load_exit_rules

        _exit_rules = load_exit_rules((cfg.get("live_trading") or {}).get("exits"))
        return ChallengeTracker(
            ch_path,
            starting_cash=float(actions_cfg.get("challenge_start_usd", 1000)),
            epoch=str(actions_cfg.get("challenge_epoch") or ""),
            rebuild_seed_usd=(
                float(actions_cfg["challenge_rebuild_seed_usd"])
                if actions_cfg.get("challenge_rebuild_seed_usd") is not None
                else None
            ),
            rebuild_reason=str(actions_cfg.get("challenge_rebuild_reason") or "") or None,
            target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
            exit_rule="tp100" if challenge_uses_tp100(_exit_rules) else "",
        )

    @app.post("/api/challenge/enter")
    def challenge_enter():
        """Paper-enter a challenge ticket by symbol/right (uses latest snapshot board)."""
        from odte_scanner.challenge import build_challenge_board
        from odte_scanner.calendars import resolve_yahoo_symbol
        from odte_scanner.data.live_quotes import fetch_live_quote

        body = request.get_json(silent=True) or {}
        symbol = str(body.get("symbol") or "").upper()
        right = str(body.get("right") or "C").upper()
        if not symbol:
            return jsonify({"ok": False, "error": "symbol required"}), 400

        tracker = _challenge_tracker()
        if tracker.open_trades() and len(tracker.open_trades()) >= int(actions_cfg.get("challenge_max_open", 1)):
            return jsonify({"ok": False, "error": "sleeve already has an open flip — EXIT first"}), 409

        scan = _read_json(ROOT / "outputs" / "latest_scan.json") or {}
        win_table = scan.get("win_rates") or load_win_rate_table() or {}
        alias = resolve_yahoo_symbol(symbol, cfg)
        q = fetch_live_quote(symbol, yahoo_symbol=alias)
        quotes = {symbol: q.to_dict()} if q else {}
        board = build_challenge_board(
            win_table=win_table if isinstance(win_table, dict) else None,
            scores=scan.get("scores") or [],
            quotes=quotes,
            aliases={symbol: alias},
            open_trades=[t.to_dict() for t in tracker.book.trades],
            start_usd=float(actions_cfg.get("challenge_start_usd", 1000)),
            target_usd=float(actions_cfg.get("challenge_target_usd", 100_000)),
            flips=int(actions_cfg.get("challenge_flips", 15)),
            max_tickets=int(actions_cfg.get("challenge_max_tickets", 10)),
            fetch_contracts=True,
            fetch_earnings=False,
            sprint_desk=bool(actions_cfg.get("challenge_sprint_desk", True)),
            min_dte=int(actions_cfg.get("challenge_min_dte", 1)),
            max_dte=int(actions_cfg.get("challenge_max_dte", 5)),
            prefer_dte=int(actions_cfg.get("challenge_prefer_dte", 2)),
            target_premium_min=float(actions_cfg.get("challenge_target_premium_min", 1.5)),
            target_premium_max=float(actions_cfg.get("challenge_target_premium_max", 2.0)),
            loss_cooldown_symbols=tracker.recent_loss_symbols(
                cooldown_days=int(actions_cfg.get("challenge_loss_cooldown_days", 5))
            ),
            pace_months=float(actions_cfg.get("challenge_pace_months", 1)),
            pace_milestone_usd=float(actions_cfg.get("challenge_pace_milestone_usd", 100_000)),
            max_ask=float(actions_cfg.get("challenge_max_ask", 2.50)),
        )
        ticket = next(
            (
                t
                for t in (board.get("tickets") or [])
                if t.get("symbol") == symbol and str(t.get("right") or "C").upper() == right
            ),
            None,
        )
        if not ticket:
            return jsonify({"ok": False, "error": f"no challenge ticket for {symbol} {right}"}), 404
        # Force ENTRY eligibility for explicit paper enter
        ticket = dict(ticket)
        ticket["action"] = "ENTRY"
        if not ticket.get("ask") or not ticket.get("contract"):
            return jsonify(
                {
                    "ok": False,
                    "error": "need live option ask + contract before ENTER",
                    "ticket": {
                        "symbol": symbol,
                        "strike": ticket.get("strike"),
                        "expiry": ticket.get("expiry"),
                        "ask": ticket.get("ask"),
                        "contract": ticket.get("contract"),
                    },
                }
            ), 409
        trade = tracker.enter(
            ticket,
            max_open=int(actions_cfg.get("challenge_max_open", 1)),
            loss_cooldown_days=int(actions_cfg.get("challenge_loss_cooldown_days", 7)),
            max_cash_frac=float(actions_cfg.get("challenge_max_cash_frac", 0.30)),
            max_contracts=int(actions_cfg.get("challenge_max_contracts", 2)),
            prefer_calls=bool(actions_cfg.get("challenge_prefer_calls", True)),
            prefer_core_megas=bool(actions_cfg.get("challenge_prefer_core_megas", True)),
            min_ensemble=float(actions_cfg.get("challenge_min_ensemble", 60)),
            mega_min_ensemble=(
                float(actions_cfg["challenge_mega_min_ensemble"])
                if actions_cfg.get("challenge_mega_min_ensemble") is not None
                else 55.0
            ),
            min_ask=float(actions_cfg.get("challenge_min_ask", 0.20)),
            max_ask=(
                float(actions_cfg["challenge_max_ask"])
                if actions_cfg.get("challenge_max_ask") is not None
                else 2.50
            ),
            max_consecutive_losses=int(actions_cfg.get("challenge_max_consecutive_losses", 3)),
        )
        if not trade:
            return jsonify({"ok": False, "error": "enter rejected (cash/contract/open limit/cooldown)"}), 409
        return jsonify({"ok": True, "trade": trade.to_dict(), "book": tracker.book.to_dict()})

    @app.post("/api/challenge/exit")
    def challenge_exit():
        body = request.get_json(silent=True) or {}
        trade_id = str(body.get("trade_id") or "")
        tracker = _challenge_tracker()
        trade = next((t for t in tracker.open_trades() if t.id == trade_id), None)
        if not trade:
            return jsonify({"ok": False, "error": "open trade not found"}), 404
        mark = float(body.get("exit_bid") or trade.mark or trade.entry_ask or 0)
        # Refresh mark from the open OCC contract (not a re-pick)
        try:
            from odte_scanner.options.live_chain import fetch_live_option_quote

            if trade.expiry and trade.strike is not None:
                opt_right = "put" if str(trade.right or "C").upper() == "P" else "call"
                live = fetch_live_option_quote(
                    trade.symbol,
                    str(trade.expiry),
                    float(trade.strike),
                    right=opt_right,
                    contract=str(trade.contract or "") or None,
                )
                if live:
                    px = None
                    if live.bid and float(live.bid) > 0:
                        px = float(live.bid)
                    elif live.last and float(live.last) > 0:
                        px = float(live.last)
                    elif live.ask and float(live.ask) > 0:
                        px = float(live.ask)
                    if px and px > 0:
                        mark = px
        except Exception:  # noqa: BLE001
            pass
        reason = body.get("reason") or trade.last_action_detail or "Manual paper EXIT"
        out = tracker.exit_trade(trade_id, exit_bid=mark, reason=str(reason))
        if not out:
            return jsonify({"ok": False, "error": "exit failed"}), 409
        return jsonify({"ok": True, "trade": out.to_dict(), "book": tracker.book.to_dict()})

    def _odte1k_tracker():
        from odte_scanner.challenge.odte_1k_tracker import Odte1kTracker

        path = Path(actions_cfg.get("odte_1k_ledger_path", "outputs/odte_1k_ledger.json"))
        if not path.is_absolute():
            path = ROOT / path
        return Odte1kTracker(
            path,
            starting_cash=float(actions_cfg.get("odte_1k_start_usd", 1000)),
            max_trades_per_day=int(actions_cfg.get("odte_1k_max_trades_per_day", 2)),
            default_size_usd=float(actions_cfg.get("odte_1k_position_size_usd", 850)),
        )

    @app.post("/api/odte1k/enter")
    def odte1k_enter():
        from odte_scanner.challenge.odte_1k import build_odte_1k_board

        body = request.get_json(silent=True) or {}
        symbol = str(body.get("symbol") or "SPY").upper()
        tracker = _odte1k_tracker()
        alias = resolve_yahoo_symbol(symbol, cfg)
        q = fetch_live_quote(symbol, yahoo_symbol=alias)
        quotes = {symbol: q.to_dict()} if q else {}
        board = build_odte_1k_board(
            quotes=quotes,
            symbols=[symbol],
            open_trades=[t.to_dict() for t in tracker.book.trades],
            book=tracker.book.to_dict(),
            starting_cash=float(actions_cfg.get("odte_1k_start_usd", 1000)),
            position_size_usd=float(actions_cfg.get("odte_1k_position_size_usd", 850)),
            position_pct=float(actions_cfg.get("odte_1k_position_pct", 0.85)),
            max_trades_per_day=int(actions_cfg.get("odte_1k_max_trades_per_day", 2)),
            fetch_bars=True,
            fetch_contracts=True,
            flatten_et=str(actions_cfg.get("odte_flatten_et", "15:45")),
            aliases={symbol: alias},
        )
        sig = next(
            (s for s in (board.get("put_now") or []) if str(s.get("symbol")) == symbol),
            board.get("primary"),
        )
        if not sig or sig.get("action") != "PUT_NOW":
            return jsonify({"ok": False, "error": "no PUT NOW signal for " + symbol, "board": board}), 409
        if not sig.get("ask"):
            return jsonify({"ok": False, "error": "need live put ask before ENTER", "signal": sig}), 409
        trade = tracker.enter(sig)
        if not trade:
            return jsonify({"ok": False, "error": "enter rejected (day cap / cash / size)"}), 409
        return jsonify({"ok": True, "trade": trade.to_dict(), "book": tracker.book.to_dict()})

    @app.post("/api/odte1k/exit")
    def odte1k_exit():
        body = request.get_json(silent=True) or {}
        trade_id = str(body.get("trade_id") or "")
        tracker = _odte1k_tracker()
        trade = next((t for t in tracker.open_trades() if t.id == trade_id), None)
        if not trade:
            return jsonify({"ok": False, "error": "open trade not found"}), 404
        mark = float(body.get("exit_bid") or trade.mark or trade.entry_ask or 0)
        out = tracker.exit_trade(trade_id, exit_bid=mark, reason=str(body.get("reason") or "Manual paper EXIT"))
        if not out:
            return jsonify({"ok": False, "error": "exit failed"}), 409
        return jsonify({"ok": True, "trade": out.to_dict(), "book": tracker.book.to_dict()})

    @app.get("/api/lunch_gex_shadow")
    def lunch_gex_shadow_results():
        """30-day negative-GEX shadow vs the real Lunch-Break Credit desk. Shadow only."""
        from odte_scanner.signals.lunch_gex_shadow import summary

        try:
            days = max(1, min(60, int(request.args.get("days") or 30)))
        except ValueError:
            days = 30
        return jsonify({**summary(days=days), "gex_regime": _gex_regime_block()})

    @app.get("/api/scan_status")
    def scan_status():
        latest = ROOT / "outputs" / "latest_scan.json"
        has_scan = latest.exists() and latest.stat().st_size > 50
        mtime = latest.stat().st_mtime if has_scan else None
        running = scan_lock.locked()
        health = _bullflow_block()
        return jsonify(
            {
                "running": running,
                "has_scan": has_scan,
                "ready": has_scan and not running,
                "latest_mtime": mtime,
                "flow_source": health.get("flow_source") or "yahoo",
                "bullflow": health,
                "polymarket": _polymarket_block(),
                "gex_regime": _gex_regime_block(),
            }
        )

    @app.post("/api/scan")
    def trigger_scan():
        if not scan_lock.acquire(blocking=False):
            return jsonify({"ok": False, "error": "scan already running"}), 409

        mode = request.args.get("mode") or "focus"

        def _job():
            try:
                cmd = [
                    sys.executable,
                    "-m",
                    "odte_scanner",
                    "-c",
                    cfg_path,
                    "scan",
                    "--no-paper",
                ]
                if mode == "ml6":
                    cmd.extend(["--horizon", "ml6"])
                elif mode in ("liquid", "screener", "all"):
                    cmd.extend(["--universe", mode])
                subprocess.run(cmd, cwd=str(ROOT), check=False)
            finally:
                scan_lock.release()

        threading.Thread(target=_job, daemon=True).start()
        return jsonify({"ok": True, "started": True, "mode": mode})

    def _webull_bundle():
        from odte_scanner.edge.gate import edge_gate_enabled
        from odte_scanner.live_desk import resolve_webull_live_flags
        from odte_scanner.signals.exit_rules import load_exit_rules
        from odte_scanner.trading.auto_trader import AutoTrader, paper_risk_kwargs
        from odte_scanner.trading.challenge_paper import challenge_paper_enabled
        from odte_scanner.trading.webull import WebullBroker

        lt = cfg.get("live_trading") or {}
        flags = resolve_webull_live_flags(lt)
        ledger = Path(lt.get("ledger_path", "outputs/webull_orders.json"))
        if not ledger.is_absolute():
            ledger = ROOT / ledger
        broker = WebullBroker(
            enabled=bool(flags["enabled"]),
            dry_run=bool(flags["dry_run"]),
            region=str(lt.get("region") or "us"),
            sandbox=bool(flags["sandbox"]),
            paper=bool(flags["paper"]),
            account_id=flags.get("account_id") or lt.get("account_id"),
            app_key=lt.get("app_key"),
            app_secret=lt.get("app_secret"),
            ledger_path=ledger,
            submit_interval_sec=float(lt.get("submit_interval_sec", 0.5)),
        )
        desk_cfg = dict(lt.get("desks") or {})
        if not desk_cfg:
            desk_cfg = {
                "lottery": True,
                "odte": True,
                "weekly": True,
                "swing": True,
                "challenge": True,
            }
        trader = AutoTrader(
            broker,
            require_perfect_hist=bool(lt.get("require_perfect_hist", True)),
            min_hist_win_pct=float(lt.get("min_hist_win_pct", 100)),
            min_hist_win_samples=int(lt.get("min_hist_win_samples", 3)),
            desks=desk_cfg,
            max_contracts=int(lt.get("max_contracts", 1)),
            max_orders_per_sync=int(lt.get("max_orders_per_sync", 3)),
            max_golden_buys_per_sync=int(lt.get("max_golden_buys_per_sync", 2)),
            golden_only=bool(flags.get("golden_only", True)),
            close_legacy_positions=bool(lt.get("close_legacy_positions", False)),
            second_desk=str(lt.get("second_desk") or "challenge"),
            exit_rules=load_exit_rules(lt.get("exits")),
            **paper_risk_kwargs(lt, cfg.get("risk") or {}),
            edge_gate=edge_gate_enabled(cfg),
            challenge_paper=challenge_paper_enabled(lt),
        )
        return broker, trader

    def _webull_status_payload() -> dict:
        try:
            broker, trader = _webull_bundle()
            st = broker.status()
            act = broker.activity(40)
            lt = cfg.get("live_trading") or {}
            return {
                "status": st,
                "broker": st,
                "auto_sync": bool(lt.get("auto_sync", True)),
                "require_perfect_hist": trader.require_perfect_hist,
                "min_hist_win_pct": trader.min_hist_win_pct,
                "min_hist_win_samples": trader.min_hist_win_samples,
                "desks": trader.desks,
                "golden_only": trader.golden_only,
                "edge_gate": trader.edge_gate,
                "edge_route": sorted(trader.edge_route),
                "recent": broker.recent(40),
                "activity": act,
                "how_to_verify": act.get("how_to_verify") or [],
                "submitted_n": 0,
                "skipped_n": 0,
                "disclaimer": st.get("disclaimer"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("webull status failed: %s", exc)
            return {"error": str(exc), "status": {"enabled": False}, "recent": [], "activity": {}}

    def _run_webull_sync(
        *,
        actions: dict | None = None,
        lottery: dict | None = None,
        challenge: dict | None = None,
        sure_winners: dict | None = None,
        option_flow: dict | None = None,
        diamond: dict | None = None,
        sniper: dict | None = None,
    ) -> dict:
        """Route current boards to Webull ledger (preview/dry-run/live)."""
        import copy

        broker, trader = _webull_bundle()
        scan = _read_json(ROOT / "outputs" / "latest_scan.json") or {}
        snap_cache = _read_json(ROOT / "outputs" / "ui_snapshot_cache.json") or {}
        if not isinstance(snap_cache, dict):
            snap_cache = {}
        # Copy — never mutate the live action board (was stuffing raw candidates into buy_now)
        actions = copy.deepcopy(actions if isinstance(actions, dict) else snap_cache.get("actions"))
        lottery = copy.deepcopy(lottery if isinstance(lottery, dict) else snap_cache.get("lottery"))
        challenge = copy.deepcopy(
            challenge if isinstance(challenge, dict) else snap_cache.get("challenge")
        )
        if not actions:
            actions = {"buy_now": [], "sell_now": []}
        if not lottery:
            lottery = {"buy_now": [], "sell_now": []}
        if not challenge:
            challenge = {"entry": [], "exit": [], "tickets": []}
        if not isinstance(sure_winners, dict):
            cached_sure = snap_cache.get("sure_winners")
            sure_winners = cached_sure if isinstance(cached_sure, dict) else None
        if not isinstance(option_flow, dict):
            cached_flow = snap_cache.get("option_flow")
            if not isinstance(cached_flow, dict) and isinstance(snap_cache.get("echo"), dict):
                cached_flow = snap_cache["echo"].get("option_flow")
            option_flow = cached_flow if isinstance(cached_flow, dict) else None
        if not isinstance(diamond, dict):
            cached_diamond = snap_cache.get("diamond")
            diamond = cached_diamond if isinstance(cached_diamond, dict) else None
        if not isinstance(sniper, dict):
            cached_sniper = snap_cache.get("sniper")
            sniper = cached_sniper if isinstance(cached_sniper, dict) else None
        try:
            from odte_scanner.backtest.win_rates import load_win_rate_table, lookup_win_stats

            wr = scan.get("win_rates") or load_win_rate_table() or {}
            # Only enrich a *private* list for Webull when desk has no actionable BUY/SELL.
            # Golden-only mode must not invent orders from raw scan candidates.
            wb_actions = copy.deepcopy(actions)
            if (not trader.golden_only) and not (
                wb_actions.get("buy_now") or wb_actions.get("sell_now")
            ):
                for c in (scan.get("call_candidates_0dte") or [])[:8]:
                    stats = lookup_win_stats(wr, c.get("symbol"), "0dte")
                    wb_actions.setdefault("buy_now", []).append(
                        {
                            **c,
                            "action": "BUY_NOW",
                            "dte_bucket": "0dte",
                            "hist_win_pct": stats.get("win_pct"),
                            "hist_samples": stats.get("trades"),
                            "win_pct": stats.get("win_pct"),
                            "win_samples": stats.get("trades"),
                            "headline": f"SCAN {c.get('symbol')} call",
                            "detail": "Webull enrich from scan candidate (not desk BUY NOW)",
                        }
                    )
                for c in (scan.get("put_candidates_0dte") or [])[:4]:
                    stats = lookup_win_stats(wr, c.get("symbol"), "0dte")
                    wb_actions.setdefault("buy_now", []).append(
                        {
                            **c,
                            "action": "BUY_NOW",
                            "dte_bucket": "0dte",
                            "right": "P",
                            "hist_win_pct": stats.get("win_pct"),
                            "hist_samples": stats.get("trades"),
                            "win_pct": stats.get("win_pct"),
                            "win_samples": stats.get("trades"),
                            "headline": f"SCAN {c.get('symbol')} put",
                            "detail": "Webull enrich from scan candidate (not desk BUY NOW)",
                        }
                    )
            else:
                wb_actions = actions
        except Exception as exc:  # noqa: BLE001
            logger.debug("webull sync enrich failed: %s", exc)
            wb_actions = actions

        out = trader.sync(
            actions=wb_actions,
            lottery=lottery,
            challenge=challenge,
            sure_winners=sure_winners,
            option_flow=option_flow,
            diamond=diamond,
            sniper=sniper,
        )
        lt = cfg.get("live_trading") or {}
        out["auto_sync"] = bool(lt.get("auto_sync", True))
        out["status"] = out.get("broker") or out.get("status")
        return out

    def _public_option_positions() -> dict:
        """Sandbox option book with ids removed. Used to verify the parser."""
        broker, _trader = _webull_bundle()
        books: list[dict] = []
        rows: list[dict] = []

        def take(label: str, parsed) -> None:
            if parsed is None:
                books.append({"book": label, "ok": False, "n": 0})
                return
            books.append({"book": label, "ok": True, "n": len(parsed)})
            for pos in parsed:
                if not isinstance(pos, dict):
                    continue
                rows.append(
                    {
                        "book": label,
                        "contract": pos.get("contract"),
                        "symbol": pos.get("symbol"),
                        "right": pos.get("right"),
                        "expiry": pos.get("expiry"),
                        "strike": pos.get("strike"),
                        "quantity": pos.get("quantity"),
                        "cost": pos.get("cost"),
                    }
                )

        take("primary", broker.list_option_positions())
        second = str(getattr(broker, "account_id_2", "") or "")
        if second and second != str(broker.account_id or ""):
            take("second", broker.list_option_positions(second))
        return {"books": books, "positions": rows, "n": len(rows)}

    @app.get("/api/paper_desks")
    def paper_desks():
        """Kotegawa and Million books, read from the saved ledgers (no cycle).

        Paper ledger only. The static Pages export reads this so it shows the
        live books instead of an empty CI copy.
        """
        from odte_scanner.desks.service import portal_view as _paper_portal_view

        view = _paper_portal_view(cfg, cycle=False)
        out = {}
        for key in ("kotegawa", "million_challenge"):
            block = dict(view.get(key) or {})
            block.pop("state_path", None)
            out[key] = block
        out["generated_at"] = datetime.now(timezone.utc).isoformat()
        return jsonify(sanitize_for_json(out))

    @app.get("/api/today_pnl")
    def today_pnl_api():
        """Today's P&L per desk (paper only). Webull fills and internal ledgers stay separate."""
        from odte_scanner.scorecard.today_pnl import _snapshot_body

        board = _snapshot_body().get("today_pnl") or {"ok": False}
        return jsonify(sanitize_for_json(board))

    @app.get("/api/ah_earnings_shadow")
    def ah_earnings_shadow_api():
        """After-hours earnings drift shadow ledger. Alerts only, never an order."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["ah_earnings_shadow"]))

    @app.get("/api/earnings_gap")
    def earnings_gap_api():
        """📈 Earnings Gap shadow desk: today's reporters, gappers, signals, outcomes. Alerts only."""
        return jsonify(sanitize_for_json(_ext_hours_blocks().get("earnings_gap") or {"ok": False}))

    @app.get("/api/overnight_bias")
    def overnight_bias_api():
        """QQQ/IWM overnight bias context + close-to-open shadow ledger. No orders."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["overnight_bias"]))

    @app.get("/api/morning_sweep_shadow")
    def morning_sweep_shadow_api():
        """Mega-cap Morning Sweep shadow ledger + promotion gate. Alerts only, never an order."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["morning_sweep_shadow"]))

    @app.get("/api/reversal_shadow")
    def reversal_shadow_api():
        """Heavy-volume Reversal 7-14 DTE shadow ledger + promotion gate. Alerts only, never an order."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["reversal_shadow"]))

    @app.get("/api/mwf_reversal_shadow")
    def mwf_reversal_shadow_api():
        """MWF Reversal 0DTE shadow ledger + gate. Alerts only, never an order."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["mwf_reversal_shadow"]))

    @app.get("/api/mwf_intraday")
    def mwf_intraday_api():
        """MWF Intraday desk (rules A-D): alerts, backtest verdicts, Webull PAPER book. Never live money."""
        return jsonify(sanitize_for_json(_ext_hours_blocks()["mwf_intraday"]))

    @app.get("/api/levels")
    def levels_api():
        """Pre-market levels card. Information only, never an order."""
        return jsonify(sanitize_for_json(_levels_card_block()))

    @app.get("/api/retest_astro")
    def retest_astro_api():
        """Retest + Astro swing scanner. Alert only, never an order."""
        return jsonify(sanitize_for_json(_retest_astro_block()))

    @app.get("/api/retest_astro/check")
    def retest_astro_check_api():
        """Read-only dry-run evaluation. Never sends Telegram and never places an order."""
        from odte_scanner.signals.retest_astro import portal_check

        return jsonify(sanitize_for_json(portal_check()))

    @app.get("/api/spx_trap_eqh")
    def spx_trap_eqh_api():
        """SPX Trap + EQH scalp. Alert only, never an order."""
        return jsonify(sanitize_for_json(_spx_trap_eqh_block()))

    @app.get("/api/spx_trap_eqh/check")
    def spx_trap_eqh_check_api():
        """Read-only dry-run evaluation. Never sends Telegram and never places an order."""
        from odte_scanner.signals.spx_trap_eqh import portal_check

        return jsonify(sanitize_for_json(portal_check()))

    @app.get("/api/graded_path")
    def graded_path_api():
        """Graded Path 0DTE desk. Alert-only / paper, never a live order."""
        return jsonify(sanitize_for_json(_graded_path_block()))

    @app.get("/api/graded_path/check")
    def graded_path_check_api():
        """Read-only dry-run evaluation. Never sends Telegram and never places an order."""
        from odte_scanner.signals.graded_path_board import portal_check

        return jsonify(sanitize_for_json(portal_check()))

    @app.get("/api/version")
    def version():
        """Git SHA and deploy time. No secrets."""
        from odte_scanner.version import version_payload

        return jsonify(version_payload())

    @app.get("/api/alerts/status")
    def alerts_status():
        """Telegram/WhatsApp configured flags and the last pulse. No secret values."""
        from odte_scanner.alert_pulse import read_alert_status

        return jsonify(read_alert_status())

    @app.get("/api/spx-strategy")
    def spx_strategy_view():
        """Today's SPX levels, regime, and paper structures. No secrets and no Webull route."""
        from odte_scanner.scorecard.service import observe_snapshot
        from odte_scanner.signals.spx_strategy import build_spx_desk

        board = build_spx_desk(cfg=cfg)
        try:
            view = observe_snapshot(spx_board=board)
            board["scorecard"] = view.get("spx_strategies")
        except Exception as exc:  # noqa: BLE001
            logger.warning("spx scorecard observe failed: %s", exc)
            board["scorecard_error"] = str(exc)[:200]
        return jsonify(board)

    @app.get("/api/alerts/log")
    def alerts_log():
        """Append-only log of alerts sent today (America/Chicago). No secrets."""
        from odte_scanner.alert_pulse import read_alert_log

        day = str(request.args.get("day") or "").strip() or None
        try:
            limit = int(request.args.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        return jsonify(read_alert_log(day=day, limit=max(1, min(limit, 500))))

    @app.get("/api/webull/status")
    def webull_status():
        payload = _webull_status_payload()
        if str(request.args.get("positions") or "") == "1":
            payload["option_positions"] = _public_option_positions()
        return jsonify(payload)

    @app.post("/api/webull/reconcile")
    def webull_reconcile():
        """Match the ledger to Webull paper: stuck staged rows and order history."""
        from odte_scanner.trading.auto_trader import _SYNC_LOCK, _maybe_close_expired, _maybe_import_history

        if not _paper_admin_ok():
            return _admin_denied()
        try:
            days = max(1, min(7, int(request.args.get("days") or 7)))
        except ValueError:
            days = 7
        broker, _trader = _webull_bundle()
        with _SYNC_LOCK:
            broker.reload()
            staged = broker.reconcile_staged()
            history = _maybe_import_history(broker, None, force=True, days=days)
            expiry = _maybe_close_expired(broker, None, force=True)
        return jsonify({"ok": True, "staged": staged, "history": history, "expiry": expiry})

    def _paper_admin_ok() -> bool:
        """Admin POSTs need X-Admin-Token == PAPER_ADMIN_TOKEN.

        With no PAPER_ADMIN_TOKEN set the endpoints are disabled (closed), not open.
        """
        import hmac
        import os as _os

        want = str(_os.environ.get("PAPER_ADMIN_TOKEN") or "").strip()
        if not want:
            return False
        got = str(request.headers.get("X-Admin-Token") or "").strip()
        return bool(got) and hmac.compare_digest(got.encode(), want.encode())

    def _admin_denied():
        import os as _os

        if not str(_os.environ.get("PAPER_ADMIN_TOKEN") or "").strip():
            return jsonify({"ok": False, "error": "disabled: PAPER_ADMIN_TOKEN is not set"}), 403
        return jsonify({"ok": False, "error": "admin token required (X-Admin-Token)"}), 403

    @app.get("/api/afternoon_puts_shadow")
    def afternoon_puts_shadow_results():
        """30-day Afternoon Puts shadow: a full exit at +150% next to the real fills. No orders."""
        from odte_scanner.signals.afternoon_puts_shadow import summary

        try:
            days = max(1, min(60, int(request.args.get("days") or 30)))
        except ValueError:
            days = 30
        return jsonify(summary(days=days))

    @app.get("/api/paper/limits")
    def paper_limits():
        """Today's paper P&L per desk, the daily limits, and the kill switch."""
        from odte_scanner.hot_state import read_ledger_orders
        from odte_scanner.trading import risk_controls as rc_mod

        controls = rc_mod.load_risk_controls()
        orders = read_ledger_orders()
        tally = rc_mod.daily_tally(orders)
        blocks = {}
        for tier in ("sniper", "diamond", "gold", "afternoon"):
            blocks[tier] = rc_mod.entry_block(tier, orders=orders, controls=controls, tally=tally)
        return jsonify(
            {
                "ok": True,
                "tally": tally,
                "blocked": blocks,
                "kill_switch": rc_mod.kill_switch_state(),
                "limits": {
                    "enabled": controls.daily_limits_enabled,
                    "desk_daily_loss_usd": controls.desk_daily_loss_usd,
                    "desk_daily_losers": controls.desk_daily_losers,
                    "account_daily_loss_usd": controls.account_daily_loss_usd,
                },
                "note": "Limits block new paper entries only. Exits and signal alerts keep running.",
            }
        )

    @app.post("/api/paper/kill-switch")
    def paper_kill_switch():
        """Pause (on=1) or resume (on=0) new paper entries. Exits keep running."""
        from odte_scanner.trading import risk_controls as rc_mod

        if not _paper_admin_ok():
            return _admin_denied()
        raw = str(request.args.get("on") or (request.get_json(silent=True) or {}).get("on") or "").strip().lower()
        if raw not in {"0", "1", "true", "false", "on", "off"}:
            return jsonify({"ok": False, "error": "on=1 or on=0"}), 400
        on = raw in {"1", "true", "on"}
        reason = str(request.args.get("reason") or (request.get_json(silent=True) or {}).get("reason") or "manual")
        state = rc_mod.set_kill_switch(on, reason)
        try:
            from odte_scanner.alerts.telegram import send_telegram_text

            if on:
                send_telegram_text(
                    f"⛔ PAPER ENTRIES PAUSED — kill switch on ({reason[:80]}). "
                    "Exits and signal alerts keep running. · paper"
                )
            else:
                send_telegram_text("✅ Paper entries resumed — kill switch off. · paper")
        except Exception:  # noqa: BLE001
            pass
        return jsonify({"ok": True, "kill_switch": state})

    @app.post("/api/webull/sync")
    def webull_sync():
        """Route current lottery / actions / challenge tickets to Webull (dry-run by default)."""
        return jsonify(_run_webull_sync())

    return app


def run_ui(host: str = "0.0.0.0", port: int = 8787, config_path: str | None = None) -> None:
    # Background focus scan + Telegram + Webull — only on always-on hosts (not Pages).
    try:
        from odte_scanner.live_desk import start_live_desk_worker

        if start_live_desk_worker(config_path):
            logger.info(
                "Live desk worker on — focus scan plus a fast Sniper/Diamond path for entry alerts"
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("live desk worker not started: %s", exc)

    app = create_app(config_path)
    logger.info("ZeroLoss Desk UI at http://%s:%s", host if host != "0.0.0.0" else "127.0.0.1", port)
    app.run(host=host, port=port, debug=False, use_reloader=False)
