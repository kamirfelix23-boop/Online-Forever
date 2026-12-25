"""Protobuf merge/serialize helpers for custom status settings sync."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateway import (  # noqa: E402
    _decode_string_value,
    _encode_proto_field,
    _encode_string_value,
    _find_proto_field,
    _len_field,
    _parse_proto_fields,
    decode_settings_data_version,
    merge_settings_payload,
    settings_match_status,
)


def string_value(text: str) -> bytes:
    return _encode_string_value(text)


def custom_status(
    text: str,
    emoji_id: int | None = None,
    emoji_name: str | None = None,
    expires_at_ms: int | None = None,
    created_at_ms: int | None = None,
    label: str | None = None,
) -> bytes:
    payload = _encode_proto_field(1, 2, text.encode("utf-8"))
    if emoji_id is not None:
        payload += _encode_proto_field(2, 1, emoji_id.to_bytes(8, "little"))
    if emoji_name is not None:
        payload += _encode_proto_field(3, 2, emoji_name.encode("utf-8"))
    if expires_at_ms is not None:
        payload += _encode_proto_field(4, 1, expires_at_ms.to_bytes(8, "little"))
    if created_at_ms is not None:
        payload += _encode_proto_field(5, 1, created_at_ms.to_bytes(8, "little"))
    if label is not None:
        payload += _encode_proto_field(6, 2, string_value(label))
    return payload


def settings(
    sections: dict[int, bytes],
    versions: bytes | None = None,
    data_version: int = 17,
) -> bytes:
    if versions is None:
        versions = _encode_proto_field(1, 0, 5) + _encode_proto_field(
            2, 0, 9
        ) + _encode_proto_field(3, 0, data_version)
    payload = _encode_proto_field(1, 2, versions)
    for number in sorted(sections):
        payload += _encode_proto_field(number, 2, sections[number])
    return payload


class ProtoMergeTests(unittest.TestCase):
    def test_merge_preserves_unknown_sections_and_other_status_fields(self):
        status = (
            _encode_proto_field(1, 2, string_value("idle"))
            + _encode_proto_field(
                2,
                2,
                custom_status(
                    "Old",
                    emoji_id=99,
                    emoji_name="wave",
                    expires_at_ms=111,
                    created_at_ms=222,
                    label="work",
                ),
            )
            + _encode_proto_field(3, 2, _encode_proto_field(1, 0, 1))
            + _encode_proto_field(4, 1, (333).to_bytes(8, "little"))
            + _encode_proto_field(5, 2, _encode_proto_field(1, 0, 444))
        )
        existing = settings(
            {
                2: b"\x0a\x03abc",  # opaque unrelated section
                7: b"other",
                11: status,
            },
            data_version=123,
        )

        merged = merge_settings_payload(existing, "dnd", "New text")

        self.assertEqual(decode_settings_data_version(merged), 123)
        top = _parse_proto_fields(merged)
        self.assertEqual(_len_field(top, 2), b"\x0a\x03abc")
        self.assertEqual(_len_field(top, 7), b"other")
        # Versions section is untouched byte for byte.
        self.assertEqual(
            _len_field(top, 1), _len_field(_parse_proto_fields(existing), 1)
        )

        status_fields = _parse_proto_fields(_len_field(top, 11))
        self.assertEqual(
            _decode_string_value(_find_proto_field(status_fields, 1)[2]), "dnd"
        )
        # Other status subfields survive.
        self.assertEqual(
            _len_field(status_fields, 3), _encode_proto_field(1, 0, 1)
        )
        self.assertEqual(
            _find_proto_field(status_fields, 4)[2], (333).to_bytes(8, "little")
        )
        self.assertEqual(
            _len_field(status_fields, 5), _encode_proto_field(1, 0, 444)
        )

        custom = _parse_proto_fields(_len_field(status_fields, 2))
        self.assertEqual(_find_proto_field(custom, 1)[2], b"New text")
        self.assertIsNone(_find_proto_field(custom, 2))
        self.assertIsNone(_find_proto_field(custom, 3))
        self.assertIsNone(_find_proto_field(custom, 4))
        self.assertEqual(
            _find_proto_field(custom, 5)[2], (222).to_bytes(8, "little")
        )
        self.assertEqual(_len_field(custom, 6), string_value("work"))
        self.assertTrue(settings_match_status(merged, "dnd", "New text"))
        self.assertFalse(settings_match_status(merged, "dnd", "Old"))
        self.assertFalse(settings_match_status(merged, "idle", "New text"))

    def test_merge_into_empty_settings_creates_sections(self):
        merged = merge_settings_payload(b"", "invisible", "Hidden")
        self.assertIsNone(decode_settings_data_version(merged))
        top = _parse_proto_fields(merged)
        status_fields = _parse_proto_fields(_len_field(top, 11))
        self.assertEqual(
            _decode_string_value(_find_proto_field(status_fields, 1)[2]),
            "invisible",
        )
        self.assertTrue(settings_match_status(merged, "invisible", "Hidden"))

    def test_clearing_text_removes_custom_status_but_keeps_status(self):
        status = (
            _encode_proto_field(1, 2, string_value("online"))
            + _encode_proto_field(2, 2, custom_status("Bye"))
            + _encode_proto_field(3, 2, _encode_proto_field(1, 0, 0))
        )
        existing = settings({11: status})
        merged = merge_settings_payload(existing, "online", "")
        status_fields = _parse_proto_fields(
            _len_field(_parse_proto_fields(merged), 11)
        )
        self.assertIsNone(_len_field(status_fields, 2))
        self.assertEqual(
            _decode_string_value(_find_proto_field(status_fields, 1)[2]), "online"
        )
        self.assertEqual(
            _len_field(status_fields, 3), _encode_proto_field(1, 0, 0)
        )
        self.assertTrue(settings_match_status(merged, "online", ""))

    def test_match_detects_expiring_or_emoji_or_mismatched_status(self):
        status = (
            _encode_proto_field(1, 2, string_value("dnd"))
            + _encode_proto_field(
                2, 2, custom_status("Busy", expires_at_ms=5)
            )
        )
        self.assertFalse(settings_match_status(settings({11: status}), "dnd", "Busy"))

        status = (
            _encode_proto_field(1, 2, string_value("dnd"))
            + _encode_proto_field(
                2, 2, custom_status("Busy", emoji_name="wave")
            )
        )
        self.assertFalse(settings_match_status(settings({11: status}), "dnd", "Busy"))

        status = _encode_proto_field(1, 2, string_value("idle")) + _encode_proto_field(
            2, 2, custom_status("Busy")
        )
        self.assertFalse(settings_match_status(settings({11: status}), "dnd", "Busy"))

        status = _encode_proto_field(1, 2, string_value("dnd"))
        self.assertFalse(settings_match_status(settings({11: status}), "dnd", "Busy"))
        self.assertTrue(settings_match_status(settings({11: status}), "dnd", ""))

    def test_malformed_payloads_fail_closed(self):
        self.assertFalse(settings_match_status(b"\x08", "online", "x"))
        self.assertIsNone(decode_settings_data_version(b"\xff" * 12))
        with self.assertRaises(ValueError):
            merge_settings_payload(b"\x0b", "online", "x")

    def test_duplicate_updated_field_is_replaced_once(self):
        existing = settings(
            {
                11: (
                    _encode_proto_field(1, 2, string_value("online"))
                    + _encode_proto_field(1, 2, string_value("idle"))
                    + _encode_proto_field(7, 0, 9)
                )
            }
        )
        merged = merge_settings_payload(existing, "dnd", "x")
        status_fields = _parse_proto_fields(
            _len_field(_parse_proto_fields(merged), 11)
        )
        statuses = [
            _decode_string_value(field[2])
            for field in status_fields
            if field[0] == 1
        ]
        self.assertEqual(statuses, ["dnd"])
        self.assertIn((7, 0, 9), status_fields)


if __name__ == "__main__":
    unittest.main()
