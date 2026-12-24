"""Error paths at the edges: relay joins, a busy keyboard, and bad daemon replies."""

import contextlib
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests import fake_nvda as f
from tests.integration.conftest import (
    Env,
    free_port,
    reap,
    run_asc,
    start_asc,
    tls_client,
    wait_until,
    worker_panic_key,
)

from agent_speech_check.config.prompts import run_setup
from agent_speech_check.config.targets import Target
from agent_speech_check.daemon import ipc, session, state
from agent_speech_check.daemon.server import START_ERROR_FILE
from agent_speech_check.errors import (
    IPC_VERSION,
    AlreadyRunning,
    DaemonUnreachable,
    NotRunning,
    OperationalError,
)
from agent_speech_check.inputs.keys import parse_hotkey
from agent_speech_check.system import locks, processes, winapi
from agent_speech_check.update import updater


@pytest.mark.windows
def test_wrong_channel_key_gets_error_and_close(env: Env) -> None:
    assert run_asc("start", "--mode", "watch").returncode == 0
    with tls_client(env.port) as sock:
        sock.sendall(b'{"type":"protocol_version","version":2}\n')
        sock.sendall(b'{"type":"join","channel":"wrong","connection_type":"slave"}\n')
        reply = sock.recv(4096)
        assert json.loads(reply) == {"type": "error", "message": "incorrect_password"}
        assert sock.recv(4096) == b""
    status = run_asc("status").stdout
    assert "nvda: not connected" in status
    assert "last error: refused a join with the wrong channel key or role" in status


@pytest.mark.windows
def test_second_press_waits_then_gives_up(env: Env) -> None:
    assert run_asc("start", "--mode", "shared", "--i-understand").returncode == 0
    fake = env.fake("watch", {"Space": f.SILENCE})
    try:
        slow = start_asc("press", "Space", "--settle", "3000")
        # Once NVDA has the key, the slow press holds the keyboard for its settle.
        assert wait_until(lambda: bool(fake.gestures)), "the slow press never reached NVDA"
        busy = run_asc("press", "Tab", "--timeout", "300")
        assert busy.returncode == 3
        assert "another asc command kept the keyboard" in busy.stderr
        assert slow.wait(30) == 0
        assert fake.gestures == ["Space"]
        assert fake.held == set()
    finally:
        fake.close()


class FakeDaemon:
    """A listener that answers one IPC request with a fixed reply, or HANG."""

    def __init__(self, reply: bytes) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.server.getsockname()[1]
        self.reply = reply
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        conn, _ = self.server.accept()
        with conn:
            conn.recv(65536)
            if self.reply == HANG:
                time.sleep(30)  # noqa: TID251 (a peer that hangs is the behavior under test)
            else:
                conn.sendall(self.reply)


HANG = b"hang"


@pytest.fixture
def daemon_reply(env: Env, request: pytest.FixtureRequest) -> Iterator[None]:
    fake = FakeDaemon(request.param)
    folder = env.folder("watch")
    folder.mkdir(parents=True)
    state = {"pid": 1, "port": fake.port, "token": "t", "started": 0}
    (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    yield
    (folder / "state.json").unlink(missing_ok=True)
    fake.server.close()


@pytest.mark.parametrize("daemon_reply", [b"not json\n"], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_garbage_from_daemon_is_internal_error() -> None:
    result = run_asc("status")
    assert result.returncode == 4
    assert "daemon response: expected JSON" in result.stderr


@pytest.mark.parametrize("daemon_reply", [b'{"v":99,"ok":true,"result":{}}\n'], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_old_daemon_version(env: Env) -> None:
    folder = env.folder("remote", "vm1")
    folder.mkdir(parents=True)
    (env.folder("watch") / "state.json").rename(folder / "state.json")
    result = run_asc("status", "--instance", "vm1")
    assert result.returncode == 3
    assert f"speaks IPC version 99, not {IPC_VERSION}" in result.stderr
    assert "hint: asc stop --instance vm1, then asc start --instance vm1\n" in result.stderr
    (folder / "state.json").unlink()


@pytest.mark.parametrize("daemon_reply", [b""], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_daemon_hangs_up() -> None:
    result = run_asc("status")
    assert result.returncode == 3
    assert "closed the connection without a reply" in result.stderr


@pytest.mark.parametrize("daemon_reply", [b"not json\n"], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_config_set_looks_for_the_daemon_before_saving(env: Env) -> None:
    path = env.root / "agent-speech-check" / "config.toml"
    before = path.read_text(encoding="utf-8")
    result = run_asc("config", "set", "port", "7000", "--mode", "watch")
    assert result.returncode == 4
    assert path.read_text(encoding="utf-8") == before


def _ipc_port(env: Env) -> int:
    state = json.loads((env.folder("watch") / "state.json").read_text(encoding="utf-8"))
    port: int = state["port"]
    return port


@pytest.mark.windows
@pytest.mark.parametrize(
    "request_line",
    [
        f'{{"v":{IPC_VERSION},"token":"wrong","cmd":"status","args":{{}}}}\n'.encode(),
        b"not json at all\n",
        b"[1,2,3]\n",
    ],
)
def test_ipc_drops_bad_requests_without_a_reply(env: Env, request_line: bytes) -> None:
    assert run_asc("start", "--mode", "watch").returncode == 0
    with socket.create_connection(("127.0.0.1", _ipc_port(env)), timeout=10) as sock:
        sock.sendall(request_line)
        assert sock.recv(4096) == b""
    assert run_asc("status").returncode == 0


def test_corrupt_state_file_means_not_running(env: Env) -> None:
    folder = env.folder("watch")
    folder.mkdir(parents=True)
    (folder / "state.json").write_text("{half", encoding="utf-8")
    result = run_asc("status")
    assert result.returncode == 3
    assert "not running" in result.stderr
    assert not (folder / "state.json").exists()


@pytest.mark.windows
def test_daemon_that_does_not_answer_counts_as_running(env: Env) -> None:
    """A live daemon that can't be talked to (here: a token it doesn't know, which it
    drops without a reply) is still running: nothing may forget it, and stop ends it."""
    assert run_asc("start", "--mode", "watch").returncode == 0
    path = env.folder("watch") / "state.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**current, "token": "not-its-token"}), encoding="utf-8")

    with pytest.raises(AlreadyRunning):
        run_setup(lambda _: "", replace_without_asking=True)
    started = run_asc("start", "--mode", "watch")
    assert started.returncode == 3, started.stderr
    assert "asc is running but doesn't answer" in started.stderr
    assert "hint: asc stop, then asc start" in started.stderr
    assert path.exists()

    stopped = run_asc("stop")
    assert stopped.returncode == 0, stopped.stderr
    assert not path.exists()
    assert processes.image_path(current["pid"]) is None


@pytest.mark.windows
def test_stop_leaves_a_process_newer_than_the_state_file(env: Env) -> None:
    """A pid in a dead daemon's file may since belong to another program."""
    assert run_asc("start", "--mode", "watch").returncode == 0
    path = env.folder("watch") / "state.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**current, "token": "x", "started": 1.0}), encoding="utf-8")
    try:
        assert run_asc("stop").returncode == 0
        assert not path.exists()
        assert processes.image_path(current["pid"]) is not None
    finally:
        processes.terminate(current["pid"], 10)


@pytest.mark.windows
def test_stop_clears_a_state_file_without_a_pid(env: Env) -> None:
    """A state file this asc can't read names no process to end: stop drops it."""
    folder = env.folder("watch")
    folder.mkdir(parents=True)
    (folder / "state.json").write_text('{"pid": "old"}', encoding="utf-8")
    assert run_asc("stop").returncode == 0
    assert not (folder / "state.json").exists()
    assert run_asc("start", "--mode", "watch").returncode == 0


@pytest.mark.parametrize(
    "daemon_reply", [f'{{"v":{IPC_VERSION},"ok":true,"result":{{}}}}\n'.encode()], indirect=True
)
@pytest.mark.usefixtures("daemon_reply")
def test_stop_ends_a_daemon_that_agrees_but_stays(env: Env) -> None:
    """In-process with a short wait: the real one is 30 s."""
    session.stop(env.folder("watch"), timeout_s=0.5)
    assert not (env.folder("watch") / "state.json").exists()


@pytest.mark.windows
@pytest.mark.parametrize("daemon_reply", [b""], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_stop_says_when_it_cannot_end_a_daemon(env: Env) -> None:
    """Pid 4 is Windows' System process: running since boot, and no one may end it."""
    path = env.folder("watch") / "state.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**current, "pid": 4, "started": time.time()}), encoding="utf-8")
    result = run_asc("stop")
    assert result.returncode == 3, result.stderr
    assert "cannot end the asc daemon (pid 4)" in result.stderr
    assert path.exists()


@pytest.mark.windows
def test_stop_all_stops_the_rest_and_names_a_daemon_it_cannot_end(env: Env) -> None:
    assert run_asc("start", "--mode", "shared", "--i-understand").returncode == 0
    # Then one only an older asc could have left next to it, in its own folder.
    fake = FakeDaemon(b"")
    path = env.folder("watch") / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"pid": 4, "port": fake.port, "token": "t", "started": time.time()}
    path.write_text(json.dumps(state), encoding="utf-8")
    result = run_asc("_stop_all")
    assert result.returncode == 3, result.stderr
    assert result.stdout == "stopped: shared\n"
    assert "cannot end the asc daemon (pid 4)" in result.stderr
    assert not (env.folder("shared") / "state.json").exists()
    assert path.exists()


@pytest.mark.windows
def test_corrupt_relay_file_is_a_clear_error(env: Env) -> None:
    folder = env.folder("watch")
    folder.mkdir(parents=True)
    (folder / "relay.json").write_text("{half", encoding="utf-8")
    result = run_asc("start", "--mode", "watch")
    assert result.returncode == 3
    assert "relay.json: expected an object" in result.stderr
    assert not (folder / "start_error.json").exists()


@pytest.mark.windows
def test_start_replaces_a_stale_state_file(env: Env) -> None:
    folder = env.folder("watch")
    folder.mkdir(parents=True)
    stale = {"pid": 1, "port": free_port(), "token": "old", "started": 0}
    (folder / "state.json").write_text(json.dumps(stale), encoding="utf-8")
    started = run_asc("start", "--mode", "watch")
    assert started.returncode == 0, started.stderr
    fresh = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    assert fresh["token"] != stale["token"]


@pytest.mark.windows
def test_stop_with_nvda_connected_closes_its_connection(env: Env) -> None:
    assert run_asc("start", "--mode", "shared", "--i-understand").returncode == 0
    fake = env.fake("watch", {"Tab": [f.speak("x")]})
    try:
        assert run_asc("press", "Tab").returncode == 0
        assert run_asc("stop").returncode == 0
        assert wait_until(lambda: not fake.connected)
        assert fake.held == set()
    finally:
        fake.close()


@pytest.mark.windows
@pytest.mark.usefixtures("env")
def test_the_named_mutex_refuses_a_second_daemon() -> None:
    """One mutex for every mode: a daemon started some other way still can't run
    next to the first."""
    assert run_asc("start", "--mode", "watch").returncode == 0
    target = Target("watch", free_port(), os="windows")
    second = run_asc("_daemon", target.to_json())
    assert second.returncode == 3
    # The mutex doesn't know the first daemon's mode.
    assert "error: asc is already running\n" in second.stderr


def test_a_daemon_whose_orca_cannot_start_stops_itself(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `asc start` waits for it (one cut short), so it stops itself, saying why first."""
    monkeypatch.setenv("PATH", str(tmp_path / "no-python"))
    target = Target("desktop", 0, os="linux", panic_key=parse_hotkey(worker_panic_key()))
    daemon = start_asc("_daemon", target.to_json())
    assert wait_until(lambda: daemon.poll() is not None, timeout_s=30)
    assert daemon.returncode == 0, daemon.stderr.read() if daemon.stderr else ""
    said = json.loads((env.folder("desktop") / START_ERROR_FILE).read_text(encoding="utf-8"))
    assert "cannot run python" in said["message"]


@pytest.mark.parametrize("daemon_reply", [HANG], indirect=True)
@pytest.mark.usefixtures("daemon_reply")
def test_daemon_that_never_answers(env: Env) -> None:
    """In-process with a short wait: the real one is 5 s."""
    request = ipc.Request("status", ipc.NoArgs())
    with pytest.raises(DaemonUnreachable, match="cannot talk to the asc daemon: no reply in time"):
        ipc.call(env.folder("watch"), request, 0.3)


@pytest.mark.usefixtures("env")
def test_too_many_gestures_send_nothing() -> None:
    result = run_asc("press", *(["Tab"] * 101))
    assert result.returncode == 2
    assert "gestures: expected 1 to 100 key names" in result.stderr


@pytest.mark.windows
def test_stop_does_not_wait_on_a_peer_that_went_silent(env: Env) -> None:
    """A peer that vanishes without closing must not hold up daemon shutdown
    while waiting for the TLS close to time out."""
    assert run_asc("start", "--mode", "watch").returncode == 0
    pid = state.read(env.folder("watch")).pid
    channel = env.channel("watch")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection(("127.0.0.1", env.port), timeout=5) as raw,
        context.wrap_socket(raw) as sock,
    ):
        sock.sendall(json.dumps({"type": "protocol_version", "version": 2}).encode() + b"\n")
        join = {"type": "join", "channel": channel, "connection_type": "slave"}
        sock.sendall(json.dumps(join).encode() + b"\n")
        received = b""
        while b"channel_joined" not in received:
            received += sock.recv(65536)
        # From here on it never reads or answers, like a peer that is gone.
        stopped = time.monotonic()
        assert run_asc("stop").returncode == 0
        left_s = 10 - (time.monotonic() - stopped)
        gone = wait_until(lambda: processes.image_path(pid) is None, left_s)
        assert gone, "the daemon waited on the silent peer"


@pytest.mark.usefixtures("env")
def test_commands_refuse_while_an_update_installs() -> None:
    installer = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    check = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    reap(check)
    try:
        updater.mark(updater.marker(), installer.pid)
        updater.mark(updater.checking(), check.pid)
        busy = run_asc("status")
        assert busy.returncode == OperationalError.exit_code
        assert "installing an update" in busy.stderr
        # The installer's own step to stop every daemon still runs, and ends
        # an update check that would otherwise outlive the install.
        assert run_asc("_stop_all").returncode == 0
        assert processes.image_path(check.pid) is None
        assert installer.poll() is None
    finally:
        for process in (installer, check):
            process.kill()
            process.wait()
    assert run_asc("status").returncode == NotRunning.exit_code


@contextlib.contextmanager
def _slow_stop_daemon(env: Env, *, hang: bool) -> Iterator[state.State]:
    """A daemon-shaped process that holds daemon.lock, removes state.json on IPC
    stop, then either exits after 0.5 s or hangs until terminated while a new
    start's state.json takes its place."""
    folder = env.folder("watch")
    lock_path = env.home() / "daemon.lock"
    after = (
        "state.State(os.getpid(), 1, 'new', time.time()).write(folder)\nsys.stdin.read()"
        if hang
        else "time.sleep(0.5)"
    )
    reply = json.dumps({"v": IPC_VERSION, "ok": True, "result": {}}).encode() + b"\n"
    script = (
        "import os, socket, sys, time\n"
        "from pathlib import Path\n"
        "from agent_speech_check.daemon import state\n"
        "from agent_speech_check.system import locks\n"
        "folder = Path(sys.argv[1])\n"
        "folder.mkdir(parents=True, exist_ok=True)\n"
        "lock = locks.take(Path(sys.argv[2]))\n"
        "assert lock is not None\n"
        "server = socket.create_server(('127.0.0.1', 0))\n"
        "port = server.getsockname()[1]\n"
        "state.State(os.getpid(), port, 't', time.time()).write(folder)\n"
        "conn, _ = server.accept()\n"
        "conn.recv(65536)\n"
        f"conn.sendall({reply!r})\n"
        "conn.close()\n"
        "server.close()\n"
        "state.remove(folder)\n"
        f"{after}\n"
    )
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", script, str(folder), str(lock_path)],
        stdin=subprocess.PIPE,
    )
    current: state.State | None = None
    try:
        assert wait_until(lambda: state.exists(folder) or proc.poll() is not None)
        assert state.exists(folder), f"helper exited early with code {proc.returncode}"
        current = state.read(folder)
        yield current
    finally:
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        proc.wait(timeout=15)
        if current is not None:
            created = processes.created_at(current.pid)
            if created is not None and created <= current.started:
                processes.terminate(current.pid, 10)


@pytest.mark.parametrize(("hang", "timeout_s"), [(False, session.STOP_TIMEOUT_S), (True, 0.5)])
def test_stop_waits_until_daemon_exits_and_releases_lock(
    env: Env, hang: bool, timeout_s: float
) -> None:
    with _slow_stop_daemon(env, hang=hang) as current:
        session.stop(env.folder("watch"), timeout_s=timeout_s)
        if hang:
            assert state.read(env.folder("watch")) != current
            state.remove(env.folder("watch"))
        assert not state.exists(env.folder("watch"))
        created = processes.created_at(current.pid)
        assert created is None or created > current.started
        lock = locks.take(env.home() / "daemon.lock")
        assert lock is not None
        if isinstance(lock, int):
            winapi.close_handle(lock)
        else:
            lock.close()
