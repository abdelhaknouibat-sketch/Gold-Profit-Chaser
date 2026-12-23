"""Local dashboard entrypoint for Gold Profit Chaser (Windows & cross-platform dev)."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import sys

from gold_profit_chaser.config import GPCConfig
from gold_profit_chaser.dashboard.controller import EngineController
from gold_profit_chaser.dashboard.server import serve
from gold_profit_chaser.integration.signal_adapter import GOLDPILOT_CONTRACT_STATUS


def _warn_if_not_venv() -> None:
    """Warn clearly if launched outside the project's .venv interpreter."""
    in_venv = (sys.prefix != getattr(sys, "base_prefix", sys.prefix))
    if not in_venv and os.environ.get("GPC_ALLOW_SYSTEM_PYTHON", "").lower() not in {"1", "true"}:
        print(
            "[WARNING] Not running inside .venv. On Windows, launch via start_dashboard.bat "
            "or .venv\\Scripts\\python.exe run_dashboard.py.",
            file=sys.stderr,
        )


def main() -> int:
    root = Path(__file__).resolve().parent
    config = GPCConfig.from_env(root)

    parser = argparse.ArgumentParser(description="Gold Profit Chaser local dashboard and strategy engine")
    parser.add_argument("--host", default=config.dashboard_host, help="Local bind address (127.0.0.1/localhost only)")
    parser.add_argument("--port", type=int, default=config.dashboard_port, help="Local HTTP port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically")
    args = parser.parse_args()

    if args.host not in {"127.0.0.1", "localhost"}:
        print("Error: Dashboard must bind strictly to 127.0.0.1 or localhost.", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _warn_if_not_venv()

    # Rebuild config if CLI overrides host/port
    effective_config = config
    if args.host != config.dashboard_host or args.port != config.dashboard_port:
        from dataclasses import replace
        effective_config = replace(config, dashboard_host=args.host, dashboard_port=args.port)
        effective_config.validate()

    controller = EngineController(root, config=effective_config)

    def _handle_sigterm(_signum, _frame) -> None:
        logging.getLogger(__name__).info("Shutdown signal received; stopping engine cleanly...")
        controller.stop()
        raise SystemExit(0)

    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except Exception:
            pass

    url = f"http://127.0.0.1:{args.port}"
    print("=" * 64)
    print(f" Gold Profit Chaser Dashboard: {url}")
    print(f" Python: {sys.executable}")
    print(f" Instrument: {effective_config.symbol} (M1 source -> derived M15 / H1)")
    print(f" Cadence: eval every {effective_config.evaluation_interval_seconds}s | reassess every {effective_config.reassessment_interval_seconds}s")
    print(f" Persistence: {effective_config.db_path}")
    print(f" GoldPilot Contract: {GOLDPILOT_CONTRACT_STATUS}")
    print(" Press Start in the dashboard to launch the real strategy engine.")
    print(" Press Ctrl+C here to shut down cleanly.")
    print("=" * 64)

    try:
        serve(controller, host=args.host, port=args.port, open_browser=not args.no_browser)
    except OSError as exc:
        print(f"Could not start dashboard at {url}: {exc}", file=sys.stderr)
        print("Close any previous dashboard window or choose another port with --port.", file=sys.stderr)
        return 2
    finally:
        try:
            controller.store.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
