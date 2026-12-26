# core/guards/news_autoclose.py
from config import ALERT_STATE
from core.guards import guard
from core.news_engine import high_impact_within


@guard("news_autoclose", scope="scan", order=11)
async def check(ctx):
    if not ALERT_STATE.get("news_autoclose_enabled", True):
        return None
    _, event = await high_impact_within(ALERT_STATE["news_autoclose_mins_before"])
    return f"auto-close window: {event}" if event else None