# bot/commands/market.py

import asyncio
from datetime import datetime, timezone, timedelta
from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE, TF_LABELS
from analysis import ALL
from bot.registry import command, callback
from bot.messaging import fit_lines
from core.db import get_recent_trades_for_chart
from core.mt5 import get_gold_symbol, get_broker_utc_offset_seconds
from core.evaluator import analyze_market
from charts import generate_chart_snapshot
from strategies import active_strategies, get_params, active_entries


# ---------------------------------------------------------------- market snapshots

@command("gold", "Real-Time Chart & Analysis", icon="📊", group="Market Analysis", order=1)
@callback("btn_gold")
async def gold_snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /gold command and menu button callbacks."""
    symbol = await asyncio.to_thread(get_gold_symbol) or "XAUUSD"

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_photo")
    analysis = await asyncio.to_thread(analyze_market, symbol, ALL, False)

    if not analysis:
        await update.effective_message.reply_text("❌ Failed to fetch MT5 market data for Gold.")
        return

    close_p = analysis["close_price"]
    rsi_p = analysis["rsi_val"]
    atr_p = analysis["atr_val"]
    tf_lbl = analysis["tf_label"]
    struct = analysis["structure"]

    caption = (
        f"📊 **XAUUSD REAL-TIME MARKET SNAPSHOT**\n\n"
        f"• **Timeframe:** `{tf_lbl}` | **Price:** `${close_p:.2f}`\n"
        f"• **RSI (14):** `{rsi_p:.1f}` | **ATR (14):** `${atr_p:.2f}`\n"
        f"• **Structure:** `{struct}`\n"
        f"• **Trend:** EMA20 {'above' if analysis['entry_bullish'] else 'below'} EMA50\n"
        f"• **Macro Bias:** {'🟢 Bullish' if analysis['macro_bullish'] else '🔴 Bearish'}"
    )

    # Fetch recent trade history from database for chart overlay
    trades_db = await asyncio.to_thread(get_recent_trades_for_chart, 40, symbol)
    offset_s = await asyncio.to_thread(get_broker_utc_offset_seconds)

    entry_lbl = TF_LABELS.get(ALERT_STATE["entry_tf"], "")
    chart_buf = await asyncio.to_thread(
        generate_chart_snapshot,
        df=analysis["df_entry"],
        title=f"XAUUSD Real-Time Chart ({entry_lbl})",
        bars=100,
        near_zone=analysis.get("near_zone"),
        order_block=analysis.get("order_block"),
        macro_fvg=analysis.get("macro_fvg"),
        trades=trades_db,
        server_offset_s=offset_s,
    )

    if chart_buf:
        await update.effective_message.reply_photo(
            photo=chart_buf,
            caption=caption,
            parse_mode="Markdown"
        )
    else:
        await update.effective_message.reply_text(caption, parse_mode="Markdown")


@command("diagnose", "Live Signal Diagnostic Check", icon="🔍", group="Market Analysis", order=5, listed=False)
async def diagnose_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    symbol = await asyncio.to_thread(get_gold_symbol)
    analysis = await asyncio.to_thread(analyze_market, symbol, ALL) if symbol else None
    if not analysis:
        await update.message.reply_text("❌ Diagnostic failed: Unable to fetch MT5 market analysis.")
        return

    entry_lbl = TF_LABELS.get(ALERT_STATE["entry_tf"], "Entry")
    trend_lbl = TF_LABELS.get(ALERT_STATE["trend_tf"], "Trend")
    macro_lbl = TF_LABELS.get(ALERT_STATE["macro_tf"], "Macro")

    ob = analysis.get("order_block", {})
    ob_status = "None"
    if ob.get("bullish_ob"):
        ob_status = f"Bullish OB @ ${ob.get('ob_level')}"
    elif ob.get("bearish_ob"):
        ob_status = f"Bearish OB @ ${ob.get('ob_level')}"

    blocks = []
    for strat, window in active_entries():
        view = {**analysis, "ctx": analysis.get("ctxs", {}).get(strat.key), "window": window}
        blocks.append(strat.diagnose(view, get_params(strat.key)))
    strat_lines = "\n\n".join(b for b in blocks if b) or "🧩 *No strategy active right now*"

    msg = (
        "🔍 **LIVE TRIGGER DIAGNOSTIC**\n\n"
        f"📍 **Price:** `${analysis['close_price']}` | **14-ATR:** `${analysis['atr_val']}`\n"
        f"📈 **RSI:** `{analysis['rsi_val']}`\n\n"
        f"• **{entry_lbl} EMA:** {'🟢 Bull' if analysis['entry_bullish'] else '🔴 Bear'}\n"
        f"• **{trend_lbl} EMA:** {'🟢 Bull' if analysis['trend_bullish'] else '🔴 Bear'}\n"
        f"• **{macro_lbl} EMA:** {'🟢 Bull' if analysis['macro_bullish'] else '🔴 Bear'}\n\n"
        f"💧 **Liquidity Sweep:** Bullish={analysis['sweeps']['bullish_sweep']}, Bearish={analysis['sweeps']['bearish_sweep']}\n"
        f"⚡ **Fair Value Gap:** Bullish={analysis['fvg']['bullish_fvg']}, Bearish={analysis['fvg']['bearish_fvg']}\n"
        f"🧱 **Order Block:** {ob_status}\n"
        f"🎯 **Nearest S/R:** {analysis['near_zone']['type'].title() if analysis['near_zone'] else 'None'} @ ${analysis['near_zone']['price'] if analysis['near_zone'] else 'N/A'}"
    )
    if strat_lines:
        msg += f"\n\n{strat_lines}"
    await update.message.reply_text(msg, parse_mode="Markdown")