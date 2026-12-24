"""Starting and stopping the daemon. No printing: `cli.py` shows the results."""

import json
import shutil
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from agent_speech_check.config.targets import Target, check_runnable
from agent_speech_check.daemon import ipc, state
from agent_speech_check.daemon.server import ERR_FILE, LOG_FILE, START_ERROR_FILE
from agent_speech_check.errors import (
    AlreadyRunning,
    AscError,
    DaemonUnreachable,
    DaemonUnstoppable,
    FileUnusable,
    MachineTaken,
    NotRunning,
    OperationalError,
    OrcaNeedsRestart,
    SharedNeedsConsent,
    UsageError,
)
from agent_speech_check.system import locks, machine, paths, processes, spawn
from agent_speech_check.system.wait import poll_until

START_TIMEOUT_S = 15.0
# Past the daemon's own worst case: 10 s for NVDA, plus shutdown.
STOP_TIMEOUT_S = 30.0
POLL_S = 0.1
TAIL_LINES = 10
STATUS_TIMEOUT_S = 5.0
CONNECT_TIMEOUT_S = 60.0
# Keys sent this recently may mean another agent is still at work.
RECENT_KEYS_S = 600


def status(folder: Path) -> dict[str, Any]:
    return ipc.call(folder, ipc.Request("status", ipc.NoArgs()), STATUS_TIMEOUT_S)


def call(root: Path, request: ipc.Request, timeout_s: float) -> dict[str, Any]:
    """Send one request to the daemon that runs, wherever its folder is."""
    for folder in state.folders(root):
        try:
            return ipc.call(folder, request, timeout_s)
        except NotRunning:
            # Stale: no daemon got the request, so the next one may.
            continue
    raise NotRunning


def _probe(folder: Path) -> tuple[dict[str, Any] | None, DaemonUnreachable | None]:
    """Whether a daemon runs in the folder, and if it doesn't answer, why.
    A stale state file is removed on the way.

    A daemon that is there but can't be talked to (an older asc, or one that
    doesn't reply) counts as running, so nothing forgets it: `stop` ends it.
    """
    if not state.exists(folder):
        return None, None
    try:
        return status(folder), None
    except NotRunning:
        return None, None
    except DaemonUnreachable as error:
        return None, error


def is_running(folder: Path) -> bool:
    return _probe(folder) != (None, None)


def running_mode(root: Path) -> str | None:
    """The mode whose daemon runs, answering or not. Only one can, but an older
    asc may have left another in its own folder."""
    return next((folder.name for folder in state.folders(root) if is_running(folder)), None)


def running_status(root: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The running daemon's status under `root`, or `(None, mode)` if it doesn't answer.
    Returns `(None, None)` when nothing runs."""
    for folder in state.folders(root):
        try:
            return status(folder), folder.name
        except NotRunning:
            continue
        except DaemonUnreachable:
            return None, folder.name
    return None, None


def _daemon_alive(current: state.State) -> bool:
    try:
        created = processes.created_at(current.pid)
    except OSError:
        # Conservative on access error so stop falls through to _end and reports DaemonUnstoppable.
        return True
    return created is not None and created <= current.started


def _still_names(folder: Path, current: state.State) -> bool:
    try:
        return state.read(folder) == current
    except NotRunning, DaemonUnreachable, OSError:
        return False


def _end(folder: Path, current: state.State | None = None) -> None:
    """End a daemon that can't be asked to stop. Its NVDA goes with it (a
    kill-on-close job)."""
    if current is None:
        try:
            current = state.read(folder)
        except NotRunning, DaemonUnreachable:
            # A file this asc can't read names no process to end: only the file goes.
            state.remove(folder)
            return
    try:
        created = processes.created_at(current.pid)
        # A pid is reused only after its process is gone, so a process made after
        # the daemon wrote the file is some other program: leave it alone.
        if created is not None and created <= current.started:
            processes.terminate(current.pid, STOP_TIMEOUT_S)
    except OSError:
        # It may still run, so the file stays: forgetting it would orphan it.
        raise DaemonUnstoppable([current.pid]) from None
    # A new start may have written its own file once the old daemon let go of the lock.
    if _still_names(folder, current):
        state.remove(folder)


def log_tail(folder: Path) -> str:
    lines: list[str] = []
    for name in (LOG_FILE, ERR_FILE):
        path = folder / name
        if path.exists():
            lines += path.read_text(encoding="utf-8", errors="replace").splitlines()[-TAIL_LINES:]
    return "\n".join(lines)


def _spawn(target: Target, folder: Path) -> spawn.Detached:
    # Shared mode keeps its relay files in watch mode's folder, so its own may not exist yet.
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / START_ERROR_FILE).unlink(missing_ok=True)
        err = (folder / ERR_FILE).open("wb")
    except OSError as error:
        raise FileUnusable.from_os(error.filename or folder, error) from None
    with err:
        return spawn.detached(spawn.asc_command("_daemon", target.to_json()), err, folder)


def check_instance(target: Target, *, defaulted: bool = False) -> None:
    """Refuse a mode this kind of instance doesn't run. `defaulted`: nobody chose
    the mode, so the error says where it came from."""
    named = paths.instance() is not None
    if target.own_reader and named:
        raise UsageError(
            f"{target.mode} mode uses your own screen reader, "
            "which only the default instance may join",
            hint="use remote mode in a named instance, or leave out --instance",
        )
    if target.named_only and not named:
        raise UsageError(
            "remote is the default mode, and it runs only in a named instance, one per VM"
            if defaulted
            else "remote mode runs only in a named instance, one per VM",
            hint=(
                "ask the user which machine to use, and don't switch modes yourself."
                " Unless asc status --all lists it: asc config set ssh USER@HOST --mode remote"
                " --instance NAME, the same for os windows|linux, then asc start --instance NAME"
            ),
        )


def precheck(target: Target) -> None:
    """Check what can fail cheaply or must happen before spawning the daemon."""
    # The instance first: a fresh install's bare `asc start` (remote) lacks ssh and os too.
    check_instance(target)
    check_runnable(target)
    if target.mode == "shared" and not target.consent:
        raise SharedNeedsConsent


def _wait_ready(target: Target, folder: Path) -> dict[str, Any]:
    """Wait until the screen reader asc starts has joined, or the tunnel NVDA joins
    through is up."""
    timeout_s = CONNECT_TIMEOUT_S
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            current = status(folder)
            if current["tunnel"]["up"] if target.tunnel else current["connected"]:
                return current
            if time.monotonic() > deadline:
                stop(folder)
                break
        except (NotRunning, DaemonUnreachable) as error:
            # It stops itself when it can't get going, saying why first.
            raise _read_start_error(folder) or error from None
        time.sleep(POLL_S)
    if target.tunnel:
        raise OperationalError(f"ssh {target.ssh} failed: no tunnel within {timeout_s:g} s")
    tail = log_tail(folder)
    extra = f"; last daemon log lines:\n{tail}" if tail else ""
    name = "Orca" if target.reader == "orca" else "NVDA"
    raise OperationalError(f"{name} did not connect within {timeout_s:g} s, so asc stopped{extra}")


def start(target: Target, folder: Path) -> dict[str, Any]:
    """Start the daemon and return its status once it is ready."""
    precheck(target)
    # Only one daemon runs, whatever its mode, even one that no longer answers.
    for other in state.folders(folder.parent):
        running, silent = _probe(other)
        if silent is not None:
            raise OperationalError(
                f"asc is running but doesn't answer: {silent.message}",
                hint="asc stop, then asc start",
            )
        if running is not None:
            raise AlreadyRunning(other.name, last_keys(running))
    process = _spawn(target, folder)
    _wait_started(process.pid, folder)
    waits = target.launches_reader or target.tunnel
    ready = _wait_ready(target, folder) if waits else status(folder)
    return {**ready, "in_callers_job": process.in_callers_job}


def last_keys(status: dict[str, Any]) -> str | None:
    """How long ago the daemon last sent keys, for another agent to see the desktop is in
    use. None if it never may, or is an older asc that doesn't say."""
    if not status["keys"] or "keys_idle_s" not in status:
        return None
    idle: int | None = status["keys_idle_s"]
    if idle is None:
        return "none sent"
    ago = f"{idle} s ago" if idle < 60 else f"{idle // 60} min ago"  # noqa: PLR2004 - a minute
    if idle < RECENT_KEYS_S:
        return f"{ago}; if that wasn't you, ask the user before going on"
    return ago


def _read_start_error(folder: Path) -> AscError | None:
    path = folder / START_ERROR_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        error = ipc.error_from(raw, "daemon startup error")
    except OSError, ValueError, AscError:
        return None
    finally:
        path.unlink(missing_ok=True)
    if raw.get("restart_needed") is True:
        return OrcaNeedsRestart(error.message, error.hint)
    if raw.get("machine_taken") is True:
        return MachineTaken(error.message, error.hint)
    return error


def forget_stray(error: MachineTaken) -> AscError:
    """Remove this instance, refused its machine, if it never held one and has only remote
    mode: an agent made it for a machine another instance has. Its daemon may still be exiting,
    so wait for the daemon lock, which also keeps a new start out until this process exits."""
    name = paths.instance()
    held: list[locks.Lock] = []  # kept until the instance is gone: on Linux, closing it unlocks
    if name is None or not _stray(name, held):
        return error
    root = paths.instance_root(name)

    def removed() -> bool:
        shutil.rmtree(root, ignore_errors=True)
        return not root.exists()

    done = "removed" if poll_until(removed, STOP_TIMEOUT_S, POLL_S) else "only partly removed"
    return MachineTaken(
        f"{error.message}; {done} instance {name}, which never held a machine", error.hint
    )


def _stray(name: str, held: list[locks.Lock]) -> bool:
    """Whether instance `name` never held a machine and has no other mode, with its daemon
    lock taken into `held`, so nothing starts in it while it goes."""
    root = paths.instance_root(name)

    def locked() -> bool:
        lock = locks.take(root / "daemon.lock")
        if lock is not None:
            held.append(lock)
        return lock is not None

    try:
        return (
            not machine.held_by(name)
            and poll_until(locked, STOP_TIMEOUT_S, POLL_S)
            and all(path.name == "remote" or not path.is_dir() for path in root.iterdir())
            and not machine.held_by(name)
        )
    except OSError:
        return False


def _start_failed(reason: str, folder: Path) -> OperationalError:
    tail = log_tail(folder)
    extra = f"\nlast daemon log lines:\n{tail}" if tail else ""
    return OperationalError(f"the asc daemon did not start: {reason}{extra}")


def _wait_started(pid: int, folder: Path) -> None:
    def gone() -> bool:
        return processes.created_at(pid) is None

    if not poll_until(lambda: gone() or state.exists(folder), START_TIMEOUT_S, POLL_S):
        raise _start_failed(f"not ready after {START_TIMEOUT_S:g} s", folder)
    if gone():
        if (error := _read_start_error(folder)) is not None:
            raise error
        raise _start_failed("it exited", folder)


def stop(folder: Path, *, timeout_s: float = STOP_TIMEOUT_S) -> None:
    try:
        current = state.read(folder)
    except DaemonUnreachable:
        _end(folder)
        return
    try:
        ipc.call(folder, ipc.Request("stop", ipc.NoArgs()), STATUS_TIMEOUT_S)
    except NotRunning:
        raise
    except DaemonUnreachable:
        _end(folder, current)
        return
    if not poll_until(
        lambda: not state.exists(folder) and not _daemon_alive(current), timeout_s, POLL_S
    ):
        # It said yes but is still there: end it.
        _end(folder, current)


def stop_all(
    roots: list[Path],
    images: Sequence[Path] = (),
    *,
    timeout_s: float = STOP_TIMEOUT_S,
) -> Iterator[Path]:
    """Stop every daemon under `roots`, for `asc stop` and uninstall/installers,
    yielding the folder of each one stopped.

    Tries them all before raising for any it couldn't end. Then waits for the
    other processes running `images`. It never ends them, as they may be a
    person's own asc commands.
    """
    stuck: list[int] = []
    for folder in (folder for root in roots for folder in state.folders(root)):
        try:
            state.read(folder)
        except NotRunning, DaemonUnreachable:
            # Gone already, or a file that names no process to stop.
            state.remove(folder)
            continue
        try:
            stop(folder)
        except NotRunning:
            continue
        except DaemonUnstoppable as error:
            stuck += error.pids
            continue
        yield folder
    if stuck:
        raise DaemonUnstoppable(stuck)
    if images and not poll_until(lambda: not processes.others_running(*images), timeout_s, POLL_S):
        pids = processes.others_running(*images)
        how = "in Task Manager" if sys.platform == "win32" else "with kill"
        raise OperationalError(
            f"asc is still running (pid {', '.join(str(pid) for pid in pids)})",
            hint=f"close it, or end it {how}, then try again",
        )
