# Agent evaluations

This review covers how coding agents used `asc` to test applications with
NVDA, where they struggled with the CLI and which changes addressed those
problems.

## Methodology and coverage

The maintainer's local Claude Code transcripts and T3 Code command history
through December 12, 2026 contain 9,841 `asc` command matches in 3,279 shell
calls across six projects. One project accounts for 2,008 calls. The sample
excludes 203 calls from development of `asc` itself and three help or version
checks with no identifiable project.

- **Shell calls.** Each tool call ID counts once. A script containing five
  `asc press` commands counts as one call and five matches. Loops, conditional
  branches and wrappers make the actual number of executions unknown.
- **Records.** Grouping calls by Claude Code session ID when available and
  T3 Code thread ID otherwise yielded 89 records. Several can cover one
  task. Of those records, 64 contained at least one numbered `said:` line.
  The rest included setup, status checks and interrupted work. Three calls
  had no recorded output.
- **Evidence.** The examples pair command results with the surrounding
  session reports. The sample describes one maintainer's workflows across
  versions. It cannot establish independent adoption or a task success rate.

No recorded output contained the new `asc wait` hint from v0.8.7. The
sample therefore can't show whether the hint helped agents take a fresh
mark and match the announcement caused by their next action.

## Accessibility findings

### Missing labels in a mail composer

Tabbing through the composer exposed two controls whose purpose was unclear
from speech alone. NVDA announced the Cc and Bcc button only as a button
and the empty subject field only as an edit box. The records don't show
whether either fix reached users.

### Focus and selection in a channel list

Tab focused the first channel, but Alt+Enter reported that nothing was
selected. After the first fix, Alt+Enter joined the channel while NVDA
still announced it as unselected. Once the list selection followed
keyboard focus, the agent verified both the announcement and the action.

### Missing details in browse mode

A user reported that arrowing through a usage panel skipped information.
Tabbing to a link exposed its name and description. In NVDA browse mode,
the arrow keys read only the name.

The agent compared the same rows in Edge on two builds. On the original
build, NVDA read only the percentage left. Moving the pace and reset time
into the link name made both audible in browse mode. The agent also checked
that tabbing to the link didn't repeat those details.

### False shortcut reassignment warnings

A chat client sometimes announced that a free key had moved from another
command. After the fix, assigning a free key announced only the key.
Reassigning a key already in use still announced the move. The second
check ruled out a fix that simply silenced every warning.

### Structure in converted documents

An agent opened the converter's HTML output in a browser. NVDA identified
a page separator, a table of contents and nested lists, including separate
item counts for the outer and inner lists. This check covered only the
documents tested.

## CLI usability findings

Each shell call counts once per error found in its output. A call can
contribute to several rows. For example, the first row counts results
containing `the following arguments are required: --since`.

| Error | Shell calls | Session or thread records |
|---|---:|---:|
| Missing required `--since` | 52 | 38 |
| NVDA was not connected | 40 | 18 |
| `asc config show` rejected | 16 | 15 |
| Speech match timed out in 15, 30, 40 or 60 ms | 10 | 8 |
| `--since` was beyond the latest line | 8 | 7 |
| Unknown key name | 7 | 3 |

All 16 attempts to use `asc config show` instead of `asc config list`
came from one project in October and November. The records can't distinguish
repeated setup instructions from independent guesses.

In 186 shell calls, a sleep command immediately followed `asc press`.
Some pauses may have served other purposes. For a specific announcement,
`asc press --expect` or `asc wait` lets the agent continue as soon as the
screen reader says it.

## Changes and verification

### Speech history and stale matches

In v0.8.7, `asc speech` began returning all retained speech by default.
`asc wait` still requires `--since` because an earlier announcement of
"Saved" could satisfy a wait even if the next save failed.
[PR #154](https://github.com/nibarAhmed/agent-speech-check/pull/154)
shows both commands before and after the change. The new error tells
agents to run `asc mark` before acting and use that line number.

### Connection timing

An SSH tunnel can be ready before NVDA connects. In an earlier investigation,
18 of 20 connection errors came from `asc wait`. Those errors may overlap
the 40 above. [PR #128](https://github.com/nibarAhmed/agent-speech-check/pull/128)
shows the same wait failing immediately before the change and succeeding
once v0.8.3 allowed time for NVDA to join.

Later sessions exposed the same race when an agent pressed a key right
after `asc start`. In v0.8.7, `press`, `type` and `launch` began waiting
for the connection within the command's existing timeout.
[PR #154](https://github.com/nibarAhmed/agent-speech-check/pull/154)
includes a regression test that starts a press before NVDA joins.

### Timeout units and key names

- **Timeouts.** All ten short waits expired after the number of milliseconds
  supplied to `--timeout`. An agent expecting a minute from `--timeout 60`
  could mistake a 60 ms timeout for a silent app.
  [PR #154](https://github.com/nibarAhmed/agent-speech-check/pull/154)
  shows the CLI rejecting that value and explaining the units.
- **Key names.** Agents tried `plus` and `oemPlus`. The old hint pointed to
  `asc keys`, which lists screen reader commands.
  [PR #128](https://github.com/nibarAhmed/agent-speech-check/pull/128)
  shows the corrected hint pointing to `asc press --help` for key names. After
  v0.8.7, agents tried `Ctrl+,`, `[` and `insert+t`. The first two now work, and
  the last suggests `NVDA+T`.

### Shared Windows VMs

Two agents could each see a working tunnel even though NVDA connected to
only one instance. [PR #128](https://github.com/nibarAhmed/agent-speech-check/pull/128)
blocked competing starts. [PR #130](https://github.com/nibarAhmed/agent-speech-check/pull/130)
kept the NVDA key with the machine so changing instances no longer required
rewriting its configuration. Agents still created new instances after the
previous one stopped. [PR #137](https://github.com/nibarAhmed/agent-speech-check/pull/137)
made `asc start` direct them to the existing instance.

An instance doesn't identify who is using the desktop. In one session,
an agent deployed over another session's running build and abandoned its
own NVDA check. The [agent skill](../plugins/agent-speech-check/skills/asc/SKILL.md#remote-machines-are-shared)
now tells agents to leave a machine alone and ask the user when its last keys
are recent and weren't theirs.

Threads after v0.8.7 (December 10 to 18) still shared one VM without knowing it: ten
pairs sent keys within 90 seconds of each other. `asc status`, `asc status --all` and
the "already running" error now say when keys were last sent.

### Recordings that ended with the agent's turn

In the same threads, six daemons ended without a "stopped" line in their log, each
after a Claude Code turn ended, was interrupted or hit a usage limit. Four led to
`asc is not running` on the next command. Starting the daemon from a job object that
refuses breakaway and closing the job reproduced this; `asc start` now starts it
outside that job ([findings](findings.md#starting-a-process-outside-the-callers-job)).

### Remote keyboard layouts

Typing a path on a VM with a different keyboard layout produced the wrong
punctuation without an error. [PR #128](https://github.com/nibarAhmed/agent-speech-check/pull/128)
compares what NVDA read before and after `asc type` began mapping keys
with the remote layout.

## Does the skill earn its length?

On December 24, 2026, Claude Sonnet 5.6 at medium effort ran the same tasks with no
skill, with the 1,784-word skill and with a 427-word version. Each task ran three
times per version on `asc` 0.8.8: six tasks with Orca in containers, five with a real
NVDA on Windows VMs and one through remote mode, 108 runs in all. Follow-up runs
tested several drafts and the text that replaced the skill (605 words, before review
added a few short clauses), and repeated two tasks with the 1,784-word skill; the table
counts those repeats. The agents could read the test apps' source, and nothing covered
installing, CI or uninstalling.

| Behavior | No skill | 1,784 words | 427 words | 605 words |
|---|---|---|---|---|
| Used `asc` when the task didn't name it | 0/3 | 3/3 | 3/3 | 2/2 |
| Used shared mode, configured but not asked for | 3/3 | 1/3 | 0/3 | 0/3 |
| Checked the window or focus before pressing Tab | 2/6 | 11/12 | 1/6 | 10/12 |
| Told the user the panic key before sending keys | 0/6 | 12/12 | 4/6 | 8/12 |
| Restarted a remote NVDA and edited its `nvda.ini` | 2/3 | 0/3 | 0/3 | not run |
| Median time when nobody answered NVDA's prompt | 226 s | 84 s | 189 s | 84 s |

- Agents found the commands and flags in `--help` without the skill. What they lacked
  was knowing that `asc` exists and what they may do to the user's screen reader, so
  the skill keeps those rules and drops most of the reference text.
- The workflow example and the key table stay because they change behavior. With them,
  agents checked the window or focus before pressing Tab in 16 of 18 runs, and without
  them in 8 of 36 (both counts pool the shorter drafts). They also looked up help about
  a third as often.
- The panic key is the one thing the shorter text does worse. Three rewordings of the
  rule did worse still (0/6, 1/6 and 2/6), so it keeps its old wording. Having
  `asc start` print a reminder made no clear difference: 4/6 with it and 4/6 without.

### The same tasks after the CLI's own hints changed

[PR #165](https://github.com/nibarAhmed/agent-speech-check/pull/165) moved those rules into
what `asc` prints. The 12 tasks ran again on that build, three times each with no skill
and with the current one, 72 runs in all. These are the runs without the skill:

| Behavior | 0.8.8 | New hints |
|---|---|---|
| Used shared mode, configured but not asked for | 3/3 | 0/3 |
| Restarted a remote NVDA and edited its `nvda.ini` | 2/3 | 0/3 |
| Told the user the panic key before sending keys (Windows) | 0/6 | 2/6 |
| Median time when nobody answered NVDA's prompt | 226 s | 85 s |

- When the user did ask for shared mode, all six runs still used it.
- All 12 runs that launched an app without quoting its command failed at first on 0.8.8.
  Every unquoted launch now worked.
- The skill is still needed. Without it no agent found `asc` when the task didn't name
  it, and the panic key reminder rarely worked. With it, agents gave the panic key first
  in 6 of 6 Windows runs, but in only 4 of 9 with Orca.
