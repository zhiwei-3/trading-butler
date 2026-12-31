# charts/schedule.py
"""Strategy schedule vs market sessions on a 24h UTC timeline."""
import io
from datetime import timedelta

import matplotlib.pyplot as plt

from charts.common import locked, BG, GRID, FG
from utils.schedule import in_window

# UTC hours, same as /session
SESSIONS = (("Sydney", 22, 7, "#8e7cc3"), ("Tokyo", 0, 9, "#e06666"),
            ("London", 8, 17, "#6fa8dc"), ("New York", 13, 22, "#f6b26b"))
_COLORS = ("#00c853", "#2962ff", "#ffb300", "#ce93d8", "#00e5ff", "#ff4081")


def _spans(start, end):
    """(left, width) pieces; start > end wraps midnight."""
    if start < end:
        return [(start, end - start)]
    return [(a, w) for a, w in ((start, 24 - start), (0, end)) if w > 0]


def _hhmm(h):
    m = round(h * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


@locked
def generate_schedule_chart(entries, now_utc, installed=None):
    """entries: [(key, start, end)] in priority order. installed: known strategy keys. Returns PNG BytesIO."""
    keys = list(dict.fromkeys(k for k, _, _ in entries))
    rows = [(name, [(s, e)], color) for name, s, e, color in SESSIONS]
    for i, key in enumerate(keys):
        label = f"#{i + 1} {key}"
        if installed is not None and key not in installed:
            label += " (missing)"
        rows.append((label, [(s, e) for k, s, e in entries if k == key], _COLORS[i % len(_COLORS)]))

    fig, ax = plt.subplots(figsize=(11, 1.8 + 0.6 * len(rows)), facecolor=BG)
    ax.set_facecolor(BG)
    ax.axvspan(13, 17, color="#ffffff", alpha=0.07, zorder=0)          # London + NY overlap

    for y, (_, windows, color) in enumerate(rows):
        for start, end in windows:
            for left, width in _spans(start, end):
                ax.barh(y, width, left=left, height=0.6, color=color, zorder=2,
                        alpha=0.55 if y < len(SESSIONS) else 0.95)
                if width >= 2:
                    ax.text(left + width / 2, y, f"{_hhmm(start)}–{_hhmm(end)}", ha="center",
                            va="center", color="white", fontsize=8, fontweight="bold", zorder=3)

    now = now_utc.hour + now_utc.minute / 60
    ax.axvline(now, color="#ff1744", linewidth=1.6, zorder=4)
    ax.axhline(len(SESSIONS) - 0.5, color="#555555", linewidth=1)

    ax.set_xlim(0, 24)
    ax.set_ylim(len(rows) - 0.5, -0.5)
    ax.set_yticks(range(len(rows)), [r[0] for r in rows])
    ticks = range(0, 25, 2)
    ax.set_xticks(ticks, [f"{h:02d}" for h in ticks])
    ax.set_xlabel(f"UTC   (red line = now {now_utc:%H:%M}, shaded = London/NY overlap)", color=FG, fontsize=8)

    top = ax.secondary_xaxis("top")
    midnight = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    top.set_xticks(ticks, [f"{(midnight + timedelta(hours=h)).astimezone():%H:%M}" for h in ticks])
    top.set_xlabel("Local PC time", color=FG, fontsize=8)

    for a in (ax, top):
        a.tick_params(colors=FG, labelsize=8)
    for spine in ax.spines.values():
        spine.set_color("#333333")
    for label, (_, windows, _color) in list(zip(ax.get_yticklabels(), rows))[len(SESSIONS):]:
        if any(in_window(now, s, e) for s, e in windows):
            label.set_color("#00e676")
            label.set_fontweight("bold")
    ax.grid(True, axis="x", color=GRID, linewidth=0.6, zorder=1)
    ax.set_title("Strategy Schedule vs Market Sessions", color="white", fontsize=12, fontweight="bold")

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf