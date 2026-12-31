# core/guards/news.py
from config import ALERT_STATE
from core.guards import guard
from core.news_engine import check_news_blockade, high_impact_within


@guard("news", scope="scan", order=10)
async def check(ctx):
    blocked, reason = await check_news_blockade()      # never blocks on a calendar outage; see the calendar_watch job
    return reason if blocked else None


@guard("news_autoclose", scope="scan", order=11)
async def check_autoclose(ctx):
    if not ALERT_STATE.get("news_autoclose_enabled", True):
        return None
    _, event = await high_impact_within(ALERT_STATE["news_autoclose_mins_before"])
    return f"auto-close window: {event}" if event else None