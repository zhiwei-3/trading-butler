import logging
import asyncio
from telegram import Update, InputMediaPhoto
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import ALERT_STATE, TIMEFRAME_PRESETS
from bot.registry import command, callback
from bot.messaging import strip_md, reply_md, reply_photo_md
from strategies import STRATEGIES, STRATEGY_PRESETS, find_param, get_params, Params, gates_summary, default_strategy_key
from utils.schedule import parse_windows
from core.mt5 import get_gold_symbol
from core.backtester import run_backtest, run_backtest_schedule, MAX_BACKTEST_DAYS
from charts import generate_equity_chart, build_backtest_charts
from ._common import admin_only

_STRAT_KEYS = ("strategy", "strat")
_WINDOW_KEYS = ("window", "win")
_CHART_MODES = ("mix", "overview", "mae", "worst", "best", "losers", "wins", "first", "random")

_USAGE = (
    "⚠️ **Usage:** `/backtest <days> [mode] [overrides...] [charts]` · `/backtest <days> [mode] schedule [charts]`\n\n"
    "**`schedule`** replays EVERY scheduled strategy on one timeline (one trade slot, one SL cooldown, "
    "schedule order = priority) and reports how they interfere.\n\n"
    "**Overrides (one-off, never touch live settings):**\n"
    "• `strategy=<key>` — run a different strategy\n"
    "• `window=7-10,13-16` — entry windows in UTC hours (default: this strategy's schedule windows; `all` = 24h)\n"
    "• `<param>=<value>` — any parameter of that strategy (see `/set strategies`)\n\n"
    "**Trade charts:** `charts` or `charts=<mode>[:n]`\n"
    "• modes: `mix` (overview + MAE/MFE + n worst + n best, default) · `overview` · `mae` · `worst` · `best` · `losers` · `wins` · `first` · `random`\n"
    "• `n` = trades per set, 1-8 (default 3)\n\n"
    "**Examples:** `/backtest 30 scalp rrr=2.0 sl=1.5` · `/backtest 14 charts=worst:5`"
)


def _parse_charts(tok):
    """'charts' | 'charts=worst' | 'charts=best:5' -> ((mode, n), error)."""
    spec = tok.partition("=")[2] or "mix"
    mode, _, n = spec.partition(":")
    if mode not in _CHART_MODES:
        return None, f"Unknown charts mode `{mode}`. Valid: `{'`, `'.join(_CHART_MODES)}`."
    count = 3
    if n:
        if not n.isdigit() or not (1 <= int(n) <= 8):
            return None, "Charts count must be a whole number from 1 to 8 (e.g. `charts=worst:5`)."
        count = int(n)
    return (mode, count), None


def _parse_backtest_overrides(tokens):
    """
    key=value tokens for a ONE-OFF /backtest run (never written to settings). `strategy=<key>` picks the
    strategy, `window=7-10,13-16|all` overrides its entry windows (UTC hours); every other key is one of THAT
    strategy's params (key, alias or 'strategy.key').
    Returns (strategy_key, param_overrides, display, window, error).
    """
    pairs = []
    for tok in tokens:
        if "=" not in tok:
            return None, None, None, None, f"`{tok}` isn't a `key=value` override."
        k, v = tok.split("=", 1)
        pairs.append((k.strip().lower(), v.strip()))

    strat_key, window = default_strategy_key(), None
    for k, v in pairs:
        if k in _STRAT_KEYS:
            if v.lower() not in STRATEGY_PRESETS:
                return None, None, None, None, (
                    f"Unknown strategy `{v}`. Valid: `{'`, `'.join(STRATEGY_PRESETS) or 'none installed'}`.")
            strat_key = v.lower()
        elif k in _WINDOW_KEYS:
            try:
                parse_windows(v)
            except ValueError as e:
                return None, None, None, None, f"Invalid window `{v}` ({e})."
            window = v.lower()

    overrides, display = {}, {}
    for k, v in pairs:
        if k in _STRAT_KEYS or k in _WINDOW_KEYS:
            display[k] = v
            continue
        prm = find_param(strat_key, k)
        if prm is None:
            valid = [p.key for p in STRATEGIES[strat_key].params] if strat_key in STRATEGIES else []
            return None, None, None, None, (f"`{k}` isn't a parameter of `{strat_key}`. "
                                            f"Valid: `strategy`, `window`, `{'`, `'.join(valid)}`.")
        try:
            overrides[prm.key] = prm.parse(v)
        except ValueError as e:
            return None, None, None, None, f"Invalid value `{v}` for `{k}` ({e})."
        display[k] = v

    if strat_key in STRATEGIES and overrides:
        merged = Params({**get_params(strat_key), **overrides})
        if not STRATEGIES[strat_key].valid_params(merged):
            return None, None, None, None, "Those overrides are inconsistent with each other (e.g. buy RSI must be below sell RSI)."
    return strat_key, overrides, display, window, None


def _window_text(result):
    ws = result.get("windows") or []
    if not ws:
        return "`24h (unrestricted)`"
    return f"`{', '.join(f'{a:g}-{b:g}' for a, b in ws)}` ({result.get('window_src')})"


async def _send_with_chart(message, text, chart_buf, chart_caption):
    """Markdown with a plain-text fallback, so one stray '_' or '*' can't swallow the whole report."""
    if chart_buf and len(text) <= 1024:
        await reply_photo_md(message, chart_buf, text)
    elif chart_buf:
        await reply_md(message, text)
        await reply_photo_md(message, chart_buf, chart_caption)
    else:
        await reply_md(message, text)


# ---------------------------------------------------------------- trade charts

async def _send_trade_charts(message, result, mode, count):
    """Renders overview / per-trade charts off the event loop and sends them as one album."""
    try:
        items = await asyncio.to_thread(build_backtest_charts, result, mode, count)
    except Exception:
        logging.exception("Backtest charts crashed")
        await message.reply_text("❌ Could not render the trade charts (see `logs/errors.log`).", parse_mode="Markdown")
        return
    if not items:
        await message.reply_text("📭 No trades to chart.", parse_mode="Markdown")
        return

    if len(items) >= 2:
        media = [InputMediaPhoto(media=buf, caption=cap, parse_mode="Markdown") for buf, cap in items]
        try:
            await message.reply_media_group(media)
            return
        except TelegramError as e:
            logging.warning(f"Album send failed ({e}); falling back to single photos")

    for buf, cap in items:
        buf.seek(0)
        try:
            await message.reply_photo(photo=buf, caption=cap, parse_mode="Markdown")
        except TelegramError:
            buf.seek(0)
            try:
                await message.reply_photo(photo=buf, caption=strip_md(cap))
            except TelegramError as e:
                logging.warning(f"Chart send failed: {e}")


# ---------------------------------------------------------------- single strategy

async def _reply_single(message, result, display):
    strat = STRATEGIES[result["strategy"]]
    summary = strat.summary(Params(result["params"]))

    if result["total_trades"] == 0:
        await message.reply_text(
            f"📭 **No signals fired** over the last `{result['days']}d` on `{result['mode']}` "
            f"for `{result['strategy']}` (`{summary}`).",
            parse_mode="Markdown"
        )
        return

    factor_lines = "\n".join(
        f"  • {name}: `{wr}%` win rate ({n} occurrences)"
        for name, wr, n in result["factor_summary"][:6]
    ) or "  • Not enough closed trades yet for a factor breakdown."

    param_lines = "\n".join(f"  • `{k}` = `{v}`" for k, v in list(result["params"].items())[:12])
    override_note = (
        f"\n🧪 **One-off overrides (live settings untouched):** `{', '.join(f'{k}={v}' for k, v in display.items())}`\n"
        if display else ""
    )

    msg = (
        f"🧪 **BACKTEST RESULTS — {result['mode'].upper()}** ({result['days']}d)\n"
        f"⚙️ **Strategy:** `{result['strategy'].replace('_', ' ').upper()}`{override_note}\n"
        f"🕒 **Entry window (UTC):** {_window_text(result)}\n"
        f"🧮 **Max open trades:** `{result['max_open_trades']}` (peak used: `{result['peak_open']}`)\n"
        f"**--- Parameters Used ---**\n{param_lines}\n"
        f"• **Hard Gates:** {gates_summary(Params(result['params']))}\n\n"
        f"**--- Performance ---**\n"
        f"• **Trades:** `{result['total_trades']}` | **Wins:** `{result['wins']}` | **Losses:** `{result['losses']}` | **Open:** `{result['open']}`\n"
        f"• **Win Rate:** `{result['win_rate']}%`\n"
        f"• **Avg R / Trade:** `{result['avg_r']}R` | **Net R:** `{result['net_r']}R`\n"
        f"• **Max Drawdown:** `{result['max_drawdown_r']}R`\n\n"
        f"📊 **Top Confluence Factors:**\n{factor_lines}\n\n"
        f"⚠️ *Simulated on historical bars with a synthetic spread and single fixed-size position — "
        f"the live bot's dual-entry sizing isn't modeled here. Real fills, slippage, and news gaps will vary.*"
    )
    if result.get("data_note"):
        msg += f"\n\n{result['data_note']}"

    chart = generate_equity_chart(
        result["equity_curve"], title=f"XAUUSD Backtest Equity — {result['mode'].upper()} ({result['days']}d)")
    await _send_with_chart(
        message, msg, chart,
        f"📈 **XAUUSD Backtest Equity Curve** (`{result['mode'].upper()}` | `{result['days']}d`)")


# ---------------------------------------------------------------- schedule replay

def _interference_lines(result):
    lines = []
    for key, reasons in result.get("lost", {}).items():
        parts = []
        for why, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
            if why == "cooldown":
                parts.append(f"`{n}`× during the SL cooldown")
            else:
                parts.append(f"`{n}`× while `{why.split(':', 1)[1]}` held the slot")
        lines.append(f"• `{key}` lost " + " · ".join(parts))
    for key, n in result.get("overridden", {}).items():
        lines.append(f"• `{key}` signalled `{n}`× on the same bar as a higher-priority strategy")
    return lines or ["• None — the strategies never competed for the slot."]


async def _reply_schedule(message, result):
    if result["total_trades"] == 0:
        await message.reply_text(
            f"📭 **No signals fired** over the last `{result['days']}d` on `{result['mode']}` "
            f"for schedule `{result['schedule']}`.", parse_mode="Markdown")
        return

    per = result["per_strategy"]
    rows = []
    for key in result["keys"]:
        r = per.get(key, {"trades": 0, "wins": 0, "losses": 0, "net_r": 0.0})
        decided = r["wins"] + r["losses"]
        wr = round(r["wins"] / decided * 100, 1) if decided else 0.0
        rows.append(f"• `{key}`: `{r['trades']}` trades · `{wr}%` WR · `{r['net_r']:+.2f}R`")

    msg = (
        f"🧪 **SCHEDULE REPLAY — {result['mode'].upper()}** ({result['days']}d)\n"
        f"🕒 **Schedule (UTC):** `{result['schedule']}`\n"
        f"🧩 Up to `{result['max_open_trades']}` open trade(s) (peak `{result['peak_open']}`) + one SL cooldown shared by all strategies, as live.\n\n"
        f"**--- Combined ---**\n"
        f"• **Trades:** `{result['total_trades']}` | **Wins:** `{result['wins']}` | **Losses:** `{result['losses']}` | **Open:** `{result['open']}`\n"
        f"• **Win Rate:** `{result['win_rate']}%` | **Avg R:** `{result['avg_r']}R` | **Net R:** `{result['net_r']}R`\n"
        f"• **Max Drawdown:** `{result['max_drawdown_r']}R`\n\n"
        f"**--- By strategy ---**\n" + "\n".join(rows) + "\n\n"
        f"**--- Interference (signals that would have fired) ---**\n" + "\n".join(_interference_lines(result)) + "\n\n"
        f"⚠️ *Not modeled: circuit breaker, news blockade, spread guard, dual-entry sizing. "
        f"Each strategy runs on the shared timeframe preset with its saved parameters.*"
    )

    if result.get("data_note"):
        msg += f"\n\n{result['data_note']}"

    chart = generate_equity_chart(
        result["equity_curve"], title=f"XAUUSD Schedule Replay — {result['mode'].upper()} ({result['days']}d)")
    await _send_with_chart(
        message, msg, chart,
        f"📈 **Schedule replay equity** (`{result['mode'].upper()}` | `{result['days']}d`)")


# ---------------------------------------------------------------- command

@command("backtest", "Replay Strategy Over History", icon="🧪", group="Testing & Utility",
         usage="/backtest <days> [mode] [schedule|overrides] [charts]", order=1)
async def backtest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    days = 30
    mode = None
    schedule_mode = False
    charts_req = None
    strat_key, overrides, display, window = None, {}, {}, None

    if args:
        remaining = list(args)
        try:
            days = int(remaining[0])
            remaining.pop(0)
        except ValueError:
            pass

        override_tokens = []
        for tok in remaining:
            low = tok.lower()
            if low == "charts" or low.startswith("charts="):
                charts_req, cerr = _parse_charts(low)
                if cerr:
                    await update.message.reply_text(f"❌ {cerr}", parse_mode="Markdown")
                    return
            elif "=" in tok:
                override_tokens.append(tok)
            elif low == "schedule":
                schedule_mode = True
            elif low in TIMEFRAME_PRESETS:
                mode = low
            else:
                await update.message.reply_text(_USAGE, parse_mode="Markdown")
                return

        if schedule_mode and override_tokens:
            await update.message.reply_text(
                "❌ `schedule` replays your live settings — one-off overrides aren't supported there. "
                "Use a plain `/backtest` for those.", parse_mode="Markdown")
            return
        if not schedule_mode:
            strat_key, overrides, display, window, err = _parse_backtest_overrides(override_tokens)
            if err:
                await update.message.reply_text(f"❌ {err}", parse_mode="Markdown")
                return

    days = max(1, min(days, MAX_BACKTEST_DAYS))

    symbol = await asyncio.to_thread(get_gold_symbol)
    if not symbol:
        await update.message.reply_text("❌ MT5 Gold symbol not found.")
        return

    label = mode or ALERT_STATE['timeframe_mode']
    if schedule_mode:
        override_tag = " `[schedule]`"
    else:
        override_tag = f" `[{', '.join(f'{k}={v}' for k, v in display.items())}]`" if display else ""
    progress_msg = await update.message.reply_text(
        f"⏳ Running backtest — `{days}d` on `{label}`{override_tag}... `0%`", parse_mode="Markdown"
    )

    loop = asyncio.get_running_loop()

    def progress_callback(pct):
        async def _edit():
            try:
                await progress_msg.edit_text(
                    f"⏳ Running backtest — `{days}d` on `{label}`{override_tag}... `{pct}%`", parse_mode="Markdown"
                )
            except Exception:
                pass
        asyncio.run_coroutine_threadsafe(_edit(), loop)

    try:
        if schedule_mode:
            result = await asyncio.to_thread(
                run_backtest_schedule, symbol, days, mode, progress_callback=progress_callback)
        else:
            result = await asyncio.to_thread(
                run_backtest, symbol, days, mode, progress_callback=progress_callback,
                strategy_name=strat_key, param_overrides=overrides, window=window)
    except Exception as e:
        logging.exception("Backtest crashed")
        await update.message.reply_text(f"❌ **Backtest crashed:** `{e}`\n\nCheck the console log for the full traceback.", parse_mode="Markdown")
        return

    if "error" in result:
        await update.message.reply_text(f"❌ **Backtest failed:** {result['error']}", parse_mode="Markdown")
        return

    if schedule_mode:
        await _reply_schedule(update.message, result)
    else:
        await _reply_single(update.message, result, display)

    if charts_req and result.get("total_trades"):
        await _send_trade_charts(update.message, result, *charts_req)