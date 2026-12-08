import json
import shutil
from pathlib import Path

import pytest

from agent_speech_check.errors import MachineTaken, OperationalError
from agent_speech_check.system import locks, machine, paths

_KEY = "debug1: Server host key: ssh-ed25519 SHA256:"
_USER = "debug1: Authenticating to {}:22 as '{}'"


def test_the_machine_is_its_last_host_key_and_user() -> None:
    # With ProxyJump the jump host's lines come first.
    lines = [
        _USER.format("jump", "me"),
        f"{_KEY}jump",
        "debug1: Authenticated to jump",
        _USER.format("vm", "asc"),
        f"{_KEY}vm",
        "debug1: Exit status 0",
    ]
    assert machine.identity("asc@vm", lines) == "asc ssh-ed25519 SHA256:vm"
    # A host certificate's line goes on with its serial, ID and CA, which change on renewal.
    cert = (
        "debug1: Server host certificate: ssh-ed25519-cert-v01@openssh.com SHA256:vm,"
        ' serial 7 ID "vm" CA ssh-ed25519 SHA256:ca valid forever'
    )
    assert (
        machine.identity("asc@vm", [_USER.format("vm", "asc"), cert])
        == "asc ssh-ed25519-cert-v01@openssh.com SHA256:vm"
    )
    for missing in ([f"{_KEY}vm"], [_USER.format("vm", "asc")]):
        with pytest.raises(OperationalError, match="can't tell the machine"):
            machine.identity("asc@vm", missing)


def _probe(hkl: int, preload: str | None, scans: dict[str, int]) -> bytes:
    found = [scans.get(char, -1) for char in machine.CHARS]
    return json.dumps({"hkl": hkl, "preload": preload, "scans": found}).encode()


def test_the_layout_maps_what_its_keys_type() -> None:
    probe = _probe(0x04090409, "00000409", {":": 0x1BA, "\\": 0xDC, "C": 0x143})
    assert machine.layout(probe) == {":": (0xBA, 1), "\\": (0xDC, 0), "C": (0x43, 1)}


@pytest.mark.parametrize(
    ("probe", "reason"),
    [
        # ssh sessions there may use another layout than the user's desktop does.
        (_probe(0x04090409, "00000414", {}), "ssh sessions there use 04090409, not 00000414"),
        (_probe(0x04090409, "00010409", {}), "ssh sessions there use 04090409, not 00010409"),
        (_probe(0x04090409, None, {}), "no default keyboard layout"),
        (b"#< CLIXML", "not the keyboard layout"),
        (json.dumps({"hkl": 0x04090409, "preload": "00000409", "scans": [1]}).encode(), "scans"),
    ],
)
def test_a_layout_asc_cant_trust_says_why(probe: bytes, reason: str) -> None:
    with pytest.raises(OperationalError, match=reason):
        machine.layout(probe)


def test_a_machine_belongs_to_one_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for home in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(home, str(tmp_path))
    for name in ("ui-arrows", "chatui"):
        (paths.instance_root(name)).mkdir(parents=True)
    vm, other = "asc ssh-ed25519 SHA256:vm", "asc ssh-ed25519 SHA256:other"
    first, vm_folder = machine.hold(vm, "ui-arrows", "asc@vm")
    try:
        # Running or not, it is ui-arrows' machine, under any address.
        with pytest.raises(
            MachineTaken, match=r"vm.local is instance ui-arrows's machine"
        ) as taken:
            machine.hold(vm, "chatui", "vm.local")
        assert taken.value.hint == "use --instance ui-arrows"
        # Gone while it runs, it still holds the machine, but no instance is there to use.
        shutil.rmtree(paths.instance_root("ui-arrows"))
        with pytest.raises(OperationalError, match="asc@vm is in use by another instance") as busy:
            machine.hold(vm, "chatui", "asc@vm")
        assert not isinstance(busy.value, MachineTaken)
        assert busy.value.hint == "wait until it stops"
    finally:
        locks.release(first)
    assert machine.held_by("ui-arrows")
    assert not machine.held_by("chatui")
    # Once ui-arrows is gone and stopped, another instance takes the machine over, and its
    # NVDA key.
    lock, again = machine.hold(vm, "chatui", "asc@vm")
    locks.release(lock)
    assert again == vm_folder
    # An instance holds one machine: moved to another, it leaves this one free.
    lock, elsewhere = machine.hold(other, "chatui", "asc@other")
    locks.release(lock)
    assert elsewhere != vm_folder
    (paths.instance_root("ui-arrows")).mkdir()
    lock, _ = machine.hold(vm, "ui-arrows", "asc@vm")
    locks.release(lock)
    # Refusing another instance while the owner is stopped must release the lock it took.
    with pytest.raises(MachineTaken, match=r"vm\.local is instance ui-arrows's machine"):
        machine.hold(vm, "chatui", "vm.local")
    lock, _ = machine.hold(vm, "ui-arrows", "asc@vm")
    locks.release(lock)
