"""DiscordREST retry, rate-limit and DM recovery tests (no network)."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateway import DM_CACHE_LIMIT, DiscordREST, MAX_RETRY_AFTER_SECONDS  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    """Replays a scripted list of responses or raises scripted exceptions."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.headers = {}
        self.closed = False

    def request(self, method, url, json=None, timeout=None):
        self.calls.append((method, url, json))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def make_rest(script):
    rest = DiscordREST("token")
    rest._session = FakeSession(script)
    return rest


class RestRetryTests(unittest.TestCase):
    def test_verify_token_retries_429_and_uses_retry_after(self):
        rest = make_rest(
            [
                FakeResponse(429, {"retry_after": 0.25}),
                FakeResponse(429, {"retry_after": 9999}),
                FakeResponse(200, {"id": 42}),
            ]
        )
        with patch("gateway.time.sleep") as sleep:
            user_id, fatal = rest.verify_token()
        self.assertEqual((user_id, fatal), ("42", False))
        self.assertEqual(len(rest._session.calls), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(sleep.call_args_list[0].args, (0.5,))
        self.assertEqual(sleep.call_args_list[1].args, (MAX_RETRY_AFTER_SECONDS,))
        self.assertEqual(rest._session.calls[0][0], "GET")
        self.assertTrue(rest._session.calls[0][1].endswith("/users/@me"))

    def test_verify_token_retries_5xx_and_transport_errors(self):
        rest = make_rest(
            [
                FakeResponse(503),
                requests.ConnectionError("drop"),
                FakeResponse(200, {"id": "7"}),
            ]
        )
        with patch("gateway.time.sleep") as sleep:
            self.assertEqual(rest.verify_token(), ("7", False))
        self.assertEqual(sleep.call_count, 2)

    def test_verify_token_transport_exhaustion_is_not_fatal(self):
        rest = make_rest([requests.Timeout("a"), requests.Timeout("b"), requests.Timeout("c")])
        with patch("gateway.time.sleep"):
            self.assertEqual(rest.verify_token(), (None, False))
        self.assertEqual(len(rest._session.calls), 3)

    def test_verify_token_401_is_fatal_without_retry(self):
        rest = make_rest([FakeResponse(401)])
        with patch("gateway.time.sleep") as sleep:
            self.assertEqual(rest.verify_token(), (None, True))
        sleep.assert_not_called()
        self.assertEqual(len(rest._session.calls), 1)

    def test_429_exhaustion_returns_failure_after_bounded_attempts(self):
        rest = make_rest([FakeResponse(429, {"retry_after": 1})] * 3)
        with patch("gateway.time.sleep"):
            self.assertEqual(rest.verify_token(), (None, False))
        self.assertEqual(len(rest._session.calls), 3)

    def test_retry_after_rejects_non_finite_and_garbage(self):
        self.assertEqual(DiscordREST._retry_after(FakeResponse(429, {"retry_after": "nan"})), 1.0)
        self.assertEqual(DiscordREST._retry_after(FakeResponse(429, ValueError("no json"))), 1.0)
        self.assertEqual(DiscordREST._retry_after(FakeResponse(429, {"retry_after": -5})), 0.5)


class SendDmTests(unittest.TestCase):
    def test_send_dm_creates_channel_and_sends(self):
        rest = make_rest(
            [
                FakeResponse(200, {"id": "chan1"}),
                FakeResponse(200, {"id": "msg1"}),
            ]
        )
        self.assertTrue(rest.send_dm("u1", "hello"))
        self.assertEqual(rest._dm_channels["u1"], "chan1")
        self.assertEqual(rest._session.calls[0][2], {"recipient_id": "u1"})

    def test_send_dm_stale_channel_recovers_once(self):
        rest = make_rest(
            [
                FakeResponse(404),
                FakeResponse(200, {"id": "new"}),
                FakeResponse(200, {"id": "msg"}),
            ]
        )
        # Seed cache to force the 404 path on first post.
        rest._dm_channels["u1"] = "old"
        self.assertTrue(rest.send_dm("u1", "hi"))
        self.assertEqual(rest._dm_channels["u1"], "new")

    def test_send_dm_retries_rate_limited_post(self):
        rest = make_rest(
            [
                FakeResponse(200, {"id": "c"}),
                FakeResponse(429, {"retry_after": 0.5}),
                FakeResponse(201, {"id": "m"}),
            ]
        )
        rest._dm_channels["u1"] = "c"
        with patch("gateway.time.sleep"):
            self.assertTrue(rest.send_dm("u1", "hi"))

    def test_send_dm_gives_up_when_channel_creation_transport_fails(self):
        rest = make_rest([requests.ConnectionError("x")] * 3)
        with patch("gateway.time.sleep"):
            self.assertFalse(rest.send_dm("u1", "hi"))
        self.assertEqual(len(rest._session.calls), 3)

    def test_dm_channel_cache_is_bounded(self):
        rest = DiscordREST("token")
        rest._dm_channels = {f"u{i}": f"c{i}" for i in range(DM_CACHE_LIMIT)}
        rest._session = FakeSession([FakeResponse(200, {"id": "fresh"})])
        channel = rest._create_dm("new-user")
        self.assertEqual(channel, "fresh")
        self.assertEqual(len(rest._dm_channels), DM_CACHE_LIMIT)
        self.assertIn("new-user", rest._dm_channels)


if __name__ == "__main__":
    unittest.main()
