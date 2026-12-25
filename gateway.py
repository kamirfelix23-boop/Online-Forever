"""Discord selfbot gateway: resilient session, presence manager and DM commands."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import random
import time
from collections import deque
from typing import Any, Optional

import requests
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from commands import (
    HELP_MSG,
    STATUS_CHANGE_REPLIES,
    STATUS_LABELS,
    ParsedCommand,
    diag_reply,
    parse_command,
    status_reply,
    uptime_reply,
    validate_status_text,
)
from config import Config
from health import HealthState
from state import PresenceState, save_state

log = logging.getLogger("online-forever.gateway")

GATEWAY_URL = "wss://gateway.discord.gg"
GATEWAY_VERSION = "10"
API_BASE = "https://discord.com/api/v10"
MAX_GATEWAY_MESSAGE_SIZE = 4 * 1024 * 1024
MAX_DM_LENGTH = 2000
DM_CACHE_LIMIT = 64

# Close codes that are worth retrying. Everything else is fatal.
FATAL_CLOSE_CODES = {4004, 4010, 4011, 4012, 4013, 4014}
SESSION_RESET_CLOSE_CODES = {4007, 4009}

PRESENCE_WINDOW_SECONDS = 60.0
PRESENCE_MAX_SENDS = 4
# Re-assert presence periodically: Discord drops a gateway-set custom status
# when another session (official client) updates the account's presence.
PRESENCE_REFRESH_SECONDS = 60.0
ACK_TIMEOUT_SECONDS = 20.0
GATEWAY_HELLO_TIMEOUT = 15.0

REST_ATTEMPTS = 3
REST_BACKOFF_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 60.0
MAX_RECONNECT_BACKOFF_SECONDS = 60.0


class FatalGatewayError(Exception):
    """Token rejected or protocol refused: retrying cannot fix it."""


def close_code(exc: BaseException) -> Optional[int]:
    """Extract a WebSocket close code across websockets legacy/new APIs."""
    for side in ("rcvd", "sent"):
        frame = getattr(exc, side, None)
        code = getattr(frame, "code", None) if frame is not None else None
        if isinstance(code, int):
            return code
    code = getattr(exc, "code", None)  # legacy websockets < 14
    return code if isinstance(code, int) else None


def build_presence_payload(status: str, text: str) -> dict[str, Any]:
    activities: list[dict[str, Any]] = []
    if text:
        activities.append(
            {
                "name": "Custom Status",
                "type": 4,
                "state": text,
                "emoji": None,
                "id": "custom",
            }
        )
    return {
        "op": 3,
        "d": {
            "since": None,
            "activities": activities,
            "status": status,
            "afk": False,
        },
    }


# Proto settings are edited as whole sections; unknown fields and other
# sections must survive a PATCH so the client does not reset user settings.
PROTO_SETTINGS_TYPE = 1
PROTO_SETTINGS_PATH = f"/users/@me/settings-proto/{PROTO_SETTINGS_TYPE}"
_FIELD_VERSIONS = 1
_FIELD_STATUS_SECTION = 11
_FIELD_STATUS_VALUE = 1
_FIELD_CUSTOM_STATUS = 2
_FIELD_CUSTOM_TEXT = 1
_FIELD_CUSTOM_EMOJI_ID = 2
_FIELD_CUSTOM_EMOJI_NAME = 3
_FIELD_CUSTOM_EXPIRES_AT = 4
_FIELD_DATA_VERSION = 3


def _encode_varint(value: int) -> bytes:
    if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
        raise ValueError("varint out of range")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _decode_varint(data: bytes, pos: int = 0) -> tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(10):
        if pos >= len(data):
            raise ValueError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            if result > 0xFFFFFFFFFFFFFFFF:
                raise ValueError("varint overflow")
            return result, pos
        shift += 7
    raise ValueError("varint too long")


def _parse_proto_fields(data: bytes) -> list[tuple[int, int, Any]]:
    """Parse protobuf wire fields: varint values are ints, others raw bytes."""
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    while pos < len(data):
        key, pos = _decode_varint(data, pos)
        number = key >> 3
        wire = key & 0x07
        if number <= 0:
            raise ValueError("invalid field number")
        if wire == 0:
            value, pos = _decode_varint(data, pos)
        elif wire == 1:
            if pos + 8 > len(data):
                raise ValueError("truncated fixed64")
            value = data[pos : pos + 8]
            pos += 8
        elif wire == 2:
            length, pos = _decode_varint(data, pos)
            if length > len(data) - pos:
                raise ValueError("truncated length-delimited field")
            value = data[pos : pos + length]
            pos += length
        elif wire == 5:
            if pos + 4 > len(data):
                raise ValueError("truncated fixed32")
            value = data[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        fields.append((number, wire, value))
    return fields


def _encode_proto_field(number: int, wire: int, value: Any) -> bytes:
    tag = _encode_varint((number << 3) | wire)
    if wire == 0:
        return tag + _encode_varint(int(value))
    if wire == 1:
        if len(value) != 8:
            raise ValueError("fixed64 requires 8 bytes")
        return tag + value
    if wire == 2:
        return tag + _encode_varint(len(value)) + value
    if wire == 5:
        if len(value) != 4:
            raise ValueError("fixed32 requires 4 bytes")
        return tag + value
    raise ValueError(f"unsupported wire type {wire}")


def _find_proto_field(fields: list[tuple[int, int, Any]], number: int):
    for field in reversed(fields):
        if field[0] == number:
            return field
    return None


def _len_field(fields: list[tuple[int, int, Any]], number: int) -> Optional[bytes]:
    field = _find_proto_field(fields, number)
    if field is None or field[1] != 2:
        return None
    return field[2]


def _merge_proto_fields(
    data: bytes, updates: dict[int, Optional[tuple[int, Any]]]
) -> bytes:
    """Replace selected fields in place, keep every other field, append new."""
    out: list[bytes] = []
    seen: set[int] = set()
    for number, wire, value in _parse_proto_fields(data):
        update = updates.get(number)
        if update is not None and number in seen:
            continue
        if number in updates:
            seen.add(number)
            if update is not None:
                out.append(_encode_proto_field(number, update[0], update[1]))
            continue
        out.append(_encode_proto_field(number, wire, value))
    for number, update in updates.items():
        if number not in seen and update is not None:
            out.append(_encode_proto_field(number, update[0], update[1]))
    return b"".join(out)


def _encode_string_value(text: str) -> bytes:
    if not text:
        return b""
    return _encode_proto_field(1, 2, text.encode("utf-8"))


def _decode_string_value(payload: bytes) -> str:
    fields = _parse_proto_fields(payload)
    field = _find_proto_field(fields, 1)
    if field is None:
        return ""
    if field[1] != 2:
        raise ValueError("StringValue value is not length-delimited")
    return field[2].decode("utf-8", errors="replace")


def _merge_custom_status(existing: Optional[bytes], text: str) -> Optional[bytes]:
    if not text:
        return None
    updates: dict[int, Optional[tuple[int, Any]]] = {
        _FIELD_CUSTOM_TEXT: (2, text.encode("utf-8")),
        # The selfbot sets text only: no emoji and no expiry.
        _FIELD_CUSTOM_EMOJI_ID: None,
        _FIELD_CUSTOM_EMOJI_NAME: None,
        _FIELD_CUSTOM_EXPIRES_AT: None,  # never-expiring custom status
    }
    return _merge_proto_fields(existing or b"", updates)


def _merge_status_section(existing: Optional[bytes], status: str, text: str) -> bytes:
    fields = _parse_proto_fields(existing or b"")
    existing_custom = _len_field(fields, _FIELD_CUSTOM_STATUS)
    custom = _merge_custom_status(existing_custom, text)
    updates: dict[int, Optional[tuple[int, Any]]] = {
        _FIELD_STATUS_VALUE: (2, _encode_string_value(status)),
        _FIELD_CUSTOM_STATUS: (2, custom) if custom is not None else None,
    }
    return _merge_proto_fields(existing or b"", updates)


def merge_settings_payload(existing: bytes, status: str, text: str) -> bytes:
    """Return PreloadedUserSettings bytes with status section merged in."""
    top = _parse_proto_fields(existing)
    status_payload = _len_field(top, _FIELD_STATUS_SECTION)
    merged_status = _merge_status_section(status_payload, status, text)
    return _merge_proto_fields(
        existing, {_FIELD_STATUS_SECTION: (2, merged_status)}
    )


def decode_settings_data_version(existing: bytes) -> Optional[int]:
    """Read Versions.data_version from PreloadedUserSettings bytes."""
    try:
        top = _parse_proto_fields(existing)
        versions_payload = _len_field(top, _FIELD_VERSIONS)
        if versions_payload is None:
            return None
        versions = _parse_proto_fields(versions_payload)
        field = _find_proto_field(versions, _FIELD_DATA_VERSION)
        if field is None or field[1] != 0:
            return None
        return int(field[2])
    except (ValueError, TypeError):
        return None


def settings_match_status(existing: bytes, status: str, text: str) -> bool:
    """True when the stored custom status equals the desired one, no expiry."""
    try:
        top = _parse_proto_fields(existing)
        status_payload = _len_field(top, _FIELD_STATUS_SECTION)
        if status_payload is None:
            return False
        fields = _parse_proto_fields(status_payload)
        status_field = _find_proto_field(fields, _FIELD_STATUS_VALUE)
        current_status = ""
        if status_field is not None:
            if status_field[1] != 2:
                return False
            current_status = _decode_string_value(status_field[2])
        if current_status != status:
            return False
        custom_payload = _len_field(fields, _FIELD_CUSTOM_STATUS)
        if not text:
            return custom_payload is None
        if custom_payload is None:
            return False
        custom_fields = _parse_proto_fields(custom_payload)
        text_field = _find_proto_field(custom_fields, _FIELD_CUSTOM_TEXT)
        current_text = ""
        if text_field is not None:
            if text_field[1] != 2:
                return False
            current_text = text_field[2].decode("utf-8", errors="replace")
        has_expiry = _find_proto_field(custom_fields, _FIELD_CUSTOM_EXPIRES_AT) is not None
        has_emoji = (
            _find_proto_field(custom_fields, _FIELD_CUSTOM_EMOJI_ID) is not None
            or _find_proto_field(custom_fields, _FIELD_CUSTOM_EMOJI_NAME) is not None
        )
        return current_text == text and not has_expiry and not has_emoji
    except (ValueError, TypeError):
        return False


class DiscordREST:
    """Synchronous REST helper; every call is dispatched via asyncio.to_thread."""

    def __init__(self, token: str) -> None:
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": token,
                "User-Agent": "OnlineForever/2.0 (selfbot)",
            }
        )
        self._dm_channels: dict[str, str] = {}

    def close(self) -> None:
        self._session.close()

    @staticmethod
    def _retry_after(resp: requests.Response) -> float:
        seconds = 1.0
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("retry_after") is not None:
                seconds = float(body["retry_after"])
        except (ValueError, TypeError, AttributeError):
            pass
        if not math.isfinite(seconds):
            seconds = 1.0
        return min(max(seconds, 0.5), MAX_RETRY_AFTER_SECONDS)

    def _request(
        self,
        method: str,
        path: str,
        json_body: Optional[dict[str, Any]] = None,
    ) -> Optional[requests.Response]:
        """Perform one REST call with bounded retries for 429, 5xx and transport errors.

        Returns the last response for non-retryable statuses, or None when every
        attempt raised a transport error.
        """
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        for attempt in range(REST_ATTEMPTS):
            last = attempt + 1 >= REST_ATTEMPTS
            try:
                resp = self._session.request(
                    method, url, json=json_body, timeout=10
                )
            except requests.RequestException as exc:
                log.warning("%s %s failed: %s", method, path, type(exc).__name__)
                if not last:
                    time.sleep(REST_BACKOFF_SECONDS * (2 ** attempt))
                    continue
                return None
            if resp.status_code == 429 and not last:
                delay = self._retry_after(resp)
                log.warning("%s %s rate limited; retrying in %.2fs", method, path, delay)
                time.sleep(delay)
                continue
            if resp.status_code >= 500 and not last:
                delay = REST_BACKOFF_SECONDS * (2 ** attempt)
                log.warning(
                    "%s %s returned HTTP %s; retrying in %.2fs",
                    method,
                    path,
                    resp.status_code,
                    delay,
                )
                time.sleep(delay)
                continue
            return resp
        return None

    def verify_token(self) -> tuple[Optional[str], bool]:
        """Return (user_id, fatal). Fatal is True only on HTTP 401."""
        resp = self._request("GET", "/users/@me")
        if resp is None:
            return None, False
        if resp.status_code == 200:
            try:
                return str(resp.json()["id"]), False
            except (ValueError, KeyError, TypeError):
                return None, False
        if resp.status_code == 401:
            return None, True
        log.warning("Token check returned HTTP %s; continuing", resp.status_code)
        return None, False

    def get_proto_settings(self) -> Optional[dict[str, Any]]:
        resp = self._request("GET", PROTO_SETTINGS_PATH)
        if resp is None:
            return None
        if resp.status_code != 200:
            log.warning("Settings fetch returned HTTP %s", resp.status_code)
            return None
        try:
            body = resp.json()
        except (ValueError, TypeError):
            return None
        if not isinstance(body, dict) or not isinstance(body.get("settings"), str):
            return None
        return body

    def edit_proto_settings(
        self, settings: str, required_data_version: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        payload: dict[str, Any] = {"settings": settings}
        if required_data_version is not None:
            payload["required_data_version"] = int(required_data_version)
        resp = self._request("PATCH", PROTO_SETTINGS_PATH, payload)
        if resp is None:
            return None
        if resp.status_code not in (200, 201, 204):
            log.warning("Settings edit returned HTTP %s", resp.status_code)
            return None
        if resp.status_code == 204:
            return {}
        try:
            body = resp.json()
        except (ValueError, TypeError):
            return {}
        return body if isinstance(body, dict) else {}

    def ping_ms(self) -> Optional[float]:
        started = time.monotonic()
        resp = self._request("GET", "/users/@me")
        if resp is None or resp.status_code != 200:
            return None
        return (time.monotonic() - started) * 1000.0

    def _create_dm(self, user_id: str) -> Optional[str]:
        resp = self._request(
            "POST", "/users/@me/channels", {"recipient_id": user_id}
        )
        if resp is None:
            return None
        if resp.status_code not in (200, 201):
            log.warning("DM channel creation returned HTTP %s", resp.status_code)
            return None
        try:
            channel_id = str(resp.json()["id"])
        except (ValueError, KeyError, TypeError):
            return None
        if len(self._dm_channels) >= DM_CACHE_LIMIT:
            self._dm_channels.pop(next(iter(self._dm_channels)))
        self._dm_channels[user_id] = channel_id
        return channel_id

    def _post_message(self, channel_id: str, content: str) -> Optional[requests.Response]:
        return self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            {"content": content[:MAX_DM_LENGTH]},
        )

    def send_dm(self, user_id: str, content: str) -> bool:
        if not content:
            return False
        channel_id = self._dm_channels.get(user_id) or self._create_dm(user_id)
        if not channel_id:
            return False
        for attempt in range(2):
            resp = self._post_message(channel_id, content)
            if resp is None:
                return False
            if resp.status_code in (200, 201):
                return True
            if resp.status_code == 404 and attempt == 0:
                # Stale DM channel cache: recreate once.
                self._dm_channels.pop(user_id, None)
                channel_id = self._create_dm(user_id)
                if not channel_id:
                    return False
                continue
            log.warning("DM send returned HTTP %s", resp.status_code)
            return False
        return False


class PresenceSender:
    """Serializes op 3 presence updates and stays inside Discord's rate window."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._sends: deque[float] = deque()

    def reset(self) -> None:
        self._sends.clear()

    async def send(self, ws: Any, state: PresenceState) -> None:
        async with self._lock:
            now = time.monotonic()
            while self._sends and now - self._sends[0] > PRESENCE_WINDOW_SECONDS:
                self._sends.popleft()
            if len(self._sends) >= PRESENCE_MAX_SENDS:
                delay = PRESENCE_WINDOW_SECONDS - (now - self._sends[0]) + 0.5
                log.info("Presence rate window full; waiting %.1fs", delay)
                await asyncio.sleep(max(0.0, delay))
                now = time.monotonic()
                while self._sends and now - self._sends[0] > PRESENCE_WINDOW_SECONDS:
                    self._sends.popleft()
            payload = build_presence_payload(state.status, state.text)
            await ws.send(json.dumps(payload))
            self._sends.append(time.monotonic())


class DiscordGateway:
    def __init__(
        self,
        cfg: Config,
        state: PresenceState,
        health: HealthState,
        rest: DiscordREST,
        user_id: Optional[str] = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.health = health
        self.rest = rest
        self.user_id = user_id

        self.session_id: Optional[str] = None
        self.resume_url: Optional[str] = None
        self.seq: Optional[int] = None

        self.ws: Any = None
        self.hb_task: Optional[asyncio.Task[None]] = None
        self.presence_task: Optional[asyncio.Task[None]] = None
        self.ack_event = asyncio.Event()
        self.presence = PresenceSender()
        self._requested_reconnect: Optional[str] = None
        self._fast_reconnect = False
        self._command_lock = asyncio.Lock()

    # ------------------------------------------------------------------ helpers
    def clear_session(self) -> None:
        self.session_id = None
        self.resume_url = None
        self.seq = None

    def _gateway_url(self) -> str:
        base = (self.resume_url if (self.session_id and self.resume_url) else GATEWAY_URL).rstrip("/")
        return f"{base}/?v={GATEWAY_VERSION}&encoding=json"

    def consume_fast_reconnect(self) -> bool:
        """True once after an owner-requested reconnect; supervisor skips backoff."""
        if self._fast_reconnect:
            self._fast_reconnect = False
            return True
        return False

    def _identify_payload(self) -> dict[str, Any]:
        return {
            "op": 2,
            "d": {
                "token": self.cfg.token,
                "properties": {
                    "os": "Windows",
                    "browser": "Chrome",
                    "device": "",
                },
                "compress": False,
                "presence": {
                    "since": None,
                    "activities": build_presence_payload(self.state.status, self.state.text)["d"]["activities"],
                    "status": self.state.status,
                    "afk": False,
                },
            },
        }

    def _resume_payload(self) -> dict[str, Any]:
        return {
            "op": 6,
            "d": {
                "token": self.cfg.token,
                "session_id": self.session_id,
                "seq": self.seq,
            },
        }

    def _sync_status_settings(self) -> None:
        """Persist the desired presence in settings-proto (never-expiring status)."""
        status = self.state.status
        text = self.state.text
        body = self.rest.get_proto_settings()
        if body is None:
            return
        try:
            existing = base64.b64decode(body["settings"], validate=True)
        except (KeyError, TypeError, ValueError):
            log.warning("settings-proto payload was not valid base64; skipping sync")
            return
        if settings_match_status(existing, status, text):
            return
        merged = merge_settings_payload(existing, status, text)
        version = decode_settings_data_version(existing)
        encoded = base64.b64encode(merged).decode("ascii")
        self.rest.edit_proto_settings(encoded, version)

    async def _sync_status_settings_async(self) -> None:
        try:
            await asyncio.to_thread(self._sync_status_settings)
        except Exception as exc:
            # A settings failure must never take the gateway session down.
            log.warning("Custom status settings sync failed: %s: %s", type(exc).__name__, exc)

    async def _apply_presence(self) -> None:
        self.health.set_presence(self.state.status, self.state.text)
        ws = self.ws
        if ws is None:
            return
        try:
            await self.presence.send(ws, self.state)
        except ConnectionClosed:
            log.info("Socket closed while sending presence; will re-apply after resume")
        except Exception as exc:
            log.warning("Presence update failed: %s: %s", type(exc).__name__, exc)
        await self._sync_status_settings_async()

    def _persist(self) -> None:
        save_state(self.cfg.state_file, self.state)

    # ---------------------------------------------------------------- heartbeat
    async def _heartbeat_loop(self, ws: Any, interval: float) -> None:
        try:
            await asyncio.sleep(random.uniform(0.0, interval))
            while True:
                self.ack_event.clear()
                sent_at = time.monotonic()
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
                try:
                    await asyncio.wait_for(self.ack_event.wait(), timeout=ACK_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    log.warning("Heartbeat ACK timed out; forcing reconnect")
                    try:
                        await ws.close(code=4000, reason="heartbeat timeout")
                    except Exception:
                        pass
                    return
                elapsed = time.monotonic() - sent_at
                await asyncio.sleep(max(0.0, interval - elapsed))
        except asyncio.CancelledError:
            raise
        except ConnectionClosed:
            return
        except Exception as exc:
            log.warning("Heartbeat loop stopped: %s: %s", type(exc).__name__, exc)
            return

    async def _stop_heartbeat(self) -> None:
        task = self.hb_task
        self.hb_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _stop_presence_refresh(self) -> None:
        task = self.presence_task
        self.presence_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _presence_refresh_loop(self, ws: Any) -> None:
        """Re-send op 3 on a timer so the custom status stays visible."""
        try:
            while True:
                await asyncio.sleep(PRESENCE_REFRESH_SECONDS)
                if self.ws is not ws:
                    return
                self.health.set_presence(self.state.status, self.state.text)
                await self.presence.send(ws, self.state)
                await self._sync_status_settings_async()
        except asyncio.CancelledError:
            raise
        except ConnectionClosed:
            return
        except Exception as exc:
            log.warning("Presence refresh loop stopped: %s: %s", type(exc).__name__, exc)
            return

    # ----------------------------------------------------------------- session
    async def run_session(self) -> None:
        resuming = bool(self.session_id and self.resume_url)
        url = self._gateway_url()
        self.health.mark_connecting()
        log.info("Connecting to gateway (%s)", "resume" if resuming else "identify")

        async with ws_connect(
            url,
            max_size=MAX_GATEWAY_MESSAGE_SIZE,
            ping_interval=20,
            ping_timeout=20,
            open_timeout=15,
            close_timeout=5,
        ) as ws:
            self.ws = ws
            self.presence.reset()
            try:
                hello_raw = await asyncio.wait_for(ws.recv(), timeout=GATEWAY_HELLO_TIMEOUT)
                hello = json.loads(hello_raw)
                if hello.get("op") != 10:
                    raise RuntimeError(f"expected HELLO (op 10), got op {hello.get('op')}")
                interval = float(hello["d"]["heartbeat_interval"]) / 1000.0
                self.health.set_interval(interval)

                self.ack_event.clear()
                if resuming:
                    await ws.send(json.dumps(self._resume_payload()))
                else:
                    await ws.send(json.dumps(self._identify_payload()))

                self.hb_task = asyncio.create_task(self._heartbeat_loop(ws, interval))
                self.presence_task = asyncio.create_task(self._presence_refresh_loop(ws))
                await self._receive_loop(ws)
            finally:
                self.ws = None
                await self._stop_presence_refresh()
                await self._stop_heartbeat()
                self.health.mark_disconnected()

    async def _receive_loop(self, ws: Any) -> None:
        while True:
            raw = await ws.recv()
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("gateway frame is not an object")
            except (ValueError, TypeError) as exc:
                # A corrupt frame must not tear down a healthy session.
                log.warning("Ignoring malformed gateway frame: %s", exc)
                continue
            op = data.get("op")
            seq = data.get("s")
            if isinstance(seq, int):
                self.seq = seq

            if op == 0:
                event = data.get("t")
                payload = data.get("d")
                if not isinstance(payload, dict):
                    payload = {}
                if event == "READY":
                    await self._on_ready(payload)
                elif event == "RESUMED":
                    self.health.mark_resumed()
                    log.info("Session resumed")
                    await self._apply_presence()
                elif event == "MESSAGE_CREATE":
                    await self._on_message_create(payload)
            elif op == 1:
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
            elif op == 7:
                log.info("Gateway requested reconnect (op 7); resuming")
                return
            elif op == 9:
                resumable = bool(data.get("d"))
                log.info("INVALID_SESSION (resumable=%s)", resumable)
                if not resumable:
                    self.clear_session()
                return
            elif op == 11:
                self.ack_event.set()
                self.health.mark_heartbeat_ack()
            elif op == 10:
                continue

            if self._requested_reconnect is not None:
                mode = self._requested_reconnect
                self._requested_reconnect = None
                self._fast_reconnect = True
                log.info("Owner requested reconnect (%s); closing socket", mode)
                try:
                    # 4000 is resumable; reset() already cleared the session.
                    await ws.close(code=4000, reason=f"requested {mode}")
                except Exception as exc:
                    log.info("Socket close during reconnect: %s", type(exc).__name__)
                return

    async def _on_ready(self, payload: dict[str, Any]) -> None:
        self.session_id = str(payload.get("session_id") or "") or None
        self.resume_url = str(payload.get("resume_gateway_url") or GATEWAY_URL)
        user = payload.get("user") or {}
        if user.get("id"):
            self.user_id = str(user["id"])
        self.health.mark_ready(self.user_id or "unknown")
        log.info("Ready as user %s (session stored)", self.user_id)
        # IDENTIFY presence is not reliably applied to user accounts; send op 3
        # explicitly once the session is READY.
        await self._apply_presence()

    # ---------------------------------------------------------------- commands
    async def _on_message_create(self, payload: dict[str, Any]) -> None:
        if payload.get("guild_id") is not None:
            return  # DMs only
        author = payload.get("author") or {}
        author_id = str(author.get("id") or "")
        if not author_id or author.get("bot"):
            return
        # Self-DMs (author == bot account) are allowed when the owner matches,
        # since the account may message itself on Discord ("notes to self").
        if self.cfg.owner_id and author_id != self.cfg.owner_id:
            log.info("Ignored DM from non-owner %s", author_id)
            return

        parsed = parse_command(payload.get("content") or "")
        if parsed is None:
            return

        log.info("Command: %s", parsed.name)
        self.health.mark_command()
        async with self._command_lock:
            try:
                reply = await self._execute(parsed)
            except Exception:
                log.exception("Command handler crashed")
                reply = "❌ Error interno ejecutando el comando."
            if reply:
                await asyncio.to_thread(self.rest.send_dm, author_id, reply)

    async def _execute(self, cmd: ParsedCommand) -> Optional[str]:
        name = cmd.name

        if name == "set_status":
            new_status = cmd.arg or "online"
            if self.state.status == new_status:
                label = STATUS_LABELS.get(new_status, new_status.upper())
                return f"ℹ️ Ya estás en **{label}**"
            self.state.status = new_status
            self._persist()
            await self._apply_presence()
            return STATUS_CHANGE_REPLIES.get(new_status, "✅ Estado actualizado")

        if name == "set_text":
            cleaned, error = validate_status_text(cmd.arg or "")
            if error:
                return error
            assert cleaned is not None
            self.state.text = cleaned
            self._persist()
            await self._apply_presence()
            return f"📝 Texto personalizado cambiado a: **{cleaned}**"

        if name == "clear_text":
            if not self.state.text:
                return "ℹ️ No hay texto personalizado activo."
            self.state.text = ""
            self._persist()
            await self._apply_presence()
            return "🧹 Texto personalizado eliminado."

        if name == "status":
            return status_reply(self.state.status, self.state.text)

        if name == "help":
            return HELP_MSG

        if name == "ping":
            ms = await asyncio.to_thread(self.rest.ping_ms)
            if ms is None:
                return "❌ No se pudo medir la latencia (API inalcanzable)."
            return f"🏓 Pong! API: **{ms:.0f} ms**"

        if name == "uptime":
            uptime, connected, sessions, resumes = self.health.uptime_info()
            return uptime_reply(uptime, connected, sessions, resumes)

        if name == "diag":
            return diag_reply(self.health.snapshot())

        if name == "reconnect":
            self._requested_reconnect = "resume"
            return "🔄 Reconectando y reanudando la sesión (RESUME)…"

        if name == "reset":
            self.clear_session()
            self._requested_reconnect = "identify"
            return "♻️ Sesión borrada. Reconectando con IDENTIFY (nueva sesión)…"

        return "❓ Comando no reconocido. Usa `rezty help`"


async def _wait_or_stop(stop: Optional[asyncio.Event], seconds: float) -> None:
    if stop is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def run_session_guarded(
    gateway: DiscordGateway, stop: Optional[asyncio.Event]
) -> bool:
    """Run one gateway session; returns False when stop was requested."""
    if stop is None:
        await gateway.run_session()
        return True
    session_task: asyncio.Task[None] = asyncio.create_task(gateway.run_session())
    stop_task: asyncio.Task[bool] = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait(
        {session_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )
    if stop_task in done and session_task not in done:
        session_task.cancel()
        await asyncio.gather(session_task, return_exceptions=True)
        return False
    stop_task.cancel()
    await asyncio.gather(stop_task, return_exceptions=True)
    session_task.result()  # re-raise session errors
    return not stop.is_set()


async def run_forever(
    cfg: Config,
    state: PresenceState,
    health: HealthState,
    rest: DiscordREST,
    stop: Optional[asyncio.Event] = None,
) -> int:
    """Supervisor loop. Returns a process exit code (0 = clean stop)."""
    user_id, fatal = await asyncio.to_thread(rest.verify_token)
    if fatal:
        log.error("Discord rejected DISCORD_TOKEN (HTTP 401). Exiting.")
        health.mark_fatal("invalid DISCORD_TOKEN (HTTP 401)")
        return 1
    if user_id:
        log.info("Token verified for user %s", user_id)
    else:
        log.warning("Token could not be verified now; letting the gateway decide")

    if not cfg.owner_restricted:
        log.warning(
            "OWNER_ID is not set: any DM from any user can control this account. "
            "Set OWNER_ID to lock it down."
        )

    gateway = DiscordGateway(cfg, state, health, rest, user_id=user_id)
    health.set_presence(state.status, state.text)
    attempt = 0

    while not (stop is not None and stop.is_set()):
        started = time.monotonic()
        try:
            keep_going = await run_session_guarded(gateway, stop)
            if not keep_going:
                log.info("Stop requested; shutting down")
                break
        except FatalGatewayError as exc:
            log.error("Fatal gateway error: %s", exc)
            health.mark_fatal(str(exc))
            return 1
        except ConnectionClosed as exc:
            code = close_code(exc)
            if code in FATAL_CLOSE_CODES:
                log.error("Gateway closed with fatal code %s. Exiting.", code)
                health.mark_fatal(f"gateway closed with fatal code {code}")
                return 1
            if code in SESSION_RESET_CLOSE_CODES:
                log.info("Gateway closed (%s); session is no longer resumable", code)
                gateway.clear_session()
            else:
                log.warning("Gateway connection closed (code %s)", code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Gateway session error: %s: %s", type(exc).__name__, exc)

        health.mark_disconnected()
        if stop is not None and stop.is_set():
            break

        elapsed = time.monotonic() - started
        if gateway.consume_fast_reconnect():
            attempt = 0
            wait = random.uniform(0.2, 0.6)
            log.info("Reconnecting now (%.2fs) as requested", wait)
        else:
            attempt = attempt + 1 if elapsed < 30.0 else 0
            cap = min(
                MAX_RECONNECT_BACKOFF_SECONDS, 5.0 * (2 ** min(attempt, 6))
            )
            wait = random.uniform(1.0, cap) if attempt else random.uniform(0.5, 2.0)
            log.info("Reconnecting in %.1fs (attempt %s)", wait, attempt)
        await _wait_or_stop(stop, wait)

    return 0
