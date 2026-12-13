# utils/schedule.py
"""Session schedule: which strategy may trade in which UTC hours. Pure.

Text form (what /set schedule takes and settings.json stores):
    zscore_reversion:0-6.5 trend_breakout:7-21
Hours are true UTC, fractional allowed. start > end wraps midnight (22-6). A bare key means all day.
Order = priority when windows overlap."""


def parse_schedule(text):
    """'a:0-6.5 b:7-21' -> [('a', 0.0, 6.5), ('b', 7.0, 21.0)]. 'off'/'none'/'' -> []. Raises ValueError."""
    s = str(text or "").strip().lower()
    if s in ("", "off", "none"):
        return []
    out = []
    for tok in s.replace(",", " ").split():
        key, _, rng = tok.partition(":")
        if not key:
            raise ValueError(f"'{tok}': missing strategy key")
        if rng in ("", "all"):
            start, end = 0.0, 24.0
        else:
            a, sep, b = rng.partition("-")
            try:
                if not sep:
                    raise ValueError
                start, end = float(a), float(b)
            except ValueError:
                raise ValueError(f"'{tok}': use key:start-end in UTC hours, e.g. {key}:0-6.5") from None
            if not (0 <= start < 24 and 0 <= end <= 24) or start == end:
                raise ValueError(f"'{tok}': hours must be 0-24 and start must differ from end")
        out.append((key, start, end))
    return out


def in_window(hour, start, end):
    """True if the UTC fractional `hour` falls in [start, end); start > end wraps midnight."""
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def schedule_text(text):
    """Setting parser: validates and returns the normalised string ('off' when empty)."""
    schedule_text.hint = "key:start-end UTC hours, e.g. rsi_reversion:4-24 trend_breakout:13-17 (or off)"
    return " ".join(f"{k}:{a:g}-{b:g}" for k, a, b in parse_schedule(text)) or "off"


def parse_windows(text):
    """'7-10,13-16' -> [(7.0, 10.0), (13.0, 16.0)]. 'all'/'off'/'none'/'' -> [] (unrestricted). Raises ValueError."""
    s = str(text or "").strip().lower()
    if s in ("", "all", "off", "none"):
        return []
    parts = [x for x in s.replace(" ", "").split(",") if x]
    try:
        return [(a, b) for _, a, b in parse_schedule(" ".join(f"w:{x}" for x in parts))]
    except ValueError:
        raise ValueError("use start-end UTC hours, e.g. 7-10 or 7-10,13-16 (or 'all')") from None


def window_at(windows, hour):
    """The first (start, end) window containing the UTC fractional `hour`, else None."""
    for start, end in windows:
        if in_window(hour, start, end):
            return (start, end)
    return None


def window_label(w):
    return f"{w[0]:g}-{w[1]:g}"


def window_state(hour, start, end):
    """(is_open, hours until the window changes state) for a UTC fractional `hour`."""
    if in_window(hour, start, end):
        return True, ((end - hour) % 24) or 24.0
    return False, (start - hour) % 24