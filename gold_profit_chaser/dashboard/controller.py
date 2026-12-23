"""Engine lifecycle controller wired to the REAL GoldProfitChaserEngine.

When Start is pressed (and no explicit test GPC_ENGINE_FACTORY override is set),
this launches the real GoldProfitChaserEngine backed by MT5MarketDataProvider,
internal M1 -> M15/H1 derivation, TrendPullbackStrategy, PersistenceStore,
isolated PendingContractSignalAdapter, and TelegramClient.

It NEVER falls back to a mock feed or an observer pretending to be a strategy engine.
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import os
from pathlib import Path
import threading
from typing import Any, Callable, Optional
import uuid

from ..config import GPCConfig
from ..domain.models import EngineState
from ..engine.strategy_engine import GoldProfitChaserEngine
from ..integration.signal_adapter import GoldPilotSignalAdapter, PendingContractSignalAdapter
from ..integration.telegram_client import TelegramClient
from ..storage.persistence import PersistenceStore
from .bridge import DashboardBridge
from .secrets_store import SecretStore
from .state import DashboardState
from .telegram import TelegramNotifier


class EngineAlreadyRunning(RuntimeError):
    """Raised when another engine worker already holds the local lock."""


class EngineController:
    def __init__(
        self,
        root_dir: Path,
        *,
        config: Optional[GPCConfig] = None,
        store: Optional[PersistenceStore] = None,
        engine_builder: Optional[Callable[[DashboardBridge, PersistenceStore, TelegramClient], Any]] = None,
        signal_adapter: Optional[GoldPilotSignalAdapter] = None,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.config = config or GPCConfig.from_env(self.root_dir)
        self.runtime_dir = self.config.runtime_dir
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.runtime_dir / "engine.lock"

        self.store = store or PersistenceStore(self.config.db_path)
        self.secret_store = SecretStore(self.runtime_dir)
        self.state = DashboardState(store=self.store)
        self.telegram_client = TelegramClient(
            self.secret_store.load,
            timeout_seconds=self.config.telegram_timeout_seconds,
            max_retries=self.config.telegram_max_retries,
            retry_base_seconds=self.config.telegram_retry_base_seconds,
        )
        self.notifier = TelegramNotifier(self.secret_store, self.state, client=self.telegram_client)
        self.signal_adapter = signal_adapter or PendingContractSignalAdapter()
        self._engine_builder = engine_builder

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused = False
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        self._lock_token: Optional[str] = None
        self.bridge = DashboardBridge(
            self.state,
            self.notifier,
            self._is_paused,
            signal_guard=self._lock,
            signal_adapter=self.signal_adapter,
        )

        self.symbol = self.config.symbol
        self.timeframe = "M1 → M15 / H1"
        self.interval = self.config.evaluation_interval_seconds

        public = self.secret_store.public_config()
        self.state.update(
            symbol=self.symbol,
            timeframe=self.timeframe,
            cycle_interval_seconds=self.config.evaluation_interval_seconds,
            reassessment_interval_seconds=self.config.reassessment_interval_seconds,
            telegram_configured=public["configured"],
            telegram_chat_id=public["chat_id"],
            telegram_status="Configured; not yet verified" if public["configured"] else "Not configured",
            signal_contract=self.signal_adapter.contract_info(),
            strategy_available=True,
        )

    def _is_paused(self) -> bool:
        with self._lock:
            return self._paused or self._stop_event.is_set()

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return ctypes.get_last_error() != 87
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    def _acquire_engine_lock(self) -> None:
        token = f"{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex}"
        for attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(token)
                self._lock_token = token
                return
            except FileExistsError:
                try:
                    existing = self.lock_path.read_text(encoding="utf-8").strip()
                    pid = int(existing.split(":", 1)[0])
                except Exception:
                    pid = -1
                if self._pid_alive(pid):
                    raise EngineAlreadyRunning(f"An engine worker already holds the local engine lock (PID {pid}).")
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError:
                    raise EngineAlreadyRunning(f"A stale engine lock could not be cleared: {self.lock_path}")
                if attempt == 1:
                    break
        raise EngineAlreadyRunning("Could not acquire the local engine lock.")

    def _release_engine_lock(self) -> None:
        token, self._lock_token = self._lock_token, None
        if token:
            try:
                if self.lock_path.read_text(encoding="utf-8").strip() == token:
                    self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {"ok": False, "message": "The engine is already starting or running."}
            self._stop_event = threading.Event()
            self._paused = False
            self._stopping = False
            self.state.update(
                system_status=EngineState.INITIALIZING.value,
                paused=False,
                control_message="Start requested; initializing Gold Profit Chaser strategy engine...",
                last_error=None,
            )
            self.state.log("INFO", "Start requested from dashboard.")
            self._thread = threading.Thread(target=self._worker, name="gpc-engine-worker", daemon=True)
            self._thread.start()
            return {"ok": True, "message": "Strategy engine start initiated."}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._paused = False
                self._stopping = False
                self.state.update(
                    system_status=EngineState.STOPPED.value,
                    paused=False,
                    mt5_connected=False,
                    next_cycle_at=None,
                    control_message="System is stopped.",
                )
                return {"ok": True, "message": "System is already stopped."}
            self._stopping = True
            self._paused = True
            self._stop_event.set()
            self.state.update(
                system_status=EngineState.STOPPING.value,
                paused=True,
                control_message="Stopping engine worker and releasing MT5 resources...",
            )
            self.state.log("INFO", "Stop requested from dashboard.")
            thread = self._thread

        thread.join(timeout=5.0)
        still_running = thread.is_alive()
        if not still_running:
            self.state.update(
                system_status=EngineState.STOPPED.value,
                paused=False,
                mt5_connected=False,
                next_cycle_at=None,
                control_message="System stopped cleanly.",
            )
        return {
            "ok": True,
            "message": "Stop requested; worker is finishing shutdown." if still_running else "System stopped cleanly.",
        }

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                return {"ok": False, "message": "Start the engine before pausing."}
            current_status = self.state.snapshot().get("system_status")
            if current_status in {EngineState.STOPPING.value, EngineState.STOPPED.value}:
                return {"ok": False, "message": "Engine is stopping or stopped."}
            self._paused = True
            self.state.update(
                system_status=EngineState.PAUSED.value,
                paused=True,
                strategy_evaluation="Paused",
                control_message="Engine paused; new strategy evaluations and signal generation are halted.",
            )
            self.state.log("WARNING", "Engine paused from dashboard.")
            return {"ok": True, "message": "Engine paused safely."}

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                return {"ok": False, "message": "Start the engine before resuming."}
            if self._stopping or self._stop_event.is_set():
                return {"ok": False, "message": "Engine is shutting down and cannot resume."}
            self._paused = False
            self.state.update(
                system_status=EngineState.RUNNING.value,
                paused=False,
                control_message="Engine resumed; continuing 2-minute evaluation cycle without duplicating prior signals.",
            )
            self.state.log("INFO", "Engine resumed from dashboard.")
            return {"ok": True, "message": "Engine resumed safely."}

    def save_telegram(self, token: str, chat_id: str) -> dict[str, Any]:
        self.secret_store.save(token, chat_id)
        public = self.secret_store.public_config()
        self.state.update(
            telegram_configured=True,
            telegram_chat_id=public["chat_id"],
            telegram_status="Configured; verification pending",
        )
        self.state.log("INFO", "Telegram credentials saved using the local secure credential store.")
        return {"ok": True, "message": "Telegram credentials saved securely.", "telegram": public}

    def check_telegram(self) -> dict[str, Any]:
        result = self.notifier.check_connection()
        return {"ok": bool(result.get("ok")), "message": result.get("detail", ""), "result": result}

    def test_telegram(self) -> dict[str, Any]:
        result = self.notifier.send("Gold Profit Chaser test message. Telegram delivery is configured and reachable.")
        return {"ok": result["ok"], "message": result["detail"]}

    def _load_plugin_factory(self) -> Optional[Callable[..., Any]]:
        spec = os.environ.get("GPC_ENGINE_FACTORY", "").strip()
        if not spec:
            return None
        engine_path = os.environ.get("GPC_ENGINE_PATH", "").strip()
        if engine_path:
            import sys

            path = str(Path(engine_path).expanduser().resolve())
            if path not in sys.path:
                sys.path.insert(0, path)
        if ":" not in spec:
            raise RuntimeError("GPC_ENGINE_FACTORY must be in module:callable format.")
        module_name, attr_name = spec.split(":", 1)
        module = importlib.import_module(module_name)
        factory = getattr(module, attr_name)
        if not callable(factory):
            raise RuntimeError("Configured GPC_ENGINE_FACTORY is not callable.")
        return factory

    def _build_default_engine(self) -> GoldProfitChaserEngine:
        if self._engine_builder is not None:
            return self._engine_builder(self.bridge, self.store, self.telegram_client)
        return GoldProfitChaserEngine(
            config=self.config,
            bridge=self.bridge,
            store=self.store,
            telegram_client=self.telegram_client,
            signal_adapter=self.signal_adapter,
        )

    def _worker(self) -> None:
        try:
            self._acquire_engine_lock()
            factory = self._load_plugin_factory()
            if factory:
                plugin = factory(self.bridge)
                run = getattr(plugin, "run", None)
                if not callable(run):
                    raise RuntimeError("Engine plugin must return an object with run(stop_event).")
                self.state.update(
                    system_status=EngineState.RUNNING.value,
                    strategy_available=True,
                    mode=f"Custom engine plugin: {os.environ.get('GPC_ENGINE_FACTORY')}",
                    started_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    control_message="Custom strategy engine plugin is running.",
                )
                self.state.log("INFO", "Custom strategy engine plugin started.")
                run(self._stop_event)
            else:
                engine = self._build_default_engine()
                engine.run(self._stop_event)
        except EngineAlreadyRunning as exc:
            self.state.update(
                system_status=EngineState.ERROR.value,
                last_error=str(exc),
                control_message=str(exc),
                mt5_connected=False,
                next_cycle_at=None,
            )
            self.state.log("ERROR", str(exc))
        except Exception as exc:
            self.state.update(
                system_status=EngineState.ERROR.value,
                last_error=str(exc),
                control_message=f"Engine error: {exc}",
                mt5_connected=False,
                next_cycle_at=None,
            )
            self.state.log("ERROR", f"Engine worker failed: {exc}")
        finally:
            self._release_engine_lock()
            with self._lock:
                stopping = self._stop_event.is_set()
                snap = self.state.snapshot()
                if stopping:
                    self.state.update(
                        system_status=EngineState.STOPPED.value,
                        paused=False,
                        mt5_connected=False,
                        next_cycle_at=None,
                        control_message="System stopped cleanly.",
                    )
                elif snap.get("system_status") not in {EngineState.ERROR.value, EngineState.STOPPED.value}:
                    self.state.update(
                        system_status=EngineState.STOPPED.value,
                        paused=False,
                        mt5_connected=False,
                        next_cycle_at=None,
                        control_message="Engine worker exited.",
                    )
                else:
                    self.state.update(paused=False, mt5_connected=False, next_cycle_at=None)
                self._paused = False
                self._stopping = False
            if stopping:
                self.state.log("INFO", "Engine worker stopped cleanly.")
