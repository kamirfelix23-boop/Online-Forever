"""Environment configuration for the Online Forever selfbot."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Optional

VALID_STATUSES = ("online", "idle", "dnd", "invisible")
MAX_STATUS_TEXT_LENGTH = 128

DEFAULT_STATUS_MODE = "online"
DEFAULT_STATUS_TEXT = "Online 24/7"
DEFAULT_PORT = 8080
DEFAULT_STATE_FILE = "data/state.json"


@dataclass(frozen=True)
class Config:
    token: str
    owner_id: Optional[str]
    status_mode: str
    status_text: str
    port: int
    state_file: str

    @property
    def owner_restricted(self) -> bool:
        return bool(self.owner_id)


def normalize_status_mode(value: str) -> str:
    """Return a gateway-valid presence status, falling back to online."""
    candidate = (value or "").strip().lower()
    if candidate in ("offline",):
        # `offline` is the user-facing word for an invisible presence.
        return "invisible"
    return candidate if candidate in VALID_STATUSES else DEFAULT_STATUS_MODE


def clamp_status_text(value: str) -> str:
    """Custom status text: single line, capped at Discord's 128 character limit."""
    collapsed = " ".join((value or "").split())
    return collapsed[:MAX_STATUS_TEXT_LENGTH]


def load_config(environ: Optional[Mapping[str, str]] = None) -> Config:
    env = os.environ if environ is None else environ

    token = (env.get("DISCORD_TOKEN") or "").strip()
    if not token:
        raise ConfigError("DISCORD_TOKEN is not set")

    raw_mode = env.get("STATUS_MODE", DEFAULT_STATUS_MODE)
    mode = normalize_status_mode(raw_mode)
    if (raw_mode or "").strip().lower() not in (*VALID_STATUSES, "offline"):
        print(f"[!] STATUS_MODE={raw_mode!r} is not valid; defaulting to {mode!r}")

    raw_text = env.get("STATUS_TEXT", DEFAULT_STATUS_TEXT)
    text = clamp_status_text(raw_text)

    raw_owner = (env.get("OWNER_ID") or "").strip()
    owner_id = raw_owner if raw_owner.isdigit() else None
    if raw_owner and not owner_id:
        print(f"[!] OWNER_ID={raw_owner!r} is not a numeric Discord user id; ignoring it")

    raw_port = (env.get("PORT") or str(DEFAULT_PORT)).strip()
    try:
        port = int(raw_port)
        if not (0 < port < 65536):
            raise ValueError
    except ValueError:
        print(f"[!] PORT={raw_port!r} is invalid; defaulting to {DEFAULT_PORT}")
        port = DEFAULT_PORT

    state_file = (env.get("STATE_FILE") or DEFAULT_STATE_FILE).strip() or DEFAULT_STATE_FILE

    return Config(
        token=token,
        owner_id=owner_id,
        status_mode=mode,
        status_text=text,
        port=port,
        state_file=state_file,
    )


class ConfigError(Exception):
    """Raised when a required setting is missing."""
