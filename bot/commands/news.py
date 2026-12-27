# bot/commands/news.py
import asyncio
from datetime import datetime, timedelta, time as dtime

from telegram import Update
from telegram.ext import ContextTypes

from bot.registry import command
from bot.messaging import reply_md, md_safe
from core.news_engine import fetch_economic_events, fetch_range, xauusd_tier

_IMPACTS = {"high": "🔴", "medium": "🟠", "low": "🟡", "holiday": "⚪", "all": ""}
_RELATIVE = {"yesterday": -1, "today": 0, "tomorrow": 1}
_WEEKDAYS = {name: i for i, names in enumerate((
    ("monday", "mon"), ("tuesday", "tue"), ("wednesday", "wed"), ("thursday", "thu"),
    ("friday", "fri"), ("saturday", "sat"), ("sunday", "sun"))) for name in names}
_USAGE = ("**Usage:** `/news [next] [day] [impact]`\n"
          "`/news` · `/news next` · `/news next friday` · `/news tomorrow` · `/news next all`")


@command("news", "XAUUSD Calendar (this + next week)", icon="🗓️", group="Market Analysis",
         usage="/news [next] [day] [impact]", order=3)
async def news_calendar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    today = datetime.now().astimezone().date()
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)      # weeks run Sunday-Saturday

    nxt, day, impact = False, None, None
    for tok in (a.lower() for a in context.args or []):
        if tok in ("next", "nextweek"):
            nxt = True
        elif tok in ("week", "thisweek"):
            continue
        elif tok in _IMPACTS and impact is None:
            impact = tok
        elif (tok in _RELATIVE or tok in _WEEKDAYS) and day is None:
            day = tok
        else:
            await reply_md(msg, _USAGE)
            return
    if nxt and day in _RELATIVE:
        await reply_md(msg, _USAGE)
        return

    if day in _RELATIVE:
        first = last = today + timedelta(days=_RELATIVE[day])
    elif day:
        first = last = week_start + timedelta(days=(_WEEKDAYS[day] + 1) % 7 + 7 * nxt)
    else:
        first = week_start + timedelta(days=7 * nxt)
        last = first + timedelta(days=6)
    impact = impact or ("all" if day else "high")

    if week_start <= first and last <= week_start + timedelta(days=6):
        source = "ForexFactory"
        events = await fetch_economic_events(impact_level="all", currency="USD")
    else:
        source = "TradingView (impact ratings can differ)"
        events = await asyncio.to_thread(
            fetch_range,
            datetime.combine(first, dtime.min).astimezone(),
            datetime.combine(last, dtime.max).astimezone(),
        )
    if events is None:
        await reply_md(msg, "📡 Calendar unavailable. Try again in a few minutes.")
        return

    rows = []
    for ev in events:
        try:
            dt = datetime.fromisoformat(ev.get("date", "").replace("Z", "+00:00")).astimezone()
        except (ValueError, TypeError):
            continue
        level = str(ev.get("impact", "")).lower()
        if first <= dt.date() <= last and impact in ("all", level):
            rows.append((dt, level, ev))
    rows.sort(key=lambda r: r[0])

    span = f"{first:%a %d %b}" if first == last else f"{first:%d %b} – {last:%d %b}"
    lines = [f"🗓️ **XAUUSD CALENDAR — {span}**",
             f"{impact.upper()} impact · local time · {source}"]
    current = None
    for dt, level, ev in rows:
        if dt.date() != current:
            current = dt.date()
            lines.append(f"\n📅 **{dt:%A, %d %b}**")
        values = " | ".join(f"{label}: {md_safe(ev[key])}" for key, label in
                            (("actual", "Act"), ("forecast", "FC"), ("previous", "Prev")) if ev.get(key))
        star = " ★" if xauusd_tier(ev.get("title", "")) == 1 else ""
        lines.append(f"{_IMPACTS.get(level, '⚪')} `{dt:%H:%M}` {md_safe(ev.get('title'))}{star}"
                     + (f" ({values})" if values else ""))
    if not rows:
        lines.append("\nNo matching events.")

    chunk = ""
    for line in lines:                       # split long weeks instead of truncating
        if chunk and len(chunk) + len(line) > 3800:
            await reply_md(msg, chunk)
            chunk = ""
        chunk += line + "\n"
    await reply_md(msg, chunk)