"""Remote mode through a real ssh tunnel. They skip unless ASC_E2E_SSH names an ssh
destination whose 127.0.0.1 is this machine, as e2e.yml does (root@localhost in its Orca job,
localhost on Windows).
A fake NVDA stands in for the one on the other machine.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
from pathlib import Path

import psutil
import pytest
from tests import fake_nvda as f
from tests.integration.conftest import (
    Env,
    free_port,
    run_asc,
    start_asc,
    wait_until,
    worker_panic_key,
)

from agent_speech_check.config.targets import Target
from agent_speech_check.daemon import session, state
from agent_speech_check.daemon.server import START_ERROR_FILE
from agent_speech_check.inputs.keys import parse_hotkey
from agent_speech_check.system import paths

DESTINATION = os.environ.get("ASC_E2E_SSH", "")
INSTANCE = "e2e-ssh"

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not DESTINATION, reason="needs ASC_E2E_SSH"),
]


def tunnels(env: Env) -> list[int]:
    """The ssh processes this test's daemon runs."""
    folder = env.folder("remote", INSTANCE)
    pid = json.loads((folder / state.FILE).read_text(encoding="utf-8"))["pid"]
    found: list[int] = []
    for child in psutil.Process(pid).children():
        with contextlib.suppress(psutil.NoSuchProcess):
            if child.name() in ("ssh", "ssh.exe"):
                found.append(child.pid)
    return found


def nvda(env: Env, port: int, replies: dict[str, f.Reply | str]) -> f.FakeNvda:
    """A fake NVDA with the other machine's key and cert, as `asc status` gives them."""
    current = session.status(env.folder("remote", INSTANCE))
    return f.FakeNvda(port, current["channel"], current["fingerprint"], replies).start()


def is_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def test_nvda_joins_through_the_tunnel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for home in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(home, str(tmp_path))
    port = free_port()
    env = Env(tmp_path, port)
    remote = f"[remote]\nos = 'windows'\nssh = '{DESTINATION}'\nport = {port}\n"
    env.config(remote, instance=INSTANCE)
    started = run_asc("start", "--mode", "remote", "--instance", INSTANCE)
    assert started.returncode == 0, started.stderr
    assert f"over ssh: {DESTINATION}, tunnel up" in started.stdout
    assert f"host 127.0.0.1:{port}" in started.stdout
    try:
        fake = nvda(env, port, {"Tab": [f.speak("first")]})
        try:
            pressed = run_asc("press", "Tab", "--instance", INSTANCE)
            assert pressed.stdout == '1 said: "first"\n', pressed.stderr
        finally:
            fake.close()
        # A lost tunnel is made again. The ssh ended is this daemon's own child.
        [lost] = tunnels(env)
        psutil.Process(lost).kill()

        def up_again() -> bool:
            current = session.status(env.folder("remote", INSTANCE))["tunnel"]["up"]
            return current and tunnels(env) not in ([], [lost])

        assert wait_until(up_again, timeout_s=60)
        fake = nvda(env, port, {"Tab": [f.speak("second")]})
        try:
            pressed = run_asc("press", "Tab", "--instance", INSTANCE)
            assert pressed.stdout.endswith('said: "second"\n'), pressed.stderr
        finally:
            fake.close()
    finally:
        stopped = run_asc("stop", "--instance", INSTANCE)
    assert stopped.returncode == 0, stopped.stderr
    # Stopping ends ssh, so the other machine's port is free again.
    assert wait_until(lambda: is_free(port), timeout_s=20)


def test_a_taken_port_on_the_other_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for home in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(home, str(tmp_path))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        env = Env(tmp_path, port)
        remote = f"[remote]\nos = 'windows'\nssh = '{DESTINATION}'\nport = {port}\n"
        env.config(remote, instance=INSTANCE)
        started = run_asc("start", "--mode", "remote", "--instance", INSTANCE)
        # An `asc start` cut short leaves no one to stop the daemon, so it stops itself.
        monkeypatch.setenv("ASC_INSTANCE", INSTANCE)
        target = Target(
            "remote",
            port,
            ssh=DESTINATION,
            os="windows",
            panic_key=parse_hotkey(worker_panic_key()),
        )
        daemon = start_asc("_daemon", target.to_json())
        assert wait_until(lambda: daemon.poll() is not None, timeout_s=60)
    assert started.returncode == 3, started.stdout + started.stderr
    assert f"port {port}" in started.stderr
    assert f"asc config set port PORT --mode remote --instance {INSTANCE}" in started.stderr
    assert run_asc("status", "--instance", INSTANCE).returncode == 3
    assert daemon.returncode == 0, daemon.stderr.read() if daemon.stderr else ""
    said = json.loads((env.folder("remote", INSTANCE) / START_ERROR_FILE).read_text("utf-8"))
    assert f"port {port}" in said["message"]


def test_one_instance_tunnels_to_a_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for home in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(home, str(tmp_path))
    env = Env(tmp_path, free_port())
    other = f"{INSTANCE}-2"

    def configure(instance: str) -> None:
        remote = f"[remote]\nos = 'windows'\nssh = '{DESTINATION}'\nport = {free_port()}\n"
        env.config(remote, instance=instance)

    configure(INSTANCE)
    configure(other)
    started = run_asc("start", "--mode", "remote", "--instance", INSTANCE)
    assert started.returncode == 0, started.stderr
    try:
        # An instance made for a machine another one has goes.
        second = run_asc("start", "--mode", "remote", "--instance", other)
        assert second.returncode == 3, second.stdout + second.stderr
        assert f"{DESTINATION} is instance {INSTANCE}'s machine" in second.stderr
        assert f"removed instance {other}" in second.stderr
        assert not paths.instance_root(other).exists()
        held = session.status(env.folder("remote", INSTANCE))
    finally:
        stopped = run_asc("stop", "--instance", INSTANCE)
    assert stopped.returncode == 0, stopped.stderr
    # Stopped, it is still that instance's machine.
    configure(other)
    third = run_asc("start", "--mode", "remote", "--instance", other)
    assert third.returncode == 3, third.stdout + third.stderr
    assert f"use --instance {INSTANCE}" in third.stderr
    # Once that instance is gone, another takes the machine over, with its NVDA key and cert.
    shutil.rmtree(paths.instance_root(INSTANCE))
    configure(other)
    started = run_asc("start", "--mode", "remote", "--instance", other)
    assert started.returncode == 0, started.stderr
    try:
        then = session.status(env.folder("remote", other))
    finally:
        stopped = run_asc("stop", "--instance", other)
    assert stopped.returncode == 0, stopped.stderr
    assert (then["channel"], then["fingerprint"]) == (held["channel"], held["fingerprint"])
