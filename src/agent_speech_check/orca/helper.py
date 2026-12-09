"""Runs on the Linux machine, local or over SSH: a private X display with its own Orca,
or in watch mode the user's own Orca, which it only records.

asc sends this file over stdin to `python3 -I -c BOOTSTRAP` (see `link.py`), so
it uses only the standard library and runs on any Python 3.9 or later. It
writes no file but a temporary folder, removed when it ends.

Over stdin and stdout, one JSON object per line. In:
- first `{}`, or `{"watch": "SECRET", "restart": "ask"|"always"|"never"}`: watch mode
- or first `{"help": "fr"}`: `asc keys`, answered by `{"help": {PATH: PAGE}}` or `failed`
- `{"key": "Insert", "down": true, "id": 1}`: an X keysym through xdotool; `id` asks for `done`
- `{"launch": "gedit --new-window", "id": 2}`: start an app on the display
Out:
- `{"ready": "51.1"}` (with `"restarted": true` if watch mode restarted Orca): speech comes next
- `{"record": {...}}`: one line of Orca's speech recording
- `{"done": 1}`, or `{"done": 2, "error": "..."}`
- `{"failed": "setup", "busy", "watch", "restart", "no_orca" or "help", "reason": "..."}`

Stdin closing, SIGTERM or SIGHUP ends it, and everything it started with it.
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

PROGRAMS = ("Xvfb", "openbox", "xdotool", "dbus-daemon", "gdbus", "orca")
MIN_ORCA = (51, 0)
READY_TIMEOUT_S = 30.0
# Xvfb's and dbus-daemon's each, which with READY_TIMEOUT_S stays inside `asc start`'s 60 s.
STARTED_TIMEOUT_S = 10.0
SERVICE = "org.gnome.Orca1.Service"
XDOTOOL_TIMEOUT_S = 10.0
MAX_RECORDS = 10_000
_DBUS_METHOD_CALL = 1
_DBUS_METHOD_RETURN = 2
_DBUS_ERROR = 3
_DBUS_FIELD_PATH = 1
_DBUS_FIELD_INTERFACE = 2
_DBUS_FIELD_MEMBER = 3
_DBUS_FIELD_REPLY_SERIAL = 5
_DBUS_FIELD_DESTINATION = 6
_DBUS_FIELD_SIGNATURE = 8
_DBUS_HEADER_LEN = 16
_DBUS_MAX_SASL_LINE = 4096
_DBUS_MAX_FIELDS = 1_000_000
_DBUS_MAX_BODY = 16_000_000
_DBUS_FIXED_TYPES: dict[str, int] = {
    "y": 1,
    "n": 2,
    "q": 2,
    "b": 4,
    "i": 4,
    "u": 4,
    "h": 4,
    "x": 8,
    "t": 8,
    "d": 8,
}
_DBUS_HELLO_TARGET = (
    "org.freedesktop.DBus",
    "/org/freedesktop/DBus",
    "org.freedesktop.DBus",
    "Hello",
)
_SET_LOG_TARGET = (
    SERVICE,
    "/org/gnome/Orca1/Service/SpeechPresenter",
    "org.gnome.Orca1.SpeechPresenter",
    "SetLogFileForTesting",
)


def orca_version(text: str) -> tuple[int, int] | None:
    """`orca --version` prints `Orca screen reader version 51.1`, or so."""
    found = re.search(r"(\d+)\.(\d+)", text)
    return None if found is None else (int(found[1]), int(found[2]))


def others_running(uid: int, proc: Path = Path("/proc")) -> bool:
    """Whether this user runs an Orca already, which a new Orca refuses to start beside."""
    for folder in proc.glob("[0-9]*"):
        try:
            comm = (folder / "comm").read_text().strip()
            owner = folder.stat().st_uid
        except OSError:
            continue
        if comm == "orca" and owner == uid:
            return True
    return False


def children_of(pid: int, proc: Path = Path("/proc")) -> list[int]:
    """Its child processes, from `/proc/N/stat`: `N (comm) state ppid ...`."""
    found = []
    for stat in proc.glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(fields[1]) == pid:
            found.append(int(stat.parent.name))
    return found


def remove_stale(temp: Path, uid: int, proc: Path = Path("/proc")) -> None:
    """Folders this user's helpers left when killed, which no `close` removed."""
    for folder in temp.glob("asc-orca-*"):
        try:
            if folder.stat().st_uid != uid:
                continue
            pid = (folder / "pid").read_text().strip()
        except OSError:
            continue
        if pid.isdigit() and not (proc / pid).exists():
            shutil.rmtree(folder, ignore_errors=True)


def can_restart(env: Mapping[str, str]) -> bool:
    """Replacing Orca without a desktop display risks leaving the user without speech."""
    return (
        bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
        and shutil.which("orca", path=env.get("PATH")) is not None
    )


class Failed(Exception):
    def __init__(self, kind: str, reason: str) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


def first_line(fd: int, program: str, timeout_s: float = STARTED_TIMEOUT_S) -> str:
    """The line `program` prints on `fd` once it has started, or "" if it exits first."""
    deadline = time.monotonic() + timeout_s
    data = b""
    while b"\n" not in data:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            raise Failed("setup", f"{program} did not start within {timeout_s:g} s")
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n")[0].decode(errors="replace").strip()


def help_pages(lang: str) -> dict[str, str]:
    """Orca's command pages in its help, by path: in `lang`, else in English (`C`)."""
    looked: list[str] = []
    variable = os.environ.get("XDG_DATA_DIRS") or os.pathsep.join(
        ("/usr/local/share", "/usr/share")
    )
    bases = [base for base in variable.split(os.pathsep) if base]
    for language in dict.fromkeys((lang, "C")):
        for base in bases:
            folder = Path(base) / "help" / language / "orca"
            # Ubuntu links a language's pages into its language pack, which may be missing.
            pages = sorted(p for p in folder.glob("commands_*.page") if p.is_file())
            try:
                if pages:
                    return {str(p): p.read_text(encoding="utf-8", errors="replace") for p in pages}
            except OSError as error:
                raise Failed("help", f"cannot read Orca's help in {folder}: {error}") from None
            looked.append(str(folder))
    raise Failed("help", f"Orca's help not found. Looked in: {'; '.join(looked)}")


class Output:
    """Stdout, one whole line at a time from either thread."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, message: dict[str, Any]) -> None:
        line = json.dumps(message).encode() + b"\n"
        with self._lock:
            try:
                self._stream.write(line)
                self._stream.flush()
            except (BrokenPipeError, ValueError):
                pass  # asc is gone; stdin closing ends this too


class Records:
    """Orca's records on their way out. Taking one in never waits: Orca stops once its
    recording pipe fills (64 KiB), so past `limit` the oldest are dropped."""

    def __init__(self, limit: int = MAX_RECORDS) -> None:
        self._lines: collections.deque[bytes] = collections.deque(maxlen=limit)
        self._changed = threading.Condition()
        self._ended = False

    def drain(self, stream: IO[bytes]) -> None:
        for line in stream:
            with self._changed:
                self._lines.append(line)
                self._changed.notify()
        with self._changed:
            self._ended = True
            self._changed.notify()

    def take(self) -> bytes | None:
        """The oldest line, or None once the stream has ended and all are taken."""
        with self._changed:
            self._changed.wait_for(lambda: self._lines or self._ended)
            return self._lines.popleft() if self._lines else None


class Session:
    def __init__(self, out: Output, watch: str | None, *, restart: str = "never") -> None:
        self.out = out
        # The secret the user's own Orca runs with, in watch mode.
        self.watch = watch
        self.restart = restart
        self.restarted = False
        self.recording = False
        remove_stale(Path(tempfile.gettempdir()), os.getuid())
        self.folder = Path(tempfile.mkdtemp(prefix="asc-orca-"))
        (self.folder / "pid").write_text(str(os.getpid()))
        self.children: list[subprocess.Popen[bytes]] = []
        self.apps: list[subprocess.Popen[bytes]] = []
        self.xvfb: subprocess.Popen[bytes] | None = None
        self.env = dict(os.environ)
        # Looked up before any fork: the child may only call it.
        prctl = ctypes.CDLL(None).prctl
        pr_set_pdeathsig, pr_set_child_subreaper = 1, 36
        self._die_with_parent = lambda: prctl(pr_set_pdeathsig, signal.SIGKILL)
        if watch is None:
            # What leaves its group, like a daemon an app starts, becomes our child, for `close`.
            prctl(pr_set_child_subreaper, 1)

    def start(self, args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """Its own session, so teardown ends its whole group, and SIGKILL if this ends."""
        kwargs.setdefault("stdout", subprocess.DEVNULL)
        kwargs.setdefault("env", self.env)
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=self._die_with_parent,  # noqa: PLW1509 - nothing but prctl runs there
            **kwargs,
        )
        self.children.append(process)
        return process

    def setup(self) -> str:
        if self.watch is not None:
            return self._join(self.watch)
        missing = [name for name in PROGRAMS if shutil.which(name) is None]
        if missing:
            raise Failed("setup", "missing programs: " + ", ".join(missing))
        try:
            found = subprocess.run(
                ["orca", "--version"], capture_output=True, text=True, check=False, timeout=30
            ).stdout
        except subprocess.TimeoutExpired:
            raise Failed("setup", "orca --version did not answer within 30 s") from None
        version = _new_enough(found)
        if others_running(os.getuid()):
            raise Failed("busy", "this user already runs Orca, and Orca runs once per user")
        secret = secrets.token_hex(16)
        # First, so the AT-SPI bus that dbus-daemon starts gets the private folders too.
        self._environment()
        self._display()
        self._bus()
        self.start(["openbox"])
        self.orca = self.start(["orca"], env={**self.env, "ORCA_TEST_RPC_SECRET": secret})
        self._wait_orca()
        if not self._record(secret):
            raise Failed("setup", "Orca refused to record its speech")
        return version

    def _join(self, secret: str) -> str:
        """Record the user's own Orca, on this session's D-Bus. Restarts it only if asked."""
        if shutil.which("gdbus") is None:
            raise Failed("setup", "missing programs: gdbus")
        if not others_running(os.getuid()):
            raise Failed("no_orca", "no Orca runs for this user")
        found = self._gdbus("/org/gnome/Orca1/Service", f"{SERVICE}.GetVersion")
        if found is None:
            reason = "Orca doesn't answer: is it 51 or later, and asc in your desktop session?"
            raise Failed("setup", reason)
        version = _new_enough(found)
        fifo = self._open_recorder()
        if self._set_log(secret, str(fifo)):
            self.recording = True
            return version
        if self.restart == "never" or not can_restart(self.env):
            raise Failed("watch", "it wasn't started with asc's secret")
        if self.restart != "always":
            raise Failed("restart", "it wasn't started with asc's secret")
        self._restart_orca(secret)
        if not self._set_log(secret, str(fifo)):
            raise Failed("watch", "restarted Orca refused to record its speech")
        self.recording = True
        self.restarted = True
        return version

    def _restart_orca(self, secret: str) -> None:
        old_owner = self._service_owner()
        if old_owner is None:
            raise Failed("no_orca", "no Orca runs for this user")
        env = {**self.env, "ORCA_TEST_RPC_SECRET": secret}
        try:
            # Detached and without PDEATHSIG: the user's Orca must outlive asc.
            replaced = subprocess.Popen(
                ["orca", "--replace"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise Failed("watch", f"cannot restart Orca: {error}") from None
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            code = replaced.poll()
            if code is not None:
                raise Failed("watch", f"restarted Orca exited with code {code}")
            left = max(2.0, deadline - time.monotonic())
            owner = self._service_owner(timeout=left)
            if owner is not None and owner != old_owner:
                left = max(2.0, deadline - time.monotonic())
                if (
                    self._gdbus("/org/gnome/Orca1/Service", f"{SERVICE}.GetVersion", timeout=left)
                    is not None
                ):
                    return
            if time.monotonic() > deadline:
                raise Failed("watch", f"restarted Orca did not answer within {READY_TIMEOUT_S:g} s")
            time.sleep(0.1)

    def _display(self) -> None:
        read, write = os.pipe()
        self.xvfb = self.start(
            ["Xvfb", "-displayfd", str(write), "-noreset", "-nolisten", "tcp"],
            pass_fds=(write,),
        )
        self.children.remove(self.xvfb)  # ended last, after everything that draws on it
        os.close(write)
        try:
            number = first_line(read, "Xvfb")
        finally:
            os.close(read)
        if not number.isdigit():
            raise Failed("setup", "Xvfb did not start")
        self.env["DISPLAY"] = f":{number}"

    def _bus(self) -> None:
        bus = self.start(
            [
                *("dbus-daemon", "--session", "--nofork", "--print-address"),
                f"--address=unix:dir={self.folder}",
            ],
            stdout=subprocess.PIPE,
        )
        address = first_line(bus.stdout.fileno(), "dbus-daemon") if bus.stdout else ""
        if not address:
            raise Failed("setup", "dbus-daemon did not start")
        self.env["DBUS_SESSION_BUS_ADDRESS"] = address

    def _environment(self) -> None:
        home = self.folder / "home"
        runtime = self.folder / "run"
        home.mkdir()
        runtime.mkdir(mode=0o700)
        self.env.update(
            HOME=str(home),
            XDG_CONFIG_HOME=str(home / ".config"),
            XDG_DATA_HOME=str(home / ".local" / "share"),
            XDG_CACHE_HOME=str(home / ".cache"),
            XDG_STATE_HOME=str(home / ".local" / "state"),
            XDG_RUNTIME_DIR=str(runtime),
            GSETTINGS_BACKEND="memory",
            GTK_A11Y="atspi",
            NO_AT_BRIDGE="0",
            GDK_BACKEND="x11",
            ACCESSIBILITY_ENABLED="1",
            GNOME_ACCESSIBILITY="1",
        )
        self.env.pop("ORCA_TEST_RPC_SECRET", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self.env.setdefault("LANG", "C.UTF-8")

    def _dbus_call(
        self, dest: str, path: str, method: str, *args: str, timeout: float = 30
    ) -> str | None:
        """What the method returned, as gdbus prints it, or None if it failed."""
        command = ["gdbus", "call", "--session", "--dest", dest, "--object-path", path]
        try:
            result = subprocess.run(
                [*command, "--method", method, *args],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise Failed("setup", "Orca did not answer on D-Bus") from None
        return result.stdout if result.returncode == 0 else None

    def _gdbus(self, path: str, method: str, *args: str, timeout: float = 30) -> str | None:
        return self._dbus_call(SERVICE, path, method, *args, timeout=timeout)

    def _service_owner(self, timeout: float = 30) -> str | None:
        out = self._dbus_call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.GetNameOwner",
            SERVICE,
            timeout=timeout,
        )
        return None if out is None else out.strip()

    def _wait_orca(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        path = "/org/gnome/Orca1/Service"
        while (
            self._gdbus(
                path, f"{SERVICE}.GetVersion", timeout=max(0.1, deadline - time.monotonic())
            )
            is None
        ):
            code = self.orca.poll()
            if code is not None:
                raise Failed("setup", f"Orca exited with code {code}")
            if time.monotonic() > deadline:
                raise Failed("setup", f"Orca did not answer within {READY_TIMEOUT_S:g} s")
            time.sleep(0.1)

    def _open_recorder(self) -> Path:
        fifo = self.folder / "speech"
        os.mkfifo(fifo, 0o600)
        records = Records()
        # The reader first: Orca's open for writing waits until one exists.
        threading.Thread(target=_drain, args=(fifo, records), daemon=True).start()
        threading.Thread(target=self._forward, args=(records,), daemon=True).start()
        return fifo

    def _record(self, secret: str) -> bool:
        """Whether Orca took the secret and now writes its speech to us."""
        fifo = self._open_recorder()
        self.recording = self._set_log(secret, str(fifo))
        return self.recording

    def _set_log(self, secret: str, path: str) -> bool:
        """An empty path stops the recording."""
        result = _dbus_call_unix(self.env, _SET_LOG_TARGET, (secret, path))
        if result is not None:
            return result
        _, obj_path, iface, member = _SET_LOG_TARGET
        return self._gdbus(obj_path, f"{iface}.{member}", secret, path) is not None

    def _forward(self, records: Records) -> None:
        for line in iter(records.take, None):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            self.out.send({"record": record})
        # Orca closed it: Orca has stopped or stopped recording, so this ends too.
        os.kill(os.getpid(), signal.SIGTERM)

    def handle(self, message: dict[str, Any]) -> None:
        ident = message.get("id")
        error = None
        try:
            if "key" in message:
                action = "keydown" if message.get("down") else "keyup"
                self._xdotool(action, str(message["key"]))
            elif "launch" in message:
                cwd = message.get("cwd")
                self._launch(str(message["launch"]), cwd if isinstance(cwd, str) else None)
        except (OSError, ValueError, subprocess.SubprocessError) as problem:
            error = str(problem) or type(problem).__name__
        if ident is not None:
            reply: dict[str, Any] = {"done": ident}
            if error is not None:
                reply["error"] = error
            self.out.send(reply)

    def _xdotool(self, action: str, keysym: str) -> None:
        subprocess.run(
            ["xdotool", action, keysym],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=XDOTOOL_TIMEOUT_S,
        )

    def _launch(self, command: str, cwd: str | None = None) -> None:
        args = shlex.split(command)
        if not args:
            raise ValueError("no command")
        if self.watch is not None:
            # On the user's desktop, theirs from now on: it outlives asc, as on Windows.
            subprocess.Popen(
                args,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        app = self.start(args, cwd=cwd)
        self.children.remove(app)
        self.apps.append(app)

    def close(self) -> None:
        # Ending Orca ends its recording, which sends SIGTERM: it must not cut this short.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        if self.watch is not None:
            # The user's Orca keeps running: only its recording stops.
            if self.recording:
                with contextlib.suppress(Failed):
                    self._set_log(self.watch, "")
            shutil.rmtree(self.folder, ignore_errors=True)
            return
        for process in [*self.apps, *reversed(self.children), *filter(None, [self.xvfb])]:
            _end_group(process)
        # Bounded: each round ends the orphans the last one left.
        for _ in range(100):
            orphans = children_of(os.getpid())
            if not orphans:
                break
            for pid in orphans:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            for pid in orphans:
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(pid, 0)
        shutil.rmtree(self.folder, ignore_errors=True)


def _dbus_unix_addresses(env: Mapping[str, str]) -> list[bytes]:
    raw = env.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not raw:
        runtime = env.get("XDG_RUNTIME_DIR", "")
        if runtime:
            bus = Path(runtime) / "bus"
            if bus.is_socket() and bus.stat().st_uid == os.geteuid():
                return [os.fsencode(bus)]
        return []
    addresses: list[bytes] = []
    for entry in raw.split(";"):
        transport, sep, rest = entry.partition(":")
        if not sep or transport != "unix":
            continue
        params: dict[str, str] = {}
        for item in rest.split(","):
            key, eq, value = item.partition("=")
            if eq:
                params[key] = value
        if params.get("path"):
            addresses.append(urllib.parse.unquote_to_bytes(params["path"]))
        elif params.get("abstract"):
            addresses.append(b"\x00" + urllib.parse.unquote_to_bytes(params["abstract"]))
        elif urllib.parse.unquote(params.get("runtime", "")) == "yes":
            runtime = env.get("XDG_RUNTIME_DIR", "")
            if runtime:
                addresses.append(os.fsencode(Path(runtime) / "bus"))
    return addresses


def _dbus_marshal_field(code: int, sig: str, value: str) -> bytes:
    prefix = bytes([code, len(sig)]) + sig.encode("ascii") + b"\x00"
    if sig == "g":
        raw = value.encode("ascii")
        return prefix + bytes([len(raw)]) + raw + b"\x00"
    raw = value.encode("utf-8")
    return prefix + struct.pack("<I", len(raw)) + raw + b"\x00"


def _dbus_marshal_call(
    serial: int, target: tuple[str, str, str, str], args: tuple[str, ...] = ()
) -> bytes:
    dest, path, iface, member = target
    entries = [
        (_DBUS_FIELD_PATH, "o", path),
        (_DBUS_FIELD_DESTINATION, "s", dest),
        (_DBUS_FIELD_INTERFACE, "s", iface),
        (_DBUS_FIELD_MEMBER, "s", member),
    ]
    if args:
        entries.append((_DBUS_FIELD_SIGNATURE, "g", "s" * len(args)))
    fields = bytearray()
    for code, sig, value in entries:
        fields.extend(b"\x00" * ((-len(fields)) % 8))
        fields.extend(_dbus_marshal_field(code, sig, value))
    body = bytearray()
    for arg in args:
        body.extend(b"\x00" * ((-len(body)) % 4))
        raw = arg.encode("utf-8")
        body.extend(struct.pack("<I", len(raw)) + raw + b"\x00")
    header_pad = b"\x00" * ((-len(fields)) % 8)
    fixed = struct.pack(
        "<BBBBIII", ord("l"), _DBUS_METHOD_CALL, 0, 1, len(body), serial, len(fields)
    )
    return fixed + bytes(fields) + header_pad + bytes(body)


def _dbus_reply_serial(endian: str, fields: bytes) -> int | None:
    pos = 0
    while pos < len(fields):
        pos = (pos + 7) & ~7
        if pos + 2 > len(fields):
            break
        code = fields[pos]
        sig_len = fields[pos + 1]
        pos += 2
        if pos + sig_len + 1 > len(fields):
            break
        sig = fields[pos : pos + sig_len].decode("ascii", errors="replace")
        pos += sig_len + 1
        if sig in ("s", "o"):
            pos = (pos + 3) & ~3
            if pos + 4 > len(fields):
                break
            (length,) = struct.unpack_from(endian + "I", fields, pos)
            pos += 4 + length + 1
        elif sig == "g":
            if pos >= len(fields):
                break
            pos += 1 + fields[pos] + 1
        elif sig in _DBUS_FIXED_TYPES:
            size = _DBUS_FIXED_TYPES[sig]
            pos = (pos + size - 1) & ~(size - 1)
            if pos + size > len(fields):
                break
            if code == _DBUS_FIELD_REPLY_SERIAL and sig == "u":
                (serial,) = struct.unpack_from(endian + "I", fields, pos)
                return int(serial)
            pos += size
        else:
            break
    return None


def _dbus_timeout(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Failed("setup", "Orca did not answer on D-Bus")
    return left


def _is_socket_timeout(error: OSError) -> bool:
    # Python 3.9's socket.timeout is an OSError, not TimeoutError.
    return isinstance(error, TimeoutError) or type(error).__name__ == "timeout"


def _dbus_read_chunk(sock: socket.socket, buf: bytearray, deadline: float) -> bool:
    sock.settimeout(_dbus_timeout(deadline))
    chunk = sock.recv(4096)
    if not chunk:
        return False
    buf.extend(chunk)
    return True


def _dbus_recv_line(sock: socket.socket, buf: bytearray, deadline: float) -> bytes | None:
    while b"\r\n" not in buf:
        if len(buf) > _DBUS_MAX_SASL_LINE or not _dbus_read_chunk(sock, buf, deadline):
            return None
    end = buf.index(b"\r\n")
    line = bytes(buf[:end])
    del buf[: end + 2]
    return line


def _dbus_recv_exact(
    sock: socket.socket, buf: bytearray, count: int, deadline: float
) -> bytes | None:
    while len(buf) < count:
        if not _dbus_read_chunk(sock, buf, deadline):
            return None
    out = bytes(buf[:count])
    del buf[:count]
    return out


def _dbus_recv_message(
    sock: socket.socket, buf: bytearray, deadline: float
) -> tuple[int, int | None] | None:
    header = _dbus_recv_exact(sock, buf, _DBUS_HEADER_LEN, deadline)
    if header is None or header[0] not in (ord("l"), ord("B")):
        return None
    endian = "<" if header[0] == ord("l") else ">"
    _, msg_type, _, _, body_len, _, fields_len = struct.unpack(endian + "BBBBIII", header)
    if fields_len > _DBUS_MAX_FIELDS or body_len > _DBUS_MAX_BODY:
        return None
    fields = _dbus_recv_exact(sock, buf, fields_len, deadline)
    pad = (-fields_len) % 8
    if (
        fields is None
        or (pad and _dbus_recv_exact(sock, buf, pad, deadline) is None)
        or (body_len and _dbus_recv_exact(sock, buf, body_len, deadline) is None)
    ):
        return None
    return msg_type, _dbus_reply_serial(endian, fields)


def _dbus_wait_reply(sock: socket.socket, buf: bytearray, serial: int, deadline: float) -> bool:
    while True:
        message = _dbus_recv_message(sock, buf, deadline)
        if message is None:
            return False
        msg_type, reply_serial = message
        if reply_serial != serial:
            continue
        if msg_type == _DBUS_METHOD_RETURN:
            return True
        if msg_type == _DBUS_ERROR:
            return False


def _dbus_call_unix(
    env: Mapping[str, str],
    target: tuple[str, str, str, str],
    args: tuple[str, ...] = (),
    *,
    timeout: float = 30.0,
) -> bool | None:
    addresses = _dbus_unix_addresses(env)
    if not addresses:
        return None
    deadline = time.monotonic() + timeout
    sock: socket.socket | None = None
    for address in addresses:
        left = _dbus_timeout(deadline)
        candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            candidate.settimeout(left)
            candidate.connect(address)
            sock = candidate
            break
        except OSError as error:
            candidate.close()
            if _is_socket_timeout(error):
                raise Failed("setup", "Orca did not answer on D-Bus") from None
    if sock is None:
        return None
    with sock:
        try:
            uid_hex = str(os.geteuid()).encode("ascii").hex()
            sock.settimeout(_dbus_timeout(deadline))
            sock.sendall(b"\x00AUTH EXTERNAL " + uid_hex.encode("ascii") + b"\r\n")
            buf = bytearray()
            auth = _dbus_recv_line(sock, buf, deadline)
            if auth is None or not auth.startswith(b"OK "):
                return False
            sock.settimeout(_dbus_timeout(deadline))
            sock.sendall(b"BEGIN\r\n" + _dbus_marshal_call(1, _DBUS_HELLO_TARGET))
            if not _dbus_wait_reply(sock, buf, 1, deadline):
                return False
            sock.settimeout(_dbus_timeout(deadline))
            sock.sendall(_dbus_marshal_call(2, target, args))
            return _dbus_wait_reply(sock, buf, 2, deadline)
        except OSError as error:
            if _is_socket_timeout(error):
                raise Failed("setup", "Orca did not answer on D-Bus") from None
            return False


def _new_enough(version_text: str) -> str:
    version = orca_version(version_text)
    if version is None or version < MIN_ORCA:
        raise Failed("setup", f"needs Orca 51 or later, found {version_text.strip()!r}")
    return "{}.{}".format(*version)


def _drain(fifo: Path, records: Records) -> None:
    with fifo.open("rb") as stream:
        records.drain(stream)


def _end_group(process: subprocess.Popen[bytes]) -> None:
    """Its whole group: dbus-daemon's group holds the AT-SPI bus it started."""
    with contextlib.suppress(ProcessLookupError, subprocess.TimeoutExpired):
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(2.0)
    # The leader may be gone while others in its group are not.
    with contextlib.suppress(ProcessLookupError, subprocess.TimeoutExpired):
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(2.0)


def _stop(*_: object) -> None:
    raise SystemExit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    out = Output(sys.stdout.buffer)
    first = json.loads(sys.stdin.buffer.readline() or b"{}")
    if "help" in first:
        try:
            out.send({"help": help_pages(first["help"])})
        except Failed as failed:
            out.send({"failed": failed.kind, "reason": failed.reason})
        return
    restart = first.get("restart")
    policy = restart if isinstance(restart, str) else "never"
    session = Session(out, first.get("watch"), restart=policy)
    try:
        try:
            version = session.setup()
        except Failed as failed:
            out.send({"failed": failed.kind, "reason": failed.reason})
            return
        ready: dict[str, Any] = {"ready": version}
        if session.restarted:
            ready["restarted"] = True
        out.send(ready)
        for line in sys.stdin.buffer:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                session.handle(message)
    finally:
        session.close()


if __name__ == "__main__":
    main()
