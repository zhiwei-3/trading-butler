# core/execution/enforcer.py
from config import ALERT_STATE
from core.db import get_active_live_signals, set_signal_status
from core.execution.common import EXEC_LOCK
from core.execution.gates import max_open_trades
from core.execution.orders import close_position
from core.execution.positions import fetch_managed


def _tickets(sig):
    return {int(t) for t in (sig["ticket"], sig["ticket2"]) if t}


def enforce_single_trade():
    """
    Safety net (name kept for callers). The only legal live state is at most `max_open_trades`
    signals' legs. Closes (a) bot positions not linked to any active signal (e.g. retry duplicates)
    and (b) positions of every owning signal beyond the oldest N. Returns report lines.

    Only signals that actually OWN an open position count: an older signal whose
    tickets are already closed (tracker hasn't resolved it yet) must neither be
    "kept" nor be marked SKIPPED, or it would cost us a freshly opened trade.
    """
    if ALERT_STATE.get("trade_dry_run", True):
        return []
    cap = max_open_trades()
    with EXEC_LOCK:
        positions = fetch_managed()
        if not positions:
            return []
        open_tickets = {int(p.ticket) for p in positions}
        signals = get_active_live_signals()          # oldest first
        owners = [s for s in signals if _tickets(s) & open_tickets]
        keep_owners = owners[:cap]
        keep_tickets = set().union(*[_tickets(s) for s in keep_owners]) if keep_owners else set()

        out = []
        for p in sorted(positions, key=lambda p: p.time):
            if int(p.ticket) in keep_tickets:
                continue
            res = close_position(p.ticket)
            out.append(f"🛑 **Extra position `#{p.ticket}` closed** (max {cap} open trade{'s' if cap != 1 else ''}) — "
                       f"{'✅' if res['ok'] else '⚠️'} {res['reason']}")
        for extra in owners[cap:]:
            set_signal_status(extra["id"], "SKIPPED")
        return out