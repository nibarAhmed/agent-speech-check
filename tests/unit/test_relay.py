from __future__ import annotations

import asyncio
import json
import shutil
import socket
import ssl
import threading
import time
from pathlib import Path
from types import TracebackType

import pytest
from cryptography.hazmat.primitives import serialization

from agent_speech_check.daemon.speech_log import SpeechLog
from agent_speech_check.errors import FileUnusable, OperationalError, ProtocolError
from agent_speech_check.inputs.keys import Key
from agent_speech_check.nvda import relay


def _client_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@pytest.mark.asyncio
async def test_connection_that_never_joins_is_dropped(tmp_path: Path) -> None:
    r = relay.Relay(relay.load_or_create(tmp_path), SpeechLog(), join_timeout_s=0.5)
    server = await r.start(0)
    context = _client_context()
    async with server:
        reader, writer = await asyncio.open_connection(relay.HOST, r.port, ssl=context)
        started = time.monotonic()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        assert 0.4 < time.monotonic() - started < 3
        writer.close()
        await writer.wait_closed()
    assert r.last_error == "the connection sent no join within 0.5 s"
    assert not r.connected
    assert r.losses == []


def _follower(port: int, channel: str, lines: list[bytes], closed: threading.Event) -> None:
    """NVDA in a thread, so it still reads while the relay's event loop is blocked."""
    join = {"type": "join", "channel": channel, "connection_type": "slave"}
    with (
        socket.create_connection((relay.HOST, port), timeout=5) as raw,
        _client_context().wrap_socket(raw) as sock,
    ):
        sock.sendall(json.dumps(join).encode() + b"\n")
        data = b""
        while chunk := sock.recv(4096):
            data += chunk
    lines.extend(data.splitlines())
    closed.set()


@pytest.mark.asyncio
async def test_stop_delivers_queued_key_releases_before_it_returns(tmp_path: Path) -> None:
    # The daemon stops NVDA or the ssh tunnel right after: a release still queued is lost.
    credentials = relay.load_or_create(tmp_path)
    r = relay.Relay(credentials, SpeechLog())
    joined = asyncio.Event()
    r.on_join = joined.set
    server = await r.start(0)
    lines: list[bytes] = []
    closed = threading.Event()
    follower = threading.Thread(
        target=_follower, args=(r.port, credentials.channel, lines, closed), daemon=True
    )
    follower.start()
    async with server:
        await asyncio.wait_for(joined.wait(), 5)
        r.write_key(Key("shift", 0x10, extended=False, keysym="Shift_L"), pressed=False)
        await r.stop()
        # Blocks the loop, as the daemon's synchronous NVDA stop does.
        assert closed.wait(5)
    follower.join(5)
    assert json.loads(lines[-1]) == {
        "type": "key",
        "vk_code": 0x10,
        "extended": False,
        "pressed": False,
    }


def _depth(tb: TracebackType | None) -> int:
    depth = 0
    while tb is not None:
        depth += 1
        tb = tb.tb_next
    return depth


def test_a_kept_protocol_error_does_not_grow_each_time_it_is_raised(tmp_path: Path) -> None:
    r = relay.Relay(relay.load_or_create(tmp_path), SpeechLog())
    r._lost(ProtocolError('NVDA reported an error: "boom"'))
    depths = []
    for _ in range(3):
        with pytest.raises(ProtocolError, match="NVDA reported an error") as caught:
            r.check(0, drop_fails=False)
        depths.append(_depth(caught.value.__traceback__))
    assert depths[0] == depths[1] == depths[2]


@pytest.mark.parametrize("content", ["not json", '{"channel": ""}', "[]"])
def test_a_broken_relay_file_needs_deleting_not_new_arguments(tmp_path: Path, content: str) -> None:
    # asc wrote relay.json itself, so no argument fixes it; deleting it does.
    relay.load_or_create(tmp_path)
    (tmp_path / "relay.json").write_text(content, encoding="utf-8")
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert str(tmp_path / "relay.json") in exc.value.message
    assert exc.value.hint is not None
    assert "delete" in exc.value.hint


def test_a_relay_file_that_cannot_be_read_fails(tmp_path: Path) -> None:
    (tmp_path / "relay.json").mkdir()
    with pytest.raises(FileUnusable) as exc:
        relay.load_or_create(tmp_path)
    assert str(tmp_path / "relay.json") in exc.value.message
    assert exc.value.hint is not None
    assert "permissions" in exc.value.hint


def test_a_relay_folder_that_cannot_be_made_fails(tmp_path: Path) -> None:
    folder = tmp_path / "target"
    folder.write_text("", encoding="utf-8")
    with pytest.raises(FileUnusable) as exc:
        relay.load_or_create(folder)
    assert str(folder) in exc.value.message


def test_a_relay_file_that_is_not_utf8_needs_deleting(tmp_path: Path) -> None:
    (tmp_path / "relay.json").write_bytes(b'{"channel": "\xff"}')
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert "delete" in (exc.value.hint or "")


def test_a_broken_relay_cert_needs_deleting(tmp_path: Path) -> None:
    relay.load_or_create(tmp_path)
    (tmp_path / "relay_cert.pem").write_text("not a cert", encoding="utf-8")
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert str(tmp_path / "relay_cert.pem") in exc.value.message
    assert "delete" in (exc.value.hint or "")


@pytest.mark.asyncio
async def test_a_flood_of_blank_lines_before_the_join_is_skipped(tmp_path: Path) -> None:
    credentials = relay.load_or_create(tmp_path)
    r = relay.Relay(credentials, SpeechLog())
    server = await r.start(0)
    context = _client_context()
    join = {"type": "join", "channel": credentials.channel, "connection_type": "slave"}
    async with server:
        reader, writer = await asyncio.open_connection(relay.HOST, r.port, ssl=context)
        writer.write(b"\n" * 5000 + json.dumps(join).encode() + b"\n")
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        writer.close()
        await writer.wait_closed()
    assert reply["type"] == "channel_joined"


@pytest.mark.asyncio
async def test_a_relay_serves_no_one_until_it_has_its_key(tmp_path: Path) -> None:
    r = relay.Relay(None, SpeechLog())
    server = await r.start(0)
    context = _client_context()
    async with server:
        with pytest.raises((ssl.SSLError, ConnectionResetError)):
            await asyncio.open_connection(relay.HOST, r.port, ssl=context)
        assert r.status_fields()["channel"] is None
        credentials = relay.load_or_create(tmp_path)
        r.use(credentials)
        join = {"type": "join", "channel": credentials.channel, "connection_type": "slave"}
        reader, writer = await asyncio.open_connection(relay.HOST, r.port, ssl=context)
        writer.write(json.dumps(join).encode() + b"\n")
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        writer.close()
        await writer.wait_closed()
    assert reply["type"] == "channel_joined"


def test_a_broken_relay_key_needs_deleting(tmp_path: Path) -> None:
    relay.load_or_create(tmp_path)
    (tmp_path / "relay_key.pem").write_text("not a key", encoding="utf-8")
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert str(tmp_path / "relay_key.pem") in exc.value.message
    assert "delete" in (exc.value.hint or "")


def test_a_relay_key_from_another_cert_needs_deleting(tmp_path: Path) -> None:
    relay.load_or_create(tmp_path)
    other = tmp_path / "other"
    relay.load_or_create(other)
    shutil.copy(other / "relay_key.pem", tmp_path / "relay_key.pem")
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert str(tmp_path / "relay_key.pem") in exc.value.message
    assert "delete" in (exc.value.hint or "")


def test_an_encrypted_relay_key_needs_deleting(tmp_path: Path) -> None:
    creds = relay.load_or_create(tmp_path)
    key = serialization.load_pem_private_key(creds.key.read_bytes(), password=None)
    creds.key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret"),
        )
    )
    with pytest.raises(OperationalError) as exc:
        relay.load_or_create(tmp_path)
    assert str(creds.key) in exc.value.message
    assert "delete" in (exc.value.hint or "")
