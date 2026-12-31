# charts/common.py
"""Merged module: theme, timeutil, primitives."""

import functools
import threading
import numpy as np
import pandas as pd
import io
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from config import ALERT_STATE, TF_LABELS


# ==================== theme ====================

BG, GRID, FG = "#121212", "#262626", "#e0e0e0"
UP, DN = "#00c853", "#ff3d00"
C_ENTRY, C_SL = "#2962ff", "#ff1744"
C_TP1, C_TP2 = "#00e676", "#00b0ff"
C_BE, C_SR, C_FVG = "#17a2b8", "#aa00ff", "#e0e0e0"
C_SUP, C_RES = "#00c853", "#ff3d00"            # Support (Green) / Resistance (Red)
C_BULL_OB, C_BEAR_OB = "#00e5ff", "#ff4081"    # Bullish OB (Cyan) / Bearish OB (Pink)
C_PAST = "#8ab4f8"                             # past (historical) trade entries

TERMINAL = ("HIT_SL", "CLOSED_TP1", "HIT_TP2", "CLOSED_BE", "CLOSED_RUNNER_SL")
STATUS_STYLE = {
    "HIT_TP1":           ("#28A745", "LEG 1 TP1 HIT — RUNNER ACTIVE"),
    "CLOSED_TP1":        ("#28A745", "TP1 HIT — FULL CLOSE"),
    "HIT_TP2":           ("#1E9E4A", "TP2 HIT — FULL TARGET"),
    "CLOSED_BE":         ("#17A2B8", "RUNNER CLOSED AT BREAK-EVEN"),
    "CLOSED_RUNNER_SL":  ("#FD7E14", "RUNNER CLOSED AT SL"),
    "CLOSED_MANUAL":     ("#9E9E9E", "CLOSED MANUALLY"),
    "HIT_SL":            ("#DC3545", "STOP LOSS HIT"),
}

# status -> (price field on the trade dict, marker kind) for historical exit markers
EXIT_RULES = {
    "HIT_SL":           ("sl", "sl"),
    "CLOSED_RUNNER_SL": ("sl", "sl"),
    "CLOSED_TP1":       ("tp1", "tp"),
    "HIT_TP1":          ("tp1", "tp"),   # leg 1 won, runner still open
    "HIT_TP2":          ("tp2", "tp"),
    "CLOSED_BE":        ("entry", "be"),
}

# matplotlib's pyplot is not thread-safe; every figure is built under this lock.
CHART_LOCK = threading.RLock()


def locked(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        with CHART_LOCK:
            return fn(*a, **k)
    return wrapper


# ==================== timeutil ====================
# Time helpers. DB timestamps are TRUE UTC; MT5 candle times are BROKER-SERVER time (epoch labelled as UTC).

_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
_ONE_SEC = pd.Timedelta(seconds=1)


def utc_epoch(value):
    """Any timestamp-ish value -> UTC epoch seconds. Naive values are treated as UTC
    (that's how the DB stores them). Returns None if unparseable."""
    if value is None:
        return None
    try:
        t = pd.Timestamp(value)
        if pd.isna(t):
            return None
        t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
        return int((t - _EPOCH) // _ONE_SEC)
    except Exception:
        return None


def series_epoch(times):
    """Candle 'time' column -> int64 epoch seconds. Resolution-agnostic (ns/us/ms/s)."""
    idx = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    return np.asarray((idx - _EPOCH) // _ONE_SEC, dtype="int64")


def resolve_offset(server_offset_s):
    """Broker-server UTC offset in seconds (add to a UTC epoch to get a server epoch).
    Callers supply it (core.mt5.get_broker_utc_offset_seconds); None means 'unknown' -> 0."""
    return int(server_offset_s) if server_offset_s is not None else 0


def candle_index(candle_ts, utc_value, offset_s):
    """
    Maps a true-UTC timestamp (from the DB) to the candle it occurred in, using
    floor-binning against BROKER-SERVER candle times. Returns None when the time
    lies outside the visible window — never clamps to an edge bar.
    """
    if candle_ts is None or len(candle_ts) == 0:
        return None
    t = utc_epoch(utc_value)
    if t is None:
        return None
    t += int(offset_s)
    bar = int(np.median(np.diff(candle_ts))) if len(candle_ts) > 1 else 60
    if t < candle_ts[0] or t >= candle_ts[-1] + max(bar, 1):
        return None
    return max(int(np.searchsorted(candle_ts, t, side="right")) - 1, 0)


# ==================== primitives ====================
# Figure, candles, axes and label helpers shared by every chart.

def new_fig(figsize=(10, 5.5)):
    fig, ax = plt.subplots(figsize=figsize, facecolor=BG)
    ax.set_facecolor(BG)
    ax.grid(True, color=GRID, linewidth=0.6, alpha=0.8)
    ax.tick_params(colors=FG, labelsize=8)
    for spine in ax.spines.values():
        spine.set_color("#333333")
    return fig, ax


def draw_candles(ax, df, width=0.62):
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    x = np.arange(len(df))
    colors = np.where(c >= o, UP, DN)
    ax.vlines(x, l, h, colors=colors, linewidth=1, zorder=3)
    min_body = max((h.max() - l.min()) * 0.0008, 1e-9)
    for xi, oi, ci, col in zip(x, o, c, colors):
        ax.add_patch(Rectangle((xi - width / 2, min(oi, ci)), width, max(abs(ci - oi), min_body),
                               facecolor=col, edgecolor=col, linewidth=0.5, zorder=4))


def set_time_ticks(ax, df, n=6, offset_s=None):
    if "time" not in df.columns or len(df) < 2:
        ax.set_xticks([])
        return
    times = pd.to_datetime(df["time"])
    idx = np.unique(np.linspace(0, len(df) - 1, n).astype(int))
    multi_day = times.iloc[0].date() != times.iloc[-1].date()
    fmt = "%d %b %H:%M" if multi_day else "%H:%M"
    ax.set_xticks(idx)
    ax.set_xticklabels([times.iloc[i].strftime(fmt) for i in idx], color=FG, fontsize=8)
    if offset_s is not None:
        ax.set_xlabel(f"Broker server time (UTC{offset_s / 3600:+g})", color="#888888", fontsize=7.5)


def fit_ylim(ax, df, levels, pad=0.08):
    vals = [float(df["low"].min()), float(df["high"].max())] + [float(v) for v in levels if v is not None]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    ax.set_ylim(lo - span * pad, hi + span * pad)


def label_x_start(n, pad):
    """Data-x where the right-hand label column ends near the right chart border."""
    return n + pad - 0.5


def place_labels(ax, labels):
    """Right-aligned price labels in axes-fraction x, nudged apart to prevent overlaps."""
    if not labels:
        return
    lo, hi = ax.get_ylim()
    gap = (hi - lo) * 0.05
    labels = sorted(labels, key=lambda t: t[0])
    ys = []
    for y, _, _ in labels:
        ys.append(y if not ys else max(y, ys[-1] + gap))
    over = ys[-1] - (hi - gap * 0.6)
    if over > 0:
        ys = [y - over for y in ys]
    for (_, text, color), y in zip(labels, ys):
        ax.text(0.992, y, text, transform=ax.get_yaxis_transform(), ha="right", va="center",
                color=color, fontsize=8, fontweight="bold", zorder=7, clip_on=False,
                bbox=dict(boxstyle="round,pad=0.25", fc=BG, ec=color, lw=0.9))


def hline(ax, y, x0, x1, color, ls="-", lw=1.4, alpha=1.0):
    ax.hlines(y, x0, x1, colors=color, linestyles=ls, linewidth=lw, alpha=alpha, zorder=5)


def r_text(price, entry, sl_dist, direction):
    if not sl_dist:
        return ""
    r = (price - entry) / sl_dist * (1 if direction == "BUY" else -1)
    return f" ({r:+.1f}R)"


def finish(fig):
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def first_touch(highs, lows, level, start, stop=None):
    """First candle in [start, stop] whose range contains `level`."""
    end = len(highs) if stop is None else min(stop + 1, len(highs))
    for i in range(max(start, 0), end):
        if lows[i] <= level <= highs[i]:
            return i
    return None


def entry_tf_label(tf_label=None):
    return tf_label or TF_LABELS.get(ALERT_STATE.get("entry_tf"), "?")


def stamp(ax, tf, n):
    """Small corner note so every chart states its timeframe and bar count."""
    ax.text(0.008, 0.015, f"{tf} candles • {n} bars", transform=ax.transAxes, ha="left", va="bottom",
            color="#9e9e9e", fontsize=7.5, zorder=8,
            bbox=dict(boxstyle="round,pad=0.2", fc=BG, ec="none", alpha=0.7))
