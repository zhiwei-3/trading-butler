# core/mt5/client.py
"""Merged module: terminal, market, clock."""

import logging
import pandas as pd
import time
from core.mt5.gateway import mt5, MT5_LOCK
from config import TF_MINUTES, ALERT_STATE, save_settings


# ==================== terminal ====================

def init_mt5():
    with MT5_LOCK:
        if mt5.terminal_info() is None:
            logging.warning("⚠️ MT5 connection lost. Re-initializing...")
            mt5.shutdown()
            if not mt5.initialize():
                logging.error(f"MT5 Initialization failed: {mt5.last_error()}")
                return False
        return True


def check_mt5_alive() -> bool:
    try:
        with MT5_LOCK:
            info = mt5.terminal_info()
            if info is None:
                init_mt5()
                info = mt5.terminal_info()
            return bool(info and info.connected)
    except Exception:
        return False


def get_gold_symbol():
    if not init_mt5():
        return None
    with MT5_LOCK:
        candidates = ["XAUUSD", "XAUUSD.a", "GOLD", "XAUUSDm"]
        for sym in candidates:
            if mt5.symbol_select(sym, True):
                return sym
        symbols = mt5.symbols_get(group="*XAU*")
        if symbols:
            mt5.symbol_select(symbols[0].name, True)
            return symbols[0].name
        return None


# ==================== market ====================
# Market data. Timeframes are plain names ("M5", "H1" — see config.TF_MINUTES); the MT5 constant is
# resolved here and nowhere else.

def tf_const(name):
    """'M5' -> mt5.TIMEFRAME_M5."""
    if name not in TF_MINUTES:
        raise ValueError(f"Unknown timeframe '{name}' (valid: {', '.join(TF_MINUTES)})")
    return getattr(mt5, f"TIMEFRAME_{name}")


def fetch_candles(symbol, timeframe, count=100):
    """The latest `count` candles, newest last. Returns None when MT5 has nothing."""
    rates = mt5.copy_rates_from_pos(symbol, tf_const(timeframe), 0, count)
    if rates is None or len(rates) == 0:
        return None
    df = pd.DataFrame(rates)
    # tz-AWARE UTC, matching fetch_history: the live and backtest paths must agree on what a bar's timestamp means.
    df['time'] = pd.to_datetime(df['time'], unit='s', utc=True)
    return df


def fetch_history(symbol, timeframe, start, end):
    """Candles in [start, end] (broker-server time). Returns None when MT5 has nothing."""
    rates = mt5.copy_rates_range(symbol, tf_const(timeframe), start, end)
    if rates is None or len(rates) == 0:
        return None
    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s', utc=True).astype('datetime64[ns, UTC]')
    return df


def get_tick(symbol):
    """Locked wrapper around symbol_info_tick."""
    if not symbol:
        logging.warning("get_tick called with None/empty symbol")
        return None
    return mt5.symbol_info_tick(symbol)


# ==================== clock ====================

_OFFSET_CACHE = {"value": None, "at": 0.0}
_OFFSET_TTL_SECONDS = 300


def _live_tick_time(symbol, wait_s=3.0):
    """Server time of a tick that changes while we watch; None if the feed is idle (weekend, daily break)."""
    first = get_tick(symbol)
    if first is None:
        return None
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(0.25)
        tick = get_tick(symbol)
        if tick is not None and tick.time_msc != first.time_msc:
            return tick.time
    return None


def get_broker_utc_offset_seconds():
    """
    MT5 candle/tick timestamps are BROKER SERVER time (epoch labelled as UTC).
    Everything the bot stores in SQLite is true UTC, so chart overlays need the
    server's offset to line trades up with candles.

    Detection: a FRESH tick's `time` minus real UTC now is a whole number of
    hours. A stale tick (weekend / market closed) is rejected and we fall back
    to the last known-good offset persisted in settings.json.
    Returns seconds (add to a UTC epoch to get broker-server epoch).
    """
    now = time.time()
    if _OFFSET_CACHE["value"] is not None and (now - _OFFSET_CACHE["at"]) < _OFFSET_TTL_SECONDS:
        return _OFFSET_CACHE["value"]

    detected_h = None
    try:
        sym = get_gold_symbol()
        tick_time = _live_tick_time(sym) if sym else None
        if tick_time:
            raw_h = (tick_time - time.time()) / 3600.0
            # live tick => within ~6 min of a whole-hour offset, and a sane timezone
            if abs(raw_h) <= 14 and abs(raw_h - round(raw_h)) <= 0.1:
                detected_h = int(round(raw_h))
    except Exception as e:
        logging.warning(f"Broker offset detection failed: {e}")

    if detected_h is not None:
        if ALERT_STATE.get("broker_utc_offset_hours") != detected_h:
            ALERT_STATE["broker_utc_offset_hours"] = detected_h
            save_settings()
        value = detected_h * 3600
    else:
        saved = ALERT_STATE.get("broker_utc_offset_hours")
        value = int(float(saved) * 3600) if saved is not None else 0

    _OFFSET_CACHE["value"], _OFFSET_CACHE["at"] = value, now
    return value
