---
name: asc
description: Check what a screen reader (NVDA on Windows, Orca on Linux) actually says, or drive an app with its keys, using asc (Agent Speech Check). Use when verifying screen reader output, live regions, focus order, labels, or keyboard navigation in a Windows, Linux or web app.
---

# asc: hear what the screen reader says

`asc` records every utterance of the screen reader, NVDA on Windows or Orca on
Linux, as numbered lines. `asc --help` and `asc <command> --help` are short and
exact; trust them over this file.

If `asc` isn't installed, install it from
https://github.com/nibarAhmed/agent-speech-check/releases/latest:

- Windows: download `agent-speech-check-VERSION.msi` and `SHA256SUMS`, check that
  the MSI's SHA-256 matches its line there, then run `msiexec /i FILE /qn` (a
  per-user install, no admin needed).
- Linux: `curl -fsSL https://github.com/nibarAhmed/agent-speech-check/releases/latest/download/install.sh | sh`

## Mode

`asc start` uses the configured mode (`asc config list` shows it; remote unless
set). Never switch modes on your own, even when the configured one isn't set
up yet: set it up (remote: the steps under Rules). Only if the configured mode
can't do the task, stop and ask the user to switch to the mode this table
suggests:

| Need | Mode |
|---|---|
| Press keys on another machine, like a VM, over ssh | `remote` with `os windows` (NVDA, the user starts and connects it; `launch` is refused) or `os linux` (Orca) |
| Hear the user's own screen reader while you act some other way (browser tools, tests, the user) | `watch` (never sends keys) |
| Press keys yourself, and no NVDA runs on this machine | `desktop` (needs `asc get-nvda` once) |
| Press keys yourself on Linux | `desktop` (its own Orca on a hidden display) |
| Press keys in the user's real session | `shared`, only when the user explicitly asks in this conversation; only then add `--i-understand` |

On Linux only desktop, watch and remote mode exist.

## Rules

- Never run a screen reader binary or installer on the host yourself: a second
  one replaces the user's screen reader. `asc get-nvda` and `asc start` are safe.
- Never stop the user's screen reader.
- Change one setting with `asc config set NAME VALUE [--mode M]`, and tell the
  user what you changed. `asc config --help` lists every setting.
- Never run `asc uninstall` unless the user explicitly asks to uninstall `asc`.
- If `asc start` prints a note that the `asc` skill was updated, tell the user
  so they can update their installed copy.
- Shared and Windows desktop mode send keys to the user's desktop. Tell the user the
  panic key from `asc status` before you send any.
- If the user names their own portable NVDA, set it for desktop mode
  (`asc config set nvda_dir DIR --mode desktop`); then `asc get-nvda` isn't needed.
- Remote mode: run `asc status --all` first: if an instance already lists the
  machine, use that one. A machine belongs to one instance, shared by every agent.
  Before deploying, sending keys or stopping the instance, check active tasks
  for other agents using that desktop. `last keys:` in `asc status` says how long
  ago any agent sent keys: a recent time that wasn't you means someone is using it,
  though an old one doesn't prove it's free. Coordinate with the other agent if
  the desktop is busy.
  If you can't tell whether it's free, ask the user before proceeding.
- Create a remote instance only if `asc status --all` doesn't list the machine.
  Configuring a named instance leaves the user's defaults alone, so you don't
  need to ask before configuring it. If you don't know which machine to use,
  ask the user for its ssh destination. Name it after the machine and pass
  `--instance NAME` (or set `ASC_INSTANCE=NAME`) on every command, including
  `asc stop`:
  1. `asc config set ssh USER@HOST --mode remote --instance NAME` and
     `asc config set os windows --mode remote --instance NAME` (`linux` for Orca).
  2. `asc start --instance NAME`. Because `ssh` runs non-interactively (no
     password prompts), if it fails with an SSH setup error, ask the user to run
     `ssh USER@HOST` once to confirm host trust and key login. If the machine is
     another instance's, use the instance `asc start` names once the desktop
     is free. For other errors, follow the printed hint and retry.
  3. With NVDA, tell the user what `asc status --instance NAME` prints so the
     remote NVDA can connect through the tunnel.

## Workflow

```
asc start                         # the configured mode
asc mark                          # mark: 40, before each step
...act (click, navigate, run the test)...
asc wait --since 40 "(?i)saved"
asc speech --since 40             # everything after the mark
asc stop                          # when done
```

- For `--since`, pass this step's mark, the last line number printed by the
  previous command, or N from `(nothing said after N)`. Line numbers reset on
  each `asc start`.
- If `asc start` says `asc` already runs and you didn't start it, another session
  may own it. `last keys:` in the error helps show whether it's busy. In the right
  mode, use it once the desktop is free. In the wrong mode, wait, and ask the user
  before stopping it.
- If a press's speech appears only in the next command's output, raise
  `settle_ms`; if a slow app times out, raise `timeout_ms` or
  `launch_timeout_ms` (`asc config set`).

## Pressing keys

`NVDA+` and `Orca+` name the same modifier, the screen reader's own. Common
commands (Orca's desktop layout, the one asc's own Orca uses):

| To | NVDA | Orca |
|---|---|---|
| Name the window in front | `NVDA+T` | `Orca+NumpadEnter` |
| Say where the focus is | `NVDA+Tab` | `NumpadEnter` |
| Switch browse and focus mode | `NVDA+Space` | `Orca+A` |
| Say the time | `NVDA+F12` | `Orca+T` |

`asc keys WORDS` searches the screen reader's own key reference, as in
`asc keys browse mode`; add `--layout laptop` for a laptop layout. Pass the
same `--mode` and `--instance` as `asc start`; in remote mode it reads the other
machine's.

- Before sending an activating key (Enter, Space, or `type`), confirm focus is
  on the intended control. Use `--expect` when you expect that press to match
  (for example, `asc press Tab --expect "(?i)send"` or asserting an action's
  result): `--expect` waits up to `--timeout` (default 5 s) before failing.
  Wait for speech with `--expect` or `asc wait`, never a sleep. Timeouts are in
  ms.
- When stepping through controls with `Tab` or arrow keys to find one, call
  `asc press Tab` without `--expect` (it returns after `settle_ms`) and inspect
  its output rather than discarding it or burning 5 s per miss. If a search
  loop hits its limit without matching, stop and inspect focus before pressing
  anything else.
- After starting or switching apps, check the active window title.
- If a press speaks `unknown` or `window unavailable`, or a screen reader
  shortcut triggers an app action instead, the app does not have focus (it is
  not a timing issue). Bring the app to the front, then retry with `--expect`.
- Silence after an action may itself be an accessibility bug: verify the action
  actually happened before blaming the key.
- `asc status` shows `browse/focus`, the mode the screen reader last switched to.

## Watch and shared mode with NVDA

- Give `asc start` a command timeout of at least 2 minutes: it waits up to 10 s
  for NVDA to reconnect on its own and up to 60 s for the user to approve the
  invite link.
- When it prints `sent NVDA a link`, tell the user to answer Yes in NVDA (and
  trust the certificate on the first connection).
- If it finishes with `nvda: not connected`, ask the user to connect manually in
  NVDA (Tools > Remote Access > Connect > Allow this computer to be controlled)
  using the host and key from `asc status`, then re-check `asc status`.
- Once connected, NVDA reconnects automatically across `watch` and `shared` mode
  (they share the same key) until NVDA restarts.
- Watch mode records everything NVDA says, including typed text, so run
  `asc stop` as soon as you finish.

## Apps

- If `asc launch` times out but lists a title under `New windows:`, the app
  started in the background. In watch mode, ask the user to switch to it.
- Remote mode with NVDA: on the remote machine, the user must enable Remote
  Access in NVDA settings and connect using the details from `asc status`. For a
  VM you manage yourself, save `asc status --nvda-ini` as UTF-8 `nvda.ini` in
  NVDA's config folder while NVDA is closed so it connects automatically at
  startup (avoid `>` in Windows PowerShell 5.1, which writes UTF-16). The key
  belongs to the machine, not the instance, so do this once per machine, and again
  only if NVDA never connects and its `nvda.ini` has another key or port. If NVDA
  isn't running there at all, don't rewrite `nvda.ini`: NVDA's "Start NVDA after
  I sign in" setting (General settings, kept in the registry, not `nvda.ini`)
  keeps it running; ask the user to turn it on (the `reg add` for it is in
  https://github.com/nibarAhmed/agent-speech-check/blob/main/docs/cli.md#remote-mode),
  or to start NVDA once. Start the
  app on the VM or ask the user to, then run `asc wait`, which also waits for
  NVDA to connect.

## Orca

- Desktop mode starts its own Orca on a hidden display, so its keys never reach
  anyone's desktop. Use `asc launch CMD` to start an app on that display.
- Requires Orca 51 or later (`orca --version`), plus Xvfb, openbox, xdotool,
  dbus-daemon, gdbus, and python3. If `asc start` fails naming a missing tool
  or old Orca, ask the user to install or upgrade it.
- To hear the user's own Orca, use watch mode. If `asc start --mode watch` fails
  because Orca lacks `asc`'s recording secret, ask the user to run
  `asc start --mode watch` in a terminal once (or the restart command if `asc`
  printed one), then continue. Never restart Orca yourself, and never set
  `restart_orca` to `always` unless the user explicitly asks: it restarts the
  screen reader they rely on.

## CI

When setting up `asc` in CI for a user, use the setup action (`nibarAhmed/agent-speech-check@vX.Y.Z`) and follow https://github.com/nibarAhmed/agent-speech-check/blob/main/docs/ci.md.

## Exit codes

| Code | Meaning | Next step |
|---|---|---|
| 1 | `wait`, `--expect` or `launch` didn't match | read what the screen reader did say |
| 2 | usage or configuration | fix the arguments or setting |
| 3 | operational failure | read the error and hint (start, retry, or ask the user for setup) |
| 4 | bug in asc | report it; the message says where the log is |
