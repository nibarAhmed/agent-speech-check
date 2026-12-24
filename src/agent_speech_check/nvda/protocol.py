"""The NVDA Remote Access wire format, as observed in `docs/protocol.md`.

Pure functions, no I/O: `parse_message` turns one received line into a frozen
dataclass, and the `encode_*` functions build the lines `asc` sends. `asc`
is the relay and the leader, and NVDA is the follower.

An unknown `type` becomes `Unknown`, so a newer NVDA doesn't break `asc`.
Anything else that doesn't fit raises `ProtocolError`.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent_speech_check.errors import ProtocolError, show
from agent_speech_check.validate import Fields

MAX_LINE = 1024 * 1024
LEADER_ID = 1


@dataclass(frozen=True)
class Join:
    channel: str
    connection_type: str


@dataclass(frozen=True)
class Speak:
    """One utterance. `text` is the spoken strings, stripped and joined by spaces."""

    text: str


@dataclass(frozen=True)
class Activity:
    """A sign that NVDA is busy, whose fields `asc` needs none of."""


@dataclass(frozen=True)
class Ping:
    pass


@dataclass(frozen=True)
class Wave:
    """A sound NVDA played. `name` is the file's base name, such as `focusMode.wav`."""

    name: str


@dataclass(frozen=True)
class Unknown:
    type: str


type Message = Join | Speak | Activity | Ping | Wave | Unknown


def _speak(f: Fields) -> Speak:
    strings = [item.strip() for item in f.items("sequence") if isinstance(item, str)]
    return Speak(" ".join(s for s in strings if s))


def _wave(f: Fields) -> Wave:
    path = f.text("fileName", max_len=4096)
    # A Windows path from NVDA's machine: keep only the base name.
    return Wave(path.replace("/", "\\").rsplit("\\", 1)[-1])


def _error(f: Fields) -> Message:
    raise ProtocolError(f"NVDA reported an error: {show(f.opt_text('message') or '(no message)')}")


_PARSERS: dict[str, Callable[[Fields], Message]] = {
    **dict.fromkeys(("protocol_version", "cancel", "tone", "pause_speech"), lambda _f: Activity()),
    "join": lambda f: Join(f.text("channel", max_len=1024), f.text("connection_type")),
    "speak": _speak,
    "ping": lambda _f: Ping(),
    "wave": _wave,
    "error": _error,
}


def parse_message(line: bytes) -> Message:
    """Parse one line received from NVDA, without its trailing newline."""
    if len(line) > MAX_LINE:
        raise ProtocolError(f"NVDA sent a line longer than {MAX_LINE} bytes")
    try:
        raw = json.loads(line)
    except (ValueError, UnicodeDecodeError) as error:
        raise ProtocolError(f"NVDA sent a line that is not a JSON object: {error}") from None
    kind = Fields(raw, "NVDA message", ProtocolError).text("type", max_len=100)
    parser = _PARSERS.get(kind)
    if parser is None:
        return Unknown(kind)
    message: Message = parser(Fields(raw, f"NVDA {kind} message", ProtocolError))
    return message


def _line(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _leader() -> dict[str, Any]:
    return {"id": LEADER_ID, "connection_type": "master"}


def encode_channel_joined(channel: str) -> bytes:
    """The relay's reply to a follower's `join`. It must list a leader, or NVDA sends no speech."""
    return _line(
        {
            "type": "channel_joined",
            "channel": channel,
            "user_ids": [LEADER_ID],
            "clients": [_leader()],
        }
    )


def encode_key(vk_code: int, *, extended: bool, pressed: bool) -> bytes:
    return _line({"type": "key", "vk_code": vk_code, "extended": extended, "pressed": pressed})


def encode_ping() -> bytes:
    return _line({"type": "ping"})


def encode_error(message: str) -> bytes:
    return _line({"type": "error", "message": message})
