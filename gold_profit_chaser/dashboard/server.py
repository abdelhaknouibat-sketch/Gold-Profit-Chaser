"""Local-only HTTP API and static asset server for the GPC dashboard."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import webbrowser

from .controller import EngineController

LOG = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).with_name("static")


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, controller: EngineController):
        self.controller = controller
        super().__init__(address, handler)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = bytes(payload)
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:",
        )
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("Requests must use Content-Type: application/json.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid Content-Length.")
        if length < 0 or length > 16384:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("JSON request body must be an object.")
        return value

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urlparse(origin)
        return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}

    def _limit(self, query: dict[str, list[str]], default: int = 100) -> int:
        raw = (query.get("limit") or [str(default)])[0]
        try:
            return max(1, min(500, int(raw)))
        except ValueError:
            return default

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        controller = self.server.controller

        if path == "/api/status":
            data = controller.state.snapshot()
            data["telegram_config"] = controller.secret_store.public_config()
            self._send(200, data)
            return
        if path == "/api/history":
            self._send(200, controller.state.history())
            return
        if path == "/api/signals":
            limit = self._limit(query, 100)
            self._send(200, {"signals": [s.to_dict() for s in controller.store.list_signals(limit=limit)]})
            return
        if path == "/api/evaluations":
            limit = self._limit(query, 100)
            self._send(200, {"evaluations": controller.store.list_evaluations(limit=limit)})
            return
        if path == "/api/reassessments":
            limit = self._limit(query, 100)
            self._send(200, {"reassessments": controller.store.list_reassessments(limit=limit)})
            return
        if path == "/api/health":
            self._send(200, {
                "ok": True,
                "service": "Gold Profit Chaser Local Dashboard",
                "system_status": controller.state.snapshot().get("system_status"),
            })
            return

        assets = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css"}
        filename = assets.get(path)
        if not filename:
            self._send(404, {"error": "Not found"})
            return
        file_path = STATIC_DIR / filename
        try:
            body = file_path.read_bytes()
        except OSError:
            self._send(500, {"error": f"Dashboard asset missing: {filename}"})
            return
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript"}:
            content_type += "; charset=utf-8"
        self._send(200, body, content_type)

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_origin():
            self._send(403, {"ok": False, "message": "Cross-origin request blocked."})
            return
        try:
            body = self._read_json()
            path = urlparse(self.path).path
            controller = self.server.controller
            if path == "/api/control/start":
                result = controller.start()
            elif path == "/api/control/stop":
                result = controller.stop()
            elif path == "/api/control/pause":
                result = controller.pause()
            elif path == "/api/control/resume":
                result = controller.resume()
            elif path == "/api/settings/telegram":
                result = controller.save_telegram(str(body.get("bot_token", "")), str(body.get("chat_id", "")))
            elif path == "/api/telegram/check":
                result = controller.check_telegram()
            elif path == "/api/telegram/test":
                result = controller.test_telegram()
            else:
                self._send(404, {"ok": False, "message": "Not found"})
                return
            self._send(200 if result.get("ok") else 409, result)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"ok": False, "message": str(exc)})
        except Exception as exc:
            LOG.exception("Dashboard request failed")
            self._send(500, {"ok": False, "message": str(exc)})


def serve(
    controller: EngineController,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("For safety, the dashboard must bind to localhost only.")
    httpd = DashboardHTTPServer((host, port), DashboardHandler, controller)
    url = f"http://127.0.0.1:{httpd.server_port}"
    LOG.info("Dashboard listening at %s", url)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            LOG.warning("Could not open a browser automatically. Visit %s", url)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        LOG.info("Dashboard shutdown requested.")
    finally:
        try:
            controller.stop()
        finally:
            try:
                controller.bridge.shutdown()
            except Exception:
                pass
            httpd.server_close()
