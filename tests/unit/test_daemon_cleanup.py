"""Daemon._cleanup order: panic hotkey and tunnel finish before state.json goes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path

import pytest

from agent_speech_check.config.targets import defaults
from agent_speech_check.daemon import server, state
from agent_speech_check.inputs.keys import parse_hotkey
from agent_speech_check.system import winapi


@pytest.mark.asyncio
async def test_cleanup_stops_panic_key_and_tunnel_before_removing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    folder = tmp_path / "watch"
    folder.mkdir(parents=True)
    state.State(os.getpid(), 12345, "token", time.time()).write(folder)

    daemon = server.Daemon(defaults("watch"), folder)
    daemon.started = True

    hotkey = None
    if sys.platform == "win32":
        hotkey = parse_hotkey("ctrl+shift+alt+f24")
        panic = winapi.GlobalHotkey(hotkey.modifiers, hotkey.vk, lambda: None)
        assert panic.start()
        daemon.panic = panic

    ready = asyncio.Event()
    state_present: bool | None = None
    panic_free = sys.platform != "win32"

    async def fake_tunnel() -> None:
        nonlocal state_present, panic_free
        ready.set()
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            state_present = state.exists(folder)
            if hotkey is not None:
                probe = winapi.GlobalHotkey(hotkey.modifiers, hotkey.vk, lambda: None)
                panic_free = probe.start()
                probe.stop()

    tunnel = asyncio.create_task(fake_tunnel())
    try:
        await ready.wait()
        await daemon._cleanup(None, None, tunnel)
    finally:
        if not tunnel.done():
            tunnel.cancel()
            with contextlib.suppress(BaseException):
                await tunnel
        if daemon.panic is not None:
            daemon.panic.stop()

    assert state_present is True
    assert panic_free is True
    assert not state.exists(folder)


@pytest.mark.asyncio
async def test_cleanup_removes_state_even_when_tunnel_crashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    folder = tmp_path / "watch"
    folder.mkdir(parents=True)
    state.State(os.getpid(), 12345, "token", time.time()).write(folder)

    daemon = server.Daemon(defaults("watch"), folder)
    daemon.started = True

    async def crashing_tunnel() -> None:
        raise RuntimeError("tunnel boom")

    tunnel = asyncio.create_task(crashing_tunnel())
    await asyncio.wait([tunnel])

    with pytest.raises(RuntimeError, match="tunnel boom"):
        await daemon._cleanup(None, None, tunnel)
    assert not state.exists(folder)
