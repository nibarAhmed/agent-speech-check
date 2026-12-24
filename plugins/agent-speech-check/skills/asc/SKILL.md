---
name: asc
description: Check what a screen reader (NVDA on Windows, Orca on Linux) actually says, or drive an app with its keys, using asc (Agent Speech Check). Use when verifying screen reader output, live regions, focus order, labels, or keyboard navigation in a Windows, Linux or web app.
---

# asc: hear what the screen reader says

`asc --help` and `asc <command> --help` are short and exact; trust them over this
file. If `asc` isn't installed, follow
https://github.com/nibarAhmed/agent-speech-check#install.

## Don't break the user's screen reader

- Never start, stop, restart or install a screen reader yourself, on this machine
  or a remote one, and never edit its configuration. `asc start` and
  `asc get-nvda` are safe. If `asc` prints an Orca restart command, hand it to the
  user, and don't set `restart_orca` to `always` unless they ask for it.
- Use the configured mode (`asc config list`; `remote` if none is set). If it isn't
  set up, ask the user for what it needs, like which machine. If it can't do the
  task, ask before switching: `desktop` presses keys in asc's own screen reader,
  `watch` only listens to the user's, `remote` uses another machine over ssh.
- Use `shared` mode (`--i-understand`) only when the user asks for it in this
  conversation. It being the configured mode isn't enough.
- Shared and Windows desktop mode send keys to the user's desktop. Tell the user the
  panic key from `asc status` before you send any.
- Watch mode records everything the user's screen reader says: `asc stop` as soon
  as you finish.
- Tell the user about any setting you change, and if `asc` says its skill was
  updated. Never run `asc uninstall` unless they ask for it.

## Remote machines are shared

- Run `asc status --all` first and use the instance that already lists the
  machine. Create one only if none does, named after the machine. Pass
  `--instance NAME` on every command, including `asc stop`.
- `last keys:` says how long ago any agent sent keys. If it's recent and wasn't
  you, someone is using that desktop: don't send keys, launch, deploy or stop
  the instance. Ask the user. An old time doesn't prove it's free: if you can't
  tell, ask.

## If NVDA isn't connected

- In watch or shared mode, `asc start` waits over a minute for the user to answer
  Yes in NVDA: give it a 2-minute timeout.
- A remote NVDA that connected before rejoins within seconds of `asc start`.
- If `asc status` still says `not connected` after that, give the user the details
  it prints, then end your turn. Don't poll: only they can connect it.
- The one exception, for a machine the user gave you to set up: follow
  https://github.com/nibarAhmed/agent-speech-check/blob/main/docs/cli.md#remote-mode.

## Workflow

```
asc start                         # the configured mode
asc status                        # tell the user the panic key now, before any keys
asc mark                          # mark: 40, before each step
asc launch "CMD" --title REGEX    # or act some other way
asc press Tab                     # prints what was said
asc wait --since 40 "(?i)saved"
asc stop                          # when done
```

| To | NVDA | Orca |
|---|---|---|
| Name the window in front | `NVDA+T` | `Orca+NumpadEnter` |
| Say where the focus is | `NVDA+Tab` | `NumpadEnter` |
| Switch browse and focus mode | `NVDA+Space` | `Orca+A` |

- After starting or switching apps, check the active window title.
- Act, then wait with `--expect` or `asc wait --since MARK`, never a sleep. Take
  the mark before the action, so an older announcement can't match.
- Before Enter, Space or `asc type`, confirm focus is on the intended control.
- Silence can be the accessibility bug: check that the action happened before
  blaming the key.
- If a press speaks `unknown` or `window unavailable`, the app doesn't have focus.
