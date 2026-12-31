# core/news_engine.py
"""USD economic calendar & breaking news:
- ForexFactory feed (live calendar guards)
- TradingView range feed (display only)
- investingLive & FXStreet RSS feeds (blocking, fail-closed pre-trade shock check)
Unconditional XAUUSD relevance filter, bias, warnings, blockade, and auto-close window."""

import re
import json
import time
import threading
import logging
import asyncio
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
import requests
from config import ALERT_STATE

_FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_TV_URL = "https://economic-calendar.tradingview.com/events"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_HEADERS = {"User-Agent": _UA, "Accept": "application/json"}
_TV_HEADERS = {**_HEADERS, "Origin": "https://www.tradingview.com"}
_RSS_HEADERS = {"User-Agent": _UA}
_TV_IMPACT = {1: "high", 0: "medium", -1: "low"}

_NEWS_CACHE = None
_LAST_OK = None             # last successful download
_LAST_ATTEMPT = None
_MAX_STALE = timedelta(hours=6)
_CALENDAR_LOCK = threading.Lock()
_TV_CACHE = {}          # url -> (monotonic time, filtered events)
_CACHE_DURATION = timedelta(minutes=10)
_TV_CACHE_TTL_S = int(_CACHE_DURATION.total_seconds())
_FAILED_COOLDOWN = timedelta(seconds=60)
_WARNED_TTL = timedelta(days=8)

_BREAKING_FEEDS = (
    "https://investinglive.com/feed",
    "https://www.fxstreet.com/rss/news",
)
_BREAKING_STALE_AFTER = timedelta(hours=3)   # a feed with nothing newer than this is not trusted
_SHOCK_RE = re.compile(
    r"\b(?:declares? war|invasion|invades?|air ?strikes?|missiles?|military (?:strikes?|action)|"
    r"attacks? (?:on|in)|explosions?|nuclear|assassinat\w+|coup|martial law|"
    r"emergency (?:meeting|rate|cut|hike|statement)|unscheduled|intervention|intervenes?|"
    r"tariffs?|sanctions|ceasefire|government shutdown|debt ceiling|debt default|"
    r"bank (?:run|collapse|failure)|flash crash|"
    r"(?:Powell|Warsh|Fed chair)\b.{0,40}\b(?:resigns?|fired|removed?|dismiss\w*))\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- XAUUSD relevance filter

# Explicit noise stripped before any keyword match (auctions, energy, housing, trade, holidays).
_NOISE_RE = re.compile(
    r"\b(?:AUCTION|BID-TO-COVER|ALLOTTED|MORTGAGE|OIL|CRUDE|NATURAL\s+GAS|GASOLINE|"
    r"DISTILLATE|PETROLEUM|REFINERY|BAKER\s+HUGHES|API|EIA|INVENTORIES|WHOLESALE|"
    r"HOUSING|HOME\s+SALES|BUILDING\s+PERMITS|CONSTRUCTION|HPI|S&P/CS|TRADE\s+BALANCE|"
    r"EXPORT\s+PRICE|IMPORT\s+PRICE|CHALLENGER|NFIB|LEADING\s+INDEX|BUDGET|"
    r"CONSUMER\s+CREDIT|FACTORY\s+ORDERS|REDBOOK|RCM/TIPP|BANK\s+HOLIDAY|"
    r"PRODUCTIVITY|FOMC\s+MEMBER)\b"
)
# Checked before Tier 1 so ADP / Minutes don't get promoted to auto-close triggers.
_TIER2_FIRST_RE = re.compile(r"\b(?:ADP|FOMC\s+(?:MEETING\s+)?MINUTES)\b")
# Tier 1: primary XAUUSD shock events (used for auto-close window).
_TIER1_RE = re.compile(
    r"\b(?:FEDERAL\s+FUNDS\s+RATE|FED(?:ERAL)?\s+(?:RESERVE\s+)?INTEREST\s+RATE|"
    r"INTEREST\s+RATE\s+DECISION|"
    r"FOMC\s+(?:STATEMENT|PRESS\s+CONFERENCE|ECONOMIC\s+PROJECTIONS|RATE\s+DECISION)|"
    r"(?:CORE\s+)?CPI|CONSUMER\s+PRICE\s+INDEX|(?:CORE\s+)?INFLATION\s+RATE|"
    r"(?:CORE\s+)?PCE|PERSONAL\s+CONSUMPTION\s+EXPENDITURES?|"
    r"NFP|NON[- ]?FARM\s+(?:EMPLOYMENT|PAYROLLS?))\b"
)
# Tier 2: secondary USD movers worth warning/blocking/displaying for gold.
_TIER2_RE = re.compile(
    r"\b(?:UNEMPLOYMENT\s+RATE|AVERAGE\s+HOURLY\s+EARNINGS|EMPLOYMENT\s+COST|"
    r"(?:INITIAL\s+JOBLESS|UNEMPLOYMENT)\s+CLAIMS|"
    r"(?:CORE\s+)?PPI|PRODUCER\s+PRICE\s+INDEX|"
    r"(?:CORE\s+)?RETAIL\s+SALES|GDP|"
    r"ISM\s+(?:MANUFACTURING|SERVICES|NON-MANUFACTURING)|"
    r"FLASH\s+(?:MANUFACTURING|SERVICES)\s+PMI|"
    r"JOLTS|JOB\s+OPENINGS|CONSUMER\s+CONFIDENCE|CONSUMER\s+SENTIMENT|"
    r"FED(?:ERAL)?\s+CHAIR|WARSH|JACKSON\s+HOLE|TESTIMONY|TESTIFIES)\b"
)


def xauusd_tier(title):
    """0 = irrelevant noise, 1 = core XAUUSD mover (auto-close), 2 = secondary gold mover."""
    t = str(title or "").upper()
    if not t or _NOISE_RE.search(t):
        return 0
    if _TIER2_FIRST_RE.search(t):
        return 2
    if _TIER1_RE.search(t):
        return 1
    if _TIER2_RE.search(t):
        return 2
    return 0


def is_xauusd_event(ev, max_tier=2):
    tier = xauusd_tier(ev.get("title", ""))
    return 0 < tier <= max_tier


def filter_xauusd_events(events, max_tier=2):
    """Return events affecting XAUUSD up to max_tier (preserves None on feed outage)."""
    if events is None:
        return None
    return [ev for ev in events if is_xauusd_event(ev, max_tier=max_tier)]


# ---------------------------------------------------------------- shared fetching

def _fetch_curl_bytes(url, headers=None, timeout=8):
    """Fallback fetcher using system curl to get past Python TLS blocks."""
    try:
        cmd = ["curl", "-s", "-f", "-L", "--max-time", str(timeout)]
        for k, v in (headers or _HEADERS).items():
            cmd += ["-H", f"{k}: {v}"]
        result = subprocess.run(cmd + [url], capture_output=True, check=True)
        return result.stdout or None
    except Exception as e:
        logging.warning(f"curl fallback failed ({url}: {e})")
        return None


def _get_bytes(url, headers=None, timeout=8, label="Feed"):
    """BLOCKING. Fetch raw bytes via requests, falling back to system curl."""
    hdrs = headers or _HEADERS
    try:
        resp = requests.get(url, headers=hdrs, timeout=timeout)
        resp.raise_for_status()
        if resp.content:
            return resp.content
        logging.warning(f"{label} returned empty body ({url}); trying curl")
    except Exception as e:
        logging.warning(f"{label} request failed ({url}: {e}); trying curl")
    return _fetch_curl_bytes(url, headers=hdrs, timeout=timeout)


def _parse_json_bytes(raw):
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if not text.startswith(("{", "[")):
        logging.warning("⚠️ curl fallback returned empty or non-JSON response from calendar API.")
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        logging.warning(f"⚠️ Failed to parse calendar JSON from curl output: {e}")
        return None


def _get_json(url, headers=None, timeout=8, label="Calendar"):
    """BLOCKING. Fetch JSON via requests, falling back to system curl."""
    hdrs = headers or _HEADERS
    try:
        resp = requests.get(url, headers=hdrs, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logging.warning(f"{label} request failed ({e}). Attempting curl fallback...")
    return _parse_json_bytes(_fetch_curl_bytes(url, headers=hdrs, timeout=timeout))


# ---------------------------------------------------------------- ForexFactory (live guards)

def _fetch_calendar_sync():
    """BLOCKING. 10-minute cache, 60 s retry throttle, stale copy served for up to 6 h.
    Returns None when there is no trustworthy calendar."""
    global _NEWS_CACHE, _LAST_OK, _LAST_ATTEMPT
    with _CALENDAR_LOCK:
        now = datetime.now(timezone.utc)
        if _LAST_OK and now - _LAST_OK < _CACHE_DURATION:
            return _NEWS_CACHE

        if not (_LAST_ATTEMPT and now - _LAST_ATTEMPT < _FAILED_COOLDOWN):
            _LAST_ATTEMPT = now
            data = _get_json(_FF_URL, _HEADERS, timeout=5, label="ForexFactory calendar")
            if isinstance(data, list) and data:
                _NEWS_CACHE, _LAST_OK = data, now
                return data

        if _LAST_OK and now - _LAST_OK < _MAX_STALE:
            return _NEWS_CACHE
        return None


async def fetch_economic_events(impact_level="high", currency="USD", max_tier=2):
    """XAUUSD-relevant events only, or None if the calendar is unavailable."""
    calendar = await asyncio.to_thread(_fetch_calendar_sync)
    if calendar is None:
        return None
    impact = str(impact_level).strip().lower()
    currency = str(currency).strip().upper()
    events = [
        ev for ev in calendar
        if (currency == "ALL" or str(ev.get("country", "")).strip().upper() == currency)
        and (impact == "all" or str(ev.get("impact", "")).strip().lower() == impact)
    ]
    return filter_xauusd_events(events, max_tier=max_tier)


# ---------------------------------------------------------------- TradingView (display only)

def _tv_value(ev, key):
    v = ev.get(key)
    if v is None:
        return ""
    return f"{v}{ev.get('scale') or ''}{'%' if ev.get('unit') == '%' else ''}"


def fetch_range(start, end):
    """BLOCKING. Aware datetimes -> XAUUSD-relevant USD events shaped like ForexFactory
    (unofficial TradingView endpoint, display only), or None on failure."""
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    url = _TV_URL + "?" + urlencode({
        "from": start.astimezone(timezone.utc).strftime(fmt),
        "to": end.astimezone(timezone.utc).strftime(fmt),
        "countries": "US",
    })
    now_mono = time.monotonic()
    hit = _TV_CACHE.get(url)
    if hit and now_mono - hit[0] < _TV_CACHE_TTL_S:
        return hit[1]

    data = _get_json(url, _TV_HEADERS, timeout=8, label="TradingView calendar")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        return None

    events = filter_xauusd_events([{
        "title": ev.get("title", "N/A"),
        "country": "USD",
        "date": ev.get("date", ""),
        "impact": _TV_IMPACT.get(ev.get("importance"), "low"),
        "forecast": _tv_value(ev, "forecast"),
        "previous": _tv_value(ev, "previous"),
        "actual": _tv_value(ev, "actual"),
    } for ev in data["result"]], max_tier=2)

    for k in [k for k, (ts, _) in _TV_CACHE.items() if now_mono - ts >= _TV_CACHE_TTL_S]:
        del _TV_CACHE[k]
    _TV_CACHE[url] = (now_mono, events)
    return events


# ---------------------------------------------------------------- Breaking news (RSS, fail-closed)

def _rss_headlines(raw):
    """[(published_utc, title), ...]"""
    out = []
    for item in ET.fromstring(raw).iter("item"):
        try:
            when = parsedate_to_datetime((item.findtext("pubDate") or "").strip())
        except (TypeError, ValueError):
            continue
        when = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)
        out.append((when, (item.findtext("title") or "").strip()))
    return out


def breaking_news_blocker():
    """BLOCKING: call from a worker thread. Fails closed.
    None = clear to trade. Otherwise the reason the trade must be cancelled."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=int(ALERT_STATE.get("breaking_news_lookback_mins", 30)))
    fresh_feeds = 0

    for url in _BREAKING_FEEDS:
        raw = _get_bytes(url, _RSS_HEADERS, timeout=4, label="News feed")
        if not raw:
            continue
        try:
            items = _rss_headlines(raw)
        except ET.ParseError as e:
            logging.warning(f"News feed unreadable ({url}: {e})")
            continue
        if not items or max(when for when, _ in items) < now - _BREAKING_STALE_AFTER:
            continue
        fresh_feeds += 1
        for when, title in items:
            if when >= cutoff and _SHOCK_RE.search(title):
                return f"breaking news: {title[:160]}"

    return None if fresh_feeds else "breaking news could not be checked (no fresh feed)"


# ---------------------------------------------------------------- XAUUSD bias

def _event_time(ev):
    """Event time in UTC, or None if unparseable."""
    try:
        return datetime.fromisoformat(ev.get("date", "").replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return None


# (pattern, effect on GOLD of a HIGHER number, category). First match wins.
_RULES = (
    (r"UNEMPLOYMENT|JOBLESS", +1, "Labour weakness"),
    (r"EMPLOYMENT COST|HOURLY EARNINGS", -1, "Wage inflation"),
    (r"CPI|PPI|PCE|PRICE INDEX|PRICES|INFLATION", -1, "Inflation"),
    (r"NON[- ]?FARM\s+(?:EMPLOYMENT|PAYROLLS?)|NFP|ADP|EMPLOYMENT CHANGE|JOLTS|JOB OPENINGS", -1, "Jobs"),
    (r"FEDERAL\s+FUNDS\s+RATE|FED(?:ERAL)?\s+(?:RESERVE\s+)?INTEREST\s+RATE|INTEREST\s+RATE\s+DECISION", -1, "Fed rate"),
    (r"RETAIL SALES|GDP|PMI|DURABLE GOODS|CONSUMER CONFIDENCE|CONSUMER SENTIMENT|"
     r"EMPIRE STATE|PHILLY FED|INDUSTRIAL PRODUCTION|HOME SALES", -1, "Growth"),
)
_TALK_RE = re.compile(r"SPEAKS|MINUTES|TESTIMONY|TESTIFIES|PRESS CONFERENCE|STATEMENT|PROJECTIONS")
_MULT = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
_LABEL = {1: "📈 Bullish gold", -1: "📉 Bearish gold", 0: "⚖️ Neutral"}


def _to_num(value):
    s = str(value or "").strip().upper().replace("%", "").replace(",", "").lstrip("<>")
    mult = 1.0
    if s and s[-1] in _MULT:
        mult, s = _MULT[s[-1]], s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def generate_xauusd_news_insight(title, forecast, previous):
    """Pre-release lean plus what a beat or a miss would mean for gold."""
    t = title.upper()
    rule = None if _TALK_RE.search(t) else next(
        ((sign, cat) for pattern, sign, cat in _RULES if re.search(pattern, t)), None)
    if rule is None:
        return "⚡ No numeric bias. Expect volatility and wait for price to pick a direction."

    sign, category = rule
    f, p = _to_num(forecast), _to_num(previous)
    lines = []
    if f is not None and p is not None:
        lean = sign * ((f > p) - (f < p))
        lines.append(f"Pre-release lean: {_LABEL[lean]} (forecast {forecast} vs previous {previous}; "
                     f"weak, often priced in)")
    ref = forecast if f is not None else previous if p is not None else None
    if ref is not None:
        lines.append(f"• Above {ref} → {_LABEL[sign]}")
        lines.append(f"• Below {ref} → {_LABEL[-sign]}")
    return "\n".join(lines) or f"{category}: no forecast or previous value yet."


# ---------------------------------------------------------------- warnings, blockade, auto-close

def _clean_val(val):
    return str(val or "").strip() or "N/A"


def _configured_impacts():
    return [i.lower() for i in ALERT_STATE.get("news_blockade_impacts", ["high"])]


async def upcoming_news_warnings():
    """Telegram messages for XAUUSD-relevant releases ~30 min away, each returned once."""
    events = await fetch_economic_events(impact_level="all", currency="USD")
    if not events:
        return []

    impacts = _configured_impacts()
    now = datetime.now(timezone.utc)
    warned = ALERT_STATE["news_warned_events"]
    for k in [k for k, t in warned.items() if t < now - _WARNED_TTL]:
        del warned[k]

    out = []
    for ev in events:
        impact = str(ev.get("impact", "")).strip().lower()
        event_dt = _event_time(ev)
        if impact not in impacts or event_dt is None:
            continue
        title = ev.get("title", "USD Economic Event")
        key = f"{title}|{ev.get('date', '')}"
        if not 25 <= (event_dt - now).total_seconds() / 60 <= 35 or key in warned:
            continue
        warned[key] = now

        local = event_dt.astimezone()
        forecast, previous = _clean_val(ev.get("forecast")), _clean_val(ev.get("previous"))
        out.append(
            f"🚨 **{impact.upper()} IMPACT NEWS HEADS-UP** 🚨\n\n"
            f"• **Event:** `{title}`\n"
            f"• **Time:** `{local:%H:%M %Z} ({event_dt:%H:%M} UTC)` (~30 mins away)\n"
            f"• **Forecast:** `{forecast}` | **Previous:** `{previous}`\n\n"
            f"📊 **XAUUSD Macro Insight:**\n{generate_xauusd_news_insight(title, forecast, previous)}\n\n"
            f"🛡️ *Scanner will auto-pause during release. Tighten SL or lock profits.*"
        )
    return out


async def check_news_blockade():
    """(is_blocked, reason) for the configured blackout window."""
    if not ALERT_STATE.get("news_blockade_enabled", True):
        return False, ""
    events = await fetch_economic_events(impact_level="all", currency="USD")

    impacts = _configured_impacts()
    before = timedelta(minutes=ALERT_STATE.get("news_blockade_mins_before", 30))
    after = timedelta(minutes=ALERT_STATE.get("news_blockade_mins_after", 30))
    now = datetime.now(timezone.utc)

    for ev in events or []:
        impact = str(ev.get("impact", "")).strip().lower()
        event_dt = _event_time(ev)
        if impact in impacts and event_dt and event_dt - before <= now <= event_dt + after:
            title = ev.get("title", "USD News Event")
            return True, f"{impact.upper()} Impact: {title} @ {event_dt.astimezone():%H:%M %Z}"
    return False, ""


async def high_impact_within(minutes):
    """(feed_ok, description) for a Tier-1 XAUUSD HIGH-impact release due within `minutes`."""
    events = await fetch_economic_events(impact_level="high", currency="USD", max_tier=1)
    if events is None:
        return False, None
    now = datetime.now(timezone.utc)
    for ev in events:
        event_dt = _event_time(ev)
        if event_dt and timedelta(0) <= event_dt - now <= timedelta(minutes=minutes):
            return True, f"{ev.get('title', 'USD News Event')} @ {event_dt.astimezone():%H:%M}"
    return True, None