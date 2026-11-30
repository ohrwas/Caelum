"""`caelum watch`: re-scan on a timer and alert when new information moves a probability
before the price follows, when a fresh backed idea appears, or when an arbitrage opens.

New METAR reports land around :51-:55 past each hour, new model runs every hour or few
hours, and NWS climate reports in the late afternoon and after midnight. Prices on thin
weather books often lag those updates; that lag is the edge this watches for.
"""

import json
import shutil
import subprocess
import time
from collections import deque
from datetime import datetime, timezone

from caelum.structure import bracket_sums

BACKED_TIERS = ("proven", "lock", "strong")


class Watcher:
    def __init__(self, engine, min_edge: float = 0.03, min_jump: float = 0.08, venues=("kalshi", "polymarket")) -> None:
        self.engine = engine
        self.min_edge = min_edge
        self.min_jump = min_jump
        self.venues = tuple(venues)
        self.state: dict[tuple[str, str], dict] = {}
        self.arbs: set[tuple[str, str]] = set()
        self.alerts: deque = deque(maxlen=500)
        self.ticks = 0

    def tick(self) -> list[dict]:
        """One scan; returns the alerts it raised (the first tick only records a baseline)."""
        result = self.engine.scan(min_edge=-1.0, limit=100_000, build=False, sort="edge", venues=self.venues)
        now = datetime.now(timezone.utc).isoformat()
        raised = []
        for o in result["opportunities"]:
            key = (o["ticker"], o["side"])
            prev = self.state.get(key)
            self.state[key] = {"p": o["probability"], "ask": o["ask"], "edge": o["edge"]}
            if prev is None or self.ticks == 0:
                continue
            jump = o["probability"] - prev["p"]
            price_move = o["ask"] - prev["ask"]
            base = {"at": now, "venue": o["venue"], "event": o["event"], "ticker": o["ticker"], "bracket": o["bracket"], "side": o["side"],
                    "probability": o["probability"], "ask": o["ask"], "edge": o["edge"], "tier": o["tier"], "evidence": o["evidence"], "url": o["url"]}
            if jump >= self.min_jump and price_move < jump / 2 and o["edge"] >= self.min_edge:
                raised.append({**base, "type": "info_ahead_of_price",
                               "why": f"probability +{jump * 100:.0f} pts since last check while the ask moved {price_move * 100:+.0f}¢"})
            elif o["edge"] >= self.min_edge and prev["edge"] < self.min_edge and o["tier"] in BACKED_TIERS:
                raised.append({**base, "type": "new_edge", "why": f"edge {o['edge'] * 100:.0f}¢ appeared ({o['tier']})"})

        pairs, _ = self.engine.open_events(self.venues)
        for arb in bracket_sums([e for e, _ in pairs]):
            key = (arb["event"], arb["trade"])
            if key not in self.arbs and self.ticks > 0:
                raised.append({"at": now, "type": "bracket_sum_arbitrage", **arb, "why": f"{arb['trade']} locks {arb['locked_profit'] * 100:.1f}¢"})
            self.arbs.add(key)
        self.ticks += 1
        self.alerts.extend(raised)
        return raised

    def run(self, interval: int = 120, on_alert=None, stop=None) -> None:
        while stop is None or not stop.is_set():
            started = time.monotonic()
            try:
                for alert in self.tick():
                    if on_alert:
                        on_alert(alert)
            except Exception as error:  # keep watching through provider hiccups
                if on_alert:
                    on_alert({"at": datetime.now(timezone.utc).isoformat(), "type": "error", "why": str(error)[:200]})
            wait = max(10.0, interval - (time.monotonic() - started))
            if stop is not None:
                stop.wait(wait)
            else:
                time.sleep(wait)

    def recent(self, since: str | None = None, limit: int = 50) -> list[dict]:
        items = [a for a in self.alerts if since is None or a["at"] > since]
        return items[-limit:]


def desktop_notify(alert: dict) -> None:
    """Show a macOS notification (no-op elsewhere)."""
    if shutil.which("osascript") is None:
        return
    title = f"Caelum: {alert['type'].replace('_', ' ')}"
    text = f"{alert.get('event', '')} {alert.get('bracket', '')} {alert.get('side', '')} - {alert.get('why', '')}"
    subprocess.run(["osascript", "-e", f"display notification {json.dumps(text)} with title {json.dumps(title)}"], check=False)
