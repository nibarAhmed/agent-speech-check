import asyncio
import os
import shlex
import sys
from pathlib import Path

import pytest

from agent_speech_check.errors import OperationalError
from agent_speech_check.system import ssh


def test_tunnel_command() -> None:
    assert ssh.tunnel_command("me@vm", 6837, 50123) == [
        *("ssh", "-v", "-N", "-o", "ExitOnForwardFailure=yes"),
        *("-R", "127.0.0.1:6837:127.0.0.1:50123"),
        *("-o", "BatchMode=yes", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"),
        *("--", "me@vm"),
    ]


@pytest.mark.parametrize(
    ("lines", "setup", "detail"),
    [
        (["Host key verification failed."], True, "Host key verification failed."),
        (
            ["Permission denied (publickey).", "Connection closed"],
            True,
            "Connection closed",
        ),
        (["connect to host vm port 22: Connection refused"], False, "Connection refused"),
        (
            [
                "OpenSSH_9.6p1, OpenSSL 3.0.13",
                'Authenticated to vm ([10.0.0.2]:22) using "publickey".',
                "Timeout, server vm not responding.",
                "Transferred: sent 2964, received 2580 bytes, in 3.2 seconds",
                "Bytes per second: sent 921.4, received 802.2",
            ],
            False,
            "Timeout, server vm not responding.",
        ),
        (
            ["Warning: Permanently added 'vm' (ED25519) to the list of known hosts."],
            False,
            "exit code 255",
        ),
    ],
)
def test_why_ssh_failed(lines: list[str], setup: bool, detail: str) -> None:
    failed = ssh.failed("me@vm", lines, 255)
    assert isinstance(failed, OperationalError)
    assert ssh.is_setup_error(lines) is setup
    assert (failed.hint is not None) is setup
    assert failed.message.startswith("ssh me@vm failed: ")
    assert detail in failed.message


def test_a_taken_port_on_the_other_machine() -> None:
    tunnel = ssh.Tunnel("me@vm", 6837, 50123)
    lines = ["Error: remote port forwarding failed for listen port 6837"]
    error = tunnel.error(255, lines)
    assert isinstance(error, OperationalError)
    assert "port 6837 is in use" in error.message
    other = tunnel.error(255, ["Connection closed by 10.0.0.2 port 22"])
    assert isinstance(other, OperationalError)
    assert other.message.startswith("ssh me@vm failed: ")


def test_no_ssh_on_this_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    tunnel = ssh.Tunnel("me@vm", 6837, 50123)
    asyncio.run(tunnel.run())
    assert isinstance(tunnel.failure, OperationalError)
    assert "cannot run ssh" in tunnel.failure.message
    assert tunnel.state() == {"up": False, "error": tunnel.failure.message}


@pytest.mark.linux
@pytest.mark.parametrize(("orig", "expected"), [(None, "<unset>"), ("/custom/lib", "/custom/lib")])
def test_frozen_linux_cleans_ssh_ld_library_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orig: str | None, expected: str
) -> None:
    out = tmp_path / "env.txt"
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        f'printf "%s|%s" "${{LD_LIBRARY_PATH-<unset>}}" "${{LD_LIBRARY_PATH_ORIG-<unset>}}"'
        f" > {shlex.quote(str(out))}\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/asc/_internal")
    if orig is None:
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    else:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", orig)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    seen: dict[str, str] = {}
    out.unlink(missing_ok=True)
    ssh.run("me@vm", "true")
    seen["run"] = out.read_text(encoding="utf-8")

    async def run_async() -> None:
        out.unlink(missing_ok=True)
        await ssh.run_fresh("me@vm", "true")
        seen["run_fresh"] = out.read_text(encoding="utf-8")

        out.unlink(missing_ok=True)
        await ssh.Tunnel("me@vm", 6837, 50123).run()
        seen["tunnel"] = out.read_text(encoding="utf-8")

    asyncio.run(run_async())

    want = f"{expected}|<unset>"
    assert seen == {"run": want, "run_fresh": want, "tunnel": want}
