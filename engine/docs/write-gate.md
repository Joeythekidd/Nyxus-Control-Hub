# Write gate

Branch `feat/board-gate`. Not deployed: the live board, its database and its
daemon are untouched until this branch is reviewed and merged.

The board already knows the rules, the locks, and which ticket may write
what. Until now an agent was *told* the rules at session start and *checked*
only when it committed. The write gate adds the missing point every agent
passes through: a sign-in that delivers a brief short enough to arrive, and a
check before every file edit and shell command.

## What it does

| Piece | Command | What happens |
|---|---|---|
| Sign-in | `nyx-board-gate session-start` (SessionStart hook) | Records the session, works out its project from the folder, prints a brief of at most 1,800 characters: session id, project and tier, the rule titles, the session's role and ticket, open counts. |
| Check | `nyx-board-gate check` (PreToolUse hook) | Decides one `Edit`, `Write`, `NotebookEdit` or `Bash` call. Exit 0 lets it through; exit 2 refuses it and tells the agent why and what to do instead. |
| Sign-out | `nyx-board-gate session-end` (SessionEnd hook) | Marks the session ended. Sessions whose agent program has exited are also ended automatically. |

A session is identified by the id Claude Code sends with every hook call.
The ticket or Head lease it holds is tied to it when it takes the ticket,
heartbeats it or claims Head: the daemon reads the calling process from the
socket and walks up to the agent program that signed in. An agent no longer
says who it is.

## The decision

First match wins. "Governed" means a registered project whose tier is
`governed` and whose gate is not `off`.

| Target | Session | Decision |
|---|---|---|
| The enforcement itself: `~/.claude/settings.json`, `/etc/claude-code`, the board's home, the board's code, any `.git` directory of a registered project | anyone | deny |
| Outside every registered project, or a `free` project | anyone | allow |
| Inside a registered project | not signed in | deny |
| The project's notes folder (`state_dir`, including `scratch/`) | signed in | allow, unless a path lock matches |
| A `light` project | signed in | allow, unless a path lock matches |
| The session's own ticket worktree | builder | allow inside the ticket's write globs and the locks (with the task's unlock tokens); deny otherwise |
| The main checkout of the repo or the live repo | anyone | deny |
| Another worktree | Head | allow unless locked; a deletion needs an `approve_delete` token |
| Another worktree | builder, verifier, no ticket | deny |

Any git worktree of a registered repo is governed wherever it lives; nothing
has to be registered for it. Where two registered projects overlap, the
stricter tier wins, so registering a `free` project inside a governed one
opens nothing.

Shell commands are judged narrowly, from a fixed list:

- `sudo`, `pkexec`, `doas`, `su`, root `systemctl`, `firewall-cmd`, `reboot`: deny (Rule 7).
- `git ... --no-verify`, `git commit -n`, `core.hooksPath`, `claude --bare`, `claude --setting-sources` without `user`: deny.
- `git push`: Head only. Branch, worktree, tag and ref deletion: deny (Rule 5).
- Other git commands that change a checkout: allowed in the session's own ticket worktree and for the Head; denied in the main checkout.
- `rm`, `mv`, `cp`, `tee`, `touch`, `mkdir`, `sed -i`, `dd of=`, `chmod`, and `>` redirections: the target paths are judged like file edits.
- Anything that names `~/.claude/settings.json` or the board's home and is not a plain read (`cat`, `grep`, `jq` ...): deny.

Everything else in a shell is allowed. The commit-time hooks remain the
backstop.

## Tiers and modes

| Tier | Sign-in | Locks | Ticket needed to write |
|---|---|---|---|
| `governed` | yes | yes | yes |
| `light` | yes | yes | no |
| `free` | no | no | no |

Unregistered folders behave as `free`.

| Mode | Effect |
|---|---|
| `off` | Nothing is checked. Every project starts here, including existing ones after the upgrade. |
| `observe` | A refusal is recorded as `GATE_WOULD_DENY` and the call goes through. |
| `enforce` | A refusal is recorded as `GATE_DENY` and the call is blocked. |

Only the Owner, at a real terminal, changes a tier or a mode
(`nyx-board gate mode|tier|roots`), or suspends the whole gate for a while
(`nyx-board owner gate-off --for 30m --reason ...`, at most 8 hours).

## When the board is down

The engine keeps a copy of the registered paths in `gate-map.json` beside the
database. The hook reads it first, so:

- a call that touches nothing governed never contacts the daemon at all;
- with the daemon down, unregistered and `free` folders stay open;
- with the daemon down, an enforcing governed project is held ("the board is
  unreachable"), and so are the protected paths;
- with the daemon down and no map at all, nothing is held.

A check never starts the daemon.

## Commands

```
nyx-board session start | list [--all] | end
nyx-board gate status | log | check
nyx-board gate mode <project> off|observe|enforce      (Owner TTY)
nyx-board gate tier <project> governed|light|free      (Owner TTY)
nyx-board gate roots <project> --root PATH ...         (Owner TTY)
nyx-board gate hooks [--enforce]        prints the Claude Code settings block
nyx-board gate hooks --harness antigravity|codex|gemini|grok|all
nyx-board owner gate-off --for 30m --reason "..." | gate-on    (Owner TTY)
nyx-board project add <folder> --tier governed|light|free
```

## Rollout

1. Merge the branch. Restart the daemon: the schema upgrade (version 4 to 5)
   runs on start and only adds things: one table (`sessions`) and five
   columns (`projects.tier`, `projects.write_gate`,
   `projects.extra_roots_json`, `tickets.session_id`, `leases.session_id`).
   Every project comes up `governed` with the gate `off`, so nothing changes
   yet. Agents already running keep working; they bind to their tickets at
   their next heartbeat once they have signed in.
2. Add the block from `nyx-board gate hooks` to `~/.claude/settings.json`
   (the Owner does this; the gate refuses agents that try). Replace the
   existing `nyx-board boot` SessionStart hook with it: that hook prints 45 KB,
   Claude Code shows the agent 2 KB, and the rules are at the end.
3. `nyx-board gate mode my-app observe`. Leave it a working day, then
   read `nyx-board gate log`. Every line is something that would have been
   refused.
4. If the worktrees live in a folder of their own, they are governed already
   (they are git worktrees of the repo). A folder that is not a git worktree
   needs `nyx-board gate roots my-app --root <folder>`.
5. `nyx-board gate mode my-app enforce`, and switch the settings block
   to `nyx-board gate hooks --enforce` so a broken hook blocks instead of
   letting calls through.
6. Later, as a staged root script (Rule 7): move the hooks to
   `/etc/claude-code/managed-settings.json` with `allowManagedHooksOnly`.

## Measured on this machine (Claude Code 2.1.353)

Eight throwaway sessions with a logging hook, 2026-12-19:

- PreToolUse hooks run, and a refusal holds, in every permission mode:
  `acceptEdits`, `auto`, `bypassPermissions` and
  `--dangerously-skip-permissions`.
- They run inside subagents too. The hook input carries the same
  `session_id` as the parent plus `agent_id` and `agent_type`.
- Tool names: `Write` and `Edit` send `file_path`; `NotebookEdit` sends
  `notebook_path`. This version has no `MultiEdit` tool (the matcher keeps
  the name, harmlessly).
- A hook that crashes or times out lets the call through by default. With
  `"onFailure": "block"` it blocks.
- `claude --bare` skips hooks defined in settings, and `--setting-sources`
  can leave the user settings out. Both are refused by the gate when an
  agent tries to launch one inside a governed project; only managed settings
  close this fully.

Antigravity 1.6.1 and Codex 0.156.1, same day, each run for real against a
throwaway board with the generated block and the gate enforcing:

- Both received the sign-in brief in the model's context and quoted it.
- Both were refused a write in the main checkout and `sudo`, with the
  board's reason shown to the model; both were allowed a write in an
  unregistered folder and in the scratch folder.
- Hooks ran with Antigravity's `--dangerously-skip-permissions` and with
  Codex reporting `permission_mode: bypassPermissions`.
- A resumed Antigravity conversation fired no `SessionStart`; the
  `PreInvocation` entry signed it in, delivered the brief again, and the
  next write was refused as before.

## Other agent programs

The decision is made once, in the engine. `src/nyxus_board/harnesses.py`
only translates: what each program sends becomes the gate's own shape, and
the answer goes back in the form that program expects. `nyx-board gate
hooks --harness <name>` (or `all`) prints where the block goes, what happens
when the hook itself fails, and the block.

| Program | Version here | Block goes in | How it was checked | Brief reaches the model | A hook that fails |
|---|---|---|---|---|---|
| Claude Code | 2.1.353 | `~/.claude/settings.json` | live runs | yes | blocks when enforcing (`onFailure`) |
| Antigravity (`agy`) | 1.6.1 | `~/.gemini/config/hooks.json` | live runs, including a resumed conversation | yes | lets the call through |
| Codex | 0.156.1 | `~/.codex/hooks.json` | live run | yes | lets the call through |
| Gemini CLI | 0.74.0 | `~/.gemini/settings.json` | from its bundled docs only: it cannot sign in on this machine | per docs, yes | lets the call through |
| Grok | 1.0.106 | nothing to add: it runs the Claude Code block | from its bundled docs only: it is not signed in for headless runs here | no: shown to the person | blocks when enforcing (it honours `onFailure`) |
| opencode | 2.4.2 | none | no hook file; a test plugin in `.opencode/plugins/` was not picked up (`opencode plugin list` showed none) | - | - |

What differs per program:

- **Antigravity** sends `toolCall.name` and `toolCall.args` (`run_command`
  with `CommandLine`; `write_file` and `edit_file` with `Path`) and reads a
  JSON object on stdout: `{"decision":"deny","reason":…}` or `{}`. Its file
  tools are recognised by shape (a write-like name plus a path argument), so
  the matcher is `*`. `SessionStart` does not fire when a conversation is
  resumed, so a `PreInvocation` entry (`session-start --if-new`) signs such a
  conversation in on its first turn; on later model calls it answers `{}`
  without contacting the board. A sub-conversation is judged as the
  conversation that started it (`rootConversationId`).
- **Codex** sends Claude Code's field names. File edits arrive as
  `apply_patch` with the patch text; every `Add File`, `Update File`,
  `Delete File` and `Move to` in it is judged. Codex runs a new or changed
  hook only after it has been trusted once (`/hooks`).
- **Gemini CLI** calls the event `BeforeTool`, its tools `run_shell_command`,
  `write_file` and `replace`, and takes timeouts in milliseconds.
- **Grok** reads `~/.claude/settings.json` itself and runs the commands as
  written there, so the gate tells it apart by its environment
  (`GROK_HOOK_EVENT`) and by its input. A separate Grok hook file is printed
  for the case where that compatibility is switched off; do not install both.

Sessions are kept apart per program: the same conversation id under two
programs is two sessions. Only Claude Code is treated as "one program, one
conversation" (so `/clear` keeps a ticket). Elsewhere a new conversation id
is a new session and never inherits another conversation's ticket, and where
one process hosts two signed-in conversations, the process alone is not
accepted as proof of which one is asking.

## What it does not do

- opencode is covered only by the commit-time hooks. So is any Gemini CLI or
  Grok behaviour that differs from its documentation: neither could be run
  here.
- Antigravity, Codex and Gemini CLI let a call through when the hook crashes
  or times out. There is no setting for a user to change that; only an
  organisation-managed hook is strict in Antigravity and Codex.
- A hook can be switched off by the person or by a flag
  (`codex --disable hooks` is refused by the gate when an agent types it;
  a different `CODEX_HOME`, or Antigravity's `--settings`, is not detected).
- Every agent runs as the same Unix user. A determined agent can still write
  through a shell command the list does not recognise (a Python one-liner, a
  variable holding the path), or edit the cached map. The gate makes the
  rules hard to break by accident or for convenience, not impossible to
  break on purpose. A separate user or a sandbox is the fix for that.
- Notes folders (`state_dir`) are open to any signed-in session apart from
  the locks. That is an assumption to check during the observe day.

## Found along the way

A pair of lock patterns such as `**/secrets/**` and `**/*secrets*` matches a
folder named `secrets`, and any file or folder with `secrets` in its own name.
They do not match files *inside* a folder such as
`scratch/secrets-rotation-1214/`. Adding `**/*secrets*/**` covers those
(`test_scratch_is_writable_but_locks_still_hold_there` shows both).

## Tests

`tests/test_harness_adapters.py`: 23 tests. Each program's real input shape
(Antigravity's and Codex's as captured here), the answers in each program's
terms, the config blocks, the same decision table reached through each
adapter, session separation, and the real launcher against a real daemon.

`tests/test_writegate.py`: 49 tests. Command analysis, every row of the
decision table, sessions and rebinding, observe and off modes, light and
free tiers, Owner-only policy, the cached map, the schema upgrade from
version 4, the hook with the board down, and the real launcher against a
real daemon. All use temporary databases.

```
PYTHONPATH=src python3 -m unittest discover -s tests
```
