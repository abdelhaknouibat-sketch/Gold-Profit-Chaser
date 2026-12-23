"""Dashboard HTTP, controller, lock, and Windows startup tests."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from gold_profit_chaser.dashboard.bridge import DashboardBridge
from gold_profit_chaser.dashboard.controller import EngineController
from gold_profit_chaser.dashboard.mt5_monitor import MT5Monitor
from gold_profit_chaser.dashboard.server import DashboardHandler, DashboardHTTPServer
from gold_profit_chaser.dashboard.state import DashboardState


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def send(self, text):
        self.messages.append(text)
        return {"ok": True, "detail": "Fake Telegram accepted."}

    def check_connection(self):
        return {"ok": True, "configured": True, "detail": "Connected as @fake_bot."}


class BridgeAndMonitorTests(unittest.TestCase):
    def test_bridge_supports_all_7_states_and_pauses_signals(self):
        state = DashboardState()
        paused = {"value": False}
        notifier = FakeNotifier()
        bridge = DashboardBridge(state, notifier, lambda: paused["value"])
        for status in ("Initializing", "Connecting", "Running", "Paused", "Stopping", "Stopped", "Error"):
            bridge.set_system_status(status)
            self.assertEqual(state.snapshot()["system_status"], status)
        paused["value"] = True
        self.assertFalse(bridge.publish_signal(direction="BUY", entry_price=2350.0, reason="should pause"))
        paused["value"] = False
        self.assertTrue(bridge.publish_signal(direction="SELL", entry_price=2340.0, reason="live test"))
        bridge._delivery_pool.shutdown(wait=True)
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("XAUUSD SELL 2340.00", notifier.messages[0])
        self.assertNotIn("\nSL ", notifier.messages[0])

    def test_mt5_monitor_read_only_and_recovery_ticks(self):
        base_time = datetime.now(timezone.utc).timestamp() - 0.5
        calls = {"tick": 0, "shutdown": 0}

        def symbol_info_tick(_symbol):
            calls["tick"] += 1
            stamp = base_time + calls["tick"] * 0.1
            return types.SimpleNamespace(time=stamp, time_msc=int(stamp * 1000), bid=2345.1, ask=2345.3)

        def copy_rates_from_pos(_symbol, _timeframe, _start, count):
            return [{"close": float(2200 + index)} for index in range(count)]

        fake = types.SimpleNamespace(
            TIMEFRAME_M1=1, TIMEFRAME_M5=5,
            initialize=lambda **_kwargs: True,
            terminal_info=lambda: types.SimpleNamespace(connected=True),
            account_info=lambda: types.SimpleNamespace(company="Test Broker", server="Test-Demo"),
            symbol_select=lambda _symbol, _selected: True,
            symbol_info_tick=symbol_info_tick,
            copy_rates_from_pos=copy_rates_from_pos,
            last_error=lambda: (0, "ok"),
            shutdown=lambda: calls.__setitem__("shutdown", calls["shutdown"] + 1),
        )
        state = DashboardState()
        bridge = DashboardBridge(state, FakeNotifier(), lambda: False)
        monitor = MT5Monitor(bridge, state)
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            monitor.connect()
            first = monitor.read_snapshot()
            second = monitor.read_snapshot()
            third = monitor.read_snapshot()
            monitor.close()
        self.assertFalse(first["available"])
        self.assertFalse(second["available"])
        self.assertTrue(third["available"])
        self.assertEqual(state.snapshot()["broker"], "Test Broker")
        self.assertEqual(calls["shutdown"], 1)


class ControllerAndHTTPTests(unittest.TestCase):
    def test_start_pause_resume_stop_plugin_and_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            old_factory = os.environ.get("GPC_ENGINE_FACTORY")
            old_path = os.environ.get("GPC_ENGINE_PATH")
            os.environ["GPC_ENGINE_FACTORY"] = "tests.fake_engine:create_engine"
            os.environ["GPC_ENGINE_PATH"] = str(Path(__file__).resolve().parents[1])
            first = EngineController(Path(temp))
            second = EngineController(Path(temp))
            try:
                self.assertTrue(first.start()["ok"])
                self.assertFalse(first.start()["ok"], "duplicate start must be rejected")
                deadline = time.time() + 2
                while time.time() < deadline and first.state.snapshot()["system_status"] != "Running":
                    time.sleep(0.01)
                self.assertEqual(first.state.snapshot()["system_status"], "Running")

                # Second controller MUST fail with lock error
                second.start()
                deadline = time.time() + 2
                while time.time() < deadline and second.state.snapshot()["system_status"] != "Error":
                    time.sleep(0.01)
                self.assertEqual(second.state.snapshot()["system_status"], "Error")
                self.assertIn("already holds", second.state.snapshot()["last_error"])

                # Pause -> Resume -> Stop
                self.assertTrue(first.pause()["ok"])
                self.assertEqual(first.state.snapshot()["system_status"], "Paused")
                self.assertFalse(first.bridge.publish_signal(direction="BUY", entry_price=2000.0, reason="paused test"))
                self.assertTrue(first.resume()["ok"])
                self.assertEqual(first.state.snapshot()["system_status"], "Running")
                self.assertTrue(first.bridge.publish_signal(direction="BUY", entry_price=2000.0, reason="resumed test"))
                self.assertTrue(first.stop()["ok"])
                self.assertEqual(first.state.snapshot()["system_status"], "Stopped")
            finally:
                first.stop()
                second.stop()
                first.store.close()
                second.store.close()
                if old_factory is None:
                    os.environ.pop("GPC_ENGINE_FACTORY", None)
                else:
                    os.environ["GPC_ENGINE_FACTORY"] = old_factory
                if old_path is None:
                    os.environ.pop("GPC_ENGINE_PATH", None)
                else:
                    os.environ["GPC_ENGINE_PATH"] = old_path

    def test_http_dashboard_endpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            old_factory = os.environ.get("GPC_ENGINE_FACTORY")
            old_path = os.environ.get("GPC_ENGINE_PATH")
            os.environ["GPC_ENGINE_FACTORY"] = "tests.fake_engine:create_engine"
            os.environ["GPC_ENGINE_PATH"] = str(Path(__file__).resolve().parents[1])
            controller = EngineController(Path(temp))
            server = DashboardHTTPServer(("127.0.0.1", 0), DashboardHandler, controller)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urlopen(base + "/api/health", timeout=2) as response:
                    self.assertTrue(json.loads(response.read())["ok"])
                with urlopen(base + "/", timeout=2) as response:
                    html = response.read()
                    self.assertIn(b"Gold Profit Chaser", html)
                    self.assertIn(b"resume-btn", html)
                for route in ("/api/signals", "/api/evaluations", "/api/reassessments", "/api/history", "/api/status"):
                    with urlopen(base + route, timeout=2) as response:
                        self.assertEqual(response.status, 200)
                req = Request(base + "/api/control/start", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(req, timeout=2) as response:
                    self.assertTrue(json.loads(response.read())["ok"])
                deadline = time.time() + 2
                while time.time() < deadline and controller.state.snapshot()["system_status"] != "Running":
                    time.sleep(0.01)
                with urlopen(base + "/api/status", timeout=2) as response:
                    snapshot = json.loads(response.read())
                self.assertEqual(snapshot["system_status"], "Running")
                stop_req = Request(base + "/api/control/stop", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(stop_req, timeout=2) as response:
                    self.assertTrue(json.loads(response.read())["ok"])
            finally:
                controller.stop()
                server.shutdown()
                server.server_close()
                worker.join(timeout=2)
                controller.store.close()
                if old_factory is None:
                    os.environ.pop("GPC_ENGINE_FACTORY", None)
                else:
                    os.environ["GPC_ENGINE_FACTORY"] = old_factory
                if old_path is None:
                    os.environ.pop("GPC_ENGINE_PATH", None)
                else:
                    os.environ["GPC_ENGINE_PATH"] = old_path


class WindowsLauncherTests(unittest.TestCase):
    def test_start_dashboard_uses_project_venv_python(self):
        root = Path(__file__).resolve().parents[1]
        start_bat = (root / "start_dashboard.bat").read_text(encoding="utf-8")
        setup_bat = (root / "setup_windows.bat").read_text(encoding="utf-8")
        self.assertIn(r'%~dp0.venv\Scripts\python.exe', start_bat)
        self.assertNotIn("py -3 run_dashboard.py", start_bat)
        self.assertIn("run_dashboard.py", start_bat)
        self.assertIn("MetaTrader5", setup_bat)
        self.assertIn("MetaTrader5", start_bat)
        self.assertIn("8765", (root / "run_dashboard.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
