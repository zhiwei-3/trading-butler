# charts/markup.py
"""SMC markup drawn on top of candle charts: BOS / CHoCH lines, swing labels (HH/HL/LH/LL), liquidity
sweeps, fair value gap boxes and equal highs/lows. Decoration only: a failure here never breaks a chart."""

import logging

from config import ALERT_STATE
from analysis.smc import smc_markup

FEATURES = ("bos", "choch", "swings", "sweeps", "fvg", "eq")
SWING = 3                  # fractal size for the markup (strategies use config's fractal_window)
CONTEXT_BARS = 150         # bars before the visible window, so structure is already known at its left edge

C_BOS, C_CHOCH, C_EQ, C_LS = "#90a4ae", "#ffb300", "#ffd54f", "#ce93d8"
C_FVG_BULL, C_FVG_BEAR = "#4db6ac", "#ff8a65"
C_SW_UP, C_SW_DN, C_SW_NEUTRAL = "#66bb6a", "#ef5350", "#9aa0a6"


def enabled(markup=None):
    """Feature names to draw: the explicit `markup` argument, else the `chart_markup` setting."""
    raw = ALERT_STATE.get("chart_markup", FEATURES) if markup is None else markup
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    names = {str(x).lower() for x in raw}
    if "off" in names or "none" in names:
        return set()
    return {x for x in names if x in FEATURES}


def compute_markup(df, lo, hi, markup=None):
    """
    df: the frame the chart was cut from. lo..hi (inclusive): the visible slice of it.
    Returns None when disabled / not enough data, else a dict whose x values are chart coordinates
    (0 = first visible bar).
    """
    feats = enabled(markup)
    if not feats or df is None:
        return None
    ctx = max(0, lo - CONTEXT_BARS)
    sub = df.iloc[ctx:hi + 1]
    if len(sub) < 12:
        return None
    try:
        raw = smc_markup(sub, left=SWING, right=SWING)
    except Exception:
        logging.exception("SMC chart markup failed — drawing the chart without it")
        return None

    off, n = lo - ctx, hi - lo + 1
    mk = {"n": n, "events": [], "swings": [], "sweeps": [], "equal": [], "fvg": []}

    for ev in raw["events"]:
        x = ev["idx"] - off
        if ("choch" if ev["kind"] == "CHOCH" else "bos") in feats and 0 <= x < n:
            mk["events"].append({**ev, "x": x, "x_from": max(ev["from_idx"] - off, 0)})
    mk["events"] = mk["events"][-8:]

    if "swings" in feats:
        mk["swings"] = [{**s, "x": s["idx"] - off} for s in raw["swings"] if 0 <= s["idx"] - off < n][-14:]

    if "sweeps" in feats:
        mk["sweeps"] = [{**s, "x": s["idx"] - off, "x_from": max(s["from_idx"] - off, 0)}
                        for s in raw["sweeps"] if 0 <= s["idx"] - off < n][-6:]

    if "eq" in feats:
        mk["equal"] = [{**e, "x_a": max(e["a"] - off, 0), "x_b": e["b"] - off}
                       for e in raw["equal"] if 0 <= e["b"] - off < n][-3:]

    if "fvg" in feats:
        for g in raw["fvgs"]:
            x_end = None if g["filled_idx"] is None else g["filled_idx"] - off
            if g["formed_idx"] - off >= n or (x_end is not None and x_end < 0):
                continue
            mk["fvg"].append({**g, "x_start": max(g["start_idx"] - off, 0), "x_end": x_end})
        mk["fvg"] = mk["fvg"][-5:]
    return mk


def draw_markup(ax, mk, ext_to=None):
    """Draws a compute_markup() result. Call AFTER the y-limits are set (items outside them are skipped)."""
    if not mk:
        return
    y_lo, y_hi = ax.get_ylim()
    end_x = (mk["n"] - 0.5) if ext_to is None else ext_to
    inside = lambda y: y_lo <= y <= y_hi

    def tag(text, x, y, color, up, size=6.5, bold=False):
        ax.annotate(text, xy=(x, y), xytext=(0, 5 if up else -5), textcoords="offset points",
                    ha="center", va="bottom" if up else "top", fontsize=size, color=color,
                    fontweight="bold" if bold else "normal", zorder=8, annotation_clip=True)

    for g in mk["fvg"]:
        if g["top"] < y_lo or g["bottom"] > y_hi:
            continue
        col = C_FVG_BULL if g["type"] == "bullish" else C_FVG_BEAR
        x1 = g["x_end"] if g["x_end"] is not None else end_x
        ax.fill_between([g["x_start"] - 0.5, x1], [g["bottom"]] * 2, [g["top"]] * 2,
                        color=col, alpha=0.13, linewidth=0, zorder=1)
        ax.text(g["x_start"], (g["top"] + g["bottom"]) / 2, " FVG", color=col, fontsize=6.5,
                va="center", ha="left", alpha=0.9, zorder=2, clip_on=True)

    for e in mk["equal"]:
        if not inside(e["price"]):
            continue
        high = e["side"] == "high"
        ax.hlines(e["price"], e["x_a"], e["x_b"], colors=C_EQ, linestyles=":", linewidth=1.1, alpha=0.9, zorder=6)
        tag("EQH" if high else "EQL", (e["x_a"] + e["x_b"]) / 2, e["price"], C_EQ, up=high)

    for s in mk["sweeps"]:
        if not inside(s["price"]):
            continue
        high = s["side"] == "high"
        ax.hlines(s["level"], s["x_from"], s["x"], colors=C_LS, linestyles=":", linewidth=0.9, alpha=0.7, zorder=5)
        ax.plot([s["x"]], [s["price"]], marker="o", markerfacecolor="none", markeredgecolor=C_LS,
                markersize=6, markeredgewidth=1.2, zorder=7)
        tag("LS", s["x"], s["price"], C_LS, up=high, bold=True)

    for s in mk["swings"]:
        if not inside(s["price"]):
            continue
        label = s["label"]
        col = C_SW_UP if label in ("HH", "HL") else C_SW_DN if label in ("LH", "LL") else C_SW_NEUTRAL
        ax.plot([s["x"]], [s["price"]], marker=".", color=col, markersize=4, zorder=5)
        if label:
            tag(label, s["x"], s["price"], col, up=s["side"] == "high")

    for ev in mk["events"]:
        if not inside(ev["level"]):
            continue
        choch = ev["kind"] == "CHOCH"
        col = C_CHOCH if choch else C_BOS
        ax.hlines(ev["level"], ev["x_from"], ev["x"], colors=col, linestyles="-" if choch else "--",
                  linewidth=1.1, alpha=0.95, zorder=6)
        ax.text((ev["x_from"] + ev["x"]) / 2, ev["level"], "CHoCH" if choch else "BOS", color=col, fontsize=7,
                fontweight="bold", ha="center", va="bottom" if ev["dir"] == "bull" else "top",
                zorder=8, clip_on=True)