from __future__ import annotations

import asyncio
import io
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent_speech_check.config.targets import Target
from agent_speech_check.daemon.speech_log import SpeechLog
from agent_speech_check.errors import OperationalError, OrcaNotConnected, ProtocolError, UsageError
from agent_speech_check.inputs.keyboard import Keyboard
from agent_speech_check.inputs.keys import KEYS, parse_gesture, typed_gestures
from agent_speech_check.orca import helper, link
from agent_speech_check.orca.link import (
    Done,
    Failed,
    Help,
    OrcaLink,
    Ready,
    Record,
    parse_message,
)
from agent_speech_check.system import spawn


@pytest.mark.parametrize(
    ("gesture", "keysyms"),
    [
        ("Orca+T", ["Insert", "t"]),
        ("NVDA+Shift+Numpad5", ["Insert", "Shift_L", "KP_Begin"]),
        ("Control+Alt+Windows+F5", ["Control_L", "Alt_L", "Super_L", "F5"]),
        ("Enter", ["Return"]),
        ("PageDown", ["Next"]),
        ("Equals", ["equal"]),
        ("7", ["7"]),
    ],
)
def test_keysyms(gesture: str, keysyms: list[str]) -> None:
    assert [key.keysym for key in parse_gesture(gesture).strokes] == keysyms


def test_typed_text_needs_no_keyboard_layout() -> None:
    gestures = typed_gestures("aB!é\r\n\t")
    assert [g.key.keysym for g in gestures] == [
        "U0061",
        "U0042",
        "U0021",
        "U00E9",
        "Return",
        "Tab",
    ]
    assert all(not g.modifiers for g in gestures)


def test_control_characters_are_not_typed() -> None:
    with pytest.raises(UsageError, match="cannot type these characters"):
        typed_gestures("a\x07b")


def test_helper_command_local_and_over_ssh() -> None:
    assert link.helper_command(None) == ["python3", "-I", "-c", link.BOOTSTRAP]
    remote = link.helper_command("me@vm")
    assert remote[:-1] == [
        *("ssh", "-T", "-o", "BatchMode=yes"),
        *("-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"),
        *("--", "me@vm"),
    ]
    assert remote[-1] == f"python3 -I -c '{link.BOOTSTRAP}'"
    # Windows passes it on one command line: nothing in it needs escaping there.
    assert not set('"\\') & set(link.BOOTSTRAP)


def test_payload_is_what_the_bootstrap_reads() -> None:
    length, rest = link.payload({"watch": "s3cret", "restart": "always"}).split(b"\n", 1)
    assert rest[: int(length)] == Path(helper.__file__).read_bytes()
    assert rest[int(length) :] == b'{"watch": "s3cret", "restart": "always"}\n'
    assert link.payload({}).endswith(b"\n{}\n")


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (b'{"ready": "51.1"}', Ready("51.1")),
        (b'{"ready": "51.1", "restarted": true}', Ready("51.1", restarted=True)),
        (b'{"record": {"kind": "speech", "text": "OK button"}}', Record("speech", "OK button")),
        (b'{"record": {"kind": "interrupt"}}', Record("interrupt", None)),
        (b'{"done": 3}', Done(3, None)),
        (b'{"done": 4, "error": "no such file"}', Done(4, "no such file")),
        # A failed launch names its command, up to ipc's 8000 characters.
        (b'{"done": 5, "error": "' + b"x" * 9000 + b'"}', Done(5, "x" * 2000)),
        (b'{"failed": "setup", "reason": "missing xdotool"}', ("missing xdotool", "install Orca")),
        (b'{"failed": "busy", "reason": "Orca runs"}', ("Orca runs", "close that Orca")),
        (b'{"failed": "watch", "reason": "no secret"}', ("no secret", "restart Orca")),
        (b'{"failed": "no_orca", "reason": "no Orca"}', ("no Orca", "start Orca first")),
        (
            b'{"failed": "restart", "reason": "no secret"}',
            ("no secret", "asc start --mode watch in a terminal"),
        ),
        (b'{"failed": "help", "reason": "not found"}', ("not found", "help readable")),
        (b'{"help": {"/a/commands_a.page": ""}}', Help({"/a/commands_a.page": ""})),
    ],
)
def test_helper_messages(line: bytes, message: object) -> None:
    got = parse_message(line)
    if isinstance(message, tuple):
        text, hint = message
        assert isinstance(got, Failed)
        assert isinstance(got.error, OperationalError)
        assert text in got.error.message
        assert hint in (got.error.hint or "")
    else:
        assert got == message


def test_clean_env_restores_pyinstaller_library_path() -> None:
    base = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/asc/_internal"}
    assert spawn.clean_env(base, platform="linux", frozen=False) is None
    assert spawn.clean_env(base, platform="win32", frozen=True) is None
    # No original LD_LIBRARY_PATH: PyInstaller's path is removed so system Orca loads its own libs.
    assert spawn.clean_env(base, platform="linux", frozen=True) == {"PATH": "/usr/bin"}
    with_orig = {**base, "LD_LIBRARY_PATH_ORIG": "/custom/lib"}
    assert spawn.clean_env(with_orig, platform="linux", frozen=True) == {
        "PATH": "/usr/bin",
        "LD_LIBRARY_PATH": "/custom/lib",
    }


def test_can_restart_needs_display_and_orca(tmp_path: Path) -> None:
    name = "orca.exe" if sys.platform == "win32" else "orca"
    exe = tmp_path / name
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    path = str(tmp_path)
    assert helper.can_restart({"DISPLAY": ":0", "PATH": path})
    assert helper.can_restart({"WAYLAND_DISPLAY": "wayland-0", "PATH": path})
    assert not helper.can_restart({"PATH": path})
    assert not helper.can_restart({"DISPLAY": ":0", "PATH": str(tmp_path / "empty")})


@pytest.mark.parametrize(
    "line", [b"not json", b"[]", b'{"done": "x"}', b'{"failed": "why"}', b'{"help": {"/a": 1}}']
)
def test_bad_helper_messages(line: bytes) -> None:
    with pytest.raises(ProtocolError):
        parse_message(line)


# The helper passes Orca's records on as Orca wrote them: one asc can't read is skipped.
@pytest.mark.parametrize(
    "line",
    [
        b'{"later": 1}',
        b'{"record": {"kind": "speech", "text": 5}}',
        b'{"record": {"text": "OK"}}',
        b'{"record": ["speech"]}',
    ],
)
def test_unknown_helper_message_is_skipped(line: bytes) -> None:
    assert parse_message(line) is None


def test_taking_records_in_never_waits_for_them_to_go_out() -> None:
    # An Orca whose recording pipe fills stops: in watch mode, the user's own.
    records = helper.Records(limit=3)
    records.drain(io.BytesIO(b"".join(b"%d\n" % n for n in range(10))))
    assert list(iter(records.take, None)) == [b"7\n", b"8\n", b"9\n"]


def test_watch_secret_is_made_once_and_kept(tmp_path: Path) -> None:
    path = tmp_path / "state" / "orca-secret"
    secret = link.watch_secret(path)
    assert len(secret) == 32
    assert link.watch_secret(path) == secret


def test_orca_version() -> None:
    assert helper.orca_version("Orca version 51.1, AT-SPI2 version: 2.62.1") == (51, 1)
    assert helper.orca_version("command not found") is None


def test_another_orca_of_the_same_user(tmp_path: Path) -> None:
    (tmp_path / "self").mkdir()  # not a pid: skipped
    (tmp_path / "41").mkdir()
    (tmp_path / "41" / "comm").write_text("bash\n")
    assert not helper.others_running((tmp_path / "41").stat().st_uid, tmp_path)
    (tmp_path / "42").mkdir()
    (tmp_path / "42" / "comm").write_text("orca\n")
    uid = (tmp_path / "42").stat().st_uid
    assert helper.others_running(uid, tmp_path)
    assert not helper.others_running(uid + 1, tmp_path)


def test_children_of_a_process(tmp_path: Path) -> None:
    (tmp_path / "self").mkdir()  # not a pid: skipped
    for pid, stat in [
        ("10", "10 (bash) S 1 10"),
        ("11", "11 (a) b) S 7 11"),
        ("12", "12 (x) Z 7 1"),
    ]:
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "stat").write_text(stat)
    assert sorted(helper.children_of(7, tmp_path)) == [11, 12]


def test_folders_of_killed_helpers_are_removed(tmp_path: Path) -> None:
    proc, temp = tmp_path / "proc", tmp_path / "tmp"
    (proc / "41").mkdir(parents=True)
    for name, pid in [("asc-orca-live", "41"), ("asc-orca-dead", "42"), ("asc-orca-new", None)]:
        (temp / name / "home").mkdir(parents=True)
        if pid is not None:
            (temp / name / "pid").write_text(pid)
    (temp / "other").mkdir()
    uid = temp.stat().st_uid
    helper.remove_stale(temp, uid + 1, proc)
    assert (temp / "asc-orca-dead").exists()
    helper.remove_stale(temp, uid, proc)
    # A helper that hasn't written its pid yet may be starting.
    assert sorted(p.name for p in temp.iterdir()) == ["asc-orca-live", "asc-orca-new", "other"]


def test_a_wait_fails_once_orca_is_gone() -> None:
    speech = SpeechLog()
    orca = OrcaLink(None, speech)
    orca._dispatch(Ready("51.1"))
    orca.check(0, drop_fails=False)
    orca._ended(0, None)
    check = lambda: orca.check(0, drop_fails=False)  # noqa: E731
    with pytest.raises(OrcaNotConnected):
        asyncio.run(speech.wait_match(re.compile("hello"), 0, 60, check))


def test_a_helper_that_stops_answering_is_a_lost_link(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(link, "ACK_TIMEOUT_S", 0.2)
    hangs = "import sys; sys.stdin.buffer.read()"  # the peer under test never answers

    async def scenario() -> OrcaLink:
        speech = SpeechLog()
        orca = OrcaLink(None, speech)
        keyboard = Keyboard(Target("desktop", 0, os="linux"), orca, speech)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", hangs, stdin=subprocess.PIPE
        )
        orca._process, orca._stdin = process, process.stdin
        orca._dispatch(Ready("51.1"))
        both = keyboard.press((parse_gesture("Tab"),), 0, 5), orca.launch("gedit")
        lost = await asyncio.gather(*both, return_exceptions=True)
        assert all(isinstance(error, OrcaNotConnected) for error in lost)
        assert not orca.connected  # as asc status says
        keyboard.release_all()  # the Tab it may still hold, with Orca gone
        orca._ended(await process.wait(), None)
        return orca

    orca = asyncio.run(scenario())
    assert orca.failure is None
    assert orca.losses == [None]
    assert orca.last_error is not None
    assert "did not answer" in orca.last_error


def test_no_ssh_on_this_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    speech = SpeechLog()
    orca = OrcaLink("me@vm", speech)
    asyncio.run(orca.run())
    assert isinstance(orca.failure, OperationalError)
    assert "cannot run ssh" in orca.failure.message
    keyboard = Keyboard(Target("remote", 0, ssh="me@vm", os="linux"), orca, speech)
    with pytest.raises(OrcaNotConnected):
        asyncio.run(keyboard.press((parse_gesture("Tab"),), 0, 1))
    with pytest.raises(OrcaNotConnected):
        orca.write_key(KEYS["tab"], pressed=True)


# select takes no pipes on Windows.
@pytest.mark.linux
@pytest.mark.parametrize(("printed", "line"), [(b"12\nmore\n", "12"), (b"12", "12"), (b"", "")])
def test_the_first_line_of_a_child_that_printed_or_exited(printed: bytes, line: str) -> None:
    read, write = os.pipe()
    os.write(write, printed)
    os.close(write)
    try:
        assert helper.first_line(read, "Xvfb", 5) == line
    finally:
        os.close(read)


# select takes no pipes on Windows.
@pytest.mark.linux
def test_a_child_that_never_prints_its_first_line_fails_setup() -> None:
    read, write = os.pipe()
    try:
        with pytest.raises(helper.Failed, match="Xvfb did not start"):
            helper.first_line(read, "Xvfb", 0.2)
    finally:
        os.close(read)
        os.close(write)


def test_desktop_environment_excludes_orca_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCA_TEST_RPC_SECRET", "inherited-secret")
    session = helper.Session.__new__(helper.Session)
    session.folder = tmp_path
    session.env = dict(os.environ)

    session._environment()

    assert "ORCA_TEST_RPC_SECRET" not in session.env


def _dbus_test_field(code: int, sig: str, value: object) -> bytes:
    header = bytes([code, len(sig)]) + sig.encode("ascii") + b"\x00"
    if sig in ("s", "o"):
        encoded = str(value).encode("utf-8")
        return header + struct.pack("<I", len(encoded)) + encoded + b"\x00"
    if sig == "g":
        encoded = str(value).encode("ascii")
        return header + bytes([len(encoded)]) + encoded + b"\x00"
    if sig == "u":
        assert isinstance(value, int)
        return header + struct.pack("<I", value)
    raise AssertionError(f"unexpected signature {sig!r}")


def _dbus_test_message(
    msg_type: int,
    serial: int,
    fields: list[tuple[int, str, object]],
    args: tuple[str, ...] = (),
) -> bytes:
    encoded_fields = bytearray()
    for code, sig, value in fields:
        encoded_fields.extend(b"\x00" * ((-len(encoded_fields)) % 8))
        encoded_fields.extend(_dbus_test_field(code, sig, value))
    body = bytearray()
    for arg in args:
        body.extend(b"\x00" * ((-len(body)) % 4))
        raw = arg.encode("utf-8")
        body.extend(struct.pack("<I", len(raw)) + raw + b"\x00")
    header_pad = b"\x00" * ((-len(encoded_fields)) % 8)
    fixed = struct.pack(
        "<BBBBIII", ord("l"), msg_type, 0, 1, len(body), serial, len(encoded_fields)
    )
    return fixed + bytes(encoded_fields) + header_pad + bytes(body)


def _dbus_test_decode_call(fields: bytes, body: bytes) -> tuple[dict[int, str], tuple[str, ...]]:
    decoded: dict[int, str] = {}
    sig_val = ""
    pos = 0
    while pos < len(fields):
        pos = (pos + 7) & ~7
        code = fields[pos]
        sig_len = fields[pos + 1]
        pos += 2
        sig = fields[pos : pos + sig_len].decode("ascii")
        pos += sig_len + 1
        if sig in ("s", "o"):
            pos = (pos + 3) & ~3
            (length,) = struct.unpack_from("<I", fields, pos)
            pos += 4
            decoded[code] = fields[pos : pos + length].decode("utf-8")
            pos += length + 1
        elif sig == "g":
            length = fields[pos]
            pos += 1
            sig_val = fields[pos : pos + length].decode("ascii")
            decoded[code] = sig_val
            pos += length + 1
        else:
            raise AssertionError(f"unexpected field signature {sig!r}")
    args: list[str] = []
    bpos = 0
    for ch in sig_val:
        assert ch == "s"
        bpos = (bpos + 3) & ~3
        (length,) = struct.unpack_from("<I", body, bpos)
        bpos += 4
        args.append(body[bpos : bpos + length].decode("utf-8"))
        bpos += length + 1
    return decoded, tuple(args)


class _FakeDbusServer:
    """Minimal local AF_UNIX D-Bus server for testing helper._dbus_call_unix."""

    def __init__(self, address: bytes, *, reply_mode: str = "ok") -> None:
        self.address = address
        self.reply_mode = reply_mode
        self.auth_lines: list[bytes] = []
        self.calls: list[tuple[str, str, str, str, tuple[str, ...]]] = []
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _FakeDbusServer:
        if sys.platform == "win32":
            raise RuntimeError("Linux only")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.address)
        sock.listen(4)
        sock.settimeout(0.2)
        self._sock = sock
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._sock is not None:
            self._sock.close()

    def _run(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5.0)
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        if sys.platform == "win32":
            raise RuntimeError("Linux only")
        with conn.makefile("rb") as rfile:
            if rfile.read(1) != b"\x00":
                return
            auth = rfile.readline().removesuffix(b"\r\n")
            self.auth_lines.append(auth)
            expected = f"AUTH EXTERNAL {str(os.geteuid()).encode('ascii').hex()}".encode("ascii")
            if auth != expected:
                conn.sendall(b"REJECTED EXTERNAL\r\n")
                return
            conn.sendall(b"OK 0123456789abcdef0123456789abcdef\r\n")
            if rfile.readline() != b"BEGIN\r\n":
                return
            out_serial = 100
            while not self._stop.is_set():
                hdr = rfile.read(16)
                if len(hdr) < 16:
                    break
                endian, _mtype, _flags, _ver, body_len, serial, fields_len = struct.unpack(
                    "<BBBBIII", hdr
                )
                assert endian == ord("l")
                fields = rfile.read(fields_len)
                pad = (-fields_len) % 8
                if len(fields) < fields_len or (pad and len(rfile.read(pad)) < pad):
                    break
                body = rfile.read(body_len)
                if len(body) < body_len:
                    break
                decoded, args = _dbus_test_decode_call(fields, body)
                dest, path, iface, member = (
                    decoded.get(6, ""),
                    decoded.get(1, ""),
                    decoded.get(2, ""),
                    decoded.get(3, ""),
                )
                self.calls.append((dest, path, iface, member, args))
                out_serial = self._send_reply(conn, out_serial, serial, dest, member)
                if out_serial < 0:
                    break

    def _send_reply(
        self, conn: socket.socket, out_serial: int, serial: int, dest: str, member: str
    ) -> int:
        out_serial += 1
        conn.sendall(
            _dbus_test_message(
                4,
                out_serial,
                [
                    (1, "o", "/org/freedesktop/DBus"),
                    (2, "s", "org.freedesktop.DBus"),
                    (3, "s", "NameAcquired"),
                    (6, "s", ":1.1"),
                    (7, "s", "org.freedesktop.DBus"),
                    (8, "g", "s"),
                ],
                (":1.1",),
            )
        )
        out_serial += 1
        if member == "Hello":
            fields: list[tuple[int, str, object]] = [
                (5, "u", serial),
                (6, "s", ":1.1"),
                (7, "s", "org.freedesktop.DBus"),
                (8, "g", "s"),
            ]
            conn.sendall(_dbus_test_message(2, out_serial, fields, (":1.1",)))
            return out_serial
        if self.reply_mode == "ok":
            conn.sendall(
                _dbus_test_message(
                    2, out_serial, [(5, "u", serial), (6, "s", ":1.1"), (7, "s", dest)]
                )
            )
            return out_serial
        if self.reply_mode == "error":
            conn.sendall(
                _dbus_test_message(
                    3,
                    out_serial,
                    [
                        (4, "s", "not.known.Error.PermissionError"),
                        (5, "u", serial),
                        (6, "s", ":1.1"),
                        (7, "s", dest),
                    ],
                )
            )
            return out_serial
        self._stop.wait(5.0)
        return -1


def _session_with_env(env: dict[str, str]) -> helper.Session:
    session = helper.Session.__new__(helper.Session)
    session.env = env
    return session


@pytest.mark.linux
def test_dbus_unix_set_log_addresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("Linux only")
    expected_auth = f"AUTH EXTERNAL {str(os.geteuid()).encode('ascii').hex()}".encode("ascii")
    empty_path = str(tmp_path / "no-bin")
    speech_fifo = str(tmp_path / "speech")

    # 1. unix:path= with %20 unescaping, preceded by a non-unix entry, plus trailing ,guid=
    spaced = tmp_path / "dbus dir"
    spaced.mkdir()
    sock_path = spaced / "session.sock"
    with _FakeDbusServer(os.fsencode(sock_path)) as server:
        quoted = str(sock_path).replace(" ", "%20")
        addr = f"tcp:host=127.0.0.1,port=1;unix:path={quoted},guid=deadbeef"
        session = _session_with_env({"DBUS_SESSION_BUS_ADDRESS": addr, "PATH": empty_path})
        assert session._set_log("top-secret", speech_fifo) is True
    assert server.auth_lines == [expected_auth]
    assert server.calls == [
        ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello", ()),
        (
            "org.gnome.Orca1.Service",
            "/org/gnome/Orca1/Service/SpeechPresenter",
            "org.gnome.Orca1.SpeechPresenter",
            "SetLogFileForTesting",
            ("top-secret", speech_fifo),
        ),
    ]

    # 2. unix:abstract= with %2C unescaping
    abstract_name = f"asc-test-dbus-{os.getpid()}-{secrets.token_hex(8)},abs"
    with _FakeDbusServer(b"\x00" + abstract_name.encode("ascii")) as server:
        addr = f"unix:abstract={abstract_name.replace(',', '%2C')}"
        session = _session_with_env({"DBUS_SESSION_BUS_ADDRESS": addr, "PATH": empty_path})
        assert session._set_log("top-secret", "") is True
    assert server.calls[-1][-1] == ("top-secret", "")

    # 3. unix:runtime=yes using XDG_RUNTIME_DIR/bus
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with _FakeDbusServer(os.fsencode(runtime / "bus")) as server:
        session = _session_with_env(
            {
                "DBUS_SESSION_BUS_ADDRESS": "unix:runtime=yes",
                "XDG_RUNTIME_DIR": str(runtime),
                "PATH": empty_path,
            }
        )
        assert session._set_log("top-secret", speech_fifo) is True
    assert len(server.calls) == 2

    # 4. Unset DBUS_SESSION_BUS_ADDRESS falls back to $XDG_RUNTIME_DIR/bus
    runtime_fallback = tmp_path / "runtime-fallback"
    runtime_fallback.mkdir()
    with _FakeDbusServer(os.fsencode(runtime_fallback / "bus")) as server:
        session = _session_with_env({"XDG_RUNTIME_DIR": str(runtime_fallback), "PATH": empty_path})
        assert session._set_log("top-secret", speech_fifo) is True
        assert len(server.calls) == 2
        # Another user's bus there is skipped, as GLib does.
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
        assert helper._dbus_unix_addresses({"XDG_RUNTIME_DIR": str(runtime_fallback)}) == []


@pytest.mark.linux
def test_dbus_unix_error_timeout_and_non_unix_fallback(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Linux only")
    empty_path = str(tmp_path / "no-bin")
    speech_fifo = str(tmp_path / "speech")

    # ERROR reply returns False directly (without invoking gdbus)
    err_sock = tmp_path / "err.sock"
    with _FakeDbusServer(os.fsencode(err_sock), reply_mode="error"):
        session = _session_with_env(
            {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={err_sock}", "PATH": empty_path}
        )
        assert session._set_log("wrong-secret", speech_fifo) is False

    # Hanging peer hits timeout and raises Failed
    hang_sock = tmp_path / "hang.sock"
    with (
        _FakeDbusServer(os.fsencode(hang_sock), reply_mode="hang"),
        pytest.raises(helper.Failed, match="Orca did not answer on D-Bus"),
    ):
        helper._dbus_call_unix(
            {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={hang_sock}"},
            helper._SET_LOG_TARGET,
            ("secret", speech_fifo),
            timeout=0.2,
        )

    # No unix address, or none that connects, returns None so _set_log can fall back to gdbus
    for addr in ("tcp:host=127.0.0.1,port=1", f"unix:path={tmp_path / 'gone'};tcp:port=1"):
        assert (
            helper._dbus_call_unix(
                {"DBUS_SESSION_BUS_ADDRESS": addr},
                helper._SET_LOG_TARGET,
                ("secret", speech_fifo),
            )
            is None
        )
