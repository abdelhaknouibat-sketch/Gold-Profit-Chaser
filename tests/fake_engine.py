class FakeEngine:
    """Test-only plugin used to exercise worker lifecycle without MT5 or trading logic."""
    def __init__(self, bridge):
        self.bridge = bridge

    def run(self, stop_event):
        self.bridge.publish_analysis(
            timeframe="M1", trend="Test only", indicators={"EMA20": 1.0},
            evaluation="No Setup", reason="Test harness only; no market feed.",
        )
        while not stop_event.wait(0.02):
            pass


def create_engine(bridge):
    return FakeEngine(bridge)
