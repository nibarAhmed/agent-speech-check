"""Starting asc's own background processes (the daemon, the updater)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from agent_speech_check.system import powershell, winapi

BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB


def clean_env(
    environ: dict[str, str] | None = None,
    *,
    platform: str = sys.platform,
    frozen: bool | None = None,
) -> dict[str, str] | None:
    """Restore pre-PyInstaller LD_LIBRARY_PATH so child processes load system libs, not asc's."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if platform == "win32" or not is_frozen:
        return None
    env = dict(os.environ if environ is None else environ)
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if orig:
        env["LD_LIBRARY_PATH"] = orig
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def asc_command(*args: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "agent_speech_check", *args]


@dataclass(frozen=True)
class Detached:
    pid: int
    # A job of the caller's still holds it, so it may end when the caller's shell does.
    in_callers_job: bool = False


def detached(command: list[str], err: IO[bytes] | int, cwd: Path) -> Detached:
    """Start `command` so that it outlives the shell it was started from. Windows can only
    do that from inside some jobs without `err`: there the process calls `log_errors_to`."""

    def popen(flags: int) -> int:
        return subprocess.Popen(  # noqa: S603 - our own executable and arguments
            command,
            creationflags=flags,
            start_new_session=sys.platform != "win32",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err,
            cwd=cwd,
            close_fds=True,
        ).pid

    if sys.platform != "win32":
        return Detached(popen(0))
    DETACHED = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    if not winapi.in_job(os.getpid()):
        return Detached(popen(DETACHED))
    # Breaking away can succeed and still leave the process in an outer job, so ask WMI first.
    outside = _start_through_wmi(command, cwd)
    if outside is not None:
        return Detached(outside)
    try:
        pid = popen(DETACHED | BREAKAWAY)
    except PermissionError:
        pid = popen(DETACHED)
    return Detached(pid, winapi.in_job(pid))


# Reads the command, its folder and then the environment, NUL-separated, from stdin. .NET only:
# a PowerShell 7 parent's PSModulePath can stop Windows PowerShell from loading its cmdlets.
_WMI_SCRIPT = """\
$ErrorActionPreference = 'Stop'
$in = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::UTF8)
$command, $cwd, $environment = $in.ReadToEnd().Split([char]0)
$startup = ([wmiclass]'Win32_ProcessStartup').CreateInstance()
$startup.ShowWindow = 0
$startup.EnvironmentVariables = [string[]]$environment
$made = ([wmiclass]'Win32_Process').Create($command, $cwd, $startup)
if ($made.ReturnValue -ne 0) { exit 1 }
[Console]::Out.Write($made.ProcessId)
"""
_WMI_TIMEOUT_S = 15


def _start_through_wmi(command: list[str], cwd: Path) -> int | None:
    """The pid of `command`, started by Windows' own WMI service and so in none of the caller's
    jobs. None if WMI won't: a policy can block it."""
    system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"
    fields = [subprocess.list2cmdline(command), str(cwd)]
    fields += [f"{name}={value}" for name, value in os.environ.items()]
    try:
        done = subprocess.run(  # noqa: S603 - Windows' own PowerShell and our own script
            [
                str(system / "WindowsPowerShell" / "v1.0" / "powershell.exe"),
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                powershell.encoded(_WMI_SCRIPT),
            ],
            input="\0".join(fields).encode("utf-8", "surrogatepass"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=_WMI_TIMEOUT_S,
            check=True,
        )
        return int(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def log_errors_to(path: Path) -> None:
    """In a process `detached` started: write errors to `path`. WMI gives it a hidden console
    as stderr; any other start already passed it the file."""
    if sys.stderr is None or sys.stderr.isatty():
        sys.stderr = path.open("w", encoding="utf-8", buffering=1)
