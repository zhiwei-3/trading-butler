# bot/commands/trading.py

import math
import asyncio
from core.mt5 import mt5
from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE, save_settings
from bot.registry import command, callback
from strategies import sizing_summary
from core.mt5 import check_mt5_alive, get_tick, MT5_LOCK
from core.db import get_open_dry_run_signals
from core.execution import (
    list_managed_positions, close_position, close_all_managed,
    modify_position_sltp, pending_intent_count,
)
from utils.fmt import money
from ._common import admin_only, md_safe


_MAX_POSITION_ROWS = 12


def _calc_pnl(symbol, direction, volume, price_open, price_current):
    if price_open is None or price_current is None or not volume:
        return 0.0
    order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
    try:
        with MT5_LOCK:
            profit = mt5.order_calc_profit(order_type, symbol, float(volume), float(price_open), float(price_current))
        if profit is not None:
            return round(float(profit), 2)
    except Exception:
        pass

    try:
        contract_size = 100.0
        with MT5_LOCK:
            info = mt5.symbol_info(symbol)
            if info and info.trade_contract_size:
                contract_size = float(info.trade_contract_size)
        diff = (price_current - price_open) if direction == "BUY" else (price_open - price_current)
        return round(diff * float(volume) * contract_size, 2)
    except Exception:
        diff = (price_current - price_open) if direction == "BUY" else (price_open - price_current)
        return round(diff * float(volume) * 100.0, 2)


def _fetch_live_positions():
    """BLOCKING. Returns (currency, list_of_open_positions, error_message)."""
    if not check_mt5_alive():
        return "USD", [], "🔴 MT5 terminal is not connected or unreachable."
    with MT5_LOCK:
        info = mt5.account_info()
        curr = info.currency if info and info.currency else "USD"
        positions = mt5.positions_get()
        if positions is None:
            err = mt5.last_error()
            if err and err[0] == getattr(mt5, "RES_S_OK", 1):
                positions = []
            else:
                return curr, [], f"MT5 positions query failed ({err})."
    return curr, list(positions or []), None


def _fetch_dry_run_positions(curr="USD"):
    signals = get_open_dry_run_signals()
    if not signals:
        return []

    fixed_lot = float(ALERT_STATE.get("fixed_lot_size", 0.01))
    ticks = {}
    positions = []

    for sig in signals:
        symbol = sig["symbol"] or "XAUUSD"
        direction = sig["direction"]
        status = sig["status"]
        dual = bool(sig["dual_entry"])

        if symbol not in ticks:
            try:
                ticks[symbol] = get_tick(symbol)
            except Exception:
                ticks[symbol] = None
        tick = ticks.get(symbol)
        live_price = float(tick.bid if direction == "BUY" else tick.ask) if tick is not None else None

        # Leg 1: only while PENDING and it was actually opened as a DRY leg
        if status == "PENDING" and sig.get("exec_mode") == "DRY":
            entry = float(sig["fill_price"]) if sig.get("fill_price") else float(sig["entry_price"])
            lots = float(sig["lots"]) if sig.get("lots") else fixed_lot
            pnl = _calc_pnl(symbol, direction, lots, entry, live_price) if live_price is not None else 0.0
            positions.append({
                "signal_id": sig["id"], "leg": 1, "label": "TP1",
                "symbol": symbol, "direction": direction, "volume": lots,
                "price_open": entry, "sl": float(sig["sl_price"]), "tp": float(sig["tp1_price"]),
                "price_current": live_price, "profit": pnl, "is_be": False,
            })

        # Leg 2: only if it was actually opened as a DRY leg
        if dual and sig.get("exec_mode2") == "DRY":
            entry2 = float(sig["fill_price2"]) if sig.get("fill_price2") else (
                float(sig["fill_price"]) if sig.get("fill_price") else float(sig["entry_price"])
            )
            lots2 = float(sig["lots2"]) if sig.get("lots2") else fixed_lot
            is_be = (status == "HIT_TP1") or bool(sig.get("be_moved2"))
            sl2 = entry2 if is_be else float(sig["sl_price"])
            pnl2 = _calc_pnl(symbol, direction, lots2, entry2, live_price) if live_price is not None else 0.0
            positions.append({
                "signal_id": sig["id"], "leg": 2,
                "label": "TP2 (Runner)" if is_be else "TP2",
                "symbol": symbol, "direction": direction, "volume": lots2,
                "price_open": entry2, "sl": sl2, "tp": float(sig["tp2_price"]),
                "price_current": live_price, "profit": pnl2, "is_be": is_be,
            })

    return positions


@command("trade", "Arm / Disarm Live Execution", icon="🤖", group="Trade Execution & History", usage="/trade [on|off|dry|live CONFIRM]", order=1)
async def trade_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Arms/disarms live execution. Going LIVE requires an explicit confirmation token."""
    args = [a.lower() for a in (context.args or [])]

    if not args:
        armed = ALERT_STATE.get("auto_trade_enabled", False)
        dry = ALERT_STATE.get("trade_dry_run", True)
        mode = "🔴 DISARMED" if not armed else ("🧪 ARMED (DRY-RUN)" if dry else "🟢 ARMED (LIVE MONEY)")
        await update.effective_message.reply_text(
            "🤖 **TRADE EXECUTION ENGINE**\n\n"
            f"• **Status:** `{mode}`\n"
            f"• **Magic Number:** `{ALERT_STATE.get('magic_number')}`\n"
            f"• **Sizing:** `{sizing_summary(ALERT_STATE.get('active_strategy'))}` "
            f"(`/set dyn_lots on|off` · `/set risk <%>` for the active strategy)\n"
            f"• **Max Open Trades:** `{ALERT_STATE.get('max_open_trades', 1)}` *(a dual entry counts as 1)*\n"
            f"• **Slippage Allowance:** `{ALERT_STATE.get('max_slippage_points')}` points\n"
            f"• **Entry Drift Abort:** `{ALERT_STATE.get('max_entry_drift_pct')}%` of SL\n"
            f"• **Flatten on Circuit Breaker:** {'ON ✅' if ALERT_STATE.get('flatten_on_circuit_breaker') else 'OFF ❌'}\n"
            f"• **Queued Intents:** `{pending_intent_count()}`\n\n"
            "**Usage:**\n"
            "• `/trade on` — arm in dry-run (safe)\n"
            "• `/trade off` — disarm entirely\n"
            "• `/trade dry` — back to dry-run\n"
            "• `/trade live CONFIRM` — ⚠️ send **real orders**\n"
            "• `/positions` · `/close <ticket|all>`",
            parse_mode="Markdown"
        )
        return

    sub = args[0]
    if sub == "on":
        ALERT_STATE["auto_trade_enabled"] = True
        ALERT_STATE["trade_dry_run"] = True
        save_settings()
        await update.effective_message.reply_text(
            "🧪 **Auto-trade ARMED in DRY-RUN.** Orders will be built and logged but never sent.\n"
            "Watch a few signals, then `/trade live CONFIRM`.", parse_mode="Markdown")
    elif sub == "off":
        ALERT_STATE["auto_trade_enabled"] = False
        save_settings()
        await update.effective_message.reply_text(
            "🔴 **Auto-trade DISARMED.** Open positions are untouched — use `/close all` to flatten.",
            parse_mode="Markdown")
    elif sub == "dry":
        ALERT_STATE["trade_dry_run"] = True
        save_settings()
        await update.effective_message.reply_text("🧪 **Dry-run re-enabled.** No further orders will be sent.", parse_mode="Markdown")
    elif sub == "live":
        if len(context.args) < 2 or context.args[1] != "CONFIRM":
            await update.effective_message.reply_text(
                "⚠️ **This sends real orders with real money.**\n\n"
                "Confirm with exactly: `/trade live CONFIRM`", parse_mode="Markdown")
            return
        ALERT_STATE["auto_trade_enabled"] = True
        ALERT_STATE["trade_dry_run"] = False
        save_settings()
        await update.effective_message.reply_text(
            "🟢 **LIVE EXECUTION ENABLED.**\n\n"
            f"• Sizing: `{sizing_summary(ALERT_STATE.get('active_strategy'))}`\n"
            f"• Each strategy decides single-leg or dual-leg entries\n"
            f"• Max `{ALERT_STATE.get('max_daily_trades')}` fills/day, up to `{ALERT_STATE.get('max_open_trades', 1)}` trade idea(s) open at once\n"
            f"• Circuit breaker: `{ALERT_STATE.get('max_daily_losses')}` losses / "
            f"`-{ALERT_STATE.get('max_daily_drawdown_r')}R`\n\n"
            "🧯 Kill switch: `/trade off` then `/close all`.\n"
            "*Confirm AutoTrading is enabled in the MT5 terminal.*", parse_mode="Markdown")
    else:
        await update.effective_message.reply_text("⚠️ Unknown option. Send `/trade` for usage.", parse_mode="Markdown")


def _project_sltp(symbol, direction, volume, entry, sl, tp):
    """
    BLOCKING (touches MT5 via _calc_pnl). Returns (tp_pnl, sl_pnl) in account
    currency, measured from the ENTRY price. A missing level (0 / None) gives None.
    """
    def at(level):
        if not level:
            return None
        return _calc_pnl(symbol, direction, volume, entry, float(level))
    return at(tp), at(sl)


def _projection_line(tp_pnl, sl_pnl, curr):
    tp_str = f"`{money(tp_pnl, curr)}`" if tp_pnl is not None else "`no TP`"
    if sl_pnl is None:
        sl_str = "`no SL ⚠️`"
    elif abs(sl_pnl) < 0.005:
        sl_str = "`0.00 (break-even)` 🔒"
    else:
        sl_str = f"`{money(sl_pnl, curr)}`"
    return f"   🎯 If TP: {tp_str} | 🛡️ If SL: {sl_str}"


def _live_projections(live_positions):
    """BLOCKING. One (tp_pnl, sl_pnl) tuple per live position, same order."""
    out = []
    for p in live_positions:
        direction = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
        out.append(_project_sltp(p.symbol, direction, p.volume, p.price_open, p.sl, p.tp))
    return out


def _dry_projections(dry_positions):
    """BLOCKING. One (tp_pnl, sl_pnl) tuple per dry-run position, same order."""
    return [
        _project_sltp(dp["symbol"], dp["direction"], dp["volume"], dp["price_open"], dp["sl"], dp["tp"])
        for dp in dry_positions
    ]


def _totals_line(projections, curr):
    """Sum of potential profit if every TP hits / potential loss if every SL hits."""
    tps = [t for t, _ in projections if t is not None]
    sls = [s for _, s in projections if s is not None]
    parts = []
    if tps:
        parts.append(f"All TP: `{money(sum(tps), curr)}`")
    if sls:
        parts.append(f"All SL: `{money(sum(sls), curr)}`")
    return ("   └ **Potential:** " + " | ".join(parts)) if parts else None


@command("positions", "Open Positions (Dry-Run & Live)", icon="💼", group="Trade Execution & History", order=2)
@callback("btn_positions")
async def positions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows ONLY currently open/running positions: live MT5 + dry-run. No filters, no history."""
    curr, live_positions, err = await asyncio.to_thread(_fetch_live_positions)
    magic = int(ALERT_STATE.get("magic_number", 770077))
    dry_positions = await asyncio.to_thread(_fetch_dry_run_positions, curr)

    # Capped to the rows actually displayed so totals match what's on screen.
    live_shown = live_positions[:_MAX_POSITION_ROWS]
    dry_shown = dry_positions[:_MAX_POSITION_ROWS]
    live_proj = await asyncio.to_thread(_live_projections, live_shown)
    dry_proj = await asyncio.to_thread(_dry_projections, dry_shown)

    mt5_warning = f"⚠️ *MT5 Offline:* `{md_safe(err)}` — live positions unavailable.\n\n" if err else ""
    total = len(live_positions) + len(dry_positions)

    sections = []
    if live_positions:
        lines = [f"🟢 **Live MT5 Positions ({len(live_positions)}):**"]
        for p, (tp_pnl, sl_pnl) in zip(live_shown, live_proj):
            side = "BUY 🟢" if p.type == mt5.POSITION_TYPE_BUY else "SELL 🔴"
            src = "🤖" if p.magic == magic else "🖐️"
            comment = f" `{md_safe(p.comment)}`" if p.comment else ""
            lines.append(
                f"• {src} `#{p.ticket}` {side} `{p.volume}` lots **{p.symbol}**{comment}\n"
                f"   Entry `${p.price_open:.2f}` ➔ Now `${p.price_current:.2f}` | "
                f"SL `${p.sl:.2f}` | TP `${p.tp:.2f}` | PnL: `{money(p.profit, curr)}`\n"
                f"{_projection_line(tp_pnl, sl_pnl, curr)}"
            )
        if len(live_positions) > _MAX_POSITION_ROWS:
            lines.append(f"   … and `{len(live_positions) - _MAX_POSITION_ROWS}` more")
        if len(live_positions) > 1:
            lines.append(f"   └ **Live Floating PnL:** `{money(sum(p.profit for p in live_positions), curr)}`")
            totals = _totals_line(live_proj, curr)
            if totals:
                lines.append(totals)
        sections.append("\n".join(lines))

    if dry_positions:
        lines = [f"🧪 **Dry-Run Positions ({len(dry_positions)}):**"]
        for dp, (tp_pnl, sl_pnl) in zip(dry_shown, dry_proj):
            side = "BUY 🟢" if dp["direction"] == "BUY" else "SELL 🔴"
            be_note = " 🔒[BE]" if dp.get("is_be") else ""
            has_px = dp.get("price_current") is not None
            now_str = f"${dp['price_current']:.2f}" if has_px else "N/A"
            pnl_str = money(dp["profit"], curr) if has_px else "N/A"
            lines.append(
                f"• `[DRY] #{dp['signal_id']} Leg {dp['leg']} ({dp['label']})` {side} "
                f"`{dp['volume']}` lots **{dp['symbol']}**{be_note}\n"
                f"   Entry `${dp['price_open']:.2f}` ➔ Now `{now_str}` | "
                f"SL `${dp['sl']:.2f}` | TP `${dp['tp']:.2f}` | PnL: `{pnl_str}`\n"
                f"{_projection_line(tp_pnl, sl_pnl, curr)}"
            )
        if len(dry_positions) > _MAX_POSITION_ROWS:
            lines.append(f"   … and `{len(dry_positions) - _MAX_POSITION_ROWS}` more")
        if len(dry_positions) > 1:
            dry_float = sum(dp["profit"] for dp in dry_positions if dp.get("price_current") is not None)
            lines.append(f"   └ **Dry-Run Floating PnL:** `{money(dry_float, curr)}`")
            totals = _totals_line(dry_proj, curr)
            if totals:
                lines.append(totals)
        sections.append("\n".join(lines))

    body = "\n\n".join(sections) if sections else "_No open or running positions (live or dry-run)._"

    await update.effective_message.reply_text(
        f"💼 **OPEN & RUNNING POSITIONS ({total})**\n\n{mt5_warning}{body}\n\n"
        "_TP/SL figures are estimates from entry price (before spread, swap, commission)._",
        parse_mode="Markdown"
    )


@command("close", "Close Position or Flatten All", icon="🧯", group="Trade Execution & History", usage="/close <ticket|all>", order=4)
async def close_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "⚠️ **Usage:** `/close <ticket>` · `/close all` · `/close <ticket> <lots>`",
            parse_mode="Markdown")
        return

    if args[0].lower() == "all":
        results = await asyncio.to_thread(close_all_managed)
        await update.effective_message.reply_text(
            "🧯 **FLATTEN MANAGED POSITIONS**\n\n" + "\n".join(f"• {r}" for r in results),
            parse_mode="Markdown")
        return

    try:
        ticket = int(args[0])
        lots = float(args[1]) if len(args) > 1 else None
    except ValueError:
        await update.effective_message.reply_text("❌ Ticket and lots must be numeric.", parse_mode="Markdown")
        return

    if lots is not None and (not math.isfinite(lots) or lots <= 0):
        await update.effective_message.reply_text("❌ Lots must be a positive number.", parse_mode="Markdown")
        return

    res = await asyncio.to_thread(close_position, ticket, lots)
    icon = "✅" if res["ok"] else "❌"
    await update.effective_message.reply_text(
        f"{icon} **Close `#{ticket}`** — {md_safe(res['reason'])}", parse_mode="Markdown")


@command("breakeven", "Move SL to Break-Even", icon="🔒", group="Trade Execution & History", usage="/breakeven <ticket>", order=5)
async def breakeven_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually trail a managed position's SL to its entry price."""
    if not context.args:
        await update.effective_message.reply_text("⚠️ **Usage:** `/breakeven <ticket>`", parse_mode="Markdown")
        return
    try:
        ticket = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("❌ Ticket must be numeric.", parse_mode="Markdown")
        return

    positions = await asyncio.to_thread(list_managed_positions)
    pos = next((p for p in positions if p.ticket == ticket), None)
    if pos is None:
        await update.effective_message.reply_text(f"❌ No managed position `#{ticket}`.", parse_mode="Markdown")
        return

    # Guard: a BE stop only makes sense once price is beyond entry. Otherwise
    # trade_engine._adjust_levels would shove the SL next to market instead of failing.
    tick = await asyncio.to_thread(get_tick, pos.symbol)
    if tick is None:
        await update.effective_message.reply_text("❌ Unable to fetch a live tick.", parse_mode="Markdown")
        return
    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    ref = tick.bid if is_buy else tick.ask
    if (is_buy and ref <= pos.price_open) or ((not is_buy) and ref >= pos.price_open):
        await update.effective_message.reply_text(
            f"⚠️ **`#{ticket}` is not in profit** (price `${ref:.2f}` vs entry `${pos.price_open:.2f}`). "
            "A break-even stop would sit on the wrong side of the market — refusing.",
            parse_mode="Markdown")
        return

    res = await asyncio.to_thread(modify_position_sltp, ticket, pos.price_open, pos.tp or None)
    icon = "✅" if res["ok"] else "❌"
    await update.effective_message.reply_text(
        f"{icon} **`#{ticket}` SL → break-even** (`${pos.price_open:.2f}`) — {md_safe(res['reason'])}",
        parse_mode="Markdown")
