# core/execution/risk.py
"""Merged module: gates, sizing."""

import math
import logging
from core.mt5 import mt5, MT5_LOCK, init_mt5
from config import ALERT_STATE
from core.db import count_live_trades_today, get_open_executed_signals, get_active_live_signals
from core.execution.common import (
    FILL_COOLDOWN_S,
    seconds_since_fill,
    pending_intent_count,
    fetch_managed,
)


# ==================== gates ====================
# The open-trade gate and the pre-send checks. FAIL CLOSED: when MT5 or the DB can't be
# queried, no new trade opens.

def max_open_trades():
    try:
        return max(1, int(ALERT_STATE.get("max_open_trades", 1)))
    except (TypeError, ValueError):
        return 1


def _tickets(sig):
    return {int(t) for t in (sig["ticket"], sig["ticket2"]) if t}


def trade_slot_blocker(symbol, exclude_signal_id=None):
    """Open-trade gate. FAILS CLOSED. Returns None if a new idea may open.
    A "trade" is one signal (a dual entry's two legs count once).
    exclude_signal_id: the signal being evaluated (so it never blocks itself)."""
    cap = max_open_trades()

    if seconds_since_fill() < FILL_COOLDOWN_S:
        return "a trade was just opened — waiting for the position list to settle."

    queued = pending_intent_count() if exclude_signal_id is None else 0

    # Dry-run has no real MT5 positions, so the DB is the source of truth for simulated trades.
    if ALERT_STATE.get("trade_dry_run", True):
        try:
            open_sigs = get_open_executed_signals(exclude_id=exclude_signal_id)
        except Exception as e:
            return f"Could not verify simulated open trades ({e}) — failing closed."
        if len(open_sigs) + queued >= cap:
            ids = ", ".join(f"#{s['id']}" for s in open_sigs) or "none"
            return f"max open trades reached ({len(open_sigs) + queued}/{cap}; simulated: {ids}, queued: {queued})."
        return None

    if not init_mt5():
        return "MT5 terminal unreachable — cannot verify open positions."
    managed = fetch_managed(symbol)
    if managed is None:
        return "Could not verify open positions (MT5 query failed) — failing closed."

    open_tickets = {int(p.ticket) for p in managed}
    try:
        signals = get_active_live_signals()
    except Exception as e:
        return f"Could not verify open signals ({e}) — failing closed."
    owners = [s for s in signals if s["id"] != exclude_signal_id and _tickets(s) & open_tickets]
    owned = set().union(*[_tickets(s) for s in signals]) if signals else set()
    orphans = open_tickets - owned                      # bot positions not linked to any signal: each counts as one

    open_n = len(owners) + len(orphans) + queued
    if open_n >= cap:
        held = ", ".join(f"#{t}" for t in sorted(open_tickets)) or "none"
        return f"max open trades reached ({open_n}/{cap}; positions: {held}, queued: {queued})."
    return None


def preflight(symbol, bypass_position_cap=False, dry=None):
    """bypass_position_cap is only set for leg 2 of a dual entry: it belongs to a trade idea leg 1 already
    cleared, so neither the open-trade slot gate nor the daily fill cap may refuse it."""
    dry = ALERT_STATE.get("trade_dry_run", True) if dry is None else dry
    if not init_mt5():
        return False, "MT5 terminal unreachable."
    with MT5_LOCK:
        term = mt5.terminal_info()
        acc = mt5.account_info()
        info = mt5.symbol_info(symbol)
    if info is None:
        return False, f"Symbol `{symbol}` not found on this server."

    if not dry:   # permissions only matter when a real order will be sent
        if term is None or not term.trade_allowed:
            return False, "AutoTrading is OFF in the MT5 terminal (enable the 'Algo Trading' button)."
        if acc is None:
            return False, "No MT5 account info available."
        if not acc.trade_allowed:
            return False, "Trading disabled for this account (investor password or server restriction)."
        if info.trade_mode != mt5.SYMBOL_TRADE_MODE_FULL:
            return False, f"`{symbol}` is not open for full trading (trade_mode={info.trade_mode})."

    if not bypass_position_cap:
        blocker = trade_slot_blocker(symbol)
        if blocker:
            return False, blocker[:1].upper() + blocker[1:]

        day_n = count_live_trades_today()
        day_cap = int(ALERT_STATE.get("max_daily_trades", 5))
        if not dry and (day_n is None or day_n >= day_cap):
            return False, f"Daily execution cap reached or unverifiable ({day_n}/{day_cap})."
    return True, ""


# ==================== sizing ====================

def calc_risk_lots(symbol, sl_dist, legs=1, risk_pct=0.5, max_lot=1.0):
    """
    BLOCKING. Volatility-scaled lot size per leg:

        lots = (balance * risk% / legs) / ((stop_distance / tick_size) * tick_value)

    stop_distance = the strategy's actual stop, so higher ATR -> wider stop -> fewer lots,
    lower ATR -> more lots, and the money at risk stays constant. risk_pct and max_lot come
    from the strategy's own params (see strategies._lib.sizing_params).
    Returns {"ok", "lots", "risk_money", "balance", "reason"}.
    """
    fail = lambda why: {"ok": False, "lots": None, "reason": why}
    try:
        if not sl_dist or sl_dist <= 0:
            return fail("Stop distance is zero.")
        if not init_mt5():
            return fail("MT5 terminal unreachable - cannot size the position.")
        with MT5_LOCK:
            acc = mt5.account_info()
            info = mt5.symbol_info(symbol)
        if acc is None or info is None:
            return fail("Account or symbol info unavailable for sizing.")

        tick_size = float(info.trade_tick_size or info.point or 0)
        tick_value = float(getattr(info, "trade_tick_value_loss", 0) or info.trade_tick_value or 0)
        if tick_size <= 0 or tick_value <= 0:
            return fail("Broker reports no tick size/value for this symbol.")

        budget = float(acc.balance) * float(risk_pct) / 100.0 / max(1, legs)
        loss_per_lot = (float(sl_dist) / tick_size) * tick_value
        raw = budget / loss_per_lot

        step = info.volume_step or 0.01
        lots = math.floor(raw / step + 1e-9) * step
        lots = round(min(lots, float(max_lot), info.volume_max), 2)
        if lots < info.volume_min - 1e-9:
            return fail(f"Risk budget too small: {risk_pct}% of balance gives {raw:.4f} lots "
                        f"(broker minimum {info.volume_min}).")
        return {"ok": True, "lots": lots, "balance": float(acc.balance),
                "risk_money": round(lots * loss_per_lot * legs, 2), "reason": ""}
    except Exception as e:
        logging.exception("calc_risk_lots failed")
        return fail(f"Sizing error: {e}")
