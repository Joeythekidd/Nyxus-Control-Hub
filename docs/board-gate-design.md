# Board sign-in and write gate: design for approval

Status: **proposal, nothing built.** Scope: steps 1 and 2 of the plan (a real
sign-in with a short brief, and a gate on every write). Written 2026-12-19.

The changes described here are to `nyxus-board` (`~/Projects/nyxus-board`) and
to the Claude Code hook configuration. This dashboard only gains two read-only
panels at the end.

## The problem in one paragraph

The board already knows the rules, the locks, who holds which ticket and what
each ticket may write. What is missing is a point every agent must pass
through. Today an agent is *told* the rules at session start and is *checked*
only when it commits. Everything in between runs on the agent choosing to
comply.

## What is true today (checked on this machine)

| Finding | Evidence |
|---|---|
| Agents do not actually receive the 12 rules at session start. | Claude Code caps session-start hook output at 10,000 characters and hands the model a 2,000-character preview plus a file path. `nyx-board boot` prints 45,137 bytes. The preview ends at line 15, inside the alert list. The rules start at line 285 of 297. This session received exactly that truncated preview. |
| 96% of the brief is noise for a worker. | Open alerts 22 KB, open proposals 21 KB. Rules 0.8 KB, locks 0.7 KB. |
| The sign-in hook cannot fail. | It is `nyx-board boot ... 2>/dev/null || true`: if the board is down, the session starts with no brief and no error. |
| It is wired to one project. | The hook hard-codes `--project nyxus-suxyn` whatever folder the session is in. One project is registered. |
| Identity is self-declared. | `agent_id` and `model` are strings the caller passes. The pre-commit hook accepts a Head from the environment variable `NYX_BOARD_AGENT_ID`. Any process can set it. There is no sessions table. |
| Nothing checks an edit, only a commit. | The pre-commit hook enforces locks, ticket scope and protected branches, but only when `git commit` runs. `git commit --no-verify` skips it. In `~/.config/quickshell`, where the shell reads files directly, an edit to a locked file takes effect with no commit at all. |
| Only the Owner path is really authenticated. | Owner actions use the socket's peer credentials, a TTY check and a typed challenge. That mechanism works and is reused below. |
| Hooks can be removed by the agent they police. | Claude Code reloads `~/.claude/settings.json` live. An agent that edits that file can delete its own hooks. No managed settings file exists. |
| Other harnesses are outside all of this. | `gemini`, `agy`, `codex`, `grok` and `opencode` are installed. Claude Code hooks do not apply to them. |

## Design

### 1. Sessions: a real sign-in

**New table `sessions`.** One row per agent session:
id (`S-0001`), harness (`claude-code`), harness session id, harness process
id and start time, project (or none), working folder, role, ticket, started,
last seen, ended.

**New command `nyx-board session start`**, run by the session-start hook. It
reads the hook's JSON from standard input (session id, working folder), and:

1. Resolves the project from the folder: the longest registered path that
   contains it, counting each project's repo, its live repo and its ticket
   worktrees. A folder under no registered project is "unregistered".
2. Creates or refreshes the session row.
3. Prints the brief.

**The brief is capped at 1,800 characters** so that it survives even the
preview limit. It contains, in this order:

- your session id, the project, and the project's tier
- the 12 rule titles, one line each (they total 761 bytes today)
- your role and ticket, and the paths that ticket lets you write
- one line saying writes are gated and what a denial looks like
- counts only for alerts and proposals, and the command for the full detail

The existing 45 KB output stays available as `nyx-board boot --full`.

**Identity comes from the process tree, not from the caller.** The daemon
already reads the peer process of every socket connection for Owner checks.
At sign-in it records the harness process. On later calls it walks from the
calling process up to a recorded harness process and uses that session. An
agent no longer states who it is; the board works it out. Taking a ticket
binds that ticket to the session, and from then on the session *is* that
builder or verifier.

This is a large improvement over a typed name, and it is still not a security
boundary: every agent runs as the same Unix user (see "What this does not
solve").

**If the board is unreachable**, the hook prints a short, explicit notice
("board unreachable: writes inside governed projects will be refused") instead
of nothing.

### 2. The write gate

**A `PreToolUse` hook that runs `nyx-board gate`** before file edits and shell
commands. Two matcher entries: `Edit|Write|MultiEdit|NotebookEdit`, and
`Bash`. Each is set to block if the hook itself fails or times out
(`"onFailure": "block"`, available since Claude Code 2.1.295; this machine
runs 2.1.353), with a 5-second timeout. The gate identifies the session from
the session id in the hook's input.

**Decisions for file edits**, first match wins:

| Target path | Session | Decision |
|---|---|---|
| The enforcement itself: `~/.claude/settings.json`, `~/.nyxus/control/`, the board's own repo, any `.git/hooks` | anyone but Owner | deny |
| Outside every registered project | anyone | allow |
| Inside a registered project | not signed in | deny: "sign in first" |
| Inside a registered project | builder with an active ticket | allow if the path is inside the ticket's worktree, matches its write globs, and passes the locks with the ticket's unlock tokens. Otherwise deny, naming the lock or the scope. |
| Inside a registered project | verifier | deny (verifiers read) |
| Inside a registered project | Head | deny for locked paths without a token; allow otherwise |
| The main checkout's working tree (`~/Nyxus-Suxyn`) | anyone but Owner | deny |

The lock and scope evaluation is the code the pre-commit hook already uses, so
an edit and a commit can never disagree.

**Decisions for shell commands.** A shell command cannot be fully understood
from its text, so this part is deliberately narrow and honest about it. The
gate denies a fixed list when it applies to a governed project: `git commit`,
`push`, `merge`, `rebase`, `reset --hard`, branch and worktree deletion
outside the session's ticket; `--no-verify`; `sudo`, `pkexec`, root
`systemctl`; and `rm` on governed paths. Everything else is allowed. The
commit-time hook remains the backstop for writes made through the shell.

**Every denial names the rule and the next step**, for example: "Denied:
`quickshell/Theme.qml` is under LOCK: FABLE. Your ticket TK-0210 does not
cover it. Propose the change with `board_propose`." A refusal the agent
understands is one it stops retrying.

**Every denial is recorded** as a `GATE_DENY` event with session, path and
reason. Allowed calls are counted, not logged one by one.

**You can never be locked out.** `nyx-board owner gate-off --for 30m`,
Owner TTY only, suspends the gate for a set time and records that it did.

### 3. Any project

`nyx-board project add <path> --tier governed|light|free` registers a repo and
installs its hooks.

| Tier | Sign-in | Locks and protected branches | Tickets required to write |
|---|---|---|---|
| governed | yes | yes | yes |
| light | yes | yes | no |
| free | no | no | no |

Unregistered folders behave as `free`. This is the first decision below.

### 4. Rollout

1. **Observe only.** The gate runs and records what it would have denied but
   denies nothing. One working day.
2. **Enforce on `nyxus-suxyn`.**
3. **Move the hooks into managed settings** (`/etc/claude-code/managed-settings.json`
   with `allowManagedHooksOnly`), so an agent cannot edit them away. That file
   is root-owned, so it arrives as a staged, reversible script for Owner
   approval, per Rule 7.

### 5. What the dashboard gains

Two panels, still read-only, once the board exposes `session list` and the
`GATE_DENY` events: **SESSIONS** (who is signed in, to which project, in which
role, last seen) and **GATE** (the most recent denials). An agent pushing
against the rules becomes visible within five seconds.

## What this does not solve

- **Other harnesses.** Gemini, Codex, Grok and the rest are not touched by
  Claude Code hooks. They are still covered only by commit-time hooks. The
  universal fix is step 4 of the wider plan: a landing repo with a
  server-side hook.
- **A determined agent with a shell.** Running as the same Unix user, an agent
  can still write files through a shell command the gate does not recognise,
  or talk to the daemon directly. Closing that needs a separate user or a
  sandbox (step 5 of the wider plan). This design makes the rules hard to
  break by accident or by convenience, not impossible to break on purpose.
- **Three things to confirm with a test hook before relying on them**, because
  the documentation did not state them outright: that hooks still run in
  `auto` and bypass permission modes; the exact tool names for multi-file and
  notebook edits; and the fields a subagent's hook input carries.

## Size of the work

All in `nyxus-board`: a schema migration for `sessions`; three engine calls
(`session_start`, `gate`, `list_sessions`); peer-process lookup in the daemon,
reusing the Owner code; two CLI commands; the hook installer; tests. Roughly
600 to 800 lines plus tests. Acceptance: each row of the decision table has a
test, a session started with the board down is refused writes in a governed
project, and the brief is under 1,800 characters for every role.

## Decisions for the Owner

1. **Unregistered folders:** free (recommended, so personal projects keep
   working untouched) or refuse writes until registered?
2. **Board down:** refuse writes in governed projects (recommended, with the
   Owner override) or allow them and raise an alert?
3. **Observe-only day first** (recommended) or enforce immediately?
4. **Who builds it:** this is work on the control plane itself. Queue it on
   the board as a flagship task, or have it built directly in the
   `nyxus-board` repo outside the ticket flow?
