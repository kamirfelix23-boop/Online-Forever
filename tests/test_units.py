"""Unit tests: config, state, command parsing, formatting, REST smoke."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from commands import (  # noqa: E402
    HELP_MSG,
    ParsedCommand,
    diag_reply,
    format_duration,
    parse_command,
    status_reply,
    uptime_reply,
    validate_status_text,
)
from config import (  # noqa: E402
    ConfigError,
    MAX_STATUS_TEXT_LENGTH,
    clamp_status_text,
    load_config,
    normalize_status_mode,
)
from health import HealthState, serve_health_in_thread, start_health_server  # noqa: E402
from state import PresenceState, load_state, save_state  # noqa: E402


class ConfigTests(unittest.TestCase):
    def base(self, **extra):
        env = {"DISCORD_TOKEN": "tok"}
        env.update(extra)
        return env

    def test_missing_token_raises(self):
        with self.assertRaises(ConfigError):
            load_config({})

    def test_defaults(self):
        cfg = load_config(self.base())
        self.assertEqual(cfg.status_mode, "online")
        self.assertEqual(cfg.status_text, "Online 24/7")
        self.assertEqual(cfg.port, 8080)
        self.assertIsNone(cfg.owner_id)
        self.assertEqual(cfg.state_file, "data/state.json")

    def test_mode_aliases(self):
        self.assertEqual(normalize_status_mode("offline"), "invisible")
        self.assertEqual(normalize_status_mode("IDLE"), "idle")
        self.assertEqual(normalize_status_mode("bogus"), "online")

    def test_owner_validation(self):
        self.assertEqual(load_config(self.base(OWNER_ID="123")).owner_id, "123")
        self.assertIsNone(load_config(self.base(OWNER_ID="abc")).owner_id)

    def test_port_validation(self):
        self.assertEqual(load_config(self.base(PORT="9000")).port, 9000)
        self.assertEqual(load_config(self.base(PORT="nope")).port, 8080)
        self.assertEqual(load_config(self.base(PORT="99999")).port, 8080)

    def test_text_clamped(self):
        long = "x" * 200
        self.assertEqual(len(load_config(self.base(STATUS_TEXT=long)).status_text), 128)
        self.assertEqual(clamp_status_text(" a \n b "), "a b")


class ParseTests(unittest.TestCase):
    def test_prefixes(self):
        self.assertEqual(parse_command("rezty ping"), ParsedCommand("ping"))
        self.assertEqual(parse_command("rezy ping"), ParsedCommand("ping"))
        self.assertEqual(parse_command("  REZTY   HELP "), ParsedCommand("help"))
        self.assertIsNone(parse_command("ping"))
        self.assertIsNone(parse_command("rezty"))
        self.assertIsNone(parse_command(""))

    def test_status_aliases(self):
        self.assertEqual(parse_command("rezty on").arg, "online")
        self.assertEqual(parse_command("rezty online").arg, "online")
        self.assertEqual(parse_command("rezty idle").arg, "idle")
        self.assertEqual(parse_command("rezty dnd").arg, "dnd")
        self.assertEqual(parse_command("rezty offline").arg, "invisible")

    def test_text_preserves_case_and_emoji(self):
        cmd = parse_command("rezty status: Coding 24/7 🌙  Ünïcode")
        self.assertEqual(cmd.name, "set_text")
        self.assertEqual(cmd.arg, "Coding 24/7 🌙  Ünïcode")

    def test_text_needs_cleanup_and_cap(self):
        self.assertEqual(
            validate_status_text("  Hello   World  "),
            ("Hello World", None),
        )
        error = validate_status_text("")[1]
        self.assertIsNotNone(error)
        error = validate_status_text("z" * (MAX_STATUS_TEXT_LENGTH + 1))[1]
        self.assertIsNotNone(error)
        fast = validate_status_text("\n\t ")
        self.assertIsNotNone(fast[1])

    def test_other_commands(self):
        self.assertEqual(parse_command("rezty status").name, "status")
        self.assertEqual(parse_command("rezty status clear").name, "clear_text")
        self.assertEqual(parse_command("rezty uptime").name, "uptime")
        self.assertEqual(parse_command("rezty banana").name, "unknown")

    def test_new_command_aliases(self):
        cmd = parse_command("rezty text Hello 🌙  World")
        self.assertEqual(cmd.name, "set_text")
        self.assertEqual(cmd.arg, "Hello 🌙  World")
        self.assertEqual(parse_command("rezty text").name, "set_text")
        self.assertEqual(parse_command("rezty text").arg, "")
        self.assertEqual(parse_command("REZY Text Mixed Case").arg, "Mixed Case")
        self.assertEqual(parse_command("rezty estado").name, "status")
        self.assertEqual(parse_command("rezty clear").name, "clear_text")
        self.assertEqual(parse_command("rezty diag").name, "diag")
        self.assertEqual(parse_command("rezty HEALTH").name, "diag")
        self.assertEqual(parse_command("rezty reconnect").name, "reconnect")
        self.assertEqual(parse_command("rezty reset").name, "reset")
        self.assertEqual(parse_command("rezty status   clear").name, "clear_text")
        self.assertIsNone(parse_command("hello rezty ping"))

    def test_help_and_errors_mention_commands(self):
        for word in ("text", "estado", "clear", "diag", "reconnect", "reset"):
            self.assertIn(word, HELP_MSG)
        error = validate_status_text("   ")[1]
        self.assertIn("rezty text", error)


class FormatTests(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(59), "59s")
        self.assertEqual(format_duration(3661), "1h 1m 1s")
        self.assertEqual(format_duration(90061), "1d 1h 1m 1s")

    def test_status_reply(self):
        self.assertIn("INVISIBLE", status_reply("invisible", "Hi"))
        self.assertIn("(sin texto)", status_reply("online", ""))

    def test_uptime_reply(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        reply = uptime_reply(125, now - timedelta(hours=1), 3, 1, now=now)
        self.assertIn("2m 5s", reply)
        self.assertIn("3", reply)

    def test_diag_reply(self):
        snap = {
            "ok": True,
            "ready": True,
            "fresh": True,
            "user_id": "42",
            "connected": "2026-01-01 12:00:00 UTC",
            "connected_seconds": 65.0,
            "uptime_seconds": 3600.0,
            "sessions": 2,
            "resumes": 1,
            "heartbeat_interval": 41.25,
            "heartbeat_ack_age_seconds": 3.2,
            "status": "invisible",
            "text": "Hi there",
            "last_command_at": "2026-01-01 12:01:00 UTC",
            "fatal_error": None,
        }
        reply = diag_reply(snap)
        self.assertIn("CONECTADO", reply)
        self.assertIn("INVISIBLE", reply)
        self.assertIn("42", reply)
        self.assertIn("1h", reply)
        self.assertIn("1m 5s", reply)
        self.assertIn("41.25s", reply)
        self.assertIn("3.2s", reply)
        self.assertIn("Hi there", reply)
        self.assertIn("Sesiones: 2 · Resumes: 1", reply)

        no_text = dict(snap, text="", heartbeat_ack_age_seconds=None)
        self.assertIn("(sin texto)", diag_reply(no_text))
        self.assertIn("sin ACK", diag_reply(no_text))

        fatal = dict(snap, ok=False, ready=False, fresh=False, fatal_error="invalid token")
        self.assertIn("FATAL", diag_reply(fatal))
        self.assertIn("invalid token", diag_reply(fatal))

        reconnecting = dict(snap, ok=False, ready=True, fresh=False, connected=None)
        self.assertIn("LISTO", diag_reply(reconnecting))
        self.assertIn("reconectando", diag_reply(reconnecting))


class StateTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "state.json")
            self.assertTrue(save_state(path, PresenceState("dnd", "Heads down")))
            loaded = load_state(path, "online", "default")
            self.assertEqual(loaded, PresenceState("dnd", "Heads down"))

    def test_corrupt_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{nope")
            loaded = load_state(path, "idle", "fallback")
            self.assertEqual(loaded.status, "idle")
            self.assertEqual(loaded.text, "fallback")

    def test_missing_falls_back_and_bad_fields_normalize(self):
        loaded = load_state("does-not-exist-xyz.json", "dnd", "x")
        self.assertEqual(loaded.status, "dnd")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"status": "weird", "text": "y" * 300}, fh)
            loaded = load_state(path, "idle", "x")
            self.assertEqual(loaded.status, "online")
            self.assertEqual(len(loaded.text), 128)


class HealthTests(unittest.TestCase):
    def test_http_endpoints(self):
        state = HealthState()
        state.set_presence("online", "Hi")
        server = start_health_server(0, state)
        port = server.server_address[1]
        serve_health_in_thread(server)
        try:
            base = f"http://127.0.0.1:{port}"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/healthz", timeout=3)
            self.assertEqual(ctx.exception.code, 503)
            self.assertIn(b"RECONNECTING", urllib.request.urlopen(base + "/", timeout=3).read())

            state.mark_ready("42")
            body = json.loads(urllib.request.urlopen(base + "/healthz", timeout=3).read())
            self.assertTrue(body["ok"])
            self.assertEqual(body["user_id"], "42")
            self.assertEqual(body["text"], "Hi")

            req = urllib.request.Request(base + "/healthz", method="HEAD")
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"")

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/nope", timeout=3)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_staleness_and_fatal(self):
        state = HealthState()
        state.mark_ready("1")
        self.assertTrue(state.snapshot()["ok"])
        state.mark_fatal("invalid token")
        snap = state.snapshot()
        self.assertFalse(snap["ok"])
        self.assertEqual(snap["fatal_error"], "invalid token")


if __name__ == "__main__":
    unittest.main()
