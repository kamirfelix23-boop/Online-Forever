"""Persistent presence state (status mode + custom status text)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Optional

from config import clamp_status_text, normalize_status_mode

log = logging.getLogger("online-forever.state")


@dataclass
class PresenceState:
    status: str
    text: str


def load_state(path: str, default_status: str, default_text: str) -> PresenceState:
    """Load state from disk, falling back to the supplied defaults.

    A missing or corrupt file is never fatal: the bot boots with env defaults.
    """
    fallback = PresenceState(
        status=normalize_status_mode(default_status),
        text=clamp_status_text(default_text),
    )
    if not path or not os.path.exists(path):
        return fallback

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
    except Exception as exc:  # corrupt JSON, permissions, half-written file
        log.warning("Could not read state file %s (%s); using env defaults", path, exc)
        return fallback

    status = normalize_status_mode(str(data.get("status", fallback.status)))
    text = clamp_status_text(str(data.get("text", fallback.text)))
    return PresenceState(status=status, text=text)


def save_state(path: str, state: PresenceState) -> bool:
    """Atomically persist state. Returns False on any filesystem failure."""
    if not path:
        return False
    tmp_path = f"{path}.tmp"
    payload = {"status": state.status, "text": state.text}
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        return True
    except OSError as exc:
        log.warning("Could not save state file %s (%s)", path, exc)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return False
