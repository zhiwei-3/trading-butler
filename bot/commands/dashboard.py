# bot/commands/dashboard.py
"""Merged module: general, menu."""

import asyncio
from datetime import datetime, timedelta, time as dtime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from config import ALERT_STATE, save_settings, TIMEFRAME_PRESETS, apply_timeframe_mode
from core.account import HISTORY_START, fetch_account_data
from core.db import get_signal_stats
from core.stats import deal_stats, signal_summary, realized_return_pct
from bot.jobs.health import build_status_snapshot
from bot.registry import command, callback, restart_job, stop_job, help_text
from bot.messaging import reply_md, money, edit_md
from strategies import STRATEGY_PRESETS, reset_runtime, active_strategies


# ==================== general ====================

_NAMED = {"week": 7, "month": 30}


def _parse_period(args):
    """(since, label). today | week | month | all | <days>. (None, None) if invalid."""
    arg = args[0].lower().strip() if args else "all"
    if arg in ("all", "max"):
        return HISTORY_START, "All time"
    if arg == "today":
        return datetime.combine(datetime.now().date(), dtime.min).astimezone(), "Today"
    digits = str(_NAMED.get(arg, arg.removesuffix("d")))
    if not digits.isdigit():
        return None, None
    days = max(1, min(int(digits), 365))
    return datetime.now().astimezone() - timedelta(days=days), f"Last {days}d"


def set_scanner(context, chat_id, on):
    ALERT_STATE["scanner_enabled"] = on
    save_settings()
    if on:
        restart_job(context.job_queue, "xauusd_scanner", chat_id)
    else:
        stop_job(context.job_queue, "xauusd_scanner")


@command("start", "Command guide", group="Core & Dashboards", order=0, listed=False)
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply_md(update.effective_message, help_text())


@command("status", "Bot health", icon="🩺", group="Core & Dashboards", order=2)
@callback("btn_status")
async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply_md(update.effective_message, await build_status_snapshot())


@command("scanner", "Signals on or off", icon="📡", group="Core & Dashboards", usage="/scanner on|off", order=3)
async def scanner_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0].lower() if context.args else ""
    if arg not in ("on", "off"):
        state = "on" if ALERT_STATE["scanner_enabled"] else "off"
        await reply_md(update.effective_message, f"📡 Scanner is **{state}**. Use `/scanner on|off`.")
        return
    set_scanner(context, update.effective_chat.id, arg == "on")
    await reply_md(update.effective_message, f"📡 Scanner **{arg}**.")


@command("heartbeat", "Periodic status pings", icon="💓", group="Core & Dashboards",
         usage="/heartbeat on|off|test", order=4)
async def heartbeat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0].lower() if context.args else ""
    if arg == "test":
        await reply_md(update.effective_message, f"💓 **Test heartbeat**\n\n{await build_status_snapshot()}")
        return
    if arg in ("on", "off"):
        ALERT_STATE["heartbeat_enabled"] = arg == "on"
        save_settings()
        restart_job(context.job_queue, "heartbeat_ping", update.effective_chat.id)     # starts only if enabled
    state = "on" if ALERT_STATE["heartbeat_enabled"] else "off"
    await reply_md(update.effective_message,
                   f"💓 Heartbeat **{state}**, every `{ALERT_STATE['heartbeat_interval_hours']}h`\n"
                   "`/heartbeat on|off|test`")


@command("account", "Balance and results", icon="💳", group="Trade Execution & History",
         usage="/account [today|week|month|all]", order=6)
@callback("btn_account")
async def account_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    since, label = _parse_period(context.args)
    if since is None:
        await reply_md(update.effective_message, "Use `/account today|week|month|all` or a number of days.")
        return
    data, err = await asyncio.to_thread(fetch_account_data)
    if err:
        await reply_md(update.effective_message, err)
        return
    sig = signal_summary(await asyncio.to_thread(get_signal_stats))
    st = deal_stats([t for t in data["trades"] if t["time"] >= since])
    ret = realized_return_pct(data["equity"], data["deposits"], data["withdrawals"])
    curr = data["currency"]
    await reply_md(update.effective_message, "\n".join([
        "💳 **Account**",
        f"Balance `{data['balance']:,.2f}` · Equity `{data['equity']:,.2f} {curr}`",
        f"Floating `{money(data['profit'], curr)}` · Free margin `{data['free_margin']:,.2f}`",
        "",
        f"**{label}:** `{money(st['pnl'], curr)}` ({st['wins']}W · {st['losses']}L)",
        f"Return on deposits: `{'N/A' if ret is None else f'{ret:+.2f}%'}`",
        f"Signal win rate (all time): `{sig['win_rate']}%` ({sig['wins']}/{sig['closed']})",
    ]))


# ==================== menu ====================

def _button(label, data):
    return InlineKeyboardButton(label, callback_data=data)


@command("menu", "Control panel", icon="🎛️", group="Core & Dashboards", order=1)
@callback("btn_main_menu")
async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    on = ALERT_STATE.get("scanner_enabled")
    active = " + ".join(s.key.replace("_", " ") for s in active_strategies()) or "none"
    mode = "off"
    if ALERT_STATE.get("auto_trade_enabled"):
        mode = "dry-run" if ALERT_STATE.get("trade_dry_run", True) else "LIVE"
    text = (f"🎛️ **Trading Butler**\n\n"
            f"Scanner: `{'on' if on else 'off'}` · Trading: `{mode}`\n"
            f"Strategy: `{active}` · Timeframe: `{ALERT_STATE.get('timeframe_mode')}`")
    markup = InlineKeyboardMarkup([
        [_button("⏸ Pause scanner" if on else "▶️ Start scanner", "btn_scanner"), _button("🩺 Status", "btn_status")],
        [_button("💼 Positions", "btn_positions"), _button("📓 Journal", "btn_journal"),
         _button("💳 Account", "btn_account")],
        [_button("📊 Chart", "btn_gold"), _button("⚙️ Strategy", "btn_strat_menu"),
         _button("🕒 Timeframe", "btn_tf_menu")],
    ])
    if update.callback_query:
        await edit_md(update.callback_query, text, markup)
    else:
        await reply_md(update.effective_message, text, reply_markup=markup)


@callback("btn_scanner")
async def toggle_scanner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    set_scanner(context, update.effective_chat.id, not ALERT_STATE.get("scanner_enabled"))
    await menu_cmd(update, context)


async def _picker(update, title, options, prefix):
    rows = [[_button(label, f"{prefix}{key}")] for key, label in options]
    rows.append([_button("« Back", "btn_main_menu")])
    await edit_md(update.callback_query, title, InlineKeyboardMarkup(rows))


@callback("btn_strat_menu")
async def strategy_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _picker(update, "⚙️ **Strategy**", [(k, k.replace("_", " ")) for k in STRATEGY_PRESETS], "set_strat_")


@callback("set_strat_", prefix=True)
async def select_strategy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = update.callback_query.data.removeprefix("set_strat_")
    if key in STRATEGY_PRESETS:
        ALERT_STATE["active_strategy"] = key
        reset_runtime()
        save_settings()
    await menu_cmd(update, context)


@callback("btn_tf_menu")
async def timeframe_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _picker(update, "🕒 **Timeframe**", [(k, v["label"]) for k, v in TIMEFRAME_PRESETS.items()], "set_tf_")


@callback("set_tf_", prefix=True)
async def select_timeframe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if apply_timeframe_mode(update.callback_query.data.removeprefix("set_tf_")):
        reset_runtime()
        save_settings()
    await menu_cmd(update, context)
