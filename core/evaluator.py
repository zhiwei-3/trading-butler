# core/evaluator.py
"""
Market analysis, strategy dispatch and signal packaging (DB log + execution intent + chart).
Strategy RULES live in strategies/ (pure); everything with side effects lives here.
"""

import logging

from config import ALERT_STATE, TIMEFRAME_PRESETS
from analysis import add_indicators, compute, View, default_config
from strategies import STRATEGIES, active_strategies, active_entries, get_params, get_runtime, MarketData
from core.db import log_signal_to_db, get_recent_trades_for_chart, set_signal_status
from core.mt5 import fetch_candles, get_broker_utc_offset_seconds
from core.execution import request_execution, trade_slot_blocker, calc_risk_lots
from charts import generate_signal_chart
from utils.common import format_reasons
from utils.logkit import trade_event


def _eval_setup_forming(a):
    """Global heads-up evaluator — runs for every strategy."""
    if not ALERT_STATE.get("setup_forming_enabled", True):
        return []

    rsi_val, close_price = a["rsi_val"], a["close_price"]
    buy_th = ALERT_STATE.get("rsi_buy_threshold", 30)
    sell_th = ALERT_STATE.get("rsi_sell_threshold", 70)
    margin = ALERT_STATE.get("watch_rsi_margin", 5)
    trend_bullish, macro_bullish = a["trend_bullish"], a["macro_bullish"]

    in_bullish_approach = (buy_th < rsi_val <= buy_th + margin)
    in_bearish_approach = (sell_th - margin <= rsi_val < sell_th)
    in_approach_zone = in_bullish_approach or in_bearish_approach

    watch_found = []
    if in_approach_zone:
        valid_bullish_watch = in_bullish_approach and (trend_bullish or macro_bullish)
        valid_bearish_watch = in_bearish_approach and (not trend_bullish or not macro_bullish)

        if (valid_bullish_watch or valid_bearish_watch) and ALERT_STATE.get("last_watch_signal") is None:
            ALERT_STATE["last_watch_signal"] = "FORMING"
            direction_icon = "🟢 BULLISH" if valid_bullish_watch else "🔴 BEARISH"
            watch_found.append(
                f"👀 **{direction_icon} SETUP FORMING (EARLY HEADS-UP)** 👀\n\n"
                f"• **Symbol:** `{a.get('symbol', 'XAUUSD')}` | **Price:** `${close_price}`\n"
                f"• **Current RSI:** `{rsi_val}` (Approaching Zone: `{buy_th}` / `{sell_th}`)\n"
                f"• **HTF Alignment:** Verified ✅\n"
                f"💡 *Monitor charts for imminent breakout or rejection.*"
            )
    else:
        ALERT_STATE["last_watch_signal"] = None

    return watch_found


def package_signal(a, direction, close_price, sl_price, tp1_price, tp2_price, base_msg, score=0, zone=None,
                   reasons=None, risk=None, dual=False, strategy=None):
    """Logs the signal, queues live execution (if armed and the slot is free), and renders the alert.
    Receives the kwargs of a strategy's utils.common.signal_spec(...)."""
    symbol = a.get("symbol", "XAUUSD")

    # Risk-based sizing (only for strategies that opt in via risk={...}); otherwise fixed lots.
    lots_leg, sizing_text, sizing_blocker = None, "", None
    if risk:
        stop = abs(close_price - sl_price)
        sz = calc_risk_lots(symbol, stop, legs=2 if dual else 1,
                            risk_pct=risk["risk_pct"], max_lot=risk["max_lot"])
        if sz["ok"]:
            lots_leg = sz["lots"]
            sizing_text = (f"`{lots_leg}` lots per leg — risk `{sz['risk_money']:,.2f}` "
                           f"(`{risk['risk_pct']}%` of `{sz['balance']:,.2f}` balance, "
                           f"stop `{stop:.2f}` pts)")
        else:
            sizing_blocker = sz["reason"]
            sizing_text = f"⚠️ unavailable — {sizing_blocker}"

    blocker = None
    if ALERT_STATE.get("auto_trade_enabled"):
        blocker = trade_slot_blocker(symbol) or sizing_blocker

    signal_id = log_signal_to_db(symbol, direction, close_price, sl_price, tp1_price, tp2_price, score,
                                 dual_entry=dual, near_zone=a.get("near_zone"),
                                 reasoning="\n".join(reasons) if reasons else None, strategy=strategy)

    if signal_id is None and ALERT_STATE.get("auto_trade_enabled") and not blocker:
        blocker = "the signal could not be logged to the database, so no untracked trade will be opened."

    queued = False
    if blocker:
        # Alert only — no order, and keep it out of the outcome tracker / stats.
        if signal_id:
            set_signal_status(signal_id, "SKIPPED")
    else:
        queued = request_execution(signal_id, symbol, direction, close_price, sl_price, tp1_price, tp2_price,
                                   score, dual_entry=dual, lots=lots_leg)
    trade_event("signal", signal=signal_id, symbol=symbol, dir=direction, entry=close_price,
                sl=sl_price, tp1=tp1_price, tp2=tp2_price, score=score, dual=dual, lots=lots_leg,
                queued=queued, skipped_because=blocker, strategy=strategy)

    lot_disp = lots_leg if lots_leg else ALERT_STATE.get("fixed_lot_size", 0.01)
    exec_note = ""
    pos_info = ""
    if blocker:
        exec_note = f"⏭️ *Alert only — no order placed:* {blocker}\n\n"
    elif not ALERT_STATE.get("auto_trade_enabled"):
        exec_note = ("📝 *Auto-trade is OFF — alert and paper-tracking only, no order will be placed "
                     "(`/trade on` arms dry-run).*\n\n")
    else:
        mode_lbl = "DRY-RUN" if ALERT_STATE.get("trade_dry_run", True) else "LIVE"
        if dual:
            exec_note = (
                f"🤖 *Auto-trade {mode_lbl}* — 2 legs of `{lot_disp}` lots each: Leg 1 closes fully "
                f"at TP1, Leg 2's SL trails to break-even the moment TP1 hits and runs for TP2.\n\n"
            )
        else:
            exec_note = (
                f"🤖 *Auto-trade {mode_lbl}* — 1 leg of `{lot_disp}` lots, targeting **TP1 only** "
                f"(this setup is single-leg).\n\n"
            )
        sizing_line = sizing_text if sizing_text else f"`{lot_disp}` lots per leg (fixed)"
        pos_info = (
            f"💼 **Position Plan:**\n"
            f"• **Sizing:** {sizing_line}\n"
            f"• **Legs:** {'2 — TP1 full close + TP2/BE runner 🎯🎯' if dual else '1 — TP1 only 🎯'}\n\n"
        )

    reasons_block = format_reasons(reasons)
    strat_tag = f"🧩 **Strategy:** `{strategy}`\n\n" if strategy else ""
    full_msg = base_msg + "\n\n" + strat_tag + (reasons_block + "\n\n" if reasons_block else "") + pos_info + exec_note

    try:
        trades_hist = get_recent_trades_for_chart(limit=30, symbol=symbol)
    except Exception:
        trades_hist = []

    chart_buf = None
    try:
        chart_buf = generate_signal_chart(
            a["df_entry"], symbol, direction, close_price, sl_price, tp1_price, tp2_price,
            fvg=zone or a.get("fvg"), near_zone=a.get("near_zone"), dual=dual,
            trades=trades_hist, exclude_id=signal_id,
            server_offset_s=int(get_broker_utc_offset_seconds()))
    except Exception:
        logging.exception("Signal chart failed — sending alert without chart")
    return (full_msg, chart_buf)


def analyze_market(symbol, features=None):
    """
    features=None  -> compute only what the strategies active right now declare (+ the volume gate if enabled).  [scanner]
    features=ALL   -> compute every public feature.                                                              [/gold, /diagnose]
    """
    entry_tf, trend_tf, macro_tf = ALERT_STATE["entry_tf"], ALERT_STATE["trend_tf"], ALERT_STATE["macro_tf"]
    strats = active_strategies()          # whoever is inside their schedule window right now

    if features is None:
        wanted = {f for s in strats for f in s.needs.features}
        if any(get_params(s.key).get("require_volume") for s in strats):
            wanted.add("vol_filter_ok")
    else:
        wanted = set(features)

    entry_bars = max((s.needs.entry_bars for s in strats), default=200)
    df_entry = fetch_candles(symbol, entry_tf, entry_bars)
    df_trend = fetch_candles(symbol, trend_tf, 200)
    df_macro = fetch_candles(symbol, macro_tf, 200)
    if df_entry is None or df_trend is None or df_macro is None:
        return None

    df_entry = add_indicators(df_entry, extras=True)
    df_trend = add_indicators(df_trend)
    df_macro = add_indicators(df_macro)

    close_price = round(df_entry['close'].iloc[-1], 2)
    rsi_val = round(df_entry['RSI'].iloc[-1], 2)
    atr_val = round(df_entry['ATR'].iloc[-1], 2)

    view = View(entry=df_entry, price=close_price, atr=atr_val, cfg=default_config(), macro=df_macro)
    a = {
        "symbol": symbol,
        "df_entry": df_entry,
        "tf_label": TIMEFRAME_PRESETS[ALERT_STATE["timeframe_mode"]]["label"],
        "close_price": close_price,
        "rsi_val": rsi_val,
        "atr_val": atr_val,
        "entry_bullish": bool(df_entry['EMA_20'].iloc[-1] > df_entry['EMA_50'].iloc[-1]),
        "trend_bullish": bool(df_trend['EMA_20'].iloc[-1] > df_trend['EMA_50'].iloc[-1]),
        "macro_bullish": bool(df_macro['EMA_20'].iloc[-1] > df_macro['EMA_50'].iloc[-1]),
        **compute(wanted, view),
        "ctx": None,
        "ctxs": {},                        # {strategy_key: ctx} - one per active strategy
    }

    # Strategy connectors: strategies are pure, so WE fetch what they declared in `needs` and pass it in.
    if strats:
        try:
            extra_bars = {}                # one fetch per extra timeframe, deepest request wins
            for s in strats:
                for name, bars in s.needs.extra:
                    extra_bars[name] = max(bars, extra_bars.get(name, 0))
            extra = {name: fetch_candles(symbol, name, bars) for name, bars in extra_bars.items()}
            md = MarketData(symbol=symbol, entry=df_entry, trend=df_trend, macro=df_macro, extra=extra,
                            broker_offset_s=int(get_broker_utc_offset_seconds()))
        except Exception:
            logging.exception("Could not assemble MarketData — continuing without strategy contexts.")
        else:
            for strat in strats:
                try:
                    a["ctxs"][strat.key] = strat.build_live_context(md, get_params(strat.key))
                except Exception:
                    logging.exception(f"Strategy '{strat.key}' build_live_context() failed — continuing without ctx.")
    return a


def evaluate_signals(a, signals_allowed=True):
    """
    Runs every strategy that is inside its schedule window, in schedule order (= priority: the first signal
    to claim the one-trade slot executes, later ones become alert-only).
    signals_allowed=False (a signal-scope guard blocked: SL cooldown, ...) still lets heads-up pings
    through, but evaluate() is not called.
    """
    entries = active_entries()
    active_keys = {s.key for s, _ in entries}
    for key in STRATEGIES:                 # sleeping strategies forget dedup/debounce so they start clean next window
        if key not in active_keys:
            get_runtime(key).clear()

    signals, watches = [], []
    watch_on = ALERT_STATE.get("setup_forming_enabled", True)

    for strat, window in entries:
        view = {**a, "ctx": a.get("ctxs", {}).get(strat.key), "window": window}
        p, mem = get_params(strat.key), get_runtime(strat.key)

        if watch_on:
            try:
                watches += [f"{w}\n🧩 `{strat.key}`" for w in (strat.watch(view, p, mem) or [])]
            except Exception:
                logging.exception(f"Strategy '{strat.key}' watch() crashed — no heads-up this tick.")

        if not signals_allowed:
            continue
        if p.get("require_volume") and not a.get("vol_filter_ok", False):
            logging.debug(f"Strategy '{strat.key}' volume/ATR gate closed — no evaluate() this tick.")
            continue                    # fail-closed: a missing feature blocks rather than passes
        try:
            specs = strat.evaluate(view, p, mem) or []
        except Exception:
            logging.exception(f"Strategy '{strat.key}' evaluate() crashed — no signals this tick.")
            continue
        signals += [package_signal(view, strategy=strat.key, **spec) for spec in specs]

    return signals, watches