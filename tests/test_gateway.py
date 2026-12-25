"""Gateway behaviour tests with a fake WebSocket server and fake REST layer."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from websockets.exceptions import ConnectionClosed  # noqa: E402

from config import load_config  # noqa: E402
from gateway import (  # noqa: E402
    DiscordGateway,
    _decode_string_value,
    _encode_proto_field,
    _encode_string_value,
    _find_proto_field,
    _len_field,
    _parse_proto_fields,
    build_presence_payload,
    close_code,
    decode_settings_data_version,
    run_forever,
    settings_match_status,
)
from health import HealthState  # noqa: E402
from state import PresenceState, load_state  # noqa: E402

HELLO = {"op": 10, "d": {"heartbeat_interval": 20000}}
READY = {
    "op": 0,
    "s": 1,
    "t": "READY",
    "d": {
        "session_id": "sess-1",
        "resume_gateway_url": "wss://resume.example",
        "user": {"id": "1"},
    },
}


class RawFrame:
    def __init__(self, text: str):
        self.text = text


def message(author_id: str, content: str, guild_id=None):
    return {
        "op": 0,
        "s": 2,
        "t": "MESSAGE_CREATE",
        "d": {
            "author": {"id": author_id, "bot": False},
            "content": content,
            "guild_id": guild_id,
        },
    }


class FakeWS:
    def __init__(self, inbox: asyncio.Queue):
        self.inbox = inbox
        self.sent: list[dict] = []

    async def recv(self) -> str:
        item = await self.inbox.get()
        if isinstance(item, Exception):
            raise item
        if isinstance(item, RawFrame):
            return item.text
        if isinstance(item, str):
            return item
        return json.dumps(item)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConnector:
    def __init__(self):
        self.plans: list[asyncio.Queue] = []
        self.sockets: list[FakeWS] = []
        self.urls: list[str] = []

    def queue(self, *items) -> None:
        q: asyncio.Queue = asyncio.Queue()
        for item in items:
            q.put_nowait(item)
        self.plans.append(q)

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        self.sockets.append(FakeWS(self.plans.pop(0)))
        return self.sockets[-1]


class FakeREST:
    def __init__(self, user_id="1", fatal=False):
        self.user_id = user_id
        self.fatal = fatal
        self.dms: list[tuple[str, str]] = []
        self.proto_settings: bytes | None = None
        self.proto_gets = 0
        self.proto_edits: list[tuple[str, int | None]] = []
        self.proto_error: BaseException | None = None

    def verify_token(self):
        return self.user_id, self.fatal

    def ping_ms(self):
        return 12.3

    def get_proto_settings(self):
        self.proto_gets += 1
        if self.proto_error is not None:
            raise self.proto_error
        if self.proto_settings is None:
            return None
        return {"settings": base64.b64encode(self.proto_settings).decode("ascii")}

    def edit_proto_settings(self, settings, required_data_version=None):
        if self.proto_error is not None:
            raise self.proto_error
        self.proto_edits.append((settings, required_data_version))
        self.proto_settings = base64.b64decode(settings)
        return {"settings": settings}

    def send_dm(self, user_id, content):
        self.dms.append((user_id, content))
        return True

    def close(self):
        return None


def make_settings(status="online", text=None, data_version=42, expiry=False):
    """Build PreloadedUserSettings bytes with versions + status + unknown data."""
    versions = _encode_proto_field(2, 0, 7) + _encode_proto_field(
        3, 0, data_version
    )
    status_fields = b""
    if status is not None:
        status_fields += _encode_proto_field(1, 2, _encode_string_value(status))
    if text is not None:
        custom = _encode_proto_field(1, 2, text.encode("utf-8"))
        if expiry:
            custom += _encode_proto_field(4, 1, (1234567890).to_bytes(8, "little"))
        status_fields += _encode_proto_field(2, 2, custom)
    unknown_section = _encode_proto_field(7, 2, b"unknown-section")
    return (
        _encode_proto_field(1, 2, versions)
        + unknown_section
        + _encode_proto_field(11, 2, status_fields)
    )


class PresencePayloadTests(unittest.TestCase):
    def test_payload_shapes(self):
        with_text = build_presence_payload("dnd", "Busy")
        self.assertEqual(with_text["op"], 3)
        self.assertEqual(with_text["d"]["status"], "dnd")
        self.assertIsNone(with_text["d"]["since"])
        self.assertEqual(with_text["d"]["activities"][0]["state"], "Busy")
        self.assertIn("emoji", with_text["d"]["activities"][0])
        self.assertIsNone(with_text["d"]["activities"][0]["emoji"])

        empty = build_presence_payload("invisible", "")
        self.assertEqual(empty["d"]["activities"], [])

    def test_close_code(self):
        class Frame:
            def __init__(self, code):
                self.code = code

        self.assertEqual(close_code(ConnectionClosed(Frame(4004), None)), 4004)
        self.assertIsNone(close_code(RuntimeError("x")))


class GatewaySessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.cfg = load_config(
            {
                "DISCORD_TOKEN": "tok",
                "OWNER_ID": "1",
                "STATUS_MODE": "online",
                "STATUS_TEXT": "Old",
                "STATE_FILE": self.state_file,
            }
        )
        self.health = HealthState()
        self.rest = FakeREST()
        self.conn = FakeConnector()

    def tearDown(self):
        self.tmp.cleanup()

    def make_gateway(self, state):
        return DiscordGateway(self.cfg, state, self.health, self.rest, user_id="1")

    async def test_identify_commands_and_owner_only(self):
        self.conn.queue(
            HELLO,
            READY,
            message("1", "rezty status: New Text 🌙"),
            message("2", "rezty dnd"),  # non-owner: ignored
            message("1", "rezty dnd", guild_id="99"),  # guild: ignored
            message("1", "rezty ping"),
            message("1", "rezty help"),
            message("1", "just chatting"),
            {"op": 7},
        )
        gateway = self.make_gateway(PresenceState("online", "Old"))

        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        url = self.conn.urls[0]
        self.assertIn("gateway.discord.gg/?v=10&encoding=json", url)

        sock = self.conn.sockets[0]
        self.assertEqual(sock.sent[0]["op"], 2)
        identify = sock.sent[0]["d"]
        self.assertEqual(identify["token"], "tok")
        self.assertEqual(identify["presence"]["status"], "online")
        self.assertEqual(identify["presence"]["activities"][0]["state"], "Old")

        # Presence op 3: explicit apply on READY, then the text command.
        op3 = [m for m in sock.sent if m["op"] == 3]
        self.assertEqual(len(op3), 2)
        self.assertEqual(op3[0]["d"]["activities"][0]["state"], "Old")
        self.assertEqual(op3[1]["d"]["activities"][0]["state"], "New Text 🌙")

        # State persisted to disk.
        self.assertEqual(
            load_state(self.state_file, "online", "x"),
            PresenceState("online", "New Text 🌙"),
        )

        # Only the owner got replies, and only for valid commands.
        self.assertEqual(len(self.rest.dms), 3)
        self.assertTrue(all(uid == "1" for uid, _ in self.rest.dms))
        self.assertIn("New Text 🌙", self.rest.dms[0][1])
        self.assertIn("12 ms", self.rest.dms[1][1])
        self.assertIn("rezty", self.rest.dms[2][1])

        snapshot = self.health.snapshot()
        self.assertFalse(snapshot["ok"])  # socket closed at end of session
        self.assertFalse(snapshot["ready"])
        self.assertEqual(snapshot["user_id"], "1")
        self.assertEqual(snapshot["text"], "New Text 🌙")
        self.assertEqual(gateway.session_id, "sess-1")
        self.assertEqual(gateway.resume_url, "wss://resume.example")

    async def test_status_and_clear_flow(self):
        self.conn.queue(
            HELLO,
            READY,
            message("1", "rezty invisible"),
            message("1", "rezty status"),
            message("1", "rezty status clear"),
            message("1", "rezty status clear"),
            message("1", "rezty bogus"),
            {"op": 7},
        )
        gateway = self.make_gateway(PresenceState("online", "Old"))

        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        replies = [content for _, content in self.rest.dms]
        self.assertIn("INVISIBLE", replies[0])
        self.assertIn("INVISIBLE", replies[1])
        self.assertIn("Old", replies[1])
        self.assertIn("eliminado", replies[2])
        self.assertIn("No hay", replies[3])
        self.assertIn("no reconocido", replies[4])

        op3 = [m for m in self.conn.sockets[0].sent if m["op"] == 3]
        # READY applies current presence (online/Old), then invisible keeps
        # the text, then clear empties it.
        self.assertEqual(
            [m["d"]["status"] for m in op3],
            ["online", "invisible", "invisible"],
        )
        self.assertEqual(op3[0]["d"]["activities"][0]["state"], "Old")
        self.assertEqual(op3[1]["d"]["activities"][0]["state"], "Old")
        self.assertEqual(op3[2]["d"]["activities"], [])
        self.assertEqual(gateway.state, PresenceState("invisible", ""))

    async def test_text_estado_diag_flow(self):
        self.conn.queue(
            HELLO,
            READY,
            message("1", "rezty text  Mixed   Case  🌙 "),
            message("1", "rezty estado"),
            message("1", "rezty health"),
            message("1", "rezty text"),
            message("1", "rezty clear"),
            message("1", "rezty clear"),
            {"op": 7},
        )
        gateway = self.make_gateway(PresenceState("online", "Old"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        replies = [content for _, content in self.rest.dms]
        self.assertIn("Mixed Case 🌙", replies[0])
        self.assertIn("Mixed Case 🌙", replies[1])
        self.assertIn("Diagnóstico", replies[2])
        self.assertIn("CONECTADO", replies[2])
        self.assertIn("ONLINE", replies[2])
        self.assertIn("rezty text", replies[3])
        self.assertIn("eliminado", replies[4])
        self.assertIn("No hay", replies[5])

        op3 = [m for m in self.conn.sockets[0].sent if m["op"] == 3]
        self.assertEqual(op3[0]["d"]["activities"][0]["state"], "Old")
        self.assertEqual(op3[1]["d"]["activities"][0]["state"], "Mixed Case 🌙")
        self.assertEqual(op3[2]["d"]["activities"], [])
        self.assertEqual(gateway.state, PresenceState("online", ""))

    async def test_reconnect_command_keeps_session_for_resume(self):
        self.conn.queue(HELLO, READY, message("1", "rezty reconnect"))
        gateway = self.make_gateway(PresenceState("online", "Hi"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(self.conn.sockets[0].closed_with[0], 4000)
        self.assertEqual(gateway.session_id, "sess-1")
        self.assertEqual(gateway.resume_url, "wss://resume.example")
        self.assertTrue(gateway.consume_fast_reconnect())
        self.assertFalse(gateway.consume_fast_reconnect())
        self.assertIn("RESUME", self.rest.dms[0][1])

        self.conn.queue(HELLO, {"op": 0, "s": 3, "t": "RESUMED", "d": {}}, {"op": 7})
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()
        self.assertEqual(self.conn.urls[1], "wss://resume.example/?v=10&encoding=json")
        self.assertEqual(self.conn.sockets[1].sent[0]["op"], 6)
        self.assertEqual(self.health.snapshot()["resumes"], 1)

    async def test_malformed_frames_do_not_kill_session(self):
        self.conn.queue(
            HELLO,
            READY,
            RawFrame("{not json"),
            RawFrame("[1,2,3]"),
            {"op": 0, "s": "bad-seq", "t": "MESSAGE_CREATE", "d": "oops"},
            message("1", "rezty ping"),
            {"op": 7},
        )
        gateway = self.make_gateway(PresenceState("online", "Hi"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(len(self.rest.dms), 1)
        self.assertIn("Pong", self.rest.dms[0][1])
        self.assertFalse(hasattr(self.conn.sockets[0], "closed_with"))
        self.assertEqual(self.health.snapshot()["sessions"], 1)

    async def test_reset_command_clears_session_and_identifies(self):
        self.conn.queue(HELLO, READY, message("1", "rezty reset"))
        gateway = self.make_gateway(PresenceState("online", "Hi"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(self.conn.sockets[0].closed_with[0], 4000)
        self.assertIsNone(gateway.session_id)
        self.assertIsNone(gateway.resume_url)
        self.assertIsNone(gateway.seq)
        self.assertTrue(gateway.consume_fast_reconnect())
        self.assertIn("IDENTIFY", self.rest.dms[0][1])

        self.conn.queue(HELLO, READY, {"op": 7})
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()
        self.assertIn("gateway.discord.gg/?v=10", self.conn.urls[1])
        self.assertEqual(self.conn.sockets[1].sent[0]["op"], 2)
        self.assertEqual(self.health.snapshot()["sessions"], 2)
        self.assertEqual(self.health.snapshot()["resumes"], 0)

    async def test_presence_reapplied_periodically_and_stops_with_session(self):
        self.conn.queue(HELLO, READY)
        gateway = self.make_gateway(PresenceState("dnd", "Always visible"))
        with patch("gateway.ws_connect", self.conn), patch(
            "gateway.PRESENCE_REFRESH_SECONDS", 0.02
        ):
            task = asyncio.create_task(gateway.run_session())
            sock = None
            for _ in range(300):
                await asyncio.sleep(0.01)
                if not self.conn.sockets:
                    continue
                sock = self.conn.sockets[0]
                if len([m for m in sock.sent if m["op"] == 3]) >= 3:
                    break
            assert sock is not None
            sock.inbox.put_nowait({"op": 7})
            await asyncio.wait_for(task, timeout=2)

        self.assertIsNone(gateway.presence_task)
        op3 = [m for m in sock.sent if m["op"] == 3]
        self.assertGreaterEqual(len(op3), 3)
        for message in op3:
            self.assertEqual(message["d"]["status"], "dnd")
            self.assertEqual(
                message["d"]["activities"][0]["state"], "Always visible"
            )
        # No refresh continues after the session has ended.
        count = len(op3)
        await asyncio.sleep(0.08)
        self.assertEqual(len([m for m in sock.sent if m["op"] == 3]), count)

    async def test_resume_uses_stored_session_and_reapplies_presence(self):
        self.conn.queue(HELLO, READY, {"op": 7})
        gateway = self.make_gateway(PresenceState("idle", "Back soon"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        # Second connection: should go to resume URL and send op 6.
        self.conn.queue(HELLO, {"op": 0, "s": 3, "t": "RESUMED", "d": {}}, {"op": 7})
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(
            self.conn.urls[1], "wss://resume.example/?v=10&encoding=json"
        )
        sock = self.conn.sockets[1]
        self.assertEqual(sock.sent[0]["op"], 6)
        self.assertEqual(sock.sent[0]["d"]["session_id"], "sess-1")
        self.assertEqual(sock.sent[0]["d"]["seq"], 1)
        # Presence re-applied after RESUME.
        op3 = [m for m in sock.sent if m["op"] == 3]
        self.assertEqual(len(op3), 1)
        self.assertEqual(op3[0]["d"]["status"], "idle")
        self.assertEqual(self.health.snapshot()["resumes"], 1)
        self.assertEqual(self.health.snapshot()["sessions"], 2)

    async def test_invalid_session_non_resumable_clears_and_reidentifies(self):
        self.conn.queue(HELLO, READY, {"op": 7})
        gateway = self.make_gateway(PresenceState("online", ""))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()
        self.assertEqual(gateway.session_id, "sess-1")

        self.conn.queue(HELLO, {"op": 9, "d": False})
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()
        self.assertIsNone(gateway.session_id)
        self.assertIsNone(gateway.resume_url)
        self.assertIsNone(gateway.seq)

        self.conn.queue(HELLO, READY, {"op": 7})
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()
        self.assertIn("gateway.discord.gg/?v=10", self.conn.urls[2])
        self.assertEqual(self.conn.sockets[2].sent[0]["op"], 2)

    async def test_ready_syncs_custom_status_to_settings_proto(self):
        self.rest.proto_settings = make_settings("idle", "Old", data_version=42)
        self.conn.queue(HELLO, READY, {"op": 7})
        gateway = self.make_gateway(PresenceState("dnd", "Always visible 🌙"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(self.rest.proto_gets, 1)
        self.assertEqual(len(self.rest.proto_edits), 1)
        encoded, version = self.rest.proto_edits[0]
        self.assertEqual(version, 42)
        sent = base64.b64decode(encoded)
        self.assertEqual(decode_settings_data_version(sent), 42)
        self.assertTrue(settings_match_status(sent, "dnd", "Always visible 🌙"))

        top = _parse_proto_fields(sent)
        # Versions and unrelated top-level sections survive the merge untouched.
        original = _parse_proto_fields(
            make_settings("idle", "Old", data_version=42)
        )
        self.assertEqual(_len_field(top, 1), _len_field(original, 1))
        self.assertEqual(_len_field(top, 7), b"unknown-section")
        status_fields = _parse_proto_fields(_len_field(top, 11))
        self.assertEqual(
            _decode_string_value(_find_proto_field(status_fields, 1)[2]), "dnd"
        )
        custom = _parse_proto_fields(_len_field(status_fields, 2))
        self.assertEqual(_find_proto_field(custom, 1)[2], "Always visible 🌙".encode())
        self.assertIsNone(_find_proto_field(custom, 4))  # never expires

    async def test_settings_sync_skips_patch_when_status_already_matches(self):
        self.rest.proto_settings = make_settings("online", "Hi", data_version=5)
        self.conn.queue(HELLO, READY, {"op": 7})
        gateway = self.make_gateway(PresenceState("online", "Hi"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(self.rest.proto_gets, 1)
        self.assertEqual(self.rest.proto_edits, [])

    async def test_settings_sync_removes_expiry_from_existing_custom_status(self):
        self.rest.proto_settings = make_settings(
            "online", "Hi", data_version=8, expiry=True
        )
        self.conn.queue(HELLO, READY, {"op": 7})
        gateway = self.make_gateway(PresenceState("online", "Hi"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        self.assertEqual(len(self.rest.proto_edits), 1)
        encoded, version = self.rest.proto_edits[0]
        self.assertEqual(version, 8)
        sent = base64.b64decode(encoded)
        top = _parse_proto_fields(sent)
        status_fields = _parse_proto_fields(_len_field(top, 11))
        custom = _parse_proto_fields(_len_field(status_fields, 2))
        self.assertIsNone(_find_proto_field(custom, 4))
        self.assertTrue(settings_match_status(sent, "online", "Hi"))

    async def test_settings_sync_failure_does_not_break_presence_or_commands(self):
        self.rest.proto_error = RuntimeError("settings unavailable")
        self.conn.queue(HELLO, READY, message("1", "rezty ping"), {"op": 7})
        gateway = self.make_gateway(PresenceState("dnd", "Still here"))
        with patch("gateway.ws_connect", self.conn):
            await gateway.run_session()

        sock = self.conn.sockets[0]
        self.assertEqual(len([m for m in sock.sent if m["op"] == 3]), 1)
        self.assertEqual(self.rest.proto_edits, [])
        self.assertEqual(len(self.rest.dms), 1)
        self.assertIn("Pong", self.rest.dms[0][1])
        self.assertEqual(self.health.snapshot()["text"], "Still here")

    async def test_periodic_refresh_resyncs_status_after_external_change(self):
        self.rest.proto_settings = make_settings(
            "online", "Always visible", data_version=3
        )
        self.conn.queue(HELLO, READY)
        gateway = self.make_gateway(PresenceState("online", "Always visible"))
        sock = None
        task = None
        try:
            with patch("gateway.ws_connect", self.conn), patch(
                "gateway.PRESENCE_REFRESH_SECONDS", 0.02
            ):
                task = asyncio.create_task(gateway.run_session())
                for _ in range(300):
                    await asyncio.sleep(0.01)
                    if self.conn.sockets and self.rest.proto_gets >= 1:
                        sock = self.conn.sockets[0]
                        break
                self.assertIsNotNone(sock)
                self.assertEqual(self.rest.proto_edits, [])

                # Another client overwrites the account settings with an expiring status.
                self.rest.proto_settings = make_settings(
                    "dnd", "Elsewhere", data_version=7, expiry=True
                )
                for _ in range(300):
                    await asyncio.sleep(0.01)
                    if self.rest.proto_edits:
                        break
                self.assertEqual(len(self.rest.proto_edits), 1)
                encoded, version = self.rest.proto_edits[0]
                self.assertEqual(version, 7)
                self.assertTrue(
                    settings_match_status(
                        base64.b64decode(encoded), "online", "Always visible"
                    )
                )

                before = len([m for m in sock.sent if m["op"] == 3])
                await asyncio.sleep(0.12)
                self.assertEqual(len(self.rest.proto_edits), 1)
                self.assertGreater(len([m for m in sock.sent if m["op"] == 3]), before)
                sock.inbox.put_nowait(json.dumps({"op": 7}))
                await task
        finally:
            if task is not None and not task.done():
                if sock is not None:
                    sock.inbox.put_nowait(json.dumps({"op": 7}))
                await task

    async def test_reconnect_after_socket_close(self):
        class ClosingFrame:
            code = 4000

        self.conn.queue(HELLO, ConnectionClosed(ClosingFrame(), None))
        gateway = self.make_gateway(PresenceState("online", ""))
        with patch("gateway.ws_connect", self.conn):
            with self.assertRaises(ConnectionClosed):
                await gateway.run_session()
        self.assertFalse(self.health.snapshot()["ok"])


class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config({"DISCORD_TOKEN": "tok", "STATE_FILE": os.path.join(self.tmp.name, "s.json")})
        self.health = HealthState()

    def tearDown(self):
        self.tmp.cleanup()

    async def test_heartbeat_sends_seq_and_waits_for_ack(self):
        ws = FakeWS(asyncio.Queue())
        gateway = DiscordGateway(self.cfg, PresenceState("online", ""), self.health, FakeREST(), user_id="1")
        gateway.seq = 42
        task = asyncio.create_task(gateway._heartbeat_loop(ws, 0.05))
        try:
            for _ in range(2):
                for _ in range(200):
                    if ws.sent:
                        break
                    await asyncio.sleep(0.005)
                self.assertTrue(ws.sent, "heartbeat was not sent")
                self.assertEqual(ws.sent[0], {"op": 1, "d": 42})
                ws.sent.clear()
                gateway.ack_event.set()
                await asyncio.sleep(0.07)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_heartbeat_timeout_closes_socket_with_4000(self):
        ws = FakeWS(asyncio.Queue())
        gateway = DiscordGateway(self.cfg, PresenceState("online", ""), self.health, FakeREST(), user_id="1")
        with patch("gateway.ACK_TIMEOUT_SECONDS", 0.05):
            await asyncio.wait_for(gateway._heartbeat_loop(ws, 0.01), timeout=2)
        self.assertEqual(ws.sent[0], {"op": 1, "d": None})
        self.assertEqual(ws.closed_with[0], 4000)

    async def test_session_heartbeat_replies_to_op1(self):
        header = {"op": 10, "d": {"heartbeat_interval": 25}}
        conn = FakeConnector()
        conn.queue(header, READY, {"op": 1, "d": None}, {"op": 7})
        gateway = DiscordGateway(self.cfg, PresenceState("online", ""), self.health, FakeREST(), user_id="1")
        with patch("gateway.ws_connect", conn):
            await gateway.run_session()
        sock = conn.sockets[0]
        op1 = [m for m in sock.sent if m["op"] == 1]
        self.assertTrue(op1)
        self.assertEqual(op1[0]["d"], 1)


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_fatal_token_exits_immediately(self):
        health = HealthState()
        rest = FakeREST(user_id="1", fatal=True)
        cfg = load_config({"DISCORD_TOKEN": "bad"})
        conn = FakeConnector()
        with patch("gateway.ws_connect", conn):
            code = await run_forever(cfg, PresenceState("online", ""), health, rest)
        self.assertEqual(code, 1)
        self.assertIn("401", health.snapshot()["fatal_error"])
        self.assertEqual(conn.urls, [])

    async def test_fatal_close_code_stops_supervisor(self):
        class ClosingFrame:
            code = 4004

        conn = FakeConnector()
        conn.queue(HELLO, ConnectionClosed(ClosingFrame(), None))
        health = HealthState()
        cfg = load_config({"DISCORD_TOKEN": "tok", "OWNER_ID": "1"})
        with patch("gateway.ws_connect", conn):
            code = await run_forever(
                cfg, PresenceState("online", ""), health, FakeREST()
            )
        self.assertEqual(code, 1)
        self.assertIn("4004", health.snapshot()["fatal_error"])
        self.assertEqual(len(conn.urls), 1)

    async def test_stop_event_exits_cleanly_and_reapplies_after_reconnect(self):
        stop = asyncio.Event()

        async def stopper():
            await asyncio.sleep(0.25)
            stop.set()

        conn = FakeConnector()
        conn.queue(HELLO, ConnectionClosed(type("F", (), {"code": 4000})(), None))
        conn.queue(HELLO, READY, {"op": 7})
        health = HealthState()
        cfg = load_config(
            {
                "DISCORD_TOKEN": "tok",
                "OWNER_ID": "1",
                "STATUS_FILE": "",
            }
        )
        task = asyncio.create_task(stopper())
        with patch("gateway.ws_connect", conn), patch(
            "gateway.random.uniform", side_effect=lambda a, b: 0.05
        ):
            code = await asyncio.wait_for(
                run_forever(cfg, PresenceState("online", "Hi"), health, FakeREST(), stop=stop),
                timeout=5,
            )
        await task
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(conn.urls), 1)


if __name__ == "__main__":
    unittest.main()
