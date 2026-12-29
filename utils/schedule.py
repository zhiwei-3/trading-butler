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


def window_label(w):
    return f"{w[0]:g}-{w[1]:g}"


def window_state(hour, start, end):
    """(is_open, hours until the window changes state) for a UTC fractional `hour`."""
    if in_window(hour, start, end):
        return True, ((end - hour) % 24) or 24.0
    return False, (start - hour) % 24


def next_change(hour, windows):
    """(is_open, hours until that flips, UTC hour it flips) for one strategy's [(start, end), ...].
    Adjacent and overlapping windows count as one. (is_open, None, None) if it never flips."""
    is_open = any(in_window(hour, a, b) for a, b in windows)
    edges = {x % 24 for w in windows for x in w}
    for edge in sorted(edges, key=lambda e: (e - hour) % 24 or 24):
        if any(in_window(edge, a, b) for a, b in windows) != is_open:
            return is_open, (edge - hour) % 24 or 24.0, edge
    return is_open, None, None


def idle_windows(windows):
    """UTC [(start, end)] not covered by any window; start > end wraps midnight."""
    if not windows:
        return [(0.0, 24.0)]
    edges = sorted({0.0, 24.0, *(x for w in windows for x in w)})
    gaps = []
    for a, b in zip(edges, edges[1:]):
        if any(in_window(a, s, e) for s, e in windows):
            continue
        if gaps and gaps[-1][1] == a:
            gaps[-1] = (gaps[-1][0], b)
        else:
            gaps.append((a, b))
    if len(gaps) > 1 and gaps[0][0] == 0 and gaps[-1][1] == 24:     # join across midnight
        first = gaps.pop(0)
        gaps[-1] = (gaps[-1][0], first[1])
    return gaps