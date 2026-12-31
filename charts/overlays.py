# charts/overlays.py
"""Merged module: overlays, markup."""

import logging
from matplotlib.lines import Line2D
from charts.common import (
    C_SUP,
    C_RES,
    C_SR,
    C_BULL_OB,
    C_BEAR_OB,
    C_PAST,
    C_TP1,
    C_BE,
    C_SL,
    EXIT_RULES,
    candle_index,
)
from config import ALERT_STATE
from analysis.smc import smc_markup


# ==================== overlays ====================
# Things drawn on top of candles: S/R box, order-block box, past-trade markers, legend.

def zone_bounds(zone):
    """(bottom, top) of a zone or level dict."""
    if not zone:
        return None
    low, high, price = zone.get("low"), zone.get("high"), zone.get("price")
    if low is None or high is None:
        if price is None:
            return None
        half = float(price) * 0.00075
        low, high = float(price) - half, float(price) + half
    low, high = float(low), float(high)
    return min(low, high), max(low, high)


def zone_style(near_zone, ref_price=None):
    """Support = green, Resistance = red. 'mixed' zones take the colour of the side price is on."""
    z_type = str(near_zone.get("type", "")).lower()
    if "support" in z_type:
        return C_SUP, "Sup"
    if "resistance" in z_type:
        return C_RES, "Res"
    if z_type == "mixed" and ref_price is not None and near_zone.get("price") is not None:
        return (C_SUP, "Sup") if ref_price >= near_zone["price"] else (C_RES, "Res")
    return C_SR, "S/R"


def draw_zone_box(ax, near_zone, x0, x1, ref_price, labels=None):
    """Shaded green (support) / red (resistance) box with edge lines (no axis text label)."""
    bounds = zone_bounds(near_zone)
    if bounds is None:
        return False
    bot, top = bounds
    lo, hi = ax.get_ylim()
    if top < lo or bot > hi:
        return False
    color, _tag = zone_style(near_zone, ref_price)
    ax.fill_between([x0, x1], [bot, bot], [top, top], color=color, alpha=0.18, linewidth=0, zorder=1)
    ax.hlines([bot, top], x0, x1, colors=color, linestyles="-", linewidth=0.9, alpha=0.8, zorder=2)
    return True


def _ob_side(ax, order_block, side, color, x0, x1):
    """One side (bullish/bearish) of a standard SMC order_block dict. Returns True if drawn."""
    if not (order_block.get(f"{side}_ob") or order_block.get(f"{side}_ob_level") is not None):
        return False
    lo, hi = ax.get_ylim()
    level = order_block.get(f"{side}_ob_level") or order_block.get("ob_level")
    bot, top = order_block.get(f"{side}_ob_bottom"), order_block.get(f"{side}_ob_top")
    if (bot is None or top is None) and level is not None:
        half = float(level) * 0.00075
        bot, top = float(level) - half, float(level) + half
    if bot is None or top is None:
        return False
    bot, top = min(bot, top), max(bot, top)
    if top < lo or bot > hi:
        return False
    ax.fill_between([x0, x1], [bot, bot], [top, top], color=color, alpha=0.18, linewidth=0, zorder=1)
    ax.hlines([bot, top], x0, x1, colors=color, linestyles="-.", linewidth=0.9, alpha=0.85, zorder=2)
    return True


def draw_ob_box(ax, order_block, x0, x1, ref_price, labels=None):
    """Shaded Cyan (Bullish OB) / Pink (Bearish OB) box with boundary lines (no axis text label)."""
    if not order_block or not isinstance(order_block, dict):
        return False

    # Case A: standard SMC order_block dictionary from detect_order_block
    if "bullish_ob" in order_block or "bearish_ob" in order_block:
        bull = _ob_side(ax, order_block, "bullish", C_BULL_OB, x0, x1)
        bear = _ob_side(ax, order_block, "bearish", C_BEAR_OB, x0, x1)
        return bull or bear

    # Case B: custom zone-style dict
    bounds = zone_bounds(order_block)
    if bounds is None:
        return False
    bot, top = bounds
    lo, hi = ax.get_ylim()
    if top < lo or bot > hi:
        return False
    z_type = str(order_block.get("type", "")).lower()
    is_bull = "bull" in z_type or (ref_price is not None and ref_price >= (bot + top) / 2)
    color = C_BULL_OB if is_bull else C_BEAR_OB
    ax.fill_between([x0, x1], [bot, bot], [top, top], color=color, alpha=0.18, linewidth=0, zorder=1)
    ax.hlines([bot, top], x0, x1, colors=color, linestyles="-.", linewidth=0.9, alpha=0.85, zorder=2)
    return True


def trade_price(t, name):
    for key in (name, f"{name}_price"):
        v = t.get(key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def overlay_trades(ax, dfp, candle_ts, trades, offset_s, exclude_id=None):
    """Draws historical trades that fall inside the visible window."""
    if not trades or candle_ts is None or len(candle_ts) == 0:
        return False

    highs, lows = dfp["high"].to_numpy(float), dfp["low"].to_numpy(float)
    drawn = False

    for t in trades:
        if exclude_id is not None and t.get("id") == exclude_id:
            continue

        direction = str(t.get("direction", "BUY")).upper()
        status = str(t.get("outcome") or t.get("status") or "")
        entry_p = trade_price(t, "entry")

        xi = candle_index(candle_ts, t.get("entry_time") or t.get("time") or t.get("timestamp"), offset_s)

        xc, exit_p, kind = None, None, None
        rule = EXIT_RULES.get(status)
        if rule:
            kind = rule[1]
            exit_p = trade_price(t, rule[0])
            xc = candle_index(candle_ts, t.get("closed_at") or t.get("updated_at"), offset_s)

        if xi is None and xc is None:
            continue
        if xi is not None and xc is not None and xc < xi:
            xc = xi

        if xi is not None:
            y = entry_p if entry_p is not None else (lows[xi] if direction == "BUY" else highs[xi])
            ax.plot([xi], [y], marker="^" if direction == "BUY" else "v", color=C_PAST,
                    markersize=8, markeredgecolor="white", markeredgewidth=0.7, alpha=0.95, zorder=7)
            drawn = True

        if xc is not None and exit_p is not None and kind:
            color = {"tp": C_TP1, "be": C_BE, "sl": C_SL}[kind]
            marker = {"tp": "*", "be": "D", "sl": "X"}[kind]
            ax.plot([xc], [exit_p], marker=marker, color=color, markersize=11 if kind == "tp" else 7.5,
                    markeredgecolor="white", markeredgewidth=0.7, zorder=7)
            if xi is not None and entry_p is not None:
                ax.plot([xi, xc], [entry_p, exit_p], color=color, linestyle=":", linewidth=1.0,
                        alpha=0.75, zorder=6)
            drawn = True

    return drawn


def trade_legend_handles():
    def h(marker, color, label, size=8):
        return Line2D([0], [0], marker=marker, color="none", markerfacecolor=color,
                      markeredgecolor="white", markersize=size, label=label)
    return [
        h("^", C_PAST, "Past entry"),
        h("*", C_TP1, "Past TP", 11),
        h("D", C_BE, "Past BE", 6),
        h("X", C_SL, "Past SL", 7),
    ]


def apply_legend(ax, with_trades=False):
    handles, _ = ax.get_legend_handles_labels()
    if with_trades:
        handles = handles + trade_legend_handles()
    if handles:
        ax.legend(handles=handles, facecolor="#1e1e1e", edgecolor="#333333", labelcolor="white",
                  loc="upper left", fontsize=7.5)


# ==================== markup ====================
# SMC markup drawn on top of candle charts: BOS / CHoCH lines, swing labels (HH/HL/LH/LL), liquidity
# sweeps, fair value gap boxes and equal highs/lows. Decoration only: a failure here never breaks a chart.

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
