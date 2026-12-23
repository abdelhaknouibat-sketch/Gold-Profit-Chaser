"""MOCK providers: invented prices and settings, for development only."""
import random
from datetime import datetime, timedelta, timezone
from ..domain.models import Candle, ExitSettings, Source, Tick, Timeframe
from .providers import ExitSettingsProvider, MarketDataProvider

class MockMarketData(MarketDataProvider):
    def __init__(self, seed=1, start=datetime(2026, 1, 5, 9, tzinfo=timezone.utc)):
        self._rng = random.Random(seed)
        self.now = start  # simulated clock, one second per poll
        self._mid = 2000.0  # arbitrary, not a market price
        self._bars = {}

    def poll(self):
        self.now += timedelta(seconds=1)
        self._mid += self._rng.uniform(-0.2, 0.2)
        bid, ask = round(self._mid - 0.1, 2), round(self._mid + 0.1, 2)
        events = [Tick("XAUUSD", self.now, bid, ask, Source.MOCK)]
        for tf in Timeframe:
            start = datetime.fromtimestamp(
                int(self.now.timestamp()) // tf.value * tf.value, timezone.utc)
            bar = self._bars.get(tf)
            if bar and bar[0] != start:
                events.append(Candle("XAUUSD", tf, *bar, Source.MOCK))
                bar = None
            if bar is None:
                self._bars[tf] = [start, bid, bid, bid, bid]
            else:
                bar[2], bar[3], bar[4] = max(bar[2], bid), min(bar[3], bid), bid
        return events

class MockExitSettings(ExitSettingsProvider):
    def read(self):
        return ExitSettings(stop_loss=3.0, take_profit=2.0,
                            trailing={"note": "mock; behaviour unknown"})
