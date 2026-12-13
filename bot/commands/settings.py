# bot/commands/settings.py
import copy
import difflib

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config import (ALERT_STATE, TIMEFRAME_PRESETS, save_settings, apply_timeframe_mode,
                    find_setting, settable_groups)
from strategies import (STRATEGY_PRESETS, STRATEGIES, reset_runtime, resolve_param,
                        Params, get_params, gates_summary)
from bot.registry import command, callback
from bot.messaging import reply_md, edit_md, md_safe, fit_lines
from utils.schedule import parse_schedule


_GATES = {"structure": "require_structure", "volume": "require_volume"}
_RESET_WORDS = ("default", "reset")
_PAGE_BUDGET = 3200          # chars of parameter text per page (Telegram limit is 4096)


# ---------------------------------------------------------------- formatting helpers

def _hint(parse):
    return getattr(parse, "hint", "") or ""


def _val(v):
    """Value as the user would type it into /set (also what tap-to-copy examples use)."""
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v))
    return str(v)


def _fmt(spec, val):
    """Core-setting display value."""
    if isinstance(val, bool):
        return "ON 🟢" if val else "OFF 🔴"
    if isinstance(val, (list, tuple)):
        return ", ".join(str(v).upper() for v in val)
    return f"{val}{spec.unit}"


def _current(skey, prm):
    return ALERT_STATE.get("strategy_params", {}).get(skey, {}).get(prm.key, prm.default)


def _running_keys():
    """Strategies that can trade at some point under the current schedule / active_strategy."""
    try:
        sched = {k for k, _, _ in parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))}
    except ValueError:
        sched = set()
    if sched:
        return sched
    active = ALERT_STATE.get("active_strategy")
    return {active} if active in STRATEGIES else set()


def _not_running_note(skey):
    if skey in _running_keys():
        return ""
    return (f"\nℹ️ `{skey}` isn't scheduled/active right now — saved anyway, it applies once the strategy runs "
            f"(`/strategy {skey}` or `/set schedule ...`).")


def _suggest(token):
    pool = set()
    for skey, strat in STRATEGIES.items():
        pool.add(skey)
        for prm in strat.params:
            pool.update((f"{skey}.{prm.key}", prm.key, *prm.aliases))
    for specs in settable_groups().values():
        for s in specs:
            pool.update((s.key, *s.aliases))
    return difflib.get_close_matches(token, sorted(pool), n=3, cutoff=0.6)


async def _unknown(update, token):
    near = _suggest(token)
    hint = f"\nDid you mean: {', '.join(f'`{n}`' for n in near)}?" if near else ""
    await update.message.reply_text(
        f"❌ Unknown setting `{token}`.{hint}\nSend `/set` for everything, or `/set strategies`.",
        parse_mode="Markdown")


# ---------------------------------------------------------------- overview (core settings + strategy index)

def _strategies_section():
    running = _running_keys()
    lines = ["**🧩 Strategies** _(tap a button to open)_"]
    if not STRATEGIES:
        lines.append("_No strategies installed._")
    for key, strat in STRATEGIES.items():
        lines.append(f"{'🟢' if key in running else '⚪'} `{key}` — {len(strat.params)} params · "
                     f"`{strat.summary(get_params(key))}`")
    return lines


def _strategies_keyboard():
    running = _running_keys()
    buttons = [InlineKeyboardButton(f"{'🟢' if k in running else '⚪'} {k}", callback_data=f"sp:{k}:0")
               for k in STRATEGIES]
    return InlineKeyboardMarkup([buttons[i:i + 2] for i in range(0, len(buttons), 2)]) if buttons else None


_HOW_TO = (
    "**How to change things**\n"
    "• `/set lot 0.02` — core setting (`/set lot` shows details)\n"
    "• `/set <strategy>` — all parameters of a strategy\n"
    "• `/set <strategy>.<param> <value>` — change one (`/set <strategy>.<param>` shows details)\n"
    "• add `default` instead of a value to reset it\n"
    "• several `/set` lines in one message run as a batch"
)


def _render_overview():
    lines = ["⚙️ **SETTINGS**\n"]
    for group, specs in settable_groups().items():
        lines.append(f"**{group}**")
        for s in specs:
            lines.append(f"• {s.label} (`{s.aliases[0]}`): `{_fmt(s, ALERT_STATE.get(s.key))}`")
        lines.append("")
    lines += _strategies_section()
    lines += ["", _HOW_TO]
    return fit_lines(lines, note="\n... *(truncated)*"), _strategies_keyboard()


def _render_index():
    lines = _strategies_section() + ["", "Open one: `/set <strategy>` or tap a button."]
    return "\n".join(lines), _strategies_keyboard()


# ---------------------------------------------------------------- one strategy (paged, with toggles)

def _param_block(skey, prm):
    cur = _current(skey, prm)
    changed = cur != prm.default
    lines = [f"• `{prm.key}` = `{_val(cur)}`{' ✏️' if changed else ''}{' 🔁' if prm.sweep else ''}"]
    info = []
    if prm.help:
        info.append(md_safe(prm.help))
    if _hint(prm.parse):
        info.append(md_safe(_hint(prm.parse)))
    if changed:
        info.append(f"default {md_safe(_val(prm.default))}")
    if info:
        lines.append("   ↳ " + " · ".join(info))
    return lines


def _strategy_pages(skey):
    """[[(param_index, block_lines), ...], ...] — whole parameters per page, never split mid-block."""
    pages, cur, used = [], [], 0
    for idx, prm in enumerate(STRATEGIES[skey].params):
        block = _param_block(skey, prm)
        size = sum(len(l) + 1 for l in block)
        if cur and used + size > _PAGE_BUDGET:
            pages.append(cur)
            cur, used = [], 0
        cur.append((idx, block))
        used += size
    if cur or not pages:
        pages.append(cur)
    return pages


def _render_strategy(skey, page=0):
    strat = STRATEGIES[skey]
    pages = _strategy_pages(skey)
    page = max(0, min(page, len(pages) - 1))
    state = "🟢 running now" if skey in _running_keys() else "⚪ not scheduled / active"

    lines = [f"🧩 `{skey}` — {md_safe(strat.label)}",
             f"{state} · `{strat.summary(get_params(skey))}`", ""]
    if not strat.params:
        lines.append("_(no parameters)_")
    for _idx, block in pages[page]:
        lines += block

    example = ""
    if strat.params:
        p0 = strat.params[0]
        example = f"\nExample: `/set {skey}.{p0.key} {_val(_current(skey, p0))}`"
    lines += [
        "",
        "✏️ changed from default · 🔁 sweepable in `/optimize`",
        f"Change: `/set {skey}.<param> <value>` · reset: `/set {skey}.<param> default`{example}",
    ]
    if len(pages) > 1:
        lines.append(f"📄 page `{page + 1}/{len(pages)}`")

    rows, row = [], []
    for idx, _block in pages[page]:
        prm = strat.params[idx]
        if isinstance(prm.default, bool):
            on = bool(_current(skey, prm))
            row.append(InlineKeyboardButton(f"{'✅' if on else '⬜'} {prm.key}",
                                            callback_data=f"spt:{skey}:{idx}:{page}"))
            if len(row) == 2:
                rows.append(row)
                row = []
    if row:
        rows.append(row)
    if len(pages) > 1:
        rows.append([
            InlineKeyboardButton("◀ Prev" if page > 0 else "·", callback_data=f"sp:{skey}:{page - 1}" if page > 0 else "sp:"),
            InlineKeyboardButton(f"{page + 1}/{len(pages)}", callback_data=f"sp:{skey}:{page}"),
            InlineKeyboardButton("Next ▶" if page + 1 < len(pages) else "·",
                                 callback_data=f"sp:{skey}:{page + 1}" if page + 1 < len(pages) else "sp:"),
        ])
    rows.append([InlineKeyboardButton("« All settings", callback_data="sp:")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- detail cards

def _core_detail(spec):
    alias = spec.aliases[0]
    lines = [f"⚙️ **{spec.label}** (`{alias}`)",
             f"• Current: `{_fmt(spec, ALERT_STATE.get(spec.key))}` · default `{_fmt(spec, spec.default)}`"]
    if _hint(spec.parse):
        lines.append(f"• Accepts: {md_safe(_hint(spec.parse))}")
    if len(spec.aliases) > 1:
        lines.append("• Also: " + ", ".join(f"`{a}`" for a in spec.aliases[1:]))
    lines.append(f"Change: `/set {alias} <value>` · reset: `/set {alias} default`")
    return "\n".join(lines)


def _param_detail(skey, prm):
    cur = _current(skey, prm)
    lines = [f"🧩 `{skey}.{prm.key}`"]
    if prm.help:
        lines.append(md_safe(prm.help))
    lines.append(f"• Current: `{_val(cur)}` · default `{_val(prm.default)}`")
    if _hint(prm.parse):
        lines.append(f"• Accepts: {md_safe(_hint(prm.parse))}")
    if prm.aliases:
        lines.append("• Aliases: " + ", ".join(f"`{a}`" for a in prm.aliases))
    if prm.sweep:
        lines.append("• 🔁 `/optimize` tries: " + ", ".join(f"`{_val(v)}`" for v in prm.sweep))
    example = _val(not cur) if isinstance(cur, bool) else _val(cur)
    lines.append(f"Change: `/set {skey}.{prm.key} {example}` · reset: `/set {skey}.{prm.key} default`")
    return "\n".join(lines)


def _pick_hit(hits):
    """Disambiguates a bare alias: the active strategy's param wins when it's the only one."""
    if len(hits) > 1:
        active = [h for h in hits if h[0] == ALERT_STATE.get("active_strategy")]
        hits = active if len(active) == 1 else hits
    return hits


# ---------------------------------------------------------------- strategy params

async def _set_strategy_param(update, key, val_str, reset=False):
    """`/set <strategy>.<param> <value|default>` (or a bare alias when unambiguous / the active strategy's)."""
    hits = _pick_hit(resolve_param(key))
    if not hits:
        await _unknown(update, key)
        return
    if len(hits) > 1:
        opts = ", ".join(f"`{s}.{prm.key}`" for s, prm in hits)
        await update.message.reply_text(f"⚠️ `{key}` matches several strategies — use one of: {opts}",
                                        parse_mode="Markdown")
        return
    skey, prm = hits[0]

    if reset:
        val = copy.deepcopy(prm.default)
    else:
        try:
            val = prm.parse(val_str)
        except ValueError as e:
            hint = f"\nAccepts: {md_safe(_hint(prm.parse))}" if _hint(prm.parse) else ""
            await update.message.reply_text(f"❌ Invalid value for `{skey}.{prm.key}`: {md_safe(e)}.{hint}",
                                            parse_mode="Markdown")
            return

    params = ALERT_STATE.setdefault("strategy_params", {}).setdefault(skey, {})
    old = params.get(prm.key, prm.default)
    if old == val:
        await update.message.reply_text(f"ℹ️ `{skey}.{prm.key}` is already `{_val(val)}`.", parse_mode="Markdown")
        return
    if not STRATEGIES[skey].valid_params(Params({**params, prm.key: val})):
        await update.message.reply_text(
            f"❌ `{prm.key}={_val(val)}` conflicts with this strategy's other settings "
            "(e.g. buy RSI must stay below sell RSI, TP2 above TP1). Adjust the other value first.\n"
            f"Overview: `/set {skey}`", parse_mode="Markdown")
        return

    params[prm.key] = val
    save_settings()
    await update.message.reply_text(
        f"✅ **{'Reset' if reset else 'Updated'}** `{skey}.{prm.key}`: `{_val(old)}` ➡️ `{_val(val)}`\n"
        f"Takes effect on the next scan.{_not_running_note(skey)}\n"
        f"↩️ Undo: `/set {skey}.{prm.key} {_val(old)}`",
        parse_mode="Markdown")


# ---------------------------------------------------------------- /set

@command("set", "View/Adjust Dynamic Parameters", icon="🔧", group="Strategy & Parameters",
         usage="/set [<key>|<strategy>[.<param>]] [value|default]", order=3)
async def set_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Core settings (config.SCHEMA) and strategy parameters (strategy_params)."""
    args = context.args or []

    if not args:
        text, kb = _render_overview()
        await reply_md(update.message, text, reply_markup=kb)
        return

    first = args[0].lower().strip()

    # ---- one token: show something
    if len(args) == 1:
        if first in ("strategies", "params"):
            text, kb = _render_index()
            await reply_md(update.message, text, reply_markup=kb)
            return
        spec = find_setting(first)
        if spec:
            await reply_md(update.message, _core_detail(spec))
            return
        if first in STRATEGIES:
            text, kb = _render_strategy(first)
            await reply_md(update.message, text, reply_markup=kb)
            return
        hits = _pick_hit(resolve_param(first))
        if len(hits) == 1:
            await reply_md(update.message, _param_detail(*hits[0]))
            return
        if len(hits) > 1:
            opts = ", ".join(f"`{s}.{prm.key}`" for s, prm in hits)
            await reply_md(update.message, f"⚠️ `{first}` matches several strategies — use one of: {opts}")
            return
        await _unknown(update, first)
        return

    # ---- key + value: change it
    val_str = " ".join(args[1:]).strip()
    reset = val_str.lower() in _RESET_WORDS

    spec = find_setting(first)
    if spec is None:
        await _set_strategy_param(update, first, val_str, reset)
        return

    if reset:
        val = copy.deepcopy(spec.default)
    else:
        try:
            val = spec.parse(val_str)
        except ValueError as e:
            hint = f"\nAccepts: {md_safe(_hint(spec.parse))}" if _hint(spec.parse) else ""
            await update.message.reply_text(f"❌ Invalid value for `{first}`: {md_safe(e)}.{hint}",
                                            parse_mode="Markdown")
            return

    if spec.key == "strategy_schedule":
        unknown = [k for k, _, _ in parse_schedule(val) if k not in STRATEGIES]
        if unknown:
            await update.message.reply_text(
                f"❌ Unknown strategy `{', '.join(unknown)}`. Installed: `{'`, `'.join(STRATEGIES) or 'none'}`.",
                parse_mode="Markdown")
            return

    old_val = ALERT_STATE.get(spec.key)
    if old_val == val:
        await update.message.reply_text(f"ℹ️ **{spec.label}** is already `{_fmt(spec, val)}`.", parse_mode="Markdown")
        return
    ALERT_STATE[spec.key] = val
    save_settings()
    await update.message.reply_text(
        f"✅ **{'Reset' if reset else 'Setting Updated'}**\n\n**{spec.label}**:\n"
        f"`{_fmt(spec, old_val)}` ➡️ `{_fmt(spec, val)}`\n"
        f"↩️ Undo: `/set {spec.aliases[0]} {_val(old_val)}`",
        parse_mode="Markdown"
    )


# ---------------------------------------------------------------- /set buttons

@callback("sp:", prefix=True)
async def settings_nav(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """sp:  -> overview · sp:<strategy>:<page> -> a strategy page."""
    query = update.callback_query
    parts = (query.data or "").split(":")
    skey = parts[1] if len(parts) > 1 else ""
    if skey in STRATEGIES:
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = _render_strategy(skey, page)
    else:
        text, kb = _render_overview()
    await edit_md(query, text, kb)


@callback("spt:", prefix=True, answers=False)      # answers the query itself (toast with the new value)
async def settings_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """spt:<strategy>:<param index>:<page> -> flips a boolean parameter."""
    query = update.callback_query
    try:
        _, skey, idx, page = (query.data or "").split(":")
        prm = STRATEGIES[skey].params[int(idx)]
        page = int(page)
    except (ValueError, KeyError, IndexError):
        await query.answer("Unknown setting")
        return

    params = ALERT_STATE.setdefault("strategy_params", {}).setdefault(skey, {})
    new = not bool(params.get(prm.key, prm.default))
    if not STRATEGIES[skey].valid_params(Params({**params, prm.key: new})):
        await query.answer("Conflicts with this strategy's other settings", show_alert=True)
        return
    params[prm.key] = new
    save_settings()
    await query.answer(f"{prm.key}: {'ON' if new else 'OFF'}")
    text, kb = _render_strategy(skey, page)
    await edit_md(query, text, kb)


# ---------------------------------------------------------------- selections & toggles

@command("timeframe", "Change Analysis Timeframe Mode", icon="🕒", group="Strategy & Parameters", usage="/timeframe <mode>", order=2)
async def set_timeframe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or args[0].lower() not in TIMEFRAME_PRESETS:
        preset_lines = "\n".join(f"• `{k}` → {v['label']}" for k, v in TIMEFRAME_PRESETS.items())
        await update.message.reply_text(f"⚠️ **Usage:** `/timeframe <mode>`\n\n{preset_lines}", parse_mode="Markdown")
        return
    mode = args[0].lower()
    apply_timeframe_mode(mode)
    reset_runtime()
    save_settings()
    await update.message.reply_text(f"✅ Timeframe set to `{mode.upper()}` ({TIMEFRAME_PRESETS[mode]['label']})", parse_mode="Markdown")


@command("strategy", "Switch Active Trading Strategy", icon="⚙️", group="Strategy & Parameters", usage="/strategy [key|none]", order=1)
async def set_strategy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    current = ALERT_STATE.get("active_strategy", "none")

    if not STRATEGY_PRESETS:
        await update.message.reply_text(
            "⚙️ **No strategies installed.**\n\n"
            "The scanner still runs analysis, but no signals are generated. "
            "Add a package to `strategies/` and restart the bot.",
            parse_mode="Markdown"
        )
        return

    choice = args[0].lower() if args else None
    if choice == "none":
        ALERT_STATE["active_strategy"] = "none"
        reset_runtime()
        save_settings()
        await update.message.reply_text("⏹️ **Strategy disabled** — scanning continues, no signals will fire.", parse_mode="Markdown")
        return

    if choice not in STRATEGY_PRESETS:
        lines = "\n".join(f"• `{k}` — {v}" for k, v in STRATEGY_PRESETS.items())
        await update.message.reply_text(
            f"⚙️ **ACTIVE STRATEGY:** `{current.upper()}`\n\n"
            f"**Available:**\n{lines}\n\n"
            f"**Usage:** `/strategy <key>` · `/strategy none` · params: `/set <strategy>`",
            parse_mode="Markdown"
        )
        return

    ALERT_STATE["active_strategy"] = choice
    reset_runtime()
    save_settings()
    sched = ALERT_STATE.get("strategy_schedule", "off")
    note = f"\n⚠️ A schedule is active (`{sched}`), so this only takes effect when it is `off`." if sched != "off" else ""
    await update.message.reply_text(
        f"✅ Active strategy updated to `{choice.upper()}`\n📝 `{STRATEGY_PRESETS[choice]}`{note}\n"
        f"🔧 Its parameters: `/set {choice}`",
        parse_mode="Markdown"
    )


@command("filters", "Per-Strategy Hard Gates (structure/volume)", icon="🎛️", group="Strategy & Parameters",
         usage="/filters [strategy] [structure|volume] [on|off]", order=4)
async def filters_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = [a.lower() for a in (context.args or [])]

    if not args:
        lines = ["🎛️ **HARD GATES (per strategy)**\n"]
        lines += [f"• `{key}` — {gates_summary(get_params(key))}" for key in STRATEGIES] or ["_No strategies installed._"]
        lines.append(
            "\n**Usage:** `/filters <strategy> structure|volume on|off`\n"
            "Same as `/set <strategy>.require_structure|require_volume on|off`.\n"
            "*The ATR/volume thresholds stay global (`atr_multiplier`, `volume_multiplier` in settings.json).*")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        return

    if len(args) == 3 and args[0] in STRATEGIES and args[1] in _GATES and args[2] in ("on", "off"):
        skey, pkey = args[0], _GATES[args[1]]
        if not any(prm.key == pkey for prm in STRATEGIES[skey].params):
            await update.message.reply_text(f"❌ `{skey}` has no {args[1]} gate.", parse_mode="Markdown")
            return
        ALERT_STATE.setdefault("strategy_params", {}).setdefault(skey, {})[pkey] = (args[2] == "on")
        save_settings()
        await update.message.reply_text(f"✅ `{skey}` {args[1]} gate **{args[2].upper()}**", parse_mode="Markdown")
        return

    await update.message.reply_text("⚠️ Invalid format. Send `/filters` alone to see usage.", parse_mode="Markdown")


@command("watchlist", "Adjust Early Watchlist Pings", icon="👀", group="Strategy & Parameters", usage="/watchlist on|off", order=5)
async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await update.message.reply_text(
            "👀 **WATCHLIST SETTINGS**\n\n"
            f"• **Status:** {'ON ✅' if ALERT_STATE['setup_forming_enabled'] else 'OFF ❌'}\n"
            "• **Trigger distance:** set per strategy — `/set <strategy>.watch_margin <val>`\n"
            "**Usage:** `/watchlist on|off`",
            parse_mode="Markdown"
        )
        return
    sub = args[0].lower()
    if sub == "on":
        ALERT_STATE["setup_forming_enabled"] = True
    elif sub == "off":
        ALERT_STATE["setup_forming_enabled"] = False
    else:
        await update.message.reply_text("⚠️ Unknown option. Use `on` or `off`.", parse_mode="Markdown")
        return
    save_settings()
    await update.message.reply_text("✅ Watchlist setting updated.", parse_mode="Markdown")