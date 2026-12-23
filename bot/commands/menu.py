from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config import ALERT_STATE, TIMEFRAME_PRESETS, save_settings, apply_timeframe_mode
from strategies import STRATEGY_PRESETS, reset_runtime, active_strategies
from bot.registry import command, callback
from bot.messaging import reply_md, edit_md
from .general import set_scanner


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
