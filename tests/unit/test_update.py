from __future__ import annotations

import contextlib
import hashlib
import os
import shlex
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest
from scripts.build_linux import write_tarball

from agent_speech_check.errors import OperationalError
from agent_speech_check.system.wait import poll_until
from agent_speech_check.update import updater
from agent_speech_check.update.updater import Release

if sys.platform == "win32":
    import winreg

SHA = "0a466295ef00dab24316d85ee735ef25a692f9682066802244a4d0d31e1ed10e"
URL = "https://github.com/nibarAhmed/agent-speech-check/releases/download/v0.5.0/agent-speech-check-0.5.0.msi"


def github(tag: str = "v0.5.0", **asset: Any) -> dict[str, Any]:
    """GitHub's latest-release answer, cut down to what asc reads, plus noise."""
    msi = {"name": "agent-speech-check-0.5.0.msi", "browser_download_url": URL}
    msi["digest"] = f"sha256:{SHA}"
    msi.update(asset)
    sums = {"name": "SHA256SUMS", "browser_download_url": URL}
    return {"tag_name": tag, "draft": False, "assets": [sums, msi]}


def test_parse_release() -> None:
    assert updater.parse_release(github(), "win32") == Release((0, 5, 0), URL, SHA)
    assert updater.parse_release(github(digest=f"sha256:{SHA.upper()}"), "win32") == Release(
        (0, 5, 0), URL, SHA
    )


def test_parse_release_takes_the_asset_built_for_this_platform() -> None:
    answer = github()
    tarballs = {}
    for machine in ("x86_64", "aarch64"):
        name = f"agent-speech-check-linux-{machine}.tar.gz"
        tarballs[machine] = URL.replace("agent-speech-check-0.5.0.msi", name)
        answer["assets"].append(
            {"name": name, "browser_download_url": tarballs[machine], "digest": f"sha256:{SHA}"}
        )
    for machine, tarball in tarballs.items():
        assert updater.parse_release(answer, "linux", machine) == Release((0, 5, 0), tarball, SHA)
    assert updater.parse_release(answer, "win32", "ARM64") == Release((0, 5, 0), URL, SHA)
    assert updater.parse_release(answer, "linux", "riscv64") is None
    assert updater.parse_release(github(), "linux", "x86_64") is None


@pytest.mark.parametrize(
    "answer",
    [
        github(tag="0.5.0"),
        github(tag="v0.5"),
        github(tag="v0.5.0-rc1"),
        github(digest=None),
        github(digest=f"sha1:{SHA[:40]}"),
        github(name="agent-speech-check-0.4.0.msi"),
        github(browser_download_url=URL.replace("nibarAhmed", "someone")),
        github(browser_download_url=URL.replace("https", "http")),
        {"tag_name": "v0.5.0"},
        {"message": "API rate limit exceeded"},
        [],
    ],
)
def test_parse_release_refuses_what_it_cannot_trust(answer: object) -> None:
    assert updater.parse_release(answer, "win32") is None


def test_newer() -> None:
    release = Release((0, 5, 0), URL, SHA)
    assert updater.newer(release, "0.4.0")
    assert updater.newer(release, "0.4.10")
    assert not updater.newer(release, "0.5.0")
    assert not updater.newer(release, "0.10.0")
    assert not updater.newer(release, "unknown")


def test_due(tmp_path: Path) -> None:
    stamp = tmp_path / "checked"
    assert updater.due(stamp, 1_000_000)
    stamp.touch()
    os.utime(stamp, (1_000_000, 1_000_000))
    assert not updater.due(stamp, 1_000_000 + updater.CHECK_EVERY_S - 1)
    assert updater.due(stamp, 1_000_000 + updater.CHECK_EVERY_S)
    # A clock set back must not stop the checks for good.
    assert updater.due(stamp, 1_000_000 - 1)
    # Deferred because asc ran: due again in an hour, not a day.
    updater.defer(stamp, 2_000_000)
    assert not updater.due(stamp, 2_000_000 + updater.RETRY_S - 1)
    assert updater.due(stamp, 2_000_000 + updater.RETRY_S)


@pytest.fixture
def state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """asc's state folders, under `tmp_path` on Windows and Linux alike."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))


@pytest.mark.usefixtures("state_home")
def test_enabled_unless_ci_or_any_instance_turns_it_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agent-speech-check"
    vm1 = home / "instances" / "vm1"
    vm1.mkdir(parents=True)
    monkeypatch.setenv("CI", "false")
    assert updater.enabled()
    monkeypatch.setenv("CI", "true")
    assert not updater.enabled()
    monkeypatch.delenv("CI")
    (home / "config.toml").write_text("[defaults]\nauto_update = true\n", encoding="utf-8")
    assert updater.enabled()
    (vm1 / "config.toml").write_text("[defaults]\nauto_update = false\n", encoding="utf-8")
    assert not updater.enabled()
    # Unreadable: it may say false, so no update.
    (vm1 / "config.toml").write_text("[defaults\n", encoding="utf-8")
    assert not updater.enabled()


@pytest.mark.usefixtures("state_home")
def test_installing_only_while_that_process_lives() -> None:
    assert not updater.installing()
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        updater.mark(updater.marker(), child.pid)
        assert updater.installing()
    finally:
        child.kill()
        child.wait()
    assert not updater.installing()
    # The same pid, reused by another process, isn't the installer.
    updater.marker().write_text(
        f'{{"pid": {os.getpid()}, "started": {psutil.Process().create_time() - 1}}}',
        encoding="utf-8",
    )
    assert not updater.installing()
    updater.marker().write_text("not json", encoding="utf-8")
    assert not updater.installing()


# Windows' TerminateProcess can't be ignored, so only Linux has a check that won't end.
@pytest.mark.linux
@pytest.mark.usefixtures("state_home")
def test_stop_check_names_a_check_that_will_not_end() -> None:
    ignore = (
        "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(flush=True); input()"
    )
    child = subprocess.Popen(  # noqa: S603 - our own interpreter
        [sys.executable, "-c", ignore], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        assert child.stdout is not None
        child.stdout.readline()
        updater.mark(updater.checking(), child.pid)
        with pytest.raises(
            OperationalError, match=rf"cannot end the update check \(pid {child.pid}\)"
        ):
            updater.stop_check(timeout_s=0.5)
    finally:
        child.kill()
        child.wait()


@pytest.mark.usefixtures("state_home")
def test_download_keeps_only_an_msi_with_the_listed_sha256(tmp_path: Path) -> None:
    source = tmp_path / "served.msi"
    source.write_bytes(b"msi")
    good = hashlib.sha256(b"msi").hexdigest()
    # One an earlier run left, cut off mid-download.
    updater.folder().mkdir(parents=True)
    (updater.folder() / "agent-speech-check-0.4.0.part").write_bytes(b"ms")
    assert updater.download(Release((0, 5, 0), source.as_uri(), SHA)) is None
    assert not list(updater.folder().iterdir())
    msi = updater.download(Release((0, 5, 0), source.as_uri(), good))
    assert msi is not None
    assert msi.read_bytes() == b"msi"


def installed(root: Path, *versions: str) -> Path:
    """A Linux install at `root` with these versions, `current` at the last one: its asc."""
    for version in versions:
        (root / "versions" / version).mkdir(parents=True)
        (root / "versions" / version / "asc").write_bytes(version.encode())
    (root / "current").symlink_to(Path("versions") / versions[-1])
    return root / "versions" / versions[-1] / "asc"


@pytest.mark.linux
def test_install_root_is_where_the_tarball_was_unpacked(tmp_path: Path) -> None:
    exe = installed(tmp_path / "agent-speech-check", "0.4.0")
    assert updater.install_root(exe) == tmp_path / "agent-speech-check"
    (tmp_path / "loose").mkdir()
    assert updater.install_root(tmp_path / "loose" / "asc") is None
    (tmp_path / "other" / "versions" / "0.4.0").mkdir(parents=True)
    assert updater.install_root(tmp_path / "other" / "versions" / "0.4.0" / "asc") is None


@pytest.mark.linux
def test_unpack_switches_current_and_keeps_only_what_may_run(tmp_path: Path) -> None:
    root = tmp_path / "agent-speech-check"
    exe = installed(root, "0.3.0", "0.4.0")
    # What a crash mid-update left: a half-unpacked tarball and a half-made link.
    (root / ".unpacking" / "junk").mkdir(parents=True)
    (root / ".current").symlink_to("nowhere")
    app = tmp_path / "app"
    app.mkdir()
    (app / "asc").write_bytes(b"0.5.0")
    tarball = tmp_path / "agent-speech-check-linux-x86_64.tar.gz"
    write_tarball(app, "0.5.0", tarball)

    updater.unpack(tarball, exe, "0.5.0")

    assert (root / "current" / "asc").read_bytes() == b"0.5.0"
    assert (root / "current").readlink() == Path("versions", "0.5.0")
    # The version this process runs from stays; the older one goes.
    assert sorted(path.name for path in (root / "versions").iterdir()) == ["0.4.0", "0.5.0"]
    assert sorted(path.name for path in root.iterdir()) == ["current", "versions"]


def test_skill_changed_notifies_once_after_a_different_hash(tmp_path: Path) -> None:
    seen = tmp_path / "update" / "skill-seen"
    # Fresh install: seed silently, no notice.
    assert not updater.skill_changed(seen, "aaa")
    assert seen.read_text(encoding="utf-8").strip() == "aaa"
    # Same skill: still silent.
    assert not updater.skill_changed(seen, "aaa")
    # Updated skill: notify once and record the new hash.
    assert updater.skill_changed(seen, "bbb")
    assert seen.read_text(encoding="utf-8").strip() == "bbb"
    assert not updater.skill_changed(seen, "bbb")
    # Empty or unreadable UTF-8 file: seed without notifying.
    seen.write_text("", encoding="utf-8")
    assert not updater.skill_changed(seen, "ccc")
    assert seen.read_text(encoding="utf-8").strip() == "ccc"
    seen.write_bytes(b"\xff\xfe")
    assert not updater.skill_changed(seen, "ddd")
    assert seen.read_text(encoding="utf-8").strip() == "ddd"


@pytest.mark.usefixtures("state_home")
def test_skill_updated_skips_uninstalled_and_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = updater.skill_seen()
    seen.parent.mkdir(parents=True)
    seen.write_text("0" * 64 + "\n", encoding="utf-8")
    monkeypatch.delenv("CI", raising=False)
    # Pytest runs from source, not an installed release, so it never notifies or overwrites.
    assert not updater.skill_updated()
    assert seen.read_text(encoding="utf-8").strip() == "0" * 64
    monkeypatch.setenv("CI", "true")
    assert not updater.skill_updated()


@pytest.mark.linux
@pytest.mark.usefixtures("state_home")
def test_skill_updated_for_installed_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = installed(tmp_path / "install" / "agent-speech-check", "0.8.5")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    seen = updater.skill_seen()
    seen.parent.mkdir(parents=True)
    seen.write_text("0" * 64 + "\n", encoding="utf-8")
    monkeypatch.setenv("CI", "true")
    assert not updater.skill_updated()
    monkeypatch.delenv("CI")
    assert updater.skill_updated()
    assert not updater.skill_updated()
    assert seen.read_text(encoding="utf-8").strip() == updater.SKILL_SHA256


_UPDATE_SCRIPT = """\
import os
import pathlib
import time

tmp = pathlib.Path("child.tmp")
tmp.write_text(f"{os.getpid()} {os.getppid()}", encoding="utf-8")
os.replace(tmp, "child.pid")
deadline = time.monotonic() + 30
while not pathlib.Path("stop").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""


@pytest.fixture
def installed_asc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    if sys.platform == "win32":
        key_path = rf"Software\asc-test-{uuid.uuid4().hex}"
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                winreg.SetValueEx(
                    key, "InstallLocation", 0, winreg.REG_SZ, str(Path(sys.executable).parent)
                )
            monkeypatch.setattr(updater, "UNINSTALL_KEY", key_path)
            yield
        finally:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
    else:
        exe = installed(tmp_path / "install" / "agent-speech-check", "0.8.5")
        exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
        monkeypatch.setattr(sys, "executable", str(exe))
        yield


def _wait_pid(pid: int) -> None:
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        proc = psutil.Process(pid)
        try:
            proc.wait(10)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(5)


@pytest.mark.usefixtures("state_home", "installed_asc")
def test_start_if_due_suppresses_unwritable_checking_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    folder = updater.folder()
    folder.mkdir(parents=True)
    # Making checking.json a directory causes mark() -> write_atomic() to raise FileUnusable.
    updater.checking().mkdir()
    (folder / "_update").write_text(_UPDATE_SCRIPT, encoding="utf-8")
    child_pid = folder / "child.pid"
    try:
        updater.start_if_due()
        assert updater.stamp().exists()
        assert updater.checking().is_dir()
        assert poll_until(child_pid.exists, 10, 0.02)
    finally:
        (folder / "stop").touch()
        if (folder / "update.log").exists() and poll_until(child_pid.exists, 10, 0.02):
            pid, ppid = map(int, child_pid.read_text(encoding="utf-8").split())
            _wait_pid(pid)
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                parent = psutil.Process(ppid)
                if ppid != os.getpid() and parent.ppid() == os.getpid():
                    _wait_pid(ppid)
