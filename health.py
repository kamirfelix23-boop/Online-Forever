"""Health tracking and the HTTP endpoint monitored by cron-job.org / Render."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

log = logging.getLogger("online-forever.health")


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HealthState:
    """Thread-safe gateway health shared between the asyncio loop and HTTP thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._ready = False
        self._user_id: Optional[str] = None
        self._connected_since: Optional[float] = None
        self._last_ack: Optional[float] = None  # monotonic clock
        self._last_ack_wall: Optional[float] = None  # wall clock for diagnostics
        self._heartbeat_interval: float = 41.25
        self._sessions = 0
        self._resumes = 0
        self._status = "online"
        self._text = ""
        self._fatal: Optional[str] = None
        self._last_command_at: Optional[float] = None

    # --- writers (called from the asyncio loop / startup) ---
    def set_presence(self, status: str, text: str) -> None:
        with self._lock:
            self._status = status
            self._text = text

    def set_interval(self, seconds: float) -> None:
        with self._lock:
            self._heartbeat_interval = float(seconds)

    def mark_connecting(self) -> None:
        with self._lock:
            self._ready = False

    def mark_ready(self, user_id: str) -> None:
        now = time.time()
        with self._lock:
            self._ready = True
            self._user_id = user_id
            if self._connected_since is None:
                self._connected_since = now
            self._last_ack = time.monotonic()
            self._last_ack_wall = now
            self._sessions += 1
            self._fatal = None

    def mark_resumed(self) -> None:
        now = time.time()
        with self._lock:
            self._ready = True
            if self._connected_since is None:
                self._connected_since = now
            self._last_ack = time.monotonic()
            self._last_ack_wall = now
            self._sessions += 1
            self._resumes += 1

    def mark_heartbeat_ack(self) -> None:
        with self._lock:
            self._last_ack = time.monotonic()
            self._last_ack_wall = time.time()

    def mark_disconnected(self) -> None:
        with self._lock:
            self._ready = False
            self._last_ack = None
            self._last_ack_wall = None

    def mark_fatal(self, reason: str) -> None:
        with self._lock:
            self._ready = False
            self._fatal = reason

    def mark_command(self) -> None:
        with self._lock:
            self._last_command_at = time.time()

    # --- reader ---
    def snapshot(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            fresh = (
                self._ready
                and self._last_ack is not None
                and (now_mono - self._last_ack) <= max(90.0, self._heartbeat_interval * 3.0)
            )
            data: dict[str, Any] = {
                "ok": bool(fresh),
                "ready": self._ready,
                "fresh": bool(fresh),
                "user_id": self._user_id,
                "status": self._status,
                "text": self._text,
                "uptime_seconds": round(now_wall - self._started_at, 1),
                "connected": _iso(self._connected_since),
                "connected_seconds": (
                    round(now_wall - self._connected_since, 1)
                    if self._connected_since is not None
                    else None
                ),
                "sessions": self._sessions,
                "resumes": self._resumes,
                "heartbeat_interval": self._heartbeat_interval,
                "heartbeat_ack_age_seconds": (
                    round(max(0.0, now_mono - self._last_ack), 1)
                    if self._last_ack is not None
                    else None
                ),
                "last_heartbeat_ack_at": _iso(self._last_ack_wall),
                "last_command_at": _iso(self._last_command_at),
                "fatal_error": self._fatal,
                "time": _iso(now_wall),
            }
        return data

    def uptime_info(self) -> tuple[float, Optional[datetime], int, int]:
        now = datetime.now(timezone.utc)
        with self._lock:
            uptime = time.time() - self._started_at
            connected = (
                datetime.fromtimestamp(self._connected_since, tz=timezone.utc)
                if self._connected_since is not None
                else None
            )
            return uptime, connected, self._sessions, self._resumes


class HealthHandler(BaseHTTPRequestHandler):
    server_version = "OnlineForever/2.0"

    def _state(self) -> HealthState:
        return self.server.health_state  # type: ignore[attr-defined]

    def _send(self, status_code: int, body: bytes, content_type: str, head_only: bool) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self) -> None:
        self._handle(head_only=False)

    def do_HEAD(self) -> None:
        self._handle(head_only=True)

    def _handle(self, head_only: bool) -> None:
        path = self.path.split("?", 1)[0]
        snapshot = self._state().snapshot()

        if path == "/healthz":
            code = 200 if snapshot["ok"] else 503
            # Compact JSON so cron-job.org's `"ok":true` substring check matches.
            body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(code, body, "application/json; charset=utf-8", head_only)
            return

        if path == "/status":
            body = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8", head_only)
            return

        if path in ("/", "/index.html"):
            state_word = "ONLINE" if snapshot["ok"] else ("FATAL" if snapshot["fatal_error"] else "RECONNECTING")
            text = (
                "Online Forever\n"
                f"Bot: {state_word}\n"
                f"Status: {snapshot['status']}\n"
                f"Text: {snapshot['text']}\n"
                f"Uptime: {snapshot['uptime_seconds']}s\n"
                f"Sessions: {snapshot['sessions']} · Resumes: {snapshot['resumes']}\n"
                f"Time: {snapshot['time']}"
            )
            if snapshot["fatal_error"]:
                text += f"\nFatal: {snapshot['fatal_error']}"
            self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8", head_only)
            return

        self._send(404, b"not found\n", "text/plain; charset=utf-8", head_only)

    def log_message(self, format: str, *args: Any) -> None:
        return


class HealthServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], health_state: HealthState) -> None:
        self.health_state = health_state
        super().__init__(address, HealthHandler)


def start_health_server(port: int, health_state: HealthState) -> HealthServer:
    """Create the server (raises OSError if the port is taken)."""
    return HealthServer(("0.0.0.0", port), health_state)


def serve_health_in_thread(server: HealthServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, name="health-http", daemon=True)
    thread.start()
    return thread
