# charts/__init__.py
"""Chart rendering (in-memory PNG via matplotlib). Pure with respect to the app: imports config,
numpy, pandas and matplotlib only — never core/, bot/, MT5 or Telegram. Callers pass whatever the
chart needs, including the broker UTC offset (server_offset_s)."""

import matplotlib
matplotlib.use("Agg")          # headless backend; must run before anything imports pyplot

from .common import CHART_LOCK
from .price import generate_chart_snapshot
from .price import generate_signal_chart
from .price import generate_outcome_chart
from .performance import generate_journal_chart
from .performance import generate_equity_chart
from .backtest import build_backtest_charts, generate_backtest_trade_chart

__all__ = [
    "CHART_LOCK", "generate_chart_snapshot", "generate_signal_chart",
    "generate_outcome_chart", "generate_journal_chart", "generate_equity_chart",
    "build_backtest_charts", "generate_backtest_trade_chart",
]