"""Remote mode's other machine. It belongs to one instance, which alone holds it, and
`asc type` maps characters to keys with its keyboard layout, not this computer's.

The machine is known by its ssh host key and the user ssh logs in as, so an alias and an
address for it match, and two users of one machine each run their own screen reader.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_speech_check.errors import FileUnusable, MachineTaken, OperationalError, UsageError
from agent_speech_check.inputs.keys import Layout
from agent_speech_check.system import locks, paths, powershell, ssh
from agent_speech_check.validate import Fields

# A certificate's line goes on with its serial, ID and CA: only its type and fingerprint stay.
_HOST_KEY = re.compile(r"debug1: Server host (?:key|certificate): (\S+ [^\s,]+)")
_USER = re.compile(r"debug1: Authenticating to \S+ as '([^']+)'")
# What `asc type` can type there: printable ASCII and Latin-1.
CHARS = "".join(map(chr, (*range(0x20, 0x7F), *range(0xA1, 0x100))))
_STANDARD = re.compile(r"0000([0-9a-fA-F]{4})")
# VkKeyScanW's shift state bits that `keys` turns into Shift, Control and Alt.
_SHIFT_STATES = 0x7
# VkKeyScanW's answers: -1 for none, else a key code and a shift state.
_SCANS = range(-1, 0x10000)
# Over a pipe PowerShell writes errors as CLIXML: the trap writes one plain line.
_LAYOUT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
trap { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }
Add-Type -Namespace Asc -Name Keys -MemberDefinition @'
[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern short VkKeyScanW(char c);
[DllImport("user32.dll")] public static extern System.IntPtr GetKeyboardLayout(uint thread);
'@
$layouts = 'HKCU:\Keyboard Layout'
$preload = (Get-ItemProperty -LiteralPath "$layouts\Preload" -ErrorAction Ignore).'1'
# Substitutes names the layout Preload's language types with, like US-International for en-US.
$substitutes = Get-ItemProperty -LiteralPath "$layouts\Substitutes" -ErrorAction Ignore
if ($preload -and $substitutes.$preload) { $preload = $substitutes.$preload }
$scans = foreach ($c in $chars.ToCharArray()) { [int][Asc.Keys]::VkKeyScanW($c) }
$hkl = [Asc.Keys]::GetKeyboardLayout(0).ToInt64()
ConvertTo-Json -Compress -InputObject @{ hkl = $hkl; preload = $preload; scans = @($scans) }
"""


@dataclass(frozen=True)
class Machine:
    lock: locks.Lock
    # Kept per machine, not per instance: its NVDA's relay key and certificate.
    folder: Path
    # None: unknown, and `unknown` says why, so `asc type` refuses rather than type wrong text.
    layout: Layout | None
    unknown: str = ""


async def claim(destination: str, owner: str, *, windows: bool) -> Machine:
    """Hold the machine `destination` reaches for the instance `owner`, or raise if another
    instance holds it. On Windows, also read its keyboard layout."""
    remote = powershell.command_line(f"$chars = {powershell.quote(CHARS)}{_LAYOUT_SCRIPT}")
    code, stdout, lines = await ssh.run_fresh(destination, remote if windows else "exit")
    lock, folder = hold(identity(destination, lines), owner, destination)
    if not windows:
        return Machine(lock, folder, None)
    if code != 0:
        return Machine(lock, folder, None, ssh.last_said(ssh.said(lines), code))
    try:
        return Machine(lock, folder, layout(stdout))
    except OperationalError as error:
        return Machine(lock, folder, None, error.message)


def identity(destination: str, lines: Sequence[str]) -> str:
    """The other machine's user and host key, from ssh -v. The last of each: with ProxyJump
    the jump host's come first."""
    users = [found.group(1) for line in lines if (found := _USER.match(line))]
    keys = [found.group(1) for line in lines if (found := _HOST_KEY.match(line))]
    if not users or not keys:
        raise OperationalError(
            f"ssh {destination} showed no host key or user, so asc can't tell the machine"
        )
    return f"{users[-1]} {keys[-1]}"


def _machines() -> Path:
    return paths.base_root() / "machines"


def _owner(path: Path) -> str:
    """The instance an owner file names, or "" if none."""
    try:
        return paths.check_instance(path.read_text(encoding="utf-8").strip())
    except (OSError, UsageError):
        return ""


def held_by(owner: str) -> bool:
    """Whether a machine belongs to the instance `owner`."""
    return any(_owner(path) == owner for path in _machines().glob("*.owner"))


def hold(identity: str, owner: str, destination: str) -> tuple[locks.Lock, Path]:
    """Hold the machine `identity` names until this process exits, for the instance `owner`.
    Also returns the folder kept for it, which only the holder may change. The machine
    belongs to the last instance that held it, while that instance exists."""
    name = hashlib.sha256(identity.encode()).hexdigest()[:32]
    folder = _machines()
    owner_file = folder / f"{name}.owner"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        lock = locks.take(folder / f"{name}.lock")
    except OSError as error:
        raise FileUnusable.from_os(folder, error) from None
    try:
        # Read under the lock, so no instance can claim it in between.
        other = _owner(owner_file)
        if other not in ("", owner) and paths.instance_root(other).is_dir():
            raise MachineTaken(  # noqa: TRY301 - release the lock before propagating
                f"{destination} is instance {other}'s machine", hint=f"use --instance {other}"
            )
        if lock is None:
            raise OperationalError(  # noqa: TRY301 - release the lock before propagating
                f"{destination} is in use by another instance", hint="wait until it stops"
            )
        paths.write_atomic(owner_file, owner)
        # An instance has one machine, so one it moved away from is free again.
        for path in folder.glob("*.owner"):
            if path != owner_file and _owner(path) == owner:
                with contextlib.suppress(OSError):
                    path.unlink()
    except BaseException:
        if lock is not None:
            locks.release(lock)
        raise
    return lock, folder / name


def layout(stdout: bytes) -> Layout:
    """The layout from `_LAYOUT_SCRIPT`'s answer. Raises if it may not be the one NVDA's
    desktop types with: ssh sessions there can use another."""
    try:
        raw = json.loads(stdout)
    except ValueError:
        raise OperationalError("PowerShell's answer is not the keyboard layout") from None
    f = Fields(raw, "keyboard layout", OperationalError, ("hkl", "preload", "scans"))
    hkl = f.number("hkl", low=-(2**63), high=2**64 - 1) & 0xFFFFFFFF
    preload = f.opt_text("preload", max_len=8)
    scans = f.items("scans")
    if len(scans) != len(CHARS) or not all(type(scan) is int and scan in _SCANS for scan in scans):
        raise OperationalError(f"keyboard layout scans: expected {len(CHARS)} key codes")
    if preload is None:
        raise OperationalError("there is no default keyboard layout")
    standard = _STANDARD.fullmatch(preload)
    lang = int(standard.group(1), 16) if standard else -1
    if hkl != (lang << 16 | lang):
        raise OperationalError(f"ssh sessions there use {hkl:08x}, not {preload}")
    found: dict[str, tuple[int, int]] = {}
    for char, scan in zip(CHARS, scans, strict=True):
        state = scan >> 8
        if scan != -1 and not state & ~_SHIFT_STATES:
            found[char] = (scan & 0xFF, state)
    return found
