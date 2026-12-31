import asyncio
from datetime import datetime, timezone, timedelta

from config import ALERT_STATE, BOT_START_TIME
from strategies import active_strategies, sizing_summary
from utils.schedule import parse_schedule, window_state
from core.db import get_sl_cooldown_remaining_s
from core.mt5 import check_mt5_alive, get_gold_symbol, get_tick
from core.execution import list_managed_positions
from core.guards import active_blocks
from core.guards.spread import pips_of_spread
from core.news_engine import fetch_economic_events
from bot.messaging import md_safe


def format_uptime(delta: timedelta) -> str:
    minutes = int(delta.total_seconds()) // 60
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return f"{days}d {hours}h" if days else f"{hours}h {minutes}m"


def _schedule_lines():
    try:
        entries = parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))
    except ValueError:
        return []
    now = datetime.now(timezone.utc)
    lines = []
    for key, start, end in entries:
        is_open, hours = window_state(now.hour + now.minute / 60.0, start, end)
        m = round(hours * 60)
        lines.append(f"{'🟢' if is_open else '⚪'} `{key}` {'closes' if is_open else 'opens'} in "
                     f"`{m // 60}h{m % 60:02d}m`")
    return lines


async def build_status_snapshot() -> str:
    mt5_ok = await asyncio.to_thread(check_mt5_alive)
    ALERT_STATE["mt5_connected"] = mt5_ok
    spread, open_n = "n/a", 0
    if mt5_ok:
        symbol = await asyncio.to_thread(get_gold_symbol)
        tick = await asyncio.to_thread(get_tick, symbol) if symbol else None
        if tick:
            spread = f"{pips_of_spread(tick)}/{ALERT_STATE['max_allowed_spread_pips']:g} pips"
        open_n = len(await asyncio.to_thread(list_managed_positions))

    mode = "off"
    if ALERT_STATE.get("auto_trade_enabled"):
        mode = "dry-run" if ALERT_STATE.get("trade_dry_run", True) else "LIVE"
    active = active_strategies()
    lines = [
        f"🩺 **Status** · up `{format_uptime(datetime.now(timezone.utc) - BOT_START_TIME)}`",
        f"MT5 {'🟢' if mt5_ok else '🔴'} · Scanner {'🟢' if ALERT_STATE['scanner_enabled'] else '🔴'} · "
        f"Trading `{mode}`",
        f"Open `{open_n}` · Spread `{spread}`",
        f"Sizing `{sizing_summary(active[0].key if active else None)}` · TF `{ALERT_STATE['timeframe_mode']}`",
    ]
    last = ALERT_STATE["last_heartbeat_at"]
    lines.append(f"Heartbeat `{'on' if ALERT_STATE['heartbeat_enabled'] else 'off'}` · last "
                 f"`{last.astimezone().strftime('%H:%M') if last else 'never'}`")
    schedule = _schedule_lines()
    lines += schedule or [f"Strategy `{active[0].key if active else 'none'}`"]

    blocks = [f"🔒 {md_safe(n)}: {md_safe(r)}" for n, r in active_blocks().items()]
    cooldown = await asyncio.to_thread(get_sl_cooldown_remaining_s)
    if cooldown > 0:
        blocks.append(f"⏸️ SL cooldown: {cooldown / 60:.0f}m left")
    if await fetch_economic_events(impact_level="all") is None:
        blocks.append("⚠️ News calendar unavailable (not blocking)")
    return "\n".join(lines + blocks)
