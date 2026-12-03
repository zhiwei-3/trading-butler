# charts/backtest.py
"""Backtest charts: a per-trade chart (reuses the outcome chart) and a price overview with every trade.
Pure with respect to the app: takes the dict returned by core.backtester (needs df_entry, trades,
broker_offset_s, entry_tf)."""

import math
import random
import logging

import numpy as np
import pandas as pd
from matplotlib.lines import Line2D

from config import TF_LABELS
from charts.theme import locked, C_SL, C_TP1, C_BE
from charts.primitives import new_fig, set_time_ticks, stamp, finish
from charts.outcome import generate_outcome_chart

_GREY = "#9e9e9e"
_MARKERS = {"HIT_SL": "X", "HIT_TP2": "*", "CLOSED_TP1": "*", "CLOSED_BE": "D"}


# ---------------------------------------------------------------- helpers

def chart_status(t):
    """Backtest outcome -> the status vocabulary the live charts use."""
    out = t["outcome"]
    if out == "HIT_TP1":                       # single leg: full TP1 win; dual: TP1 leg + runner stopped at BE
        return "CLOSED_BE" if t.get("dual") else "CLOSED_TP1"
    if out == "OPEN":
        return "PENDING"
    return out                                 # HIT_SL | HIT_TP2


def _color(t):
    return {"HIT_SL": C_SL, "HIT_TP2": C_TP1, "CLOSED_TP1": C_TP1, "CLOSED_BE": C_BE}.get(chart_status(t), _GREY)


def _utc(ts, offset_s):
    """Backtest timestamps are broker-server time; the chart helpers expect TRUE UTC (they add the offset back)."""
    return pd.Timestamp(ts) - pd.Timedelta(seconds=int(offset_s))


def _bar_index(times, ts):
    """Index of the candle containing `ts` (times = sorted datetime64 array)."""
    return max(int(np.searchsorted(times, np.datetime64(ts), side="right")) - 1, 0)


def _exit_price(t):
    status = chart_status(t)
    if status == "HIT_SL":
        return t["sl"]
    if status == "HIT_TP2":
        return t["tp2"]
    if status == "CLOSED_TP1":
        return t["tp1"]
    return t["entry"]                          # CLOSED_BE


def _as_overlay(t, k, offset_s):
    """A backtest trade in the dict shape charts.overlays.overlay_trades reads."""
    return {
        "id": k, "direction": t["direction"], "entry_time": _utc(t["time"], offset_s),
        "entry": t["entry"], "sl": t["sl"], "tp1": t["tp1"], "tp2": t["tp2"],
        "status": chart_status(t),
        "closed_at": None if t["outcome"] == "OPEN" else _utc(t["closed_at"], offset_s),
    }


# ---------------------------------------------------------------- one trade

def generate_backtest_trade_chart(df, trades, k, symbol_label="XAUUSD", server_offset_s=0, tf_label=None,
                                  pre_bars=40, post_bars=10):
    """Outcome-style chart of trades[k]: entry/SL/TP lines, exit markers, S/R zone, order block,
    plus the other backtest trades that fall inside the window."""
    t = trades[k]
    off = int(server_offset_s)
    times = df["time"].values
    e_idx = int(t["entry_idx"])
    c_idx = _bar_index(times, t["closed_at"])
    lo = max(0, e_idx - 80)
    hi = min(len(df) - 1, c_idx + 20)
    dfp = df.iloc[lo:hi + 1]

    neighbours = [_as_overlay(o, j, off) for j, o in enumerate(trades)
                  if j != k and lo <= o["entry_idx"] <= hi]
    is_open = t["outcome"] == "OPEN"
    return generate_outcome_chart(
        dfp, t["entry"], t["sl"], t["tp1"], t["tp2"], chart_status(t), symbol=symbol_label,
        direction=t["direction"], entry_time=_utc(t["time"], off),
        exit_time=None if is_open else _utc(t["closed_at"], off),
        dual=bool(t.get("dual")), pre_bars=pre_bars, post_bars=post_bars,
        trades=neighbours, exclude_id=k, server_offset_s=off,
        near_zone=t.get("near_zone"), order_block=t.get("order_block"), tf_label=tf_label)


# ---------------------------------------------------------------- overview

@locked
def _draw_overview(df, trades, times, lo, hi, title, off, tf_label):
    dfp = df.iloc[lo:hi + 1].reset_index(drop=True)
    n = len(dfp)
    fig, ax = new_fig(figsize=(11, 5.5))
    ax.plot(np.arange(n), dfp["close"].to_numpy(float), color="#9aa0a6", linewidth=0.8, zorder=3)

    for t in trades:
        e = int(t["entry_idx"])
        if not (lo <= e <= hi):
            continue
        xi, col = e - lo, _color(t)
        ax.plot([xi], [t["entry"]], marker="^" if t["direction"] == "BUY" else "v", color=col,
                markersize=8, markeredgecolor="white", markeredgewidth=0.7, zorder=7)
        if t["outcome"] == "OPEN":
            continue
        xc = max(min(_bar_index(times, t["closed_at"]) - lo, n - 1), xi)
        ex = _exit_price(t)
        ax.plot([xi, xc], [t["entry"], ex], color=col, linestyle=":", linewidth=1.0, alpha=0.8, zorder=6)
        mk = _MARKERS.get(chart_status(t), "o")
        ax.plot([xc], [ex], marker=mk, color=col, markersize=11 if mk == "*" else 7.5,
                markeredgecolor="white", markeredgewidth=0.7, zorder=7)

    def h(color, label):
        return Line2D([0], [0], marker="o", color="none", markerfacecolor=color,
                      markeredgecolor="white", markersize=7, label=label)
    ax.legend(handles=[h(C_TP1, "Win (TP1 / TP2)"), h(C_BE, "Runner BE"), h(C_SL, "Stop loss"), h(_GREY, "Open")],
              facecolor="#1e1e1e", edgecolor="#333333", labelcolor="white", loc="upper left", fontsize=7.5)

    ax.set_xlim(-1, n)
    ax.margins(y=0.06)
    set_time_ticks(ax, dfp, offset_s=off)
    stamp(ax, tf_label, n)
    ax.set_title(title, color="white", fontsize=11, fontweight="bold")
    return finish(fig)


def _overview_windows(trades, times, max_charts=3, max_bars=1500, pad=15):
    """Splits the span first-entry .. last-exit into <= max_charts equal windows (each <= ~max_bars wide)."""
    n = len(times)
    lo = min(int(t["entry_idx"]) for t in trades)
    hi = max(_bar_index(times, t["closed_at"]) for t in trades)
    span = max(1, hi - lo + 1)
    k = min(max_charts, max(1, math.ceil(span / max_bars)))
    step = math.ceil(span / k)
    wins = [(max(0, lo + j * step - pad), min(n - 1, lo + (j + 1) * step - 1 + pad)) for j in range(k)]
    return [w for w in wins if any(w[0] <= t["entry_idx"] <= w[1] for t in trades)]


# ---------------------------------------------------------------- selection + album

def _select(trades, mode, n):
    closed = [k for k, t in enumerate(trades) if t["outcome"] != "OPEN"]
    by_r = lambda k: trades[k]["r_multiple"]
    if mode == "worst":
        return sorted(closed, key=by_r)[:n]
    if mode == "best":
        return sorted(closed, key=by_r, reverse=True)[:n]
    if mode == "losers":
        return [k for k in closed if trades[k]["outcome"] == "HIT_SL"][:n]
    if mode == "wins":
        return [k for k in closed if trades[k]["outcome"] in ("HIT_TP1", "HIT_TP2")][:n]
    if mode == "first":
        return closed[:n]
    if mode == "random":
        return sorted(random.Random(7).sample(closed, min(n, len(closed))))
    if mode == "mix":
        worst = sorted(closed, key=by_r)[:n]
        best = [k for k in sorted(closed, key=by_r, reverse=True) if k not in worst][:n]
        return worst + best
    return []                                   # "overview": no per-trade charts


def _caption(k, t, off):
    when = _utc(t["time"], off).strftime("%d %b %H:%M")
    return (f"🧪 *#{k + 1}* `{t['strategy']}` {t['direction']} — `{t['outcome']}` `{t['r_multiple']:+.2f}R`\n"
            f"Entry `${t['entry']}` · SL `${t['sl']}` · TP1 `${t['tp1']}` · {when} UTC")


def build_backtest_charts(result, mode="mix", n=3, max_total=10):
    """
    BLOCKING. Returns [(BytesIO, caption)] for a backtest/schedule-replay result.
    mode: mix (overview + n worst + n best) | overview | worst | best | losers | wins | first | random.
    Telegram albums hold 10 items, hence max_total.
    """
    trades, df = result.get("trades") or [], result.get("df_entry")
    if df is None or not trades:
        return []
    off = int(result.get("broker_offset_s", 0))
    entry_tf = result.get("entry_tf")
    tf = TF_LABELS.get(entry_tf, entry_tf or "?")
    symbol = result.get("symbol", "XAUUSD")
    times = df["time"].values
    items = []

    if mode in ("mix", "overview"):
        closed = [t for t in trades if t["outcome"] != "OPEN"]
        wins = sum(1 for t in closed if t["outcome"] in ("HIT_TP1", "HIT_TP2"))
        losses = sum(1 for t in closed if t["outcome"] == "HIT_SL")
        net = round(sum(t["r_multiple"] for t in closed), 2)
        label = result.get("strategy", "")
        wins_ = _overview_windows(trades, times)
        for j, (lo, hi) in enumerate(wins_, 1):
            part = f" ({j}/{len(wins_)})" if len(wins_) > 1 else ""
            title = f"{symbol} · {label} · {tf} — {wins}W / {losses}L · {net:+.2f}R{part}"
            try:
                buf = _draw_overview(df, trades, times, lo, hi, title, off, tf)
            except Exception:
                logging.exception("Backtest overview chart failed")
                continue
            if buf:
                items.append((buf, f"🗺️ *Backtest overview*{part} — `{len(trades)}` trades, "
                                   f"`{wins}W/{losses}L`, net `{net:+.2f}R`"))

    for k in _select(trades, mode, n)[:max(0, max_total - len(items))]:
        t = trades[k]
        try:
            buf = generate_backtest_trade_chart(df, trades, k, f"{symbol} · {t['strategy']}", off, tf)
        except Exception:
            logging.exception(f"Backtest trade chart #{k + 1} failed")
            continue
        if buf:
            items.append((buf, _caption(k, t, off)))
    return items[:max_total]