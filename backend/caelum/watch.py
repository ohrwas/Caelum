"""`caelum watch`: re-assess open markets on a timer and emit factual events.

Events (one JSON object each):
- new_report         a new routine report, or a special report that moved the value so far
- bracket_decided    a bracket became impossible, certain or settled
- climate_report     a preliminary or final NWS climate report appeared (Kalshi stations)
- forecast_moved     a bracket's forecast probability moved 15+ points
- market_moved       a bracket's market-implied probability moved 15+ points
- rules_changed      an event's rules or brackets changed
- bracket_sum_gap    an event's bracket prices add up to a locked-in gap after fees

New METAR reports land around :51-:55 past each hour, model runs hourly to six-hourly,
and NWS climate reports in the late afternoon and after midnight.
"""

import json
import shutil
import subprocess
import time
from collections import deque
from datetime import datetime, timezone

from caelum.structure import bracket_sums

MOVE = 0.15


class Watcher:
    def __init__(self, engine, venues=("kalshi", "polymarket"), move: float = MOVE) -> None:
        self.engine = engine
        self.venues = tuple(venues)
        self.move = move
        self.state: dict[str, dict] = {}
        self.gaps: set[tuple[str, str]] = set()
        self.events: deque = deque(maxlen=1000)
        self.ticks = 0

    def tick(self) -> list[dict]:
        """One assessment; returns the events it raised (the first tick only records a baseline)."""
        rows, _ = self.engine.assess(build=False, venues=self.venues)
        now = datetime.now(timezone.utc).isoformat()
        raised = []
        for row in rows:
            prev = self.state.get(row["event"])
            self.state[row["event"]] = row
            if prev is None or self.ticks == 0:
                continue
            base = {"at": now, "venue": row["venue"], "event": row["event"], "city": row["city"], "kind": row["kind"], "day": row["day"]}
            changed = row["value_so_far"] != prev["value_so_far"]
            if row["latest_report"] and row["latest_report"] != prev["latest_report"] and (row.get("latest_routine", True) or changed):
                # A special report that leaves the value unchanged is noise; routine reports always count.
                raised.append({**base, "type": "new_report", "value_so_far": row["value_so_far"], "previous_value": prev["value_so_far"],
                               "report_time": row["latest_report"]})
            for key, label in (("preliminary_report", "preliminary"), ("final_report", "final")):
                if row[key] is not None and row[key] != prev[key]:
                    raised.append({**base, "type": "climate_report", "which": label, "value": row[key]})
            if row["rules_hash"] != prev["rules_hash"]:
                raised.append({**base, "type": "rules_changed"})
            for ticker, (forecast, market, state) in row["probabilities"].items():
                old = prev["probabilities"].get(ticker)
                if old is None:
                    continue
                if state != "open" and old[2] == "open":
                    raised.append({**base, "type": "bracket_decided", "ticker": ticker, "state": state})
                if abs(forecast - old[0]) >= self.move:
                    raised.append({**base, "type": "forecast_moved", "ticker": ticker, "from": old[0], "to": forecast})
                if market is not None and old[1] is not None and abs(market - old[1]) >= self.move:
                    raised.append({**base, "type": "market_moved", "ticker": ticker, "from": old[1], "to": market})

        pairs, _ = self.engine.open_events(self.venues)
        for gap in bracket_sums([e for e, _ in pairs]):
            key = (gap["event"], gap["trade"])
            if key not in self.gaps and self.ticks > 0:
                raised.append({"at": now, "type": "bracket_sum_gap", **gap})
            self.gaps.add(key)
        self.ticks += 1
        self.events.extend(raised)
        return raised

    def run(self, interval: int = 300, on_event=None, stop=None) -> None:
        while stop is None or not stop.is_set():
            started = time.monotonic()
            try:
                for event in self.tick():
                    if on_event:
                        on_event(event)
            except Exception as error:  # keep watching through provider hiccups
                if on_event:
                    on_event({"at": datetime.now(timezone.utc).isoformat(), "type": "error", "detail": str(error)[:200]})
            wait = max(30.0, interval - (time.monotonic() - started))
            if stop is not None:
                stop.wait(wait)
            else:
                time.sleep(wait)

    def recent(self, since: str | None = None, limit: int = 100, types: list[str] | None = None) -> list[dict]:
        items = [e for e in self.events if (since is None or e["at"] > since) and (not types or e["type"] in types)]
        return items[-limit:]


def desktop_notify(event: dict) -> None:
    """Show a macOS notification (no-op elsewhere)."""
    if shutil.which("osascript") is None:
        return
    title = f"Caelum: {event['type'].replace('_', ' ')}"
    text = " ".join(str(event.get(k, "")) for k in ("city", "kind", "day", "value_so_far", "state", "which", "value") if event.get(k) is not None)
    subprocess.run(["osascript", "-e", f"display notification {json.dumps(text)} with title {json.dumps(title)}"], check=False)
