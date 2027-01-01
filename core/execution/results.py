# core/execution/results.py
"""Merged module: reconcile, pnl."""

import logging
from datetime import datetime, timezone, timedelta
from core.mt5 import mt5, MT5_LOCK
from core.execution.common import position_by_ticket, fixed_lot


# ==================== reconcile ====================
# Reading back what the broker did: how a leg closed, and what it really made.

def reconcile_exit(ticket, candidates):
    """
    If `ticket`'s position is closed, classify HOW it closed.

    Returns:
      * a label from `candidates` ONLY when the broker closed it at SL/TP
        (deal.reason), or - if the build exposes no reason - when the exit price
        sits near one of the levels;
      * "MANUAL" when it was closed by something else (/close, terminal click,
        flatten, stop-out) - never forced into SL/TP;
      * None if still open or no deal history yet.
    """
    if position_by_ticket(ticket) is not None:
        return None
    try:
        with MT5_LOCK:
            deals = mt5.history_deals_get(position=int(ticket))
        if not deals:
            now = datetime.now(timezone.utc)
            with MT5_LOCK:
                window = mt5.history_deals_get(now - timedelta(days=8), now + timedelta(days=1))
            deals = [d for d in (window or []) if int(d.position_id) == int(ticket)]
    except Exception as e:
        logging.warning(f"Deal history lookup failed for #{ticket}: {e}")
        return None
    if not deals:
        return None

    out_deals = [d for d in deals if d.entry == mt5.DEAL_ENTRY_OUT]
    if not out_deals:
        return None
    last_deal = max(out_deals, key=lambda d: d.time)
    exit_price = float(last_deal.price)

    scored = {k: v for k, v in candidates.items() if v is not None}
    if not scored:
        return None
    nearest = min(scored, key=lambda k: abs(exit_price - scored[k]))

    reason = getattr(last_deal, "reason", None)
    if reason is not None:
        broker_levels = (getattr(mt5, "DEAL_REASON_SL", 4), getattr(mt5, "DEAL_REASON_TP", 5))
        return nearest if reason in broker_levels else "MANUAL"

    # Fallback (no deal.reason): require the exit to be close to a level.
    span = max(scored.values()) - min(scored.values())
    tol = span * 0.25 if span > 0 else 0.0
    return nearest if abs(exit_price - scored[nearest]) <= tol else "MANUAL"


def position_realized_pnl(ticket):
    """Net realised P&L (profit + swap + commission + fee over ALL deals) of a CLOSED
    position. None if still open or no history yet."""
    try:
        with MT5_LOCK:
            deals = mt5.history_deals_get(position=int(ticket))
    except Exception as e:
        logging.warning(f"Realised P&L lookup failed for #{ticket}: {e}")
        return None
    if not deals:
        return None
    out_kinds = (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_INOUT, mt5.DEAL_ENTRY_OUT_BY)
    if not any(d.entry in out_kinds for d in deals):
        return None
    return round(sum(d.profit + d.swap + d.commission + getattr(d, "fee", 0.0) for d in deals), 2)


# ==================== pnl ====================
# Telegram-ready P&L blocks for the legs a status transition closed.

def _account_currency():
    try:
        with MT5_LOCK:
            acc = mt5.account_info()
        if acc is not None and acc.currency:
            return acc.currency
    except Exception:
        pass
    return "USD"


def _sim_leg_pnl(symbol, direction, lots, entry, exit_price):
    size = 100.0
    try:
        with MT5_LOCK:
            info = mt5.symbol_info(symbol)
        if info and info.trade_contract_size:
            size = float(info.trade_contract_size)
    except Exception:
        pass
    diff = (exit_price - entry) if direction == "BUY" else (entry - exit_price)
    return round(diff * float(lots) * size, 2)


def _manual_close_pnl(sig):
    """Real realised P&L of the legs that were closed outside SL/TP."""
    curr = _account_currency()
    lines, total = [], 0.0
    for leg_no, k in ((1, ""), (2, "2")):
        ticket = sig.get("ticket" + k)
        if sig.get("exec_mode" + k) != "LIVE" or not ticket:
            continue
        pnl = position_realized_pnl(ticket)
        if pnl is None:
            continue
        total += pnl
        icon = "✅" if pnl > 0.005 else ("❌" if pnl < -0.005 else "🔒")
        lines.append(f"• Leg {leg_no} {icon}: `{pnl:+,.2f} {curr}`")
    if not lines:
        return ""
    if len(lines) > 1:
        lines.append(f"• **Trade net:** `{total:+,.2f} {curr}`")
    return "💰 **Trade P&L (manual close)**\n" + "\n".join(lines)


def manual_close_r(sig):
    """Realised R over the live legs of a trade closed outside SL/TP. None if unknown."""
    order_type = mt5.ORDER_TYPE_BUY if sig["direction"] == "BUY" else mt5.ORDER_TYPE_SELL
    pnl_total = risk_total = 0.0
    for k in ("", "2"):
        ticket, lots = sig.get("ticket" + k), sig.get("lots" + k)
        if sig.get("exec_mode" + k) != "LIVE" or not ticket:
            continue
        pnl = position_realized_pnl(ticket)
        if pnl is None or not lots:
            return None
        entry = float(sig.get("fill_price" + k) or sig["entry_price"])
        risk = mt5.order_calc_profit(order_type, sig["symbol"], float(lots), entry, float(sig["sl_price"]))
        if risk is None:
            return None
        pnl_total += pnl
        risk_total += abs(risk)
    return round(pnl_total / risk_total, 2) if risk_total > 0 else None


def summarize_outcome_pnl(sig, new_status):
    """
    BLOCKING. Telegram-ready P&L block for the legs a status transition closed
    (and, on terminal statuses of a dual trade, the whole-trade total).
      LIVE leg -> real MT5 deal history (falls back to an estimate if history lags)
      DRY leg  -> simulated at the signal levels
      NONE     -> paper (fixed lot at the signal levels)
    """
    sig = dict(sig)

    if new_status == "CLOSED_MANUAL":
        return _manual_close_pnl(sig)

    direction = sig["direction"]
    symbol = sig.get("symbol") or "XAUUSD"
    entry, sl, tp1, tp2 = (float(sig[k]) for k in ("entry_price", "sl_price", "tp1_price", "tp2_price"))
    dual = bool(sig.get("dual_entry"))
    sl_dist = abs(entry - sl)

    if dual:
        plan = {
            "HIT_TP1":   [(1, tp1, "TP1")],
            "HIT_SL":    [(1, sl, "SL"), (2, sl, "SL")],
            "HIT_TP2":   [(1, tp1, "TP1"), (2, tp2, "TP2")],
            "CLOSED_BE": [(1, tp1, "TP1"), (2, entry, "BE")],
        }
    else:
        plan = {"CLOSED_TP1": [(1, tp1, "TP1")], "HIT_SL": [(1, sl, "SL")]}
    legs = plan.get(new_status)
    if not legs:
        return ""
    terminal = new_status != "HIT_TP1"

    curr = _account_currency()
    fmt = lambda v: f"{v:+,.2f} {curr}"
    tags = {"real": "", "est": " (est.)", "sim": " 🧪", "paper": " 📝"}
    lines, total_pnl, total_r = [], 0.0, 0.0

    for leg_no, exit_p, label in legs:
        k = "" if leg_no == 1 else "2"
        mode = sig.get("exec_mode" + k) or "NONE"
        ticket = sig.get("ticket" + k)
        lots = float(sig.get("lots" + k) or fixed_lot())
        fill = float(sig.get("fill_price" + k) or entry)

        pnl, src = None, "real"
        if mode == "LIVE" and ticket:
            pnl = position_realized_pnl(ticket)
        if pnl is None:
            pnl = _sim_leg_pnl(symbol, direction, lots, fill, exit_p)
            src = "est" if mode == "LIVE" else ("sim" if mode == "DRY" else "paper")

        r = ((exit_p - entry) if direction == "BUY" else (entry - exit_p)) / sl_dist if sl_dist > 0 else 0.0
        icon = "✅" if pnl > 0.005 else ("❌" if pnl < -0.005 else "🔒")
        lines.append(f"• Leg {leg_no} ({label}) {icon}: `{fmt(pnl)}` · `{r:+.2f}R`{tags[src]}")
        total_pnl += pnl
        total_r += r

    out = ["💰 **Trade P&L**"] + lines
    if terminal and len(legs) > 1:
        legs_total = 2 if dual else 1
        out.append(f"• **Trade net:** `{fmt(total_pnl)}` · `{total_r / legs_total:+.2f}R`")
    if new_status == "HIT_TP1":
        out.append("• _Runner still open (SL at break-even)._")
    return "\n".join(out)
