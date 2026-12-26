# bot/commands/optimize.py

import time
import json
import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE, TIMEFRAME_PRESETS, save_settings, apply_timeframe_mode
from bot.registry import command
from bot.messaging import fit_lines, reply_md
from strategies import (STRATEGIES, STRATEGY_PRESETS, get_params, plan_sweep, reset_runtime, gates_summary,
                        get_runtime, default_strategy_key, Params)
from utils.schedule import parse_windows, parse_schedule, window_label
from core.db import (
    get_sweep_run, get_latest_sweep_run, get_sweep_results,
    count_sweep_runs, get_sweep_history, get_sweep_history_ranked,
    log_sweep_run,
)
from core.mt5 import get_gold_symbol
from core.backtester import run_backtest_sweep, resolve_windows, MIN_SWEEP_SAMPLE, MAX_SWEEP_COMBOS, MAX_BACKTEST_DAYS

# Shared by /optimize view and /optimize history. "column" feeds the DB query
# (history) or the dict key (view, sorted in Python); "reverse"/"sql_dir" both
# encode the same direction in each engine's own vocabulary. dd sorts ascending
# (lower drawdown is better) — everything else sorts descending.
SORT_FIELDS = {
    "netr":     {"column": "net_r",          "sql_dir": "DESC", "reverse": True,  "label": "Net R"},
    "trades":   {"column": "total_trades",   "sql_dir": "DESC", "reverse": True,  "label": "# Trades"},
    "avgr":     {"column": "avg_r",          "sql_dir": "DESC", "reverse": True,  "label": "Avg R"},
    "dd":       {"column": "max_drawdown_r", "sql_dir": "ASC",  "reverse": False, "label": "Max Drawdown"},
    "winrate":  {"column": "win_rate",       "sql_dir": "DESC", "reverse": True,  "label": "Win Rate"},
    "strategy": {"column": "strategy",       "sql_dir": "ASC",  "reverse": False, "label": "Strategy"},
}

RANK_FLAGS = ("calmar", "avgr")

_USAGE = (
    "**Usage:** `/optimize [days] [scalp|intraday|swing] [axes...] [strategy=<key>] [strategies] [window=7-10] [calmar|avgr]`\n"
    "• Axes are the active strategy's own sweepable params (🔁 in `/set strategies`), up to 3.\n"
    "• `strategies` sweeps every installed strategy at once.\n"
    "• `window=7-10|10-13|13-17` (or `window=sessions` / `blocks4`) sweeps the entry window as an axis; "
    "add `none` to sweep ONLY windows.\n\n"
    "**Other subcommands:**\n"
    "• `/optimize history [n]` — past sweeps for this chat\n"
    "• `/optimize apply <rank>` · `/optimize apply <run_id> <rank>` — promote a result"
)


# Shortcuts for `window=<preset>`: candidate windows (UTC hours) to sweep.
WINDOW_PRESETS = {
    "sessions": ["0-7", "7-13", "13-17", "17-21"],
    "blocks4":  ["0-4", "4-8", "8-12", "12-16", "16-20", "20-24"],
    "gold":     ["0-7", "7-12", "12-16", "16-21", "7-16", "12-21"],   # asia / london / ny-open / ny-late + two wide combos
    "all":      ["0-7", "7-13", "13-17", "17-21", "0-4", "4-8", "8-12", "12-16", "16-20", "20-24", "7-12", "16-21", "7-16", "12-21"],
}


def _parse_window_arg(arg):
    """'7-10|13-16,18-20|all' or a preset name -> list of candidate window strings (deduped, order kept).
    Raises ValueError on a bad candidate. One candidate = a plain override, 2+ = a swept axis."""
    raw = WINDOW_PRESETS.get(arg.lower()) or [c for c in arg.split("|") if c.strip()]
    if not raw:
        raise ValueError("empty window list")
    out = []
    for cand in raw:
        cand = cand.strip().lower()
        parse_windows(cand)                       # raises ValueError
        if cand not in out:
            out.append(cand)
    return out


def _run_axes(run):
    """Axis names of a saved run (legacy rows fall back to their old swept_* flags)."""
    raw = run.get("axes_json")
    if raw:
        try:
            return list(json.loads(raw))
        except ValueError:
            pass
    legacy = (("swept_strategies", "strategies"), ("swept_rrr", "min_rrr"), ("swept_score", "min_score"),
              ("swept_sl", "sl_mult"), ("swept_rsi", "rsi_buy"), ("swept_rsi", "rsi_sell"))
    return [name for flag, name in legacy if run.get(flag)] or ["min_rrr", "min_score"]

def _resolve_sort_key(token):
    """Returns the canonical SORT_FIELDS key for a token, or None if it's not a sort keyword."""
    return token if token in SORT_FIELDS else None


def _format_sweep_rows(rows, min_sample, rank_mode, axes):
    """Shared renderer for a sweep's top rows — used by the just-finished run and by /optimize view.
    Shows the STORED rank (the one /optimize apply uses), even when the rows were re-sorted for display."""
    def sample_size(g):
        return (g.get("wins") or 0) + (g.get("losses") or 0)

    def describe(g):
        parts = []
        if "strategies" in axes and g.get("strategy"):
            parts.append(f"`{g['strategy'].replace('_', ' ').title()}`")
        if "window" in axes and g.get("window_text"):
            parts.append(f"`window={g['window_text']}`")
        params = g.get("params") or {}
        for k in axes:
            if k not in ("strategies", "window") and k in params:
                parts.append(f"`{k}={params[k]}`")
        return " ".join(parts) if parts else "(single combination)"

    lines = []
    for i, g in enumerate(rows, 1):
        rank = g.get("rank") or i
        thin_flag = " ⚠️*low sample*" if sample_size(g) < min_sample else ""
        calmar_str = f" | Calmar `{round(g['calmar'], 2)}`" if rank_mode == "calmar" and g.get("calmar") is not None else ""
        lines.append(
            f"`{rank}.` {describe(g)}{thin_flag}\n"
            f"    → Net `{g['net_r']}R` | WR `{g['win_rate']}%` "
            f"({g['wins']}W/{g['losses']}L) | Avg `{g['avg_r']}R` | DD `{g['max_drawdown_r']}R`{calmar_str}"
        )
    return lines


async def _reply_chunked(message, lines, budget=3800):
    """Sends `lines` as as many messages as needed, splitting only BETWEEN lines (a result row is one line
    here, so no row is ever cut in half and no Markdown span is broken)."""
    chunks, cur, used = [], [], 0
    for line in lines:
        if cur and used + len(line) + 1 > budget:
            chunks.append("\n".join(cur))
            cur, used = [], 0
        cur.append(line)
        used += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    for chunk in chunks:
        await reply_md(message, chunk)


# ---------------------------------------------------------------- /optimize view

async def _optimize_view(update: Update, args, chat_id):
    if len(args) < 2 or not args[1].isdigit():
        await update.effective_message.reply_text(
            "⚠️ **Usage:** `/optimize view <run_id> [sort]`\n\n"
            f"**Sort keys:** `{'`, `'.join(SORT_FIELDS)}` (default: however the sweep itself ranked)\n"
            "See `/optimize history` for run ids.",
            parse_mode="Markdown"
        )
        return

    run_id = int(args[1])
    sort_key = None
    if len(args) >= 3:
        sort_key = _resolve_sort_key(args[2].lower())
        if sort_key is None:
            await update.effective_message.reply_text(
                f"❌ Unknown sort key `{args[2]}`. Valid: `{'`, `'.join(SORT_FIELDS)}`.",
                parse_mode="Markdown"
            )
            return

    run = get_sweep_run(run_id)
    if not run or run["chat_id"] != chat_id:
        await update.effective_message.reply_text(
            f"❌ No sweep run `#{run_id}` found for this chat.", parse_mode="Markdown"
        )
        return

    rows = get_sweep_results(run_id)
    if not rows:
        await update.effective_message.reply_text(
            f"❌ Sweep `#{run_id}` has no saved results.", parse_mode="Markdown"
        )
        return

    if sort_key:
        spec = SORT_FIELDS[sort_key]
        col = spec["column"]
        present = [r for r in rows if r.get(col) is not None]
        missing = [r for r in rows if r.get(col) is None]
        rows = sorted(present, key=lambda r: r[col], reverse=spec["reverse"]) + missing
        rank_label = spec["label"]
    else:
        rank_label = "Net R ÷ Max Drawdown (risk-adjusted)" if run["rank_mode"] == "calmar" \
            else "Avg R per Trade" if run["rank_mode"] == "avgr" else "Net R"

    axes = _run_axes(run)

    lines = [
        f"🧪 **SWEEP `#{run_id}`** — `{run['timeframe_mode'].upper()}` "
        f"({run['days']}d | ⚡ `{run['elapsed_seconds']}s` | {run['created_at']}) "
        f"— `{len(rows)}` saved result(s)\n",
        f"🏆 **Results (by {rank_label}):**",
    ]

    if run.get("window_text"):
        shown = "swept — see each result" if run["window_text"] == "swept" else run["window_text"]
        lines.insert(1, f"🕒 **Entry window (UTC):** `{shown}`")

    lines.extend(_format_sweep_rows(rows, run["min_sample"], run["rank_mode"], axes))
    lines.append(f"\n💡 `/optimize apply {run_id} <rank>` to promote one of these.")
    if not sort_key:
        lines.append(f"*(add a sort key to reorder: `{'`, `'.join(SORT_FIELDS)}` — e.g.* `/optimize view {run_id} avgr`*)*")

    await _reply_chunked(update.effective_message, lines)


# ---------------------------------------------------------------- /optimize history

async def _optimize_history(update: Update, args, chat_id):
    PAGE_SIZE = 10
    sub_args = [a.lower() for a in args[1:]]

    sort_key = None
    filtered = []
    for a in sub_args:
        resolved = _resolve_sort_key(a) if sort_key is None else None
        if resolved:
            sort_key = resolved
        else:
            filtered.append(a)

    show_all = bool(filtered) and filtered[0] == "all"
    page = 1
    if not show_all and filtered and filtered[0].isdigit():
        page = max(1, int(filtered[0]))

    total = count_sweep_runs(chat_id)
    if total == 0:
        await update.effective_message.reply_text(
            "📭 No sweep history yet. Run `/optimize` to create one.", parse_mode="Markdown"
        )
        return

    limit = total if show_all else PAGE_SIZE
    offset = 0 if show_all else (page - 1) * PAGE_SIZE

    if sort_key:
        spec = SORT_FIELDS[sort_key]
        runs = get_sweep_history_ranked(chat_id, sort_column=spec["column"], sort_dir=spec["sql_dir"],
                                         limit=limit, offset=offset)
    else:
        runs = get_sweep_history(chat_id, limit=limit, offset=offset)

    if not runs:
        last_page = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        await update.effective_message.reply_text(
            f"📭 No sweeps on page `{page}` — there are `{total}` total "
            f"(`{last_page}` page(s) of `{PAGE_SIZE}`). Try `/optimize history 1`.",
            parse_mode="Markdown"
        )
        return

    sort_label = f" — sorted by {SORT_FIELDS[sort_key]['label']}" if sort_key else ""
    header = f"🗂️ **SWEEP HISTORY**{sort_label} — `{total}` total"
    if not show_all:
        last_page = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        header += f" (page `{page}`/`{last_page}`)"
    lines = [header + "\n"]

    for run in runs:
        axes_str = "+".join(_run_axes(run))

        if sort_key:
            top_strategy = run.get("top_strategy") or "?"
            strat_label = top_strategy.replace("_", " ").title()
            top_str = (
                f"`{strat_label}` — Net `{run['top_net_r']}R` | Trades `{run['top_trades']}` | "
                f"Avg `{run['top_avg_r']}R` | WR `{run['top_win_rate']}%` | DD `{run['top_dd']}R`"
            )
            thin_flag = " ⚠️*low sample*" if (run["top_wins"] + run["top_losses"]) < run["min_sample"] else ""
        else:
            top = get_sweep_results(run["id"], limit=1)
            if top:
                strat_label = (top[0].get("strategy") or "?").replace("_", " ").title()
                top_str = f"`{strat_label}` — Net `{top[0]['net_r']}R`"
            else:
                top_str = "n/a"
            thin_flag = ""

        lines.append(
            f"`#{run['id']}` {run['created_at']} — `{run['timeframe_mode']}` {run['days']}d "
            f"`{axes_str}` rank=`{run['rank_mode']}`{thin_flag} — top: {top_str}\n"
            f"    → `/optimize view {run['id']}` · `/optimize apply {run['id']} 1`"
        )

    if not show_all:
        nav_prefix = f"history {sort_key}" if sort_key else "history"
        nav = []
        if page > 1:
            nav.append(f"`/optimize {nav_prefix} {page - 1}` ◀️ newer")
        if offset + len(runs) < total:
            nav.append(f"▶️ older `/optimize {nav_prefix} {page + 1}`")
        if nav:
            lines.append("\n" + " · ".join(nav))
        lines.append(f"*(or* `/optimize {nav_prefix} all` *to list every sweep in one message)*")
        if not sort_key:
            lines.append(f"*(add a sort key to reorder: `{'`, `'.join(SORT_FIELDS)}` — e.g.* `/optimize history netr`*)*")

    text = fit_lines(lines, note=(f"\n... *(truncated — {total} total sweeps; use* "
                                  f"`/optimize history <page>` *to page through)*"))
    await update.effective_message.reply_text(text, parse_mode="Markdown")


# ---------------------------------------------------------------- /optimize apply

def _fmt_ws(ws):
    return ",".join(window_label(w) for w in ws) or "24h"


def _schedule_with_window(skey, window_text):
    """Current schedule with `skey`'s entries replaced by `window_text` (keeps priority order).
    'all' -> skey:0-24. If skey wasn't in the schedule it is appended."""
    entries = parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))
    new = [(skey, a, b) for a, b in parse_windows(window_text)] or [(skey, 0.0, 24.0)]
    out, placed = [], False
    for k, a, b in entries:
        if k == skey:
            if not placed:
                out += new
                placed = True
            continue
        out.append((k, a, b))
    if not placed:
        out += new
    return " ".join(f"{k}:{a:g}-{b:g}" for k, a, b in out)


async def _optimize_apply(update: Update, args, chat_id):
    apply_args = args[1:]
    if not apply_args or not all(a.isdigit() for a in apply_args) or len(apply_args) > 2:
        await update.effective_message.reply_text(
            "⚠️ **Usage:** `/optimize apply <rank>` (from your most recent sweep)\n"
            "or `/optimize apply <run_id> <rank>` (from a past sweep — see `/optimize history`).",
            parse_mode="Markdown"
        )
        return

    if len(apply_args) == 2:
        run_id, rank = int(apply_args[0]), int(apply_args[1])
        run = get_sweep_run(run_id)
        if not run or run["chat_id"] != chat_id:
            await update.effective_message.reply_text(
                f"❌ No sweep run `#{run_id}` found for this chat.", parse_mode="Markdown")
            return
    else:
        rank = int(apply_args[0])
        run = get_latest_sweep_run(chat_id)
        if not run:
            await update.effective_message.reply_text(
                "❌ No sweep results saved for this chat yet. Run `/optimize` first.", parse_mode="Markdown")
            return
        run_id = run["id"]

    rows = get_sweep_results(run_id)
    if not rows or not (1 <= rank <= len(rows)):
        max_rank = len(rows) if rows else 0
        await update.effective_message.reply_text(
            f"❌ Rank must be between `1` and `{max_rank}` for sweep `#{run_id}`.", parse_mode="Markdown")
        return

    row = rows[rank - 1]
    skey = row["strategy"]
    strat = STRATEGIES.get(skey)
    if strat is None:
        await update.effective_message.reply_text(
            f"❌ Strategy `{skey}` is not installed anymore — nothing applied.", parse_mode="Markdown")
        return

    # Only the swept axes are written: every other param keeps its current (possibly retuned) value.
    run_axes = set(_run_axes(run))
    known = {prm.key for prm in strat.params}
    swept = (run_axes - {"strategies", "window"}) & known
    if not swept and "window" not in run_axes:
        swept = known                      # legacy rows without axis info
    store = ALERT_STATE.setdefault("strategy_params", {}).setdefault(skey, {})

    proposed = {k: v for k, v in (row.get("params") or {}).items() if k in swept}
    # The sweep validated these values against the settings of THAT day; re-check against today's.
    if not strat.valid_params(Params({**store, **proposed})):
        await update.effective_message.reply_text(
            f"❌ Result #{rank} conflicts with `{skey}`'s current settings (e.g. buy RSI must stay below sell RSI, "
            f"TP2 above TP1) — nothing applied. Adjust the other value first (`/set {skey}`).",
            parse_mode="Markdown")
        return

    changes = []
    for k, v in proposed.items():
        if store.get(k) != v:
            changes.append(f"• `{k}`: `{store.get(k)}` ➡️ `{v}`")
            store[k] = v

    scheduled = {k for k, _, _ in parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))}
    notes, strat_line, tf_note, tf_switched = [], "", "", False

    if (row.get("wins") or 0) + (row.get("losses") or 0) < (run.get("min_sample") or 0):
        notes.append(f"low sample ({(row.get('wins') or 0) + (row.get('losses') or 0)} closed trades, "
                     f"reliable starts at {run.get('min_sample')}) — treat this result as noise until validated.")

    # Swept entry window -> becomes this strategy's schedule window.
    win_txt = row.get("window_text") if "window" in run_axes else None
    if win_txt and (scheduled or win_txt != "all"):
        old_sched = ALERT_STATE.get("strategy_schedule", "off")
        new_sched = _schedule_with_window(skey, win_txt)
        if new_sched != old_sched:
            ALERT_STATE["strategy_schedule"] = new_sched
            changes.append(f"• `schedule`: `{old_sched}` ➡️ `{new_sched}`")
            if not scheduled:
                notes.append("the schedule was off — it now contains only this strategy, so no other strategy "
                             "will trade until you extend it with `/set schedule ...`.")
        scheduled = {k for k, _, _ in parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))}

    if scheduled:
        # The schedule decides who trades: leave active_strategy alone.
        if skey not in scheduled:
            notes.append(f"`{skey}` is not in your schedule, so it will not trade — add it with `/set schedule ...`.")
    else:
        old_strategy = ALERT_STATE.get("active_strategy")
        ALERT_STATE["active_strategy"] = skey
        strat_line = f"• **Strategy:** `{old_strategy}` ➡️ `{skey}`\n"

    sweep_mode, old_mode = run.get("timeframe_mode"), ALERT_STATE.get("timeframe_mode")
    if sweep_mode and sweep_mode != old_mode:
        if scheduled:
            notes.append(f"swept on `{sweep_mode}` but live is `{old_mode}` — not switching, because every scheduled "
                         f"strategy shares one timeframe. Use `/timeframe {sweep_mode}` if you want it.")
        elif apply_timeframe_mode(sweep_mode):
            tf_switched = True
            tf_note = f"\n• **Timeframe:** `{old_mode}` ➡️ `{sweep_mode}` *(matches the backtest this result came from)*"

    tested = run.get("window_text")
    if tested and tested not in ("schedule", "swept"):
        try:
            tested_ws = parse_windows(tested)
        except ValueError:
            tested_ws = None
        live_ws, _src = resolve_windows(skey)
        if tested_ws is not None and tested_ws != live_ws:
            notes.append(f"swept on window `{_fmt_ws(tested_ws)}` but live runs it on `{_fmt_ws(live_ws)}` — "
                         f"confirm with `/backtest 30 strategy={skey}`.")

    if tf_switched:
        reset_runtime()                  # the whole timeframe changed: every strategy starts clean
    else:
        get_runtime(skey).clear()        # only this strategy's params changed: leave the others' dedup alone
    save_settings()

    changes_txt = "\n".join(changes) if changes else "• _(parameters already at these values)_"
    notes_txt = "".join(f"\n⚠️ {n}" for n in notes)
    await update.effective_message.reply_text(
        f"✅ **Applied Sweep `#{run_id}` Result #{rank}** — `{skey}`\n\n"
        f"{strat_line}{changes_txt}{tf_note}\n"
        f"{notes_txt}\n\n"
        f"📊 *Backtested: Net `{row['net_r']}R` | WR `{row['win_rate']}%` "
        f"({row['wins']}W/{row['losses']}L) | DD `{row['max_drawdown_r']}R`*\n\n"
        "⚠️ *Live-armed execution now uses these parameters immediately — "
        "watch `/diagnose` or a few live signals before trusting size.*",
        parse_mode="Markdown"
    )


# ---------------------------------------------------------------- /optimize (run a sweep)

async def _optimize_run(update: Update, args, chat_id):
    if not STRATEGY_PRESETS:
        await update.message.reply_text(
            "📭 **No strategies installed** — nothing to optimize. Add a package to `strategies/` first.\n"
            "`/optimize history` and `/optimize view` still work for past sweeps.",
            parse_mode="Markdown"
        )
        return

    days, mode, rank_mode = 30, None, "net_r"
    sweep_all, only_key, axes, window_arg = False, None, [], None
    remaining = list(args)
    if remaining and remaining[0].isdigit():
        days = int(remaining.pop(0))
    for arg in remaining:
        a = arg.lower()
        if a == "strategies":
            sweep_all = True
        elif a in RANK_FLAGS:
            rank_mode = a
        elif a in TIMEFRAME_PRESETS:
            mode = a
        elif a.startswith("strategy="):
            only_key = a.split("=", 1)[1]
        elif a.startswith("window="):
            window_arg = a.split("=", 1)[1]
        else:
            axes.append(a)
    days = max(1, min(days, MAX_BACKTEST_DAYS))
    window_only = "none" in axes                      # `none` = sweep the windows only, no param axes
    axes = [a for a in axes if a != "none"]

    keys = list(STRATEGY_PRESETS) if sweep_all else [only_key or default_strategy_key()]
    if not sweep_all and keys[0] not in STRATEGY_PRESETS:
        await update.message.reply_text(
            "⚠️ **No active strategy.** Pick one with `/strategy`, pass `strategy=<key>`, "
            "or add the `strategies` flag.\n\n" + _USAGE, parse_mode="Markdown")
        return

    win_list = []                                     # 2+ candidates -> the window is a swept axis
    if window_arg is not None:
        try:
            cands = _parse_window_arg(window_arg)
        except ValueError as e:
            await update.message.reply_text(f"⚠️ Invalid window `{window_arg}` ({e}).\n\n{_USAGE}", parse_mode="Markdown")
            return
        if len(cands) > 1:
            win_list, window_arg = cands, None
        else:
            window_arg = cands[0]

    if window_only and not win_list:
        await update.message.reply_text(
            "⚠️ `none` only makes sense with a window sweep, e.g. `window=sessions none`.\n\n" + _USAGE,
            parse_mode="Markdown")
        return

    if window_only:
        plan, used_default, err = [(k, {}) for k in keys], False, None
    else:
        plan, used_default, err = plan_sweep(keys, axes, max_combos=MAX_SWEEP_COMBOS // max(1, len(win_list)))
    if err:
        await update.message.reply_text(f"⚠️ {err}\n\n{_USAGE}", parse_mode="Markdown")
        return

    symbol = await asyncio.to_thread(get_gold_symbol)
    if not symbol:
        await update.message.reply_text("❌ MT5 Gold symbol not found.")
        return

    label = mode or ALERT_STATE.get('timeframe_mode', 'scalp')
    shown_axes = axes + (["window"] if win_list else [])
    flag_str = "" if (used_default and not win_list) else f" `[{', '.join(shown_axes)}]`"
    rank_str = " · calmar" if rank_mode == "calmar" else ""
    progress_msg = await update.message.reply_text(
        f"⏳ Running optimization sweep — `{days}d` on `{label.upper()}`{flag_str}{rank_str}... `0%`",
        parse_mode="Markdown"
    )

    loop = asyncio.get_running_loop()
    last_edit_time = [0.0]
    last_pct = [-1]

    def progress_callback(pct):
        now = time.time()
        if pct != last_pct[0] and (now - last_edit_time[0] >= 1.5 or pct == 100):
            last_edit_time[0] = now
            last_pct[0] = pct

            async def _edit():
                try:
                    await progress_msg.edit_text(
                        f"⏳ Running optimization sweep — `{days}d` on `{label.upper()}`{flag_str}{rank_str}... `{pct}%`",
                        parse_mode="Markdown"
                    )
                except Exception:
                    pass
            asyncio.run_coroutine_threadsafe(_edit(), loop)

    start_time = time.perf_counter()
    try:
        result = await asyncio.to_thread(
            run_backtest_sweep, symbol, days, mode, plan=plan, progress_callback=progress_callback,
            window=window_arg, windows=win_list or None
        )
    except Exception as e:
        logging.exception("Optimization sweep crashed")
        await update.message.reply_text(f"❌ **Sweep crashed:** `{e}`", parse_mode="Markdown")
        return
    elapsed = round(time.perf_counter() - start_time, 1)

    if "error" in result:
        await update.message.reply_text(f"❌ **Sweep rejected:** {result['error']}", parse_mode="Markdown")
        return

    grid = result.get("grid", [])
    valid = [g for g in grid if "error" not in g]
    if not valid:
        first_error = grid[0].get("error", "No valid parameter combinations produced signals.") if grid else "No results returned."
        await update.message.reply_text(f"❌ **Sweep failed:** {first_error}", parse_mode="Markdown")
        return

    min_sample = result.get("min_sample", MIN_SWEEP_SAMPLE)
    run_axes = result.get("axes", [])

    def sample_size(g):
        return g.get("wins", 0) + g.get("losses", 0)

    def calmar_score(g):
        dd = g.get("max_drawdown_r", 0.0)
        return (g["net_r"] / dd) if dd > 0.01 else g["net_r"]

    if rank_mode == "calmar":
        sort_key = calmar_score
    elif rank_mode == "avgr":
        sort_key = lambda g: g["avg_r"]
    else:
        sort_key = lambda g: g["net_r"]

    reliable = sorted([g for g in valid if sample_size(g) >= min_sample], key=sort_key, reverse=True)
    thin = sorted([g for g in valid if sample_size(g) < min_sample], key=sort_key, reverse=True)
    saved_rows = reliable + thin                     # EVERY valid combo is saved and shown; thin ones rank last
    failed = len(grid) - len(valid)

    if win_list:
        sweep_window = "swept"         # each saved result carries its own window
    elif window_arg is not None:
        sweep_window = ",".join(window_label(w) for w in parse_windows(window_arg)) or "all"
    elif len(keys) == 1:
        sweep_window = ",".join(window_label(w) for w in resolve_windows(keys[0])[0]) or "all"
    else:
        sweep_window = "schedule"      # multi-strategy sweep: each strategy used its own schedule windows

    saved_rows = [{**g, "calmar": round(calmar_score(g), 4)} for g in saved_rows]
    run_id = log_sweep_run(
        chat_id=chat_id, symbol=symbol, timeframe_mode=label, days=days, rank_mode=rank_mode,
        axes=run_axes, min_sample=min_sample, elapsed_seconds=elapsed, rows=saved_rows,
        window_text=sweep_window,
    )

    run_tag = f" | 💾 `#{run_id}`" if run_id else " | ⚠️ *not saved (DB error)*"
    lines = [f"🧪 **OPTIMIZATION SWEEP — {label.upper()}** ({days}d | ⚡ `{elapsed}s`{run_tag})\n"]

    if len(keys) == 1:
        base_txt = f"`{keys[0]}` · `{STRATEGIES[keys[0]].summary(get_params(keys[0]))}`"
    else:
        base_txt = "each strategy at its saved settings"
    lines.append(f"📌 **Base settings:** {base_txt} *(swept params override these)*")
    gates_txt = gates_summary(get_params(keys[0])) if len(keys) == 1 else "per strategy"
    lines.append(f"⚙️ **Hard Gates:** {gates_txt}")
    if win_list:
        win_txt = "swept: " + " | ".join(f"`{w}`" for w in win_list)
    elif len(keys) == 1:
        ws, src = resolve_windows(keys[0], window_arg)
        win_txt = (f"`{', '.join(f'{a:g}-{b:g}' for a, b in ws)}` ({src})" if ws else "`24h (unrestricted)`")
    else:
        win_txt = f"`{window_arg}` (override)" if window_arg else "per strategy (schedule)"
    lines.append(f"🕒 **Entry window (UTC):** {win_txt}")
    lines.append(
        f"📏 `{len(reliable)}` reliable (≥ `{min_sample}` closed trades) · "
        f"`{len(thin)}` ⚠️ low-sample (ranked last)"
        + (f" · `{failed}` failed" if failed else "")
    )

    rank_label = ("Net R ÷ Max Drawdown (risk-adjusted)" if rank_mode == "calmar"
                  else "Avg R per Trade" if rank_mode == "avgr" else "Net R")
    lines.append(f"\n🏆 **All {len(saved_rows)} Results (by {rank_label}, reliable samples first):**")
    lines.extend(_format_sweep_rows(saved_rows, min_sample, rank_mode, run_axes))

    if run_id:
        lines.append(f"\n💡 `/optimize apply <rank>` to promote a result · `/optimize view {run_id}` or `/optimize history` to browse past sweeps.")
    lines.append(
        "\n⚠️ *Backtested on historical bars with synthetic spread. Sweeping multiple dimensions "
        "increases overfit risk — validate on out-of-sample data before live deployment.*"
    )

    await _reply_chunked(update.effective_message, lines)


# ---------------------------------------------------------------- dispatcher

@command("optimize", "Parameter Optimization Sweep", icon="⚡", group="Testing & Utility", usage="/optimize [days] [mode] [axes]", order=2, listed=False)
async def optimize_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    chat_id = update.effective_chat.id
    sub = args[0].lower() if args else None

    if sub == "view":
        await _optimize_view(update, args, chat_id)
    elif sub == "history":
        await _optimize_history(update, args, chat_id)
    elif sub == "apply":
        await _optimize_apply(update, args, chat_id)
    else:
        await _optimize_run(update, args, chat_id)