# core/execution/orders.py
"""Merged module: broker, orders."""

import math
import logging
from core.mt5 import mt5, MT5_LOCK, get_tick
from config import ALERT_STATE
from core.execution.common import (
    MAX_SEND_RETRIES,
    RC_FILL_REJECTS,
    RC_RETRYABLE,
    comment,
    deviation,
    magic,
    mark_fill,
    rc_text,
    fetch_managed,
    position_by_ticket,
)
from core.execution.risk import preflight
from utils.logkit import trade_event


# ==================== broker ====================
# Broker quirks: which filling mode it accepts, minimum stop distance, volume step.

_FILLING_CACHE = {}   # symbol -> filling mode that the broker actually accepted


def remember_filling(symbol, mode):
    _FILLING_CACHE[symbol] = mode


def forget_filling(symbol):
    _FILLING_CACHE.pop(symbol, None)


def filling_modes(symbol, info):
    cached = _FILLING_CACHE.get(symbol)
    if cached is not None:
        return [cached]
    mask = getattr(info, "filling_mode", 0) or 0
    ordered = []
    if mask & getattr(mt5, "SYMBOL_FILLING_FOK", 1):
        ordered.append(mt5.ORDER_FILLING_FOK)
    if mask & getattr(mt5, "SYMBOL_FILLING_IOC", 2):
        ordered.append(mt5.ORDER_FILLING_IOC)
    for mode in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        if mode not in ordered:
            ordered.append(mode)
    return ordered


def adjust_levels(info, direction, price, sl, tp):
    """Pushes SL/TP outside the broker's minimum stop distance, then rounds to digits."""
    point = info.point or 0.01
    digits = info.digits
    min_dist = max(int(getattr(info, "trade_stops_level", 0) or 0), 0) * point
    if direction == "BUY":
        if sl is not None and (price - sl) < min_dist:
            sl = price - min_dist
        if tp is not None and (tp - price) < min_dist:
            tp = price + min_dist
    else:
        if sl is not None and (sl - price) < min_dist:
            sl = price + min_dist
        if tp is not None and (price - tp) < min_dist:
            tp = price - min_dist
    return (round(sl, digits) if sl is not None else None,
            round(tp, digits) if tp is not None else None)


def snap_volume(info, volume):
    step = info.volume_step or 0.01
    vol = math.floor((volume / step) + 1e-9) * step
    return round(max(info.volume_min, min(info.volume_max, vol)), 2)


# ==================== orders ====================
# Everything that sends an order to the broker: open, modify SL/TP, close, trail to break-even.

def _new_fill(symbol, direction, before):
    """A managed position of the right side that wasn't there before we started sending."""
    want = mt5.POSITION_TYPE_BUY if direction == "BUY" else mt5.POSITION_TYPE_SELL
    for p in (fetch_managed(symbol) or []):
        if p.ticket not in before and p.type == want:
            return p
    return None


_STYLES = ("positional", "kwargs", "request=")
_style = "positional"       # the call style this MetaTrader5 build accepted last (remembered per process)


def _invoke(fn, request, style):
    if style == "positional":
        return fn(request)
    if style == "kwargs":
        return fn(**request)             # request fields passed as named arguments
    return fn(request=request)


def _call_with_styles(fn, request):
    """Calls an MT5 request function (order_send / order_check). Some builds refuse the positional form with
    (-2, 'Unnamed arguments not allowed'); that error means the call was refused before processing, so
    trying another style can never double-send. The working style is remembered."""
    global _style
    with MT5_LOCK:
        for style in (_style, *[s for s in _STYLES if s != _style]):
            try:
                result = _invoke(fn, request, style)
            except Exception as e:
                logging.warning("%s(%s) raised %s: %s", getattr(fn, "__name__", "mt5 call"), style,
                                type(e).__name__, e)
                continue
            if result is not None:
                if style != _style:
                    logging.warning("MT5 request call style switched %s -> %s", _style, style)
                    _style = style
                return result
            err = mt5.last_error()
            if not (err and err[0] == -2 and "unnamed" in str(err[1]).lower()):
                return None              # a genuine failure, not a call-style problem
        return None


def _order_send(request):
    return _call_with_styles(mt5.order_send, request)


def _check_text(request):
    """order_check's explanation of a rejected request (diagnostics only, never raises)."""
    try:
        chk = _call_with_styles(mt5.order_check, request)
        if chk is None:
            with MT5_LOCK:
                return f"order_check returned None ({mt5.last_error()})"
        return f"order_check retcode={chk.retcode} comment={chk.comment!r}"
    except Exception as e:
        return f"order_check failed: {e}"


# ---------------------------------------------------------------- open

def _open_position(symbol, direction, lots, sl, tp, dry_run=None, tag=None, bypass_position_cap=False):
    dry = ALERT_STATE.get("trade_dry_run", True) if dry_run is None else dry_run
    ok, reason = preflight(symbol, bypass_position_cap=bypass_position_cap, dry=dry)
    if not ok:
        return {"ok": False, "dry_run": dry, "ticket": None, "reason": reason}

    with MT5_LOCK:
        info = mt5.symbol_info(symbol)
        if info is not None and not info.visible:
            mt5.symbol_select(symbol, True)
            info = mt5.symbol_info(symbol)
    if info is None:
        return {"ok": False, "dry_run": dry, "ticket": None, "reason": "Symbol info unavailable."}

    lots = snap_volume(info, float(lots))
    if lots <= 0:
        return {"ok": False, "dry_run": dry, "ticket": None, "reason": "Computed lot size is zero."}

    order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
    last_reason = "Order was never sent."
    before = {p.ticket for p in (fetch_managed(symbol) or [])}

    for attempt in range(1, MAX_SEND_RETRIES + 1):
        tick = get_tick(symbol)
        if tick is None:
            return {"ok": False, "dry_run": dry, "ticket": None, "reason": "No live tick for pricing."}

        if attempt > 1:
            # A previous attempt may have filled even though we got None/timeout/requote back.
            dup = _new_fill(symbol, direction, before)
            if dup is not None:
                mark_fill()
                return {"ok": True, "dry_run": False, "ticket": int(dup.ticket),
                        "price": float(dup.price_open), "lots": float(dup.volume),
                        "sl": dup.sl, "tp": dup.tp, "retcode": mt5.TRADE_RETCODE_DONE,
                        "reason": "Filled (confirmed from position list after ambiguous reply)."}

        price = tick.ask if direction == "BUY" else tick.bid
        adj_sl, adj_tp = adjust_levels(info, direction, price, sl, tp)

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(lots),
            "type": order_type,
            "price": float(price),
            "sl": float(adj_sl) if adj_sl is not None else 0.0,
            "tp": float(adj_tp) if adj_tp is not None else 0.0,
            "deviation": deviation(),
            "magic": magic(),
            "comment": comment(tag),
            "type_time": mt5.ORDER_TIME_GTC,
        }

        if dry:
            request["type_filling"] = filling_modes(symbol, info)[0]
            logging.info(f"🧪 DRY-RUN order_send: {request}")
            return {"ok": True, "dry_run": True, "ticket": None, "price": price,
                    "lots": lots, "sl": adj_sl, "tp": adj_tp, "request": request,
                    "reason": "Dry-run — no order sent."}

        retry_outer = False
        for filling in filling_modes(symbol, info):
            request["type_filling"] = filling
            result = _order_send(request)

            if result is None:
                with MT5_LOCK:
                    err = mt5.last_error()
                last_reason = f"order_send returned None ({err})."
                logging.warning("order_send returned None: err=%s request=%s types=%s mt5=%s",
                                err, request, {k: type(v).__name__ for k, v in request.items()},
                                getattr(mt5, "__version__", "?"))
                retry_outer = not (err and err[0] == -2)      # bad arguments: retrying can't help
                break

            if result.retcode == mt5.TRADE_RETCODE_DONE:
                mark_fill()
                remember_filling(symbol, filling)
                ticket = int(result.order)
                # result.order is not reliably the POSITION ticket (e.g. on a netting account adding
                # to an existing position). Resolve the real position id from the fill's own deal
                # record so every downstream lookup (position_by_ticket, reconcile_exit, close)
                # targets the right position.
                deal_id = int(getattr(result, "deal", 0) or 0)
                if deal_id:
                    with MT5_LOCK:
                        deals = mt5.history_deals_get(ticket=deal_id)
                    if deals:
                        ticket = int(deals[0].position_id)
                return {"ok": True, "dry_run": False, "ticket": ticket,
                        "price": float(result.price or price), "lots": float(result.volume or lots),
                        "sl": adj_sl, "tp": adj_tp, "retcode": result.retcode,
                        "reason": "Filled."}

            if result.retcode in RC_FILL_REJECTS:
                # 10030 (unsupported filling) or 10013 (some brokers' way of saying the same): rejected
                # server-side, nothing executed, so trying the next filling mode is safe.
                logging.warning("order rejected: retcode=%s comment=%r filling=%s request=%s | %s",
                                result.retcode, result.comment, filling, request, _check_text(request))
                forget_filling(symbol)
                last_reason = f"{rc_text(result.retcode)} — {result.comment} (filling={filling})"
                continue

            last_reason = f"{rc_text(result.retcode)} — {result.comment}"
            if result.retcode in RC_RETRYABLE:
                retry_outer = True
                break
            return {"ok": False, "dry_run": False, "ticket": None,
                    "retcode": result.retcode, "reason": last_reason}

        if not retry_outer:
            break

    return {"ok": False, "dry_run": dry, "ticket": None,
            "reason": f"{last_reason} (gave up after {attempt} attempt{'s' if attempt > 1 else ''})"}


def open_position(symbol, direction, lots, sl, tp, dry_run=None, tag=None, bypass_position_cap=False):
    res = _open_position(symbol, direction, lots, sl, tp, dry_run, tag, bypass_position_cap)
    trade_event("order.open", logging.INFO if res["ok"] else logging.WARNING,
                ok=res["ok"], dry=res.get("dry_run"), symbol=symbol, dir=direction,
                lots=res.get("lots", lots), ticket=res.get("ticket"), price=res.get("price"),
                sl=res.get("sl", sl), tp=res.get("tp", tp), tag=tag, reason=res.get("reason"))
    return res


# ---------------------------------------------------------------- modify / close

def _modify_position_sltp(ticket, sl=None, tp=None):
    pos = position_by_ticket(ticket)
    if pos is None:
        return {"ok": False, "reason": "Position not found (already closed?)."}

    with MT5_LOCK:
        info = mt5.symbol_info(pos.symbol)
    tick = get_tick(pos.symbol)
    if info is None or tick is None:
        return {"ok": False, "reason": "Symbol data unavailable."}

    direction = "BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL"
    ref_price = tick.bid if direction == "BUY" else tick.ask
    adj_sl, adj_tp = adjust_levels(info, direction, ref_price,
                                   sl if sl is not None else (pos.sl or None),
                                   tp if tp is not None else (pos.tp or None))

    request = {
        "action": mt5.TRADE_ACTION_SLTP,
        "position": int(ticket),
        "symbol": pos.symbol,
        "sl": float(adj_sl) if adj_sl else 0.0,
        "tp": float(adj_tp) if adj_tp else 0.0,
        "magic": magic(),
    }
    with MT5_LOCK:
        result = _order_send(request)
        err = mt5.last_error() if result is None else None
    if result is None:
        return {"ok": False, "reason": f"order_send returned None ({err})."}
    if result.retcode == mt5.TRADE_RETCODE_DONE:
        return {"ok": True, "sl": adj_sl, "tp": adj_tp, "reason": "SL/TP updated."}
    if result.retcode == getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025):
        return {"ok": True, "sl": adj_sl, "tp": adj_tp, "reason": "SL/TP already at requested levels."}
    return {"ok": False, "retcode": result.retcode,
            "reason": f"{rc_text(result.retcode)} — {result.comment}"}


def modify_position_sltp(ticket, sl=None, tp=None):
    res = _modify_position_sltp(ticket, sl, tp)
    trade_event("order.modify", logging.INFO if res["ok"] else logging.WARNING,
                ok=res["ok"], ticket=ticket, sl=res.get("sl", sl), tp=res.get("tp", tp), reason=res.get("reason"))
    return res


def _close_position(ticket, lots=None):
    pos = position_by_ticket(ticket)
    if pos is None:
        return {"ok": False, "reason": "Position not found (already closed?)."}
    if pos.magic != magic():
        return {"ok": False, "reason": "Not a bot-managed position (magic mismatch) — refusing."}

    with MT5_LOCK:
        info = mt5.symbol_info(pos.symbol)
    if info is None:
        return {"ok": False, "reason": "Symbol info unavailable."}

    vol = pos.volume if lots is None else float(lots)
    close_vol = snap_volume(info, min(vol, pos.volume))
    remaining = round(pos.volume - close_vol, 2)
    if 0 < remaining < (info.volume_min - 1e-9):
        close_vol = pos.volume          # remainder would be untradeable -> close it all
    if close_vol < info.volume_min - 1e-9:
        return {"ok": False, "reason": f"Cannot close {vol} lots — below volume_min {info.volume_min}."}

    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    order_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
    last_reason = "Close was never sent."

    for _ in range(MAX_SEND_RETRIES):
        tick = get_tick(pos.symbol)
        if tick is None:
            return {"ok": False, "reason": "No live tick for closing price."}
        price = tick.bid if is_buy else tick.ask

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "position": int(ticket),
            "symbol": pos.symbol,
            "volume": float(close_vol),
            "type": order_type,
            "price": float(price),
            "deviation": deviation(),
            "magic": magic(),
            "comment": "TB close"[:31],
            "type_time": mt5.ORDER_TIME_GTC,
        }
        for filling in filling_modes(pos.symbol, info):
            request["type_filling"] = filling
            result = _order_send(request)
            if result is None:
                last_reason = "order_send returned None."
                break
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                remember_filling(pos.symbol, filling)
                return {"ok": True, "closed": close_vol, "price": float(result.price or price),
                        "reason": f"Closed {close_vol} lots."}
            if result.retcode in RC_FILL_REJECTS:
                # Unsupported filling mode (10030, or 10013 on some brokers): nothing executed, try the next mode.
                forget_filling(pos.symbol)
                last_reason = f"{rc_text(result.retcode)} — {result.comment} (filling={filling})"
                continue
            last_reason = f"{rc_text(result.retcode)} — {result.comment}"
            if result.retcode not in RC_RETRYABLE:
                return {"ok": False, "retcode": result.retcode, "reason": last_reason}
            break

    return {"ok": False, "reason": last_reason}


def close_position(ticket, lots=None):
    res = _close_position(ticket, lots)
    trade_event("order.close", logging.INFO if res["ok"] else logging.WARNING,
                ok=res["ok"], ticket=ticket, lots=res.get("closed", lots), price=res.get("price"),
                reason=res.get("reason"))
    return res


def close_all_managed(symbol=None):
    positions = fetch_managed(symbol)
    if positions is None:
        return ["❌ MT5 position query FAILED — nothing was closed. Retry or close manually in the terminal."]
    out = []
    for pos in positions:
        res = close_position(pos.ticket)
        out.append(f"#{pos.ticket} {pos.volume} lots — {'✅' if res['ok'] else '❌'} {res['reason']}")
    return out or ["No managed positions open."]


# ---------------------------------------------------------------- leg management

def trail_leg_to_breakeven(ticket, entry_price):
    """Moves the leg's SL to its REAL open price (the signal price is bid-based, so a BUY filled at the ask
    would otherwise get a 'break-even' stop one spread below true break-even)."""
    pos = position_by_ticket(ticket)
    if pos is None:
        return True, "Leg already closed by the broker — nothing to trail."
    be = float(pos.price_open) if pos.price_open else float(entry_price)
    res = modify_position_sltp(ticket, sl=be, tp=pos.tp or None)
    return res["ok"], f"SL → BE: {'✅' if res['ok'] else '⚠️'} {res['reason']}"


def force_close_leg(ticket, reason_label="invalidated"):
    """Closes a leg immediately at market — used when its sibling leg just hit
    SL, so the whole trade idea is invalidated and the runner shouldn't be left
    dangling on its own."""
    pos = position_by_ticket(ticket)
    if pos is None:
        return f"Leg already closed — nothing to do ({reason_label})."
    res = close_position(ticket)
    return f"Force-close ({reason_label}): {'✅' if res['ok'] else '⚠️'} {res['reason']}"
