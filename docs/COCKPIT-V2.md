# Nyxus Control Board v2 — the Cockpit

The user guide to the Cockpit, its phone companion and their settings. Paths
like `bin/nyxus-board-32` are inside a checkout of this repository; after an
install the same commands are in `~/.local/bin`.

**What guards what.** Installing turns nothing on by itself. The write gate
starts at `off` for every project and refuses nothing before you set it to
`enforce`; git hooks are installed only by `nyx-hub-init --git-hooks`. An
agent started without the jail runs as the same user as you: the gate and the
Owner check stop mistakes and shortcuts there, and the jail (section 4) is
what keeps an agent away from the rest of the machine.
[write-gate.md](../engine/docs/write-gate.md) lists what the gate checks.

**New here?** `./install.sh` from the repository root installs everything in
about a minute with no sudo and no network: the `nyx-board` control-plane
engine (bundled under `engine/`), this Cockpit, Nyxus Pocket and
`nyx-hub-init`. See [section 0](#0-install-in-60-seconds).

Contents

0. [Install in 60 seconds](#0-install-in-60-seconds)
1. [Test-drive it](#1-test-drive-it)
2. [What is on the screen](#2-what-is-on-the-screen)
3. [Keys and mouse](#3-keys-and-mouse)
4. [Projects, the vault and the jail](#4-projects-the-vault-and-the-jail)
5. [Agents: launch, jump, attach, resume](#5-agents-launch-jump-attach-resume)
6. [Messages and Owner actions](#6-messages-and-owner-actions)
7. [Alerts, the watchdog and waking agents](#7-alerts-the-watchdog-and-waking-agents)
8. [Stage Queue (the Queue Deck)](#8-stage-queue-the-queue-deck)
9. [The Queue Deck engine](#9-the-queue-deck-engine)
10. [Usage, budgets and live context](#10-usage-budgets-and-live-context)
11. [Network and machine panel](#11-network-and-machine-panel)
12. [Phone notifications (off by default)](#12-phone-notifications-off-by-default)
13. [Nyxus Pocket, the phone companion](#13-nyxus-pocket-the-phone-companion)
14. [Mission Progress and the ambient view](#14-mission-progress-and-the-ambient-view)
15. [Settings files](#15-settings-files)
16. [Cutover in three steps](#16-cutover-in-three-steps)
17. [What was added beyond the spec](#17-what-was-added-beyond-the-spec)
18. [Tests](#18-tests)
19. [Not verified, and known limits](#19-not-verified-and-known-limits)

---

## 0. Install in 60 seconds

```
git clone https://github.com/Joeythekidd/Nyxus-Control-Hub
cd Nyxus-Control-Hub
./install.sh                              # ~/.local/share/nyxus-control-hub + ~/.local/bin
cd /path/to/your/repo && nyx-hub-init     # register the repo on your local board
nyxus-board-32 --here                    # the Cockpit: run inside the repo, it opens that project
```

Needs Python 3.11+ and git; nothing else is downloaded. What lands where:

| Path | What |
|---|---|
| `~/.local/share/nyxus-control-hub/` | a copy of `engine/`, `bin/`, `nyxus_board32/`, `scripts/`, `share/`, `examples/` |
| `~/.local/bin/` | links: `nyx-board`, `nyx-board-mcp`, `nyx-board-wait`, `nyx-board-daemon`, `nyx-board-gate`, `nyx-board-ui`, `nyx-board-ui-toggle`, `nyxus-board-32`, `nyxus-statusline`, `nyxus-pocket`, `nyx-hub-init` |
| `~/.nyxus/control/` | the board itself (`board.db`, socket), created on first use; `NYX_BOARD_HOME` (or `NYXUS_BOARD_HOME`) moves it |

| `install.sh` option | Does |
|---|---|
| `--prefix DIR` / `--bin-dir DIR` | install somewhere else (default `~/.local`, `<prefix>/bin`) |
| `--link` | developer mode: link the commands to this checkout instead of copying |
| `--with-tui` | a venv with Textual for `nyx-board ui` (the only option that downloads) |
| `--dry-run` | print the plan, change nothing |
| `--check` | what is installed, whether the board answers, next steps |
| `--uninstall` | remove exactly the links and folder it created; `~/.nyxus` and your settings stay |
| `--force` | a command name already taken by something else is moved aside as `NAME.bak-<time>` (never deleted); without it the installer stops and changes nothing |

`nyx-hub-init` (run inside any git repo, or `--repo PATH --project SLUG`)
registers the repo with `nyx-board project add`, with the starter path locks
(`secrets/**`, `security/**`, `infra/**`, `protected/**`, `.env` and key
files, plus your own `~/.config/nyxus-board/locked-paths.list`; see
`nyx-board locks defaults`). It then prints the write-gate hook block for your
agent program (`--harness claude-code|antigravity|codex|gemini|grok|all`), the
MCP server entry, and the three commands to start. It edits no settings file,
and it does not install the board's git hooks unless you pass `--git-hooks`
(they refuse direct commits on the ship branch, so work flows through
tickets). `--dry-run` registers nothing; running it twice is safe.

Owner-only actions (unlock tokens, lane pause, gate mode) are confirmed with
a one-time code typed on a real terminal, on Linux and macOS. The daemon
verifies it through the kernel's peer credentials (`SO_PEERCRED` on Linux,
`LOCAL_PEERCRED` + `LOCAL_PEERPID` on macOS) and checks that the caller's
stdin and stdout are a terminal (`/proc` on Linux, `ps` + `lsof` on macOS).

## 1. Test-drive it

```
bin/nyxus-board-32 --here
```

This runs it from the checkout, in the terminal you type it in, next to an
installed one if you have that, and changes nothing on disk except its own small state files (listed in
[section 15](#15-settings-files)). `Q` quits and puts the terminal back
exactly as it was.

- It needs a terminal of at least **110 × 34** cells. Smaller, it says so
  and waits for you to enlarge the window.
- It reads the live board through `nyx-board --json` queries, the same way
  v1 does. It never opens `board.db`.
- Anything that changes the board (a message, releasing a held task, a
  token) goes through the real `nyx-board owner ...` command, and **you**
  type the one-time code the board prints. The cockpit cannot type it.
- Which project it opens: `--project ID` if given, else
  `NYXUS_BOARD_PROJECT`, else the project this folder belongs to (the repo,
  or the main checkout of a worktree), else the project with an active Head
  or the latest activity. On an empty board it shows how to register a repo
  and switches to the first project as soon as one exists.
  `--which-project` prints the choice and the reason. `--view ambient` opens
  on the v1 showcase with the ASCII hero.

## 2. What is on the screen

Three columns. Every panel stretches to fill its share of the height, so
nothing sits crammed at the top with a blank slab under it; a taller
terminal shows more (taller graphs, more history, more detail per row).

| Column | Panels |
|---|---|
| Left | **PROJECTS** (your vault, sized to its list) and **SYSTEM** (network, CPU, memory, disk, GPU) |
| Middle | **AGENTS & LANES** and the **MESSAGE BOARD** with its tabs and composer |
| Right | **HEAD** (lease clock), **PIPELINE**, **NEEDS OWNER**, **USAGE**, **ALERTS & ACTIVITY** |

The top line is the health strip: `net` (online state), `daemon`, the
verification gate, vault free space, GitHub sign-in, and whether this copy
is the one sending alerts. When anything waits on you, a highlighted
**NEEDS OWNER** strip appears under it; click an item to open it.

On a narrow terminal the strip sheds chips from the least important
upward; the network word is the last to go.

## 3. Keys and mouse

Everything clickable also has a key. `?` shows this list on the board.

| Where | Key | Mouse | Does |
|---|---|---|---|
| Projects | `P` | | show / hide the sidebar (pinned open when the terminal is wide) |
| | `↑ ↓ Enter` | click | open a project: every panel follows it |
| | `Ctrl-N` | `[+ New Project]` | new project in the vault |
| | `*` | | pin / unpin |
| | `S` | | sandbox: jail ↔ host (asks first) |
| | `G` | | git and GitHub quick peek (read-only) |
| | `O` | | the v1 project library |
| Agents | `L` | `[+ Launch Agent]` | launch drawer |
| | | click a row | open that agent's console tab |
| | `J` | double-click, `[Jump]` | focus its window |
| | `J` | `[Attach]` | open a new window onto an agent running without one |
| | `N` | `[Nudge]` | wake it and offer a check-in message |
| | `R` | `[Resume]` | resume / respawn a stopped agent |
| Launch drawer | `2` | | Claude second account |
| | `T` | | survive logout (tmux) on / off |
| | `R` | | resume the last session instead of starting fresh |
| Messages | `Tab` `Shift-Tab` `1`–`9` | click a tab | switch tab |
| | `M` or `Enter` | click the input line | write as Owner |
| | in the composer | | `Tab` who, `Shift-Tab` channel, `Enter` send, `Esc` cancel |
| | `PgUp` `PgDn` `Home` `End` | wheel | scroll |
| | | click a message | expand / collapse |
| Owner | `→` to NEEDS OWNER, `Enter` | click an item | release a held task, inspect a root script, mint a token |
| | `T` | `[T Mint unlock token]` | mint an unlock token |
| Board | `D` | `[Stage Queue]`, the PIPELINE panel | the five-column pipeline |
| | `U` | `[Usage]`, the USAGE panel | usage drawer with billing links |
| | `Ctrl-K` or `/` | | command palette |
| | `V` | | ambient showcase view |
| | `r` | | refresh now |
| | `?` | | help |
| | `Q` | | quit |

Pasting text never sends anything: a paste only ever lands in the composer
as text, and you still press Enter.

## 4. Projects, the vault and the jail

The sidebar lists the folders directly inside `~/Projects`, plus board
projects that live elsewhere (the OS itself, badged `OS / HOST`). Each row
shows `JAIL` or `HOST`, a tier (`GOV`, `LIGHT`, `FREE` on the board;
`LOCAL` if it is not registered), a dot per running agent, an alert dot,
and a git badge.

**Private locked folders.** List private words or folder names (one per line,
`#` comments ignored) in `~/.config/nyxus-board-32/locked-words.list` (or set
`NYXUS_BOARD32_LOCKED_WORDS`). Any folder whose path matches an entry is shown
by name only, with Terminal and Files and nothing else. It is never stat-ed,
entered, handed to git or gh, or offered an agent. This is checked by tests
that trace every file access (`T60_LockGuard`, and a strace run of the vault
script).

**The jail.** Everything in the vault runs jailed by default: the agent
starts inside a bubblewrap sandbox (`bin/nyxus-agent-jail`) that can see
that one project folder, the board's socket, and its own sign-in folder,
and nothing else in your home. `S` switches a project to `HOST` after
asking; the choice is kept in `~/.config/nyxus-board-32/projects.json`
(mode 0600). The Launch drawer's **Jail Shell** opens a shell in the same
jail so you can see exactly what an agent would see.

**The vault as its own Btrfs subvolume (optional, yours to run).**
`scripts/owner-setup-projects-vault.sh` moves `~/Projects` onto its own
subvolume with optional quota and Snapper snapshots. No agent and no board
ever runs it.

```
scripts/owner-setup-projects-vault.sh --status              what is true now
scripts/owner-setup-projects-vault.sh --dry-run --quota 200G --snapper     the plan; changes nothing
sudo scripts/owner-setup-projects-vault.sh --apply --quota 200G --snapper
sudo scripts/owner-setup-projects-vault.sh --undo
```

It keeps the old folder (renamed, never deleted), leaves locked folders
where they are and bind-mounts them back, refuses while an rsync is
running or programs are working inside the folder, and saves `/etc/fstab`
before touching it. `--status` and `--dry-run` were run on this machine;
`--apply` and `--undo` were not. Check the file before running it:

```
sha256sum scripts/owner-setup-projects-vault.sh
8eae95dcbdfa457db2820d4da7aca464843a487c4e73429305c244cd1981f06d
```

## 5. Agents: launch, jump, attach, resume

`L` opens the launch drawer for the open project: Claude Code on Fable 5.2,
Opus 5.5, the Sonnet verifier, plain Claude, Claude resume; Antigravity,
Codex, Gemini, Grok; and Terminal, Jail Shell, Files, Run, Open on GitHub.
One click picks an entry; a second click on it, or `Enter`, launches. Each
agent opens in its own Ghostty window titled `NYXUS-AGENT:<project>:<role>`.

For the OS project (`nyxus-suxyn`) the Fable / Opus / Verifier entries run
your existing `nyxus-fable`, `nyxus-opus` and `nyxus-verifier` launchers
unchanged.

### Agents that survive a logout

With **Survive logout (tmux)** on (the default when tmux is installed; `T`
in the drawer, remembered), the agent runs inside a tmux session and the
window is only a view of it:

- Close the window, or log out and back in: the agent keeps running.
- Its row then shows **[Attach]** in place of [Jump]. Attach opens a new
  window onto the same agent. Nothing is restarted.
- Launching a role that is already running attaches to it; an agent is
  never started twice.
- A jailed agent is jailed inside the session exactly as before.

The sessions live on a tmux server of the board's own (`tmux -L nyxus`),
with the settings in `share/tmux-agent.conf`. Your own tmux and
`~/.tmux.conf` are not touched. From a plain terminal:
`tmux -L nyxus ls`, `tmux -L nyxus attach -t nyxus-<project>-<role>`.

Two things to know:

- **Agents already running were not started this way** and will not
  survive the first logout. Only agents launched from v2 with the option on
  do.
- The machine has to stay on. A reboot ends every session.

## 6. Messages and Owner actions

The message board has a tab for everything, one for the Head, one for
alerts, the Stage Queue, and one per agent. Times are 12-hour. Long
messages are folded; click to expand.

`M` opens the composer. `Tab` picks who it is for (the board, the Head, or
an agent), `Shift-Tab` the channel. The Head sees every Owner message.

Every Owner action opens a confirmation sheet that shows the **exact
command** that will run. On confirm, the cockpit runs the real
`nyx-board owner ...` command on a private terminal; the board prints its
one-time code, the sheet shows the prompt, and you type the code. A wrong
code or `Esc` changes nothing.

- **Release a held task** (`unhold`), with the reason shown.
- **Root scripts**: the sheet shows the staged script's path and SHA-256.
  Inspecting opens it in a visible terminal through `bin/nyxus-root-run`,
  which re-checks the hash, runs `--dry-run` as you, and only offers
  `--apply` if you type `APPLY`; sudo then asks for your password itself.
  The board never runs sudo.
- **Mint an unlock token**: target, action, lifetime and reason on the
  sheet. Token strings are never drawn anywhere on the board, including
  the activity log.

## 7. Alerts, the watchdog and waking agents

One alert watcher per machine (a lock decides which open board speaks;
`nyxus-board-32 --notify` runs it alone, `--watch` includes it). It sends a
desktop notification and a chime, each thing once, rate-limited, with
optional quiet hours.

It tells you when a task is held for you, a root script is staged, an
agent addresses the Owner or asks for a token, Stage 1 fails, a task hits
strike 2, a worker's heartbeat stalls, the Head lease is about to lapse, or
a task lands.

**Agent Health Watchdog.** Each agent row carries a badge:

| Badge | Means | How it is decided |
|---|---|---|
| `DEAD` (red) | the process is gone while its ticket is still ACTIVE | recorded pid, checked against the board; offers **[Resume]** |
| `IDLE 6m` (amber) | nothing has moved | session log, worktree, board heartbeat and CPU of its child processes all quiet past the threshold. A long test run or build counts as work, not a stall |
| `LOOP?` (magenta) | probably spinning | the same tool call failing 4+ times in a row in its session log, or heavy token output with no change on disk |

Dead, idle and loop findings go to you and to the Head, once each.

**[Nudge]** writes a wake event for that agent and opens the composer with
a check-in message you can send or skip. **[Jump]** focuses its window. The
board never types into an agent's terminal.

**Waking waiting agents.** `bin/nyxus-wake wait --project P --lane L` is a
companion to `nyx-board-wait`: it returns the same answers plus `WAKE` the
moment something is addressed to that lane (you wrote to it; a build
entered Stage 1, which wakes the verifier; Stage 1 passed, which wakes the
Head). Waiting costs a file stat every quarter second.

Optional hook, so a busy Claude lane hears wake-ups between tool calls. Add
it yourself to that agent's Claude settings; nothing here edits
`~/.claude/settings.json`:

```json
"hooks": {
  "PostToolUse": [
    {"hooks": [{"type": "command",
                "command": "~/.local/share/nyxus-control-hub/bin/nyxus-wake hook --project my-app --lane fable"}]}
  ]
}
```

## 8. Stage Queue (the Queue Deck)

`D`, the `[Stage Queue]` tab, or a click on the PIPELINE panel opens the
live pipeline in five columns:

1. **STAGED / QUEUED** — grouped by lane, with what each task is waiting on
   and which are `READY`
2. **BUILDING** — the builder and how long it has been at it
3. **STAGE 1 VERIFY** — waiting for, or with, the verifier
4. **STAGE 2 HEAD** — Stage 1 passed; waiting on the Head's review and land
5. **LANDED**

Above the columns: the **NEEDS OWNER** strip when anything waits on you,
and the lanes (click one to pause or resume it). Below them: **LANE LOAD**
(per lane: open or paused, waiting, ready, building) and **JUST MOVED**
(the latest pipeline events).

`← →` move between columns, `↑ ↓` between cards, `Enter` or a click opens a
card: dependencies, worktree, tickets and its message thread. From a card,
`J` jumps to the agent, `O` opens its thread tab, `+` raises its priority.
A double-click on a card jumps straight to its agent.

Pause, resume and priority are Owner actions and go through the same
confirm-and-code sheet as every other.

The engine behind staged tasks, dependencies and lane pause is described in
[section 9](#9-the-queue-deck-engine).
Against a board without that engine (the live one today) the view still
works: it shows the five columns from the task list and says
`engine not on this board yet`.

## 9. The Queue Deck engine

The Stage Queue view reads any board. Staged tasks, dependencies, lanes and
lane pause need the board engine to know about them, and that engine work is
in its own repository:

- **Where:** bundled in this repository under `engine/` (its own README,
  docs and 173-test suite included), scrubbed for public release: the
  machine name comes from `$NYXUS_MACHINE` or the hostname, and the starter
  locks are generic. It started as a standalone clone of the
  `nyxus-board-gate` code at `457eee9`.
- **Commits:** `b92839a` engine, `9b197f2` socket / CLI / MCP, `8668d0f`
  `bin/nyx-board-wait`, `543e741` tests, `d7c01bb` its own guide,
  `docs/QUEUE-DECK.md`.

What it adds:

| Piece | What it does |
|---|---|
| `depends_on` and `STAGED` | `task create --depends-on T-1,T-2` files a task as `STAGED` until every task it depends on has `LANDED` |
| Auto-unlock | the moment a task lands, each `STAGED` task whose dependencies have all landed becomes `QUEUED` |
| Lanes | every task has a lane (`opus`, `fable`, `codex`, `verifier`, ...), set with `--lane` or taken from its specialist tag |
| Pre-staged tickets | Head can issue the next builder ticket while its task is still `STAGED`, so it is ready to claim the instant the task unlocks |
| Lane pause | `nyx-board queue pause` / `queue resume` stops or restarts a lane handing out work; Owner TTY code required |
| Priority | `nyx-board queue priority` (also Owner-only, with the code) |
| `queue show` | the whole pipeline by lane, as JSON for the board |
| `nyx-board-wait` | answers on events, not by polling: `TICKET_READY`, `VERIFY_READY`, `HEAD_REVIEW_READY`, `LANE_PAUSED`, `WAIT_AGAIN`, `ALL_DONE`. With `--claim` it takes the next ticket for you, through the same checks as a manual take |

Measured on this machine against a temporary database: a waiting verifier
and a waiting Head both answer about 30 ms after a build is submitted or
Stage 1 passes, and the builder's own waiter has its next pre-staged ticket
in the same moment.

The house rules still hold for `--claim`: the 3-party gate, locks,
specialist isolation (a fable-lane task must be tagged `--specialist fable`,
or the claim is refused with `SPECIALIST_VIOLATION`), the 2-strike lockout,
and a paused lane (its waiter hears `LANE_PAUSED` and is given nothing).

**Proven:** the engine's full suite, 161 tests including the 111 that were
there before, passes (`PYTHONPATH=src python3 -m unittest discover -s
tests`). The one existing test changed was a schema-version literal (`"5"`
became the constant). In this repository `tests/test_queue_engine.py` runs
the cockpit against that engine on a temporary database: staged cards show
their dependencies and pre-staged tickets, the Owner pauses a lane through
the code sheet, a wrong code changes nothing, `+` raises a priority, and one
landing wakes the verifier and Head at once, unlocks only the tasks whose
dependencies have all landed, and hands the builder its next ticket while a
paused lane's waiter gets nothing.

**Putting it on the live board** is the Owner's and Head's to do, and only
after it passes your normal gate. Follow "Adopting it on the live board" in
`engine/docs/QUEUE-DECK.md`. In short:

1. Land it through Stage 1 and Stage 2 like any other change.
2. Back up `board.db` with SQLite's backup API (the guide has the
   five-line command; it is safe while the daemon runs).
3. Put the new code in place and restart the daemon. The first new daemon
   to open the database upgrades it to schema 6 in one transaction and keeps
   every row.
4. Restart the long-running clients (each agent's MCP server, the
   dashboard, any `nyx-board-wait` loop) so they load the new code. The
   `nyx-board-wait` in `~/.local/bin` today is the old helper; the new one
   must sit beside a Queue Deck `nyx-board`.
5. Going back is clean only until the first task is `STAGED`. After that,
   go forward or restore the backup.

## 10. Usage, budgets and live context

The **USAGE** panel adds up token counts from the session logs the agents
already write on this machine: Claude Main (`~/.claude/projects`), Claude
2nd (a second config folder, if you keep one), Codex and Antigravity. Main and 2nd sit
side by side with rolling 5-hour, today, burn per hour, a 24-hour
sparkline and the 7-day total.

It is local and read-only. It reads no sign-in file, no API key, no OAuth
token, and calls no billing or usage endpoint. It is an estimate and says
so. Of each log line only token counts, model, timestamp and ids are read.

`U` or `[Usage]` opens the drawer: the full table, an estimated API cost
column, and one-key links that open the official pages in your browser:

| Key | Page |
|---|---|
| `1` | Claude usage and billing — https://claude.ai/settings/usage |
| `2` | Anthropic API console — https://console.anthropic.com/settings/billing |
| `3` | OpenAI / Codex usage — https://platform.openai.com/usage |
| `4` | Google One AI credits (Antigravity) — https://one.google.com/ai |
| `5` | xAI / Grok console — https://console.x.ai |

**Cost column.** List prices per million tokens for Claude models are
built in. No price is invented for other providers; add your own in
`~/.config/nyxus-board-32/pricing.json`. A subscription is not billed per
token: the column shows what the same tokens would cost on the API.

**Budget warnings.** Off until you set a ceiling. In
`~/.config/nyxus-board-32/notify.json`:

```json
{"budgets": {"claude-main": {"tokens_5h": 40000000},
             "claude-2nd":  {"usd_5h": 60}},
 "budget_warn_at": 0.8}
```

Sources are `claude-main`, `claude-2nd`, `codex`, `antigravity`. You get
one notice at the warn level and one at 100 %, and it re-arms only after
usage has really dropped. The USAGE panel shows a bar for each ceiling.

**Live context per Claude lane (opt-in).** `bin/nyxus-statusline` is an
official Claude Code `statusLine` command. It writes each session's model,
context % and token counts to
`$XDG_RUNTIME_DIR/nyxus-board-32/statusline/`, where the board reads them
for the LIVE CONTEXT rows and the context % on agent rows. It reads nothing
but what Claude Code hands it. To turn it on, add this to
`~/.claude/settings.json` yourself (and to the `settings.json` in your second
account's config folder, if you have one):

```json
"statusLine": {"type": "command",
               "command": "~/.local/bin/nyxus-statusline",
               "padding": 0}
```

If you already have a `statusLine`, this replaces it; keep yours if you
prefer it and skip this.

## 11. Network and machine panel

**SYSTEM** (left column) and the `net` word in the top strip:

- **NET** — `ONLINE`, `NO INTERNET` (connected to a network that has no
  route out), `SIGN-IN PAGE` (a captive portal), or `OFFLINE`; the interface;
  live download and upload rates; a graph; totals since the board started.
- **CPU** — load, temperature, fan speed, history graph.
- **MEM** — used / total and what is available.
- **DISK** — free space on the filesystem holding the vault, and the NVMe
  temperature.
- **GPU** — load, temperature, VRAM.

The network state comes from the kernel's own tables (`/proc/net`,
`/sys/class/net`) and NetworkManager's verdict when `nmcli` is installed.
The board itself never pings or connects to anything; a test asserts that.
Without NetworkManager it reports "link up with a default route" and says
that it could not check further.

## 12. Phone notifications (off by default)

This is the only feature that sends anything off this machine. It ships
**off**, and it stays off until you turn it on and give it an address.
Nothing was sent to any outside service while building or testing it; the
tests use a server on 127.0.0.1.

It posts to a notification address you choose, in the format ntfy uses
(a self-hosted ntfy server, ntfy.sh, or anything that accepts the same
POST). In `~/.config/nyxus-board-32/notify.json`:

```json
{"phone": {"enabled": true,
           "url": "https://ntfy.example.org/your-private-topic",
           "token": "",
           "detail": "minimal",
           "levels": ["critical"]}}
```

What leaves the machine, by `detail`:

| `detail` | Title | Text |
|---|---|---|
| `minimal` (default) | `Nyxus board needs you` | the kind of thing only, for example `a task is held for you` |
| `project` | same | project name and the kind |
| `full` | project and the alert's title | the alert's text (task ids, agent names, message excerpts) |

Rules it enforces: `https` only (plain `http` is accepted only for this
machine or your local network); no passwords in the address (use
`token`); nothing about a private locked project is ever pushed; only
the levels you list; a phone that cannot be reached never delays the
desktop notice.

With a public service such as ntfy.sh, anyone who knows the topic name can
read what is posted to it. Use a long random topic name, keep `detail` at
`minimal`, or run your own server.

## 13. Nyxus Pocket, the phone companion

A small web app, served by this computer, with the most-used controls from
the board, one column with big tap targets. It does not replace the desk
board. Nothing about it is on until you set it up.

**Set it up (once):**

```
nyxus-board-32 --pocket-setup     # choose a PIN, what the phone may do, which Tailscale accounts
nyxus-board-32 --pocket           # serve it on 127.0.0.1:8377 (Ctrl-C stops it)
tailscale serve --bg 8377         # yours to run: puts it on https://<this machine>.<tailnet>.ts.net
```

On the phone (signed in to the same tailnet), open that address in Safari,
then Share, Add to Home Screen. It opens full-screen like an app, with its
own icon. `nyxus-board-32 --pocket-status` shows what is set.

Use `tailscale serve` only — never expose the port to the public internet.
Pocket itself only ever listens on `127.0.0.1` and refuses to
start on any other address, or with no PIN set.

**What is on it:** five tabs.

- **Now:** what waits on you (held tasks, staged root scripts, agents asking
  for you), the pipeline with counts and ETA, Head, alerts, machine and
  network, usage.
- **Agents:** each agent with its sandbox and health badges; Message,
  Nudge, and Stop (for one running in its own tmux session); and Start an
  agent.
- **Messages:** the message board with the same tabs as the desk; write to
  Head, one agent or `@all`. The text box takes the keyboard's dictation.
- **Queue:** the five-column pipeline as stacked lists, and the lanes.
- **Proposals:** what agents suggest, worst first, with the Head's advice and
  the command that decides it. Reading only: the board takes that command at
  your own terminal.

A task with a commit gets a **Diff** button: the change, highlighted, with line
numbers. Now also draws CPU, GPU, RAM, VRAM and landings per day as small
curves. [docs/POCKET-V2.md](POCKET-V2.md) has the details.

**What the phone may do** is set in `--pocket-setup`. Reading is always on
once signed in.

| Permission | Default | Lets the phone |
|---|---|---|
| `messages` | on | write messages as Owner |
| `agents` | off | start, nudge and stop agents |
| `owner` | off | release held tasks, mint unlock tokens, pause or resume lanes |

**Rules it keeps:**

- **The Owner code is still typed.** Every Owner action runs the real
  `nyx-board owner ...` (or `post --role owner`) command on this computer,
  exactly as the desk board does. The board shows its one-time code; the
  phone shows it to you and passes on only what you type. A wrong code
  changes nothing.
- **Unlock tokens never reach the phone.** The phone hears "done" or the
  error, never the token.
- **Root scripts can be read, never run or decided** from the phone: the
  file, its pinned SHA-256 and whether the file still matches, and its
  contents.
- **Agents start only in tmux, with no window**, in a board project, with
  that project's sandbox (the jail by default). Terminal and Files are not
  offered. Stop works only on an agent the board started in its own tmux
  session, and asks you to confirm.
- **Private locked folders appear by name only.** Nothing is read from them
  and nothing starts in them.
- **Sign-in:** the PIN is kept only as a salted scrypt hash. Five wrong
  tries lock out the device they came from for 5 minutes, then 10, up to an
  hour. Twenty from devices never seen before, together, make all of those
  wait the same way; a phone that has signed in before is not held up by
  them. A sign-in ends after 12 hours (`session_hours`). Sessions live in
  memory, so stopping `--pocket` signs every phone out.
- **Tailscale accounts:** with `allow_logins` set, only those Tailscale
  users get in, read from the `Tailscale-User-Login` header that
  `tailscale serve` adds. Any program can send that header, so on Linux it
  counts only when the program at the other end of the connection runs as
  root, as `tailscaled` does. If yours runs as another user, name it in
  `proxy_user` (`any` turns the check off). macOS cannot tell, so there the
  list keeps other people on your tailnet out, not programs on the computer.
- **Web hygiene:** it answers only to `127.0.0.1`, `localhost` and
  `*.ts.net` names (plus any in `hosts`), so a hostile web page cannot
  reach it by DNS rebinding. Once `hosts` has your own `….ts.net` name, no
  other one is answered. Changes need the session's CSRF header and have to
  come from this server's own page: another machine on a tailnet is another
  site. The cookie is `HttpOnly` and `SameSite=Strict`, and a strict
  Content-Security-Policy is sent. The page loads nothing from the internet.
- **Two phones, two projects:** every action says which project it is for,
  so what one phone looks at never changes what another one acts on.
- **Audit log:** every sign-in and action (never a PIN, code or token) goes
  to `~/.local/state/nyxus-board-32/pocket-audit.log`.

**A lost or borrowed phone:** remove the device from your tailnet in the
Tailscale admin page, and stop and restart `--pocket` (that signs every
phone out). Run `--pocket-setup` to change the PIN.

## 14. Mission Progress and the ambient view

`V` switches to the ambient view: the v1 layout with the big hero box.
Scene 1, the default, is now **MISSION PROGRESS**, in the same plum-to-rose
gradient as the wave scene:

- the project progress bar: `X / Y tasks landed (Z%)`, what remains
  (queued / building / verifying / held), total project time, and a smart
  ETA (average time between recent landings × tasks remaining; `--` until
  there are two landings)
- a velocity / burndown graph of landings over time and the remaining load
- one row per lane (HEAD, FABLE, OPUS, VERIFIER, CODEX…) with a pulsing
  activity meter, current task, time on it, and the watchdog's word
  (`WORKING`, `VERIFYING`, `IDLE`, `LOOP?`)

Planet, Starfield, Live Wave and Emblem are scenes 2–5. Keys `1`–`5`, or
`nyxus-board-32 --scene mission|planet|starfield|wave|emblem|next|prev`.

## 15. Settings files

All optional. None exists until you or the board creates it.

| File | What |
|---|---|
| `~/.config/nyxus-board-32/locked-words.list` | private lock words/substrings (one per line, `#` comments ignored; also `NYXUS_BOARD32_LOCKED_WORDS`) |
| `~/.config/nyxus-board-32/projects.json` (0600) | per-project sandbox (`jail` / `host`) and `run` command |
| `~/.config/nyxus-board-32/notify.json` | alerts: `desktop`, `chime`, `quiet_hours`, `rate`, `stall_minutes`, `idle_minutes`, `loop_failures`, `landed`, `budgets`, `phone` |
| `~/.config/nyxus-board-32/pricing.json` | your own prices per million tokens |
| `~/.config/nyxus-board-32/pocket.json` (0600) | Nyxus Pocket: the PIN's scrypt hash, `listen`, `allow`, `allow_logins`, `hosts`, `session_hours`, `proxy_user` (written by `--pocket-setup`) |
| `~/.local/state/nyxus-board-32/` | what the board remembers: pins, last opened, the survive-logout choice, which alerts were already said, a usage cache, agent session records, and Pocket's audit log |
| `$XDG_RUNTIME_DIR/nyxus-board-32/` | runtime: the notifier lock, pending count, wake spool, statusline files |

Environment: `NYXUS_BOARD32_TMUX=off` hides the tmux option;
`NYXUS_BOARD32_NMCLI=off` skips NetworkManager.

## 16. Cutover in three steps

Take these when you are ready. Each is yours to run; none was run for you.

**1. Try it beside the board you have.** From the new checkout:

```
bin/nyxus-board-32 --here
```

**2. Make it the board.** If `~/.local/bin/nyxus-board-32` is a link to an
older checkout, point it at this one and restart the watcher. The old folder
stays where it is.

```
nyxus-board-32 --stop all
ln -sfn "$PWD/bin/nyxus-board-32" ~/.local/bin/nyxus-board-32
nyxus-board-32 --autostart on
```

`--autostart on` rewrites the login entry
(`~/.config/autostart/nyxus-board-32.desktop`) to start the new watcher. The
parked copy stays on workspace 9.

**3. Opt in to the extras you want**, each on its own: the `statusLine`
snippet (section 10), the wake hook (section 7), budgets (section 10), phone
notifications (section 12), Nyxus Pocket (section 13), the vault script
(section 4), and the Queue Deck engine once it has passed your gate
(section 9).

**To go back:** `nyxus-board-32 --stop all`, then the same `ln -sfn` from the
old checkout, and `nyxus-board-32 --autostart on`.

## 17. What was added beyond the spec

- Usage panel with Main vs 2nd side by side, cost estimate, billing links
- `statusLine` collector for live context % (opt-in)
- Budget warnings on the rolling 5 hours
- Agent Health Watchdog (DEAD / IDLE / LOOP?), Nudge, Resume / Respawn
- Wake listener (`nyxus-wake`) and the optional Claude Code hook
- Stage Queue: five columns, NEEDS OWNER strip, lane load, card details
- Mission Progress as the default hero scene
- Command palette (`Ctrl-K`), view modes, git / GitHub quick peek
- SYSTEM panel: online state, network rates, CPU, memory, disk, GPU
- Agents that survive a logout (tmux) with Attach
- Phone notifications (opt-in, off by default)
- Nyxus Pocket: the board on your phone over Tailscale, PIN-locked, Owner
  code still typed, permissions off by default
- A layout that shares height by need at every terminal size
- `bin/nyxus-root-run`: hash-checked, dry-run-first viewer for root scripts

## 18. Tests

```
tests/run_all.sh                            the suites below, real exit codes, nothing silenced
python3 tests/test_security_hardening.py    this one runs by itself (and on GitHub, on Ubuntu)
```

| Suite | What it proves |
|---|---|
| `engine/tests/` | the bundled `nyx-board` engine: SQLite truth, Head leases, tickets, the 3-party gate, locks and deletions, hooks and `aw-merge`, reconciler, snapshots, socket daemon, MCP server, write gate, Queue Deck, TUI, starter locks and the hostname default (`pytest engine/tests`) |
| `tests/test_dropin_install.py` | `./install.sh` into a throwaway prefix with no sudo (stubs record any call) and no network (a namespace without one, where the kernel allows); every command starts; `nyx-hub-init` registers a fresh repo with `NYXUS_BOARD_HOME`, `nyx-board boot` reports it, a rerun is a no-op; `--check`, `--dry-run`, `--link`, `--force` (moves aside, never deletes) and `--uninstall` (keeps the board data) |
| `tests/test_public_clean.py` | no personal data in any tracked file, `engine/**`, `install.sh` and `bin/nyx-hub-init` included: home paths, webmail addresses, tailnet names and addresses, API keys, this machine's own login and host names, and any private word list kept outside the repo |
| `tests/test_agent_jail.py` | the real bwrap jail: what an agent can and cannot see or write |
| `tests/test_cockpit_v2.py` | cockpit, messages, Owner actions, alerts, git, private lock guard, usage, watchdog, deck, mission scene, against a temporary board and database |
| `tests/test_desk_v2.py` | layout at five sizes (no gaps, no blank slabs, nothing crammed), network panel, budgets, phone push to a local server, tmux agents surviving their window |
| `tests/test_queue_engine.py` | the Stage Queue against the real Queue Deck engine on a temporary database: dependencies, pre-staged tickets, lane pause with the code, instant wake-ups, unlock on landing (the bundled `engine/`; `NYXUS_QUEUE_DECK` points it at another) |
| `tests/test_pocket.py` | Nyxus Pocket over HTTP on 127.0.0.1: PIN hash and lockout, host / origin / CSRF checks, permissions, Owner actions with the board's code typed (and a wrong one), tokens never returned, root scripts read-only, agents only in detached tmux, audit log, the page's script checked with Node |
| `tests/test_security_hardening.py` | the v2.2 security audit's fixes outside the engine, tried from the attacker's side: leftover request bodies, foreign origins, claimed account names, guessed PINs, two phones on two projects, the bundled board without `PATH`, an install under a linked temp folder, CI coverage |
| `tests/test_vault_script.py` | the vault script's dry run, refusals, and that it never touches a locked folder |
| `tests/run_pty.py --resize` | a real pseudo-terminal: keys, SGR mouse clicks and wheel, resizes, and the terminal restored after quit, crash, SIGTERM and SIGHUP |

Every suite runs in a throwaway world: its own board database and daemon,
its own vault and config folders, and stand-ins for hyprctl, gh and
notify-send. The first cockpit test asserts that isolation before anything
else is trusted.

## 19. Not verified, and known limits

- **Real agents inside tmux.** The tmux mechanics are tested (a jailed
  process survives its window being killed, Attach finds it, nothing runs
  twice). A real Claude Code session inside tmux inside Ghostty was not
  run. `share/tmux-agent.conf` turns on extended keys so Shift+Enter
  reaches the agent; if a key misbehaves, press `T` in the launch drawer to
  turn the option off.
- **An actual logout** was not performed. What was tested is the window
  dying, which is what a logout does to it.
- **Vault script `--apply` / `--undo`** were never run. They need root and
  are yours to run.
- **Phone push** was only ever sent to a test server on this machine.
- **Nyxus Pocket over Tailscale** was not tried: no `tailscale` command was
  run. The page was driven in Chromium at phone width on `127.0.0.1`
  against a temporary board (sign-in, the four tabs, releasing a held task
  with the code, reading a root script, the token and message sheets). It
  was not opened in Safari on an iPhone, and Add to Home Screen was not
  tried.
- **The Queue Deck engine on the live board.** It ran only against
  temporary databases.
- **Usage figures** are estimates from local logs. The provider's page is
  the authority.
- **Online state** without NetworkManager means "has a link and a default
  route", which is not proof the internet is reachable.
