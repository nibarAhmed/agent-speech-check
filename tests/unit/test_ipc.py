from pathlib import Path

import pytest

from agent_speech_check.config.targets import defaults
from agent_speech_check.daemon import ipc, server
from agent_speech_check.errors import UsageError


def test_the_daemon_handles_every_command_the_client_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon = server.Daemon(defaults("watch"), tmp_path)
    assert daemon.handlers.keys() == ipc.COMMANDS.keys()


@pytest.mark.parametrize(
    ("cmd", "raw"),
    [("speech", {}), ("wait", {"pattern": "OK", "timeout_ms": 1000})],
)
def test_reading_speech_needs_since(cmd: str, raw: dict[str, object]) -> None:
    # The daemon keeps no position of its own, so each caller names one.
    with pytest.raises(UsageError, match="since"):
        ipc.parse_request(cmd, raw)


@pytest.mark.parametrize(
    ("command", "reader", "line"),
    [
        (("py -m app",), "nvda", "py -m app"),
        (("python3 'my app.py'",), "orca", "python3 'my app.py'"),
        (("py", "my app.py", ""), "nvda", 'py "my app.py" ""'),
        (("python3", "my app.py", "$x"), "orca", "python3 'my app.py' '$x'"),
    ],
)
def test_launch_quotes_separate_words_for_the_reader(
    command: tuple[str, ...], reader: str, line: str
) -> None:
    raw = {"command": list(command), "timeout_ms": 1000}
    args = ipc.parse_request("launch", raw).args
    assert isinstance(args, ipc.LaunchArgs)
    assert server.command_line(args.command, reader) == line


@pytest.mark.parametrize("command", [[], [""], ["x", 1], ["x", "y" * ipc.MAX_COMMAND], "x"])
def test_launch_refuses_a_bad_command(command: object) -> None:
    with pytest.raises(UsageError, match="command"):
        ipc.parse_request("launch", {"command": command, "timeout_ms": 1000})
