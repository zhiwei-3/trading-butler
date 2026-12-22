import math
import copy
import logging
import itertools
from collections import defaultdict

import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

from config import ALERT_STATE, TIMEFRAME_PRESETS, TF_MINUTES
from core.mt5 import mt5, fetch_history, get_broker_utc_offset_seconds
from analysis import add_indicators, compute, View, default_config
from strategies import get_strategy, get_params, STRATEGIES, Params, BacktestData, default_strategy_key
from utils.schedule import parse_schedule, parse_windows, in_window, window_label

MIN_WARMUP_BARS = 210
MAX_BARS_FORWARD = None          # a trade stays open until SL/TP or the end of the data, as live
ENTRY_WINDOW = 200
HTF_WINDOW = 200
MIN_INDICATOR_BARS = 200         # same higher-timeframe depth the live scanner fetches
MAX_SWEEP_COMBOS = 150
MIN_SWEEP_SAMPLE = 5
MAX_BACKTEST_DAYS = 365          # hard cap for /backtest and /optimize
MAX_WARMUP_DAYS = 30             # indicator warm-up never needs more than this on top of the test range
COVERAGE_TOLERANCE_DAYS = 5      # weekends/holidays: ignore gaps shorter than this


def _min_warmup_days_for(timeframe, min_bars=MIN_INDICATOR_BARS):
    minutes = TF_MINUTES.get(timeframe, 60)
    return minutes * min_bars / (60 * 24) * 1.5 + 4      # x1.5 + 4 days covers weekends and holidays


def _advance_cursor(times_arr, cursor, ts):
    n = len(times_arr)
    while cursor + 1 < n and times_arr[cursor + 1] <= ts:
        cursor += 1
    return cursor


def _simulate_trade(df_entry, entry_idx, trade, spread_price=0.0, max_bars_forward=MAX_BARS_FORWARD, dual=True):
    """Returns (outcome, close_time, mae_r, mfe_r).
    mae_r / mfe_r = max adverse / favorable excursion from entry up to the exit bar, in multiples of the
    ORIGINAL stop distance (1.0 = a full SL's worth)."""
    direction = trade["direction"]
    entry = trade["entry"]
    sl, tp1, tp2 = trade["sl_price"], trade["tp1_price"], trade["tp2_price"]
    risk = abs(entry - sl)
    last_idx = len(df_entry) - 1
    end_idx = last_idx if max_bars_forward is None else min(entry_idx + max_bars_forward, last_idx)
    hit_tp1 = False
    mae = mfe = 0.0

    highs = df_entry['high'].values
    lows = df_entry['low'].values
    times = df_entry['time'].values

    def done(outcome, i):
        if risk > 0:
            return outcome, times[i], round(mae / risk, 2), round(mfe / risk, 2)
        return outcome, times[i], 0.0, 0.0

    for i in range(entry_idx + 1, end_idx + 1):
        high, low = highs[i], lows[i]

        if direction == "BUY":
            sim_low, sim_high = low - spread_price, high - spread_price
            mae, mfe = max(mae, entry - sim_low), max(mfe, sim_high - entry)
            if not hit_tp1:
                if sim_low <= sl:
                    return done("HIT_SL", i)
                if sim_high >= tp1:
                    if not dual:
                        return done("HIT_TP1", i)      # single leg: fully closed at TP1
                    hit_tp1 = True
                    sl = entry
                    if sim_high >= tp2:
                        return done("HIT_TP2", i)
                    continue
            else:
                if sim_low <= sl:
                    return done("HIT_TP1", i)
                if sim_high >= tp2:
                    return done("HIT_TP2", i)
        else:
            sim_low, sim_high = low + spread_price, high + spread_price
            mae, mfe = max(mae, sim_high - entry), max(mfe, entry - sim_low)
            if not hit_tp1:
                if sim_high >= sl:
                    return done("HIT_SL", i)
                if sim_low <= tp1:
                    if not dual:
                        return done("HIT_TP1", i)      # single leg: fully closed at TP1
                    hit_tp1 = True
                    sl = entry
                    if sim_low <= tp2:
                        return done("HIT_TP2", i)
                    continue
            else:
                if sim_high >= sl:
                    return done("HIT_TP1", i)
                if sim_low <= tp2:
                    return done("HIT_TP2", i)

    return done("HIT_TP1" if hit_tp1 else "OPEN", end_idx)


def _prepare_history(symbol, days, timeframe_mode):
    mode = timeframe_mode or ALERT_STATE["timeframe_mode"]
    if mode not in TIMEFRAME_PRESETS:
        return {"error": f"Unknown timeframe mode '{mode}'"}
    preset = TIMEFRAME_PRESETS[mode]

    # MT5 candle timestamps are broker-SERVER time (epoch labelled as UTC), so the
    # request window must be expressed in server time too.
    offset = timedelta(seconds=get_broker_utc_offset_seconds())
    end = datetime.now(timezone.utc) + offset
    start = end - timedelta(days=days)
    warmup_days = max(
        10,
        min(days // 4, MAX_WARMUP_DAYS),
        _min_warmup_days_for(preset["entry"]),
        _min_warmup_days_for(preset["trend"]),
        _min_warmup_days_for(preset["macro"]),
    )
    warmup_start = start - timedelta(days=warmup_days)

    df_entry_raw = fetch_history(symbol, preset["entry"], warmup_start, end)
    df_trend_raw = fetch_history(symbol, preset["trend"], warmup_start, end)
    df_macro_raw = fetch_history(symbol, preset["macro"], warmup_start, end)
    if df_entry_raw is None or df_trend_raw is None or df_macro_raw is None:
        return {"error": "Insufficient MT5 historical data returned for the requested range/timeframe. "
                         "In MT5: Tools > Options > Charts > set 'Max bars in chart' to Unlimited, "
                         "then open the symbol's chart on this timeframe and scroll left to download history."}

    # Did MT5 really give us the whole range? (it silently returns whatever it has)
    data_note = None
    first_bar = pd.Timestamp(df_entry_raw["time"].iloc[0])
    gap_days = (first_bar - pd.Timestamp(start)).days
    if gap_days > COVERAGE_TOLERANCE_DAYS:
        have_days = max(0, days - gap_days)
        data_note = (f"⚠️ MT5 only has ~`{have_days}d` of `{preset['entry']}` history for this symbol "
                     f"(requested `{days}d`). Results cover the shorter range.")
        logging.warning(f"Backtest history short: wanted {days}d, entry data starts {first_bar} "
                        f"(gap {gap_days}d).")

    df_entry = add_indicators(df_entry_raw, extras=True)      # same builder the live path uses
    df_trend = add_indicators(df_trend_raw)
    df_macro = add_indicators(df_macro_raw)

    if df_trend['EMA_50'].notna().sum() == 0 or df_macro['EMA_50'].notna().sum() == 0:
        return {"error": "Not enough historical bars on the trend/macro timeframe to compute a 50-period EMA."}

    return {"mode": mode, "preset": preset, "symbol": symbol, "start": start, "end": end,
            "df_entry": df_entry, "df_trend": df_trend, "df_macro": df_macro,
            "extra": {},     # lazily filled with the extra timeframes strategies declare in needs.extra
            "memo": {},      # shared across the runs of one sweep (BacktestData.memo)
            "data_note": data_note}


def _extra_frame(prepared, name):
    """Raw history for a strategy-requested timeframe (e.g. 'H1'), fetched once and cached."""
    cache = prepared["extra"]
    if name not in cache:
        if name not in TF_MINUTES:
            cache[name] = None
        else:
            warm = max(30, _min_warmup_days_for(name, 300))
            cache[name] = fetch_history(prepared["symbol"], name,
                                        prepared["start"] - timedelta(days=warm), prepared["end"])
    return cache[name]


def resolve_windows(strategy_key, override=None):
    """Entry windows (UTC hours) a strategy may trade in: the explicit override, else its entries in the live
    schedule, else unrestricted. Returns (windows, source); windows == [] means 24h. Raises ValueError."""
    if override is not None:
        return parse_windows(override), "override"
    own = [(a, b) for k, a, b in parse_schedule(ALERT_STATE.get("strategy_schedule", "off")) if k == strategy_key]
    return own, ("schedule" if own else "none")


def _fresh_state(strat, p):
    state = {
        "fractal_window": ALERT_STATE["fractal_window"],
        "prev_ema_bearish": False,
        "prev_ema_bullish": False,
    }
    state.update(strat.init_state(p))
    return state


# ---------------------------------------------------------------- the replay engine

def _replay(prepared, strategies, entries, symbol, days, spread_pips, progress_callback, track_lost):
    """
    One pass over the entry bars for one or more strategies that share up to max_open_trades trade slots and SL cooldowns.
      strategies: {key: (Strategy, Params)}
      entries:    [(key, (start, end) | None)] in priority order - the shape of the live schedule
                  (None = unrestricted). Window membership is decided on the bar's CLOSE time, in UTC.
      track_lost: also evaluate strategies during an SL cooldown (on throwaway state copies) and tally the
                  signals they would have produced. Never changes the trade results.

    Live parity for strategy memory (core.evaluator.evaluate_signals):
      * SL cooldown  -> evaluate() is not called at all: memory is frozen.
      * busy slot    -> evaluate() still runs, the signal merely becomes alert-only: memory (dedup/fired) advances.
    """
    mode, preset, start = prepared["mode"], prepared["preset"], prepared["start"]
    df_entry, df_trend, df_macro = prepared["df_entry"], prepared["df_trend"], prepared["df_macro"]

    cfg = default_config()
    macro_store = {}                           # macro-scope features are recomputed only when a macro bar closes
    spread_price = spread_pips / 10.0

    first_valid_idx = df_entry['ATR_AVG'].first_valid_index() or 0
    test_start_idx = max(MIN_WARMUP_BARS, first_valid_idx, int(df_entry['time'].searchsorted(start, side='left')))
    if test_start_idx >= len(df_entry) - 1:
        return {"error": "Not enough historical bars after warmup to run a backtest over this range."}

    close_arr = df_entry['close'].values
    time_arr = df_entry['time'].values
    rsi_arr = df_entry['RSI'].values
    atr_arr = df_entry['ATR'].values
    ema20_arr = df_entry['EMA_20'].values
    ema50_arr = df_entry['EMA_50'].values

    trend_time_arr = df_trend['time'].values
    trend_ema20_arr = df_trend['EMA_20'].values
    trend_ema50_arr = df_trend['EMA_50'].values

    macro_time_arr = df_macro['time'].values
    macro_ema20_arr = df_macro['EMA_20'].values
    macro_ema50_arr = df_macro['EMA_50'].values

    entry_minutes = TF_MINUTES[preset["entry"]]
    entry_td = np.timedelta64(entry_minutes, "m")
    trend_close_arr = trend_time_arr + np.timedelta64(TF_MINUTES[preset["trend"]], "m")
    macro_close_arr = macro_time_arr + np.timedelta64(TF_MINUTES[preset["macro"]], "m")

    trend_cursor = max(0, int(np.searchsorted(trend_close_arr, time_arr[test_start_idx] + entry_td, side='right')) - 1)
    macro_cursor = max(0, int(np.searchsorted(macro_close_arr, time_arr[test_start_idx] + entry_td, side='right')) - 1)

    broker_offset_s = int(get_broker_utc_offset_seconds())
    close_utc = (pd.DatetimeIndex(df_entry["time"]) + pd.Timedelta(minutes=entry_minutes)
                 - pd.Timedelta(seconds=broker_offset_s))
    hour_arr = np.asarray(close_utc.hour + close_utc.minute / 60.0, dtype=float)    # window clock = bar CLOSE

    # ---- one runner per strategy: its params, prepared data, own dedup state
    runners = {}
    for key, (strat, p) in strategies.items():
        gate_vol = bool(p.get("require_volume", False))
        bt = BacktestData(
            symbol=symbol, entry=df_entry, trend=df_trend, macro=df_macro,
            extra={name: _extra_frame(prepared, name) for name, _bars in strat.needs.extra},
            entry_minutes=entry_minutes, broker_offset_s=broker_offset_s,
            memo=prepared["memo"],
        )
        try:
            prep = strat.prepare_backtest(bt, p)
        except Exception as e:
            logging.exception(f"Strategy '{key}' prepare_backtest() failed")
            return {"error": f"Strategy `{key}` could not prepare its backtest data: {e}"}
        runners[key] = {
            "key": key, "strat": strat, "p": p, "prep": prep, "gate_vol": gate_vol,
            "features": tuple(set(strat.needs.features) | ({"vol_filter_ok"} if gate_vol else set())),
            "state": _fresh_state(strat, p), "awake": False,
        }

    cd_mins = int(ALERT_STATE.get("sl_cooldown_minutes", 30)) if ALERT_STATE.get("sl_cooldown_enabled", True) else 0
    cooldown = np.timedelta64(cd_mins, "m")

    max_open = max(1, int(ALERT_STATE.get("max_open_trades", 1)))
    trades, factor_stats = [], {}
    lost = defaultdict(lambda: defaultdict(int))       # key -> {"hold:<owner>" | "cooldown": count}
    overridden = defaultdict(int)                      # key -> signals that lost the slot to a higher priority
    probe = {}                                         # key -> throwaway state copy for the current cooldown episode
    open_trades = []                                   # [{"close", "owner"}] trades still running at the current bar
    cd_windows = []                                    # [(start, end)] SL cooldowns; one only starts when its trade closes
    peak_open = 0

    total_iters = max(1, len(df_entry) - test_start_idx)
    last_reported_pct = -1

    for pos, i in enumerate(range(test_start_idx, len(df_entry))):
        if progress_callback:
            pct = int(pos / total_iters * 100)
            if pct >= last_reported_pct + 10:
                last_reported_pct = pct
                try:
                    progress_callback(pct)
                except Exception:
                    pass

        ts = time_arr[i]
        hour = hour_arr[i]

        # ---- who may trade on this bar (mirrors core.strategies.active_entries)
        active, seen = [], set()
        for key, win in entries:
            if key in seen:
                continue
            if win is None:
                active.append((runners[key], "all"))
            elif in_window(hour, win[0], win[1]):
                active.append((runners[key], window_label(win)))
            else:
                continue
            seen.add(key)
        for r in runners.values():
            if r["key"] in seen:
                r["awake"] = True
            elif r["awake"]:                                       # live parity: a sleeping strategy forgets its memory
                r["state"] = _fresh_state(r["strat"], r["p"])
                r["awake"] = False
                probe.pop(r["key"], None)
        if not active:
            continue

        open_trades = [t for t in open_trades if t["close"] > ts]
        cd_windows = [w for w in cd_windows if w[1] > ts]
        slot_full = len(open_trades) >= max_open
        in_cooldown = any(w[0] <= ts < w[1] for w in cd_windows)
        blocked = slot_full or in_cooldown                         # no NEW trade may open on this bar
        frozen = in_cooldown                                       # live: evaluate() is not even called
        if frozen and not track_lost:
            continue
        if not frozen and probe:
            probe.clear()

        rsi_val, close_price, atr_val = rsi_arr[i], close_arr[i], atr_arr[i]
        if np.isnan(rsi_val) or np.isnan(atr_val) or atr_val <= 0:
            continue

        trend_cursor = _advance_cursor(trend_close_arr, trend_cursor, ts + entry_td)
        macro_cursor = _advance_cursor(macro_close_arr, macro_cursor, ts + entry_td)
        if trend_cursor < 1 or macro_cursor < 1:
            continue
        if (np.isnan(trend_ema20_arr[trend_cursor]) or np.isnan(trend_ema50_arr[trend_cursor])
                or np.isnan(macro_ema20_arr[macro_cursor]) or np.isnan(macro_ema50_arr[macro_cursor])):
            continue

        entry_bullish = bool(ema20_arr[i] > ema50_arr[i])
        trend_bullish = bool(trend_ema20_arr[trend_cursor] > trend_ema50_arr[trend_cursor])
        macro_bullish = bool(macro_ema20_arr[macro_cursor] > macro_ema50_arr[macro_cursor])
        prev_bear = bool(ema20_arr[i - 1] <= ema50_arr[i - 1]) if i > 0 else False
        prev_bull = bool(ema20_arr[i - 1] >= ema50_arr[i - 1]) if i > 0 else False

        # ---- each active strategy builds its ctx (or skips the bar cheaply). During an SL cooldown it works on a
        #      throwaway copy of its state (live doesn't evaluate then), so measuring lost signals can never
        #      change the real run. In every other case it uses its REAL state, exactly like live.
        candidates = []
        for r, wid in active:
            if frozen:
                st = probe.get(r["key"])
                if st is None:
                    st = probe[r["key"]] = copy.deepcopy(r["state"])
            else:
                st = r["state"]
            st["prev_ema_bearish"], st["prev_ema_bullish"] = prev_bear, prev_bull
            ctx_bar = r["strat"].bar_context(r["prep"], i, r["p"], st)
            if ctx_bar is not None:
                candidates.append((r, wid, ctx_bar, st))
        if not candidates:
            continue

        price_r, rsi_r, atr_r = round(float(close_price), 2), round(float(rsi_val), 2), round(float(atr_val), 2)

        # ---- the SAME analysis pipeline the live scanner uses (slices are lazy: only built if a feature needs them)
        mc = macro_cursor
        view = View(
            entry=lambda i=i: df_entry.iloc[max(0, i - (ENTRY_WINDOW - 1)):i + 1],
            price=price_r, atr=atr_r, cfg=cfg,
            macro=lambda mc=mc: df_macro.iloc[max(0, mc - (HTF_WINDOW - 1)):mc + 1].reset_index(drop=True),
            macro_store=macro_store, macro_key=mc,
        )

        winners = []
        slots_free = max_open - len(open_trades)
        for r, wid, ctx_bar, st in candidates:
            if r["gate_vol"] and not view.get("vol_filter_ok"):
                continue
            values = compute(r["features"], view)
            a = {
                "symbol": symbol, "close_price": price_r, "rsi_val": rsi_r, "atr_val": atr_r,
                "entry_bullish": entry_bullish, "trend_bullish": trend_bullish, "macro_bullish": macro_bullish,
                "df_entry": view.entry, **values, "ctx": ctx_bar,
                "window": wid,
            }
            c = {
                "a": a,                                   # same shape as the live analysis dict
                "close_price": price_r, "rsi_val": rsi_r, "atr_val": atr_r,
                "entry_bullish": entry_bullish, "trend_bullish": trend_bullish, "macro_bullish": macro_bullish,
                "full": values, "ctx": ctx_bar, "state": st, "p": r["p"],
                "structure": values.get("structure"), "near_zone": values.get("near_zone"),
                "window": wid,
            }
            trade = r["strat"].decide(c)
            if trade is None:
                continue
            if blocked:
                if track_lost:                            # live: alert-only; tallied for the schedule report
                    if in_cooldown:
                        lost[r["key"]]["cooldown"] += 1
                    else:
                        holder = min(open_trades, key=lambda t: t["close"])["owner"]   # the trade that frees a slot first
                        lost[r["key"]][f"hold:{holder}"] += 1
            elif len(winners) < slots_free:
                winners.append((r, wid, trade, values))
            else:
                overridden[r["key"]] += 1                 # live: alert-only, the slot is already claimed
        if not winners:
            continue

        for r, wid, trade, values in winners:
            is_dual = r["strat"].is_dual(trade["score"], r["p"])
            outcome, close_time, mae_r, mfe_r = _simulate_trade(df_entry, i, trade, spread_price=spread_price, dual=is_dual)
            open_trades.append({"close": close_time, "owner": r["key"]})
            peak_open = max(peak_open, len(open_trades))
            if outcome == "HIT_SL" and cd_mins > 0:
                cd_windows.append((close_time, close_time + cooldown))

            tp1_r = trade["tp1_dist"] / trade["sl_dist"] if trade["sl_dist"] > 0 else 0.0
            tp2_r = trade["tp2_dist"] / trade["sl_dist"] if trade["sl_dist"] > 0 else 0.0

            if outcome == "HIT_SL":
                r_multiple = -1.0
            elif outcome == "OPEN":
                r_multiple = 0.0
            elif not is_dual:
                r_multiple = round(tp1_r, 2)                    # single leg closes at TP1
            elif outcome == "HIT_TP1":
                r_multiple = round(tp1_r / 2, 2)                # leg1 TP1 + runner BE
            else:                                               # HIT_TP2
                r_multiple = round((tp1_r + tp2_r) / 2, 2)

            trades.append({
                "time": ts, "strategy": r["key"], "window": wid,
                "direction": trade["direction"], "entry": trade["entry"],
                "sl": trade["sl_price"], "tp1": trade["tp1_price"], "tp2": trade["tp2_price"],
                "score": trade["score"], "outcome": outcome, "r_multiple": r_multiple,
                "closed_at": close_time,
                # chart data
                "dual": is_dual, "entry_idx": i,
                "mae_r": mae_r, "mfe_r": mfe_r,
                "near_zone": values.get("near_zone"), "order_block": values.get("order_block"),
            })

            won = outcome in ("HIT_TP1", "HIT_TP2")
            if outcome in ("HIT_TP1", "HIT_TP2", "HIT_SL"):
                for label, earned, possible in trade.get("breakdown", []):
                    if possible <= 0:
                        continue
                    fs = factor_stats.setdefault(label, {"wins": 0, "present": 0})
                    if earned == possible:
                        fs["present"] += 1
                        if won:
                            fs["wins"] += 1
        probe.clear()

    if progress_callback:
        try:
            progress_callback(100)
        except Exception:
            pass

    # Overlapping trades close out of order, so the curve (and max drawdown) must follow CLOSE time.
    equity = [0.0]
    for t in sorted(trades, key=lambda t: t["closed_at"]):
        equity.append(round(equity[-1] + t["r_multiple"], 2))

    total = len(trades)
    wins = sum(1 for t in trades if t["outcome"] in ("HIT_TP1", "HIT_TP2"))
    losses = sum(1 for t in trades if t["outcome"] == "HIT_SL")
    still_open = sum(1 for t in trades if t["outcome"] == "OPEN")
    closed = wins + losses
    win_rate = round((wins / closed * 100), 1) if closed > 0 else 0.0
    closed_r = [t["r_multiple"] for t in trades if t["outcome"] != "OPEN"]
    avg_r = round(sum(closed_r) / len(closed_r), 2) if closed_r else 0.0
    net_r = round(sum(closed_r), 2)

    peak, max_dd = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        max_dd = max(max_dd, peak - e)

    factor_summary = [
        (label, round(fs["wins"] / fs["present"] * 100, 1), fs["present"])
        for label, fs in factor_stats.items() if fs["present"] > 0
    ]
    factor_summary.sort(key=lambda x: x[1], reverse=True)

    per = {}
    for t in trades:
        row = per.setdefault(t["strategy"], {"trades": 0, "wins": 0, "losses": 0, "open": 0, "net_r": 0.0})
        row["trades"] += 1
        if t["outcome"] in ("HIT_TP1", "HIT_TP2"):
            row["wins"] += 1
        elif t["outcome"] == "HIT_SL":
            row["losses"] += 1
        else:
            row["open"] += 1
        row["net_r"] = round(row["net_r"] + t["r_multiple"], 2)

    return {
        "symbol": symbol, "mode": mode, "days": days,
        "total_trades": total, "wins": wins, "losses": losses, "open": still_open,
        "win_rate": win_rate, "avg_r": avg_r, "net_r": net_r, "max_drawdown_r": round(max_dd, 2),
        "equity_curve": equity, "trades": trades, "factor_summary": factor_summary,
        "per_strategy": per,
        "lost": {k: dict(v) for k, v in lost.items()},
        "overridden": dict(overridden),
        "max_open_trades": max_open, "peak_open": peak_open,
        "df_entry": df_entry, "broker_offset_s": broker_offset_s, "entry_tf": preset["entry"],
    }


# ---------------------------------------------------------------- entry points

def run_backtest(symbol, days=30, timeframe_mode=None, spread_pips=2.0, progress_callback=None,
                 strategy_name=None, param_overrides=None, window=None, _prepared=None):
    """ONE strategy over its own entry windows (override > live schedule > unrestricted)."""
    strat = get_strategy(strategy_name or default_strategy_key())
    if strat is None:
        return {"error": "No strategy selected or installed — add a package to `strategies/` and pick it with `/strategy`."}

    prepared = _prepared or _prepare_history(symbol, days, timeframe_mode)
    if "error" in prepared:
        return prepared

    p = Params({**get_params(strat.key), **(param_overrides or {})})     # one-off overrides never touch live settings
    try:
        windows, window_src = resolve_windows(strat.key, window)
    except ValueError as e:
        return {"error": f"Invalid entry window: {e}"}

    entries = [(strat.key, w) for w in windows] or [(strat.key, None)]
    res = _replay(prepared, {strat.key: (strat, p)}, entries, symbol, days, spread_pips,
                  progress_callback, track_lost=False)
    if "error" in res:
        return res
    res.update(strategy=strat.key, params=dict(p), windows=windows, window_src=window_src,
               data_note=prepared.get("data_note"))
    return res


def run_backtest_schedule(symbol, days=30, timeframe_mode=None, spread_pips=2.0, progress_callback=None,
                          _prepared=None):
    """EVERY scheduled strategy on one timeline: up to max_open_trades trade slots, SL cooldowns, schedule order = priority."""
    try:
        sched = parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))
    except ValueError as e:
        return {"error": f"Invalid schedule: {e}"}
    if not sched:
        return {"error": "No schedule set — try `/set schedule zscore_reversion:0-6.5 trend_breakout:7-21`. "
                         "For a single strategy use a plain `/backtest`."}
    unknown = sorted({k for k, _, _ in sched if k not in STRATEGIES})
    if unknown:
        return {"error": f"Scheduled strategy not installed: `{', '.join(unknown)}`."}

    prepared = _prepared or _prepare_history(symbol, days, timeframe_mode)
    if "error" in prepared:
        return prepared

    strategies = {}
    for key, _a, _b in sched:
        strategies.setdefault(key, (STRATEGIES[key], get_params(key)))
    entries = [(key, (a, b)) for key, a, b in sched]

    res = _replay(prepared, strategies, entries, symbol, days, spread_pips, progress_callback, track_lost=True)
    if "error" in res:
        return res
    res.update(strategy="schedule", schedule=ALERT_STATE.get("strategy_schedule", "off"),
               keys=list(strategies), data_note=prepared.get("data_note"))
    return res


def _window_label_text(window):
    """'7-10, 13-16' style canonical text of a window override ('all' when unrestricted)."""
    return ",".join(window_label(w) for w in parse_windows(window)) or "all"


def run_backtest_sweep(symbol, days=30, timeframe_mode=None, plan=None, spread_pips=2.0, window=None,
                       progress_callback=None, windows=None):
    """plan: [(strategy_key, {param_key: [values]})] from strategies.plan_sweep().
    window:  ONE entry-window override applied to every combo (or None = each strategy's schedule windows).
    windows: list of window strings to SWEEP as an extra axis (each combo runs once per window).
             2+ entries sweep the window; exactly 1 entry is treated as a plain `window` override."""
    if not STRATEGIES:
        return {"error": "No strategies installed — add a package to `strategies/` first."}

    sweep_windows = list(windows or [])
    if len(sweep_windows) == 1:
        window, sweep_windows = sweep_windows[0], []
    sweeping_windows = len(sweep_windows) > 1
    win_list = sweep_windows if sweeping_windows else [window]

    param_combos = []
    for skey, axes in (plan or []):
        strat = STRATEGIES.get(skey)
        if strat is None:
            continue
        base = get_params(skey)
        names = list(axes)
        for vals in itertools.product(*(axes[n] for n in names)):
            over = dict(zip(names, vals))
            merged = {**base, **over}
            if "tp1_rr" in over and over["tp1_rr"] < merged.get("min_rrr", 0):
                continue                      # below the floor: would not be the RR actually traded
            if strat.valid_params(Params(merged)):
                param_combos.append((skey, over))

    combos = [(skey, over, w) for skey, over in param_combos for w in win_list]

    if not combos:
        return {"error": "The sweep grid is empty (every combination was invalid)."}
    if len(combos) > MAX_SWEEP_COMBOS:
        return {"error": f"Sweep would run {len(combos)} backtests (cap is {MAX_SWEEP_COMBOS}). "
                          f"Sweep fewer dimensions or windows at once."}

    prepared = _prepare_history(symbol, days, timeframe_mode)
    if "error" in prepared:
        return {"error": prepared["error"]}

    results = []
    for idx, (skey, over, w) in enumerate(combos):
        if progress_callback:
            try:
                progress_callback(int(idx / len(combos) * 100))
            except Exception:
                pass

        res = run_backtest(symbol, days=days, timeframe_mode=timeframe_mode, spread_pips=spread_pips,
                           strategy_name=skey, param_overrides=over, window=w, _prepared=prepared)
        row = {"strategy": skey, "params": {**get_params(skey), **over},
               "window_text": _window_label_text(w) if sweeping_windows else None}
        if "error" in res:
            row["error"] = res["error"]
        else:
            row.update({
                "total_trades": res["total_trades"], "wins": res["wins"], "losses": res["losses"],
                "open": res["open"], "win_rate": res["win_rate"], "avg_r": res["avg_r"],
                "net_r": res["net_r"], "max_drawdown_r": res["max_drawdown_r"],
            })
        results.append(row)

    if progress_callback:
        try:
            progress_callback(100)
        except Exception:
            pass

    axes_swept = []
    if len({s for s, _ in plan}) > 1:
        axes_swept.append("strategies")
    for _, axes in plan:
        for k in axes:
            if k not in axes_swept:
                axes_swept.append(k)
    if sweeping_windows:
        axes_swept.append("window")

    return {
        "symbol": symbol, "mode": timeframe_mode, "days": days, "grid": results,
        "axes": axes_swept,
        "min_sample": max(MIN_SWEEP_SAMPLE, math.ceil(days * 0.5)),
    }