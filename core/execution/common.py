# core/execution/common.py
"""Merged module: common, positions, intents."""

import time
import threading
import logging
from core.mt5 import mt5, MT5_LOCK
from config import ALERT_STATE
from datetime import datetime, timezone


# ==================== common ====================
# Shared constants, setting readers and tiny cross-module state for the execution package.

MAX_SEND_RETRIES = 3
FILL_COOLDOWN_S = 5                  # block new trade ideas this long after any fill (positions_get settle time)

EXEC_LOCK = threading.Lock()         # serialises check-and-open so two drains can never interleave

RC_INVALID_FILL = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
RC_INVALID_REQUEST = getattr(mt5, "TRADE_RETCODE_INVALID", 10013)
RC_FILL_REJECTS = {RC_INVALID_FILL, RC_INVALID_REQUEST}     # brokers report an unsupported filling mode as either
RC_RETRYABLE = {
    getattr(mt5, "TRADE_RETCODE_REQUOTE", 10004),
    getattr(mt5, "TRADE_RETCODE_PRICE_CHANGED", 10020),
    getattr(mt5, "TRADE_RETCODE_PRICE_OFF", 10021),
    getattr(mt5, "TRADE_RETCODE_CONNECTION", 10031),
}
_RC_TEXT = {
    10004: "Requote",
    10006: "Request rejected by broker",
    10013: "Invalid request",
    10014: "Invalid volume",
    10015: "Invalid price",
    10016: "Invalid stops (SL/TP too close or wrong side)",
    10018: "Market is closed",
    10019: "Insufficient free margin",
    10027: "AutoTrading disabled in terminal",
    10028: "AutoTrading disabled by server",
    10030: "Unsupported filling mode",
    10031: "No connection to trade server",
}


def rc_text(rc):
    return _RC_TEXT.get(rc, f"retcode {rc}")


# ---------------------------------------------------------------- settings (read at call time, never cached)

def magic():
    return int(ALERT_STATE.get("magic_number", 770077))


def comment(tag=None):
    return str(tag or ALERT_STATE.get("trade_comment", "TradingButler"))[:31]


def deviation():
    return int(ALERT_STATE.get("max_slippage_points", 30))


def fixed_lot():
    return float(ALERT_STATE.get("fixed_lot_size", 0.01))


# ---------------------------------------------------------------- last-fill timestamp

_last_fill_at = float("-inf")        # monotonic time of the last real fill


def mark_fill():
    global _last_fill_at
    _last_fill_at = time.monotonic()


def seconds_since_fill():
    return time.monotonic() - _last_fill_at


def wait_for_fill_settle():
    """BLOCKING. Sleeps out the post-fill cooldown so a queued second intent waits instead of being skipped."""
    remaining = FILL_COOLDOWN_S - seconds_since_fill()
    if 0 < remaining <= FILL_COOLDOWN_S:
        time.sleep(remaining)


# ==================== positions ====================

def fetch_managed(symbol=None):
    """
    Returns the list of this bot's positions, or None if MT5 could not be queried.
    (None must NOT be treated as 'no positions' — that was the fail-open bug.)
    """
    with MT5_LOCK:
        positions = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
        err = mt5.last_error() if positions is None else None
    if positions is None:
        # Some terminal builds return None + (1, 'Success') for "no positions".
        if err and err[0] == getattr(mt5, "RES_S_OK", 1):
            return []
        return None
    return [p for p in positions if p.magic == magic()]


def list_managed_positions(symbol=None):
    """Only positions carrying this bot's magic number — manual trades are untouchable."""
    return fetch_managed(symbol) or []


def position_by_ticket(ticket):
    with MT5_LOCK:
        positions = mt5.positions_get(ticket=int(ticket))
    return positions[0] if positions else None


def query_position(ticket):
    """(query_ok, position or None)."""
    with MT5_LOCK:
        positions = mt5.positions_get(ticket=int(ticket))
        err = mt5.last_error() if positions is None else None
    if positions is None and not (err and err[0] == getattr(mt5, "RES_S_OK", 1)):
        return False, None
    return True, positions[0] if positions else None


# ==================== intents ====================
# The queue strategies push trade ideas into. Pure bookkeeping: never touches MT5.

_LOCK = threading.Lock()
_PENDING = []


def request_execution(signal_id, symbol, direction, entry, sl_price, tp1_price, tp2_price, score,
                      dual_entry=False, lots=None):
    """Called by the strategy layer. Queues an intent; never touches MT5 itself."""
    if not ALERT_STATE.get("auto_trade_enabled", False):
        return False
    if not signal_id:
        logging.error("request_execution: signal was not logged to the DB — refusing to open an untracked trade.")
        return False
    with _LOCK:
        _PENDING.append({
            "signal_id": signal_id, "symbol": symbol, "direction": direction,
            "entry": float(entry), "sl": float(sl_price),
            "tp1": float(tp1_price), "tp2": float(tp2_price),
            "score": score, "dual_entry": bool(dual_entry),
            "lots": float(lots) if lots else None,      # None -> fixed_lot_size
            "queued_at": datetime.now(timezone.utc),
        })
    return True


def pending_intent_count():
    with _LOCK:
        return len(_PENDING)


def take_pending():
    """Atomically removes and returns every queued intent."""
    with _LOCK:
        batch = list(_PENDING)
        _PENDING[:] = []
    return batch
