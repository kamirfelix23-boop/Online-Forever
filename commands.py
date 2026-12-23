"""Pure command parsing and reply formatting. No I/O in this module."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from config import MAX_STATUS_TEXT_LENGTH

# Both spellings were supported by the original script; keep them working.
PREFIX_PATTERN = re.compile(r"^(?:rezty|rezy)\s+(.+)$", re.IGNORECASE | re.DOTALL)

STATUS_WORDS = {
    "on": "online",
    "online": "online",
    "idle": "idle",
    "ausente": "idle",
    "dnd": "dnd",
    "offline": "invisible",
    "invisible": "invisible",
}

STATUS_LABELS = {
    "online": "ONLINE",
    "idle": "IDLE",
    "dnd": "DO NOT DISTURB",
    "invisible": "INVISIBLE",
}

STATUS_CHANGE_REPLIES = {
    "online": "✅ Estado cambiado a **ONLINE**",
    "idle": "💤 Estado cambiado a **IDLE**",
    "dnd": "🚫 Estado cambiado a **DO NOT DISTURB**",
    "invisible": "🌙 Estado cambiado a **INVISIBLE**",
}

HELP_MSG = (
    "📖 **Comandos de Online Forever**\n"
    "Prefijo: `rezty ` o `rezy `\n\n"
    "**Presencia**\n"
    "• `rezty on` / `rezty online` → Online\n"
    "• `rezty idle` → Ausente\n"
    "• `rezty dnd` → No molestar\n"
    "• `rezty offline` → Invisible\n"
    "• `rezty status: texto` → Cambiar texto personalizado (máx. 128)\n"
    "• `rezty status clear` → Quitar el texto personalizado\n"
    "• `rezty status` → Ver estado actual\n\n"
    "**Información**\n"
    "• `rezty ping` → Latencia de la API de Discord\n"
    "• `rezty uptime` → Tiempo encendido y sesiones\n"
    "• `rezty help` → Esta ayuda"
)


@dataclass(frozen=True)
class ParsedCommand:
    name: str
    arg: Optional[str] = None


def parse_command(content: str) -> Optional[ParsedCommand]:
    """Parse a DM body into a command.

    Keywords are case-insensitive; `status:` payloads keep their original case
    and emoji. Returns None when the message is not addressed to the bot.
    """
    if not content:
        return None
    body = content.strip()
    match = PREFIX_PATTERN.match(body)
    if not match:
        return None

    rest = match.group(1).strip()
    if not rest:
        return None

    lowered = rest.lower()

    if lowered.startswith("status:"):
        arg = rest[len("status:"):].strip()
        return ParsedCommand("set_text", arg)

    if lowered == "status clear":
        return ParsedCommand("clear_text")

    first_token = lowered.split(None, 1)[0]

    if first_token in STATUS_WORDS:
        return ParsedCommand("set_status", STATUS_WORDS[first_token])
    if lowered == "status":
        return ParsedCommand("status")
    if lowered == "help":
        return ParsedCommand("help")
    if lowered == "ping":
        return ParsedCommand("ping")
    if lowered == "uptime":
        return ParsedCommand("uptime")

    return ParsedCommand("unknown")


def validate_status_text(text: str) -> tuple[Optional[str], Optional[str]]:
    """Return (clean_text, error_reply). Keeps case and emoji, strips newlines."""
    if not text:
        return None, "❌ Escribe: `rezty status: nuevo texto`"
    cleaned = " ".join(text.split())
    if not cleaned:
        return None, "❌ Escribe: `rezty status: nuevo texto`"
    if len(cleaned) > MAX_STATUS_TEXT_LENGTH:
        return None, (
            f"❌ El texto es demasiado largo ({len(cleaned)}/{MAX_STATUS_TEXT_LENGTH} caracteres)."
        )
    return cleaned, None


def status_reply(status: str, text: str) -> str:
    label = STATUS_LABELS.get(status, status.upper())
    shown_text = text if text else "(sin texto)"
    return f"📊 Estado actual: **{label}**\n📝 Texto: {shown_text}"


def uptime_reply(
    process_uptime_seconds: float,
    connected_since: Optional[datetime],
    sessions: int,
    resumes: int,
    now: Optional[datetime] = None,
) -> str:
    lines = [f"⏱️ Uptime del proceso: {format_duration(process_uptime_seconds)}"]
    if connected_since is not None:
        current = now or datetime.now(timezone.utc)
        since = connected_since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        connected_for = max(0.0, (current - connected_since).total_seconds())
        lines.append(f"🔌 Conectado desde: {since} ({format_duration(connected_for)})")
    else:
        lines.append("🔌 Gateway: reconectando…")
    lines.append(f"🔄 Sesiones: {sessions} · Resumes: {resumes}")
    return "\n".join(lines)


def format_duration(seconds: float) -> str:
    total = int(max(0.0, seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)
