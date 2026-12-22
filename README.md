# Nyxus Control Hub

A local control plane for AI coding agents, and the 32-inch Cockpit to run it
from. Agents work in scoped tickets, an independent verifier checks every
build, and nothing lands without the Head's review. Locked paths stay
locked, and no agent can quietly use `sudo`. One SQLite board, a UNIX-socket daemon, a
CLI and an MCP server, so Claude Code, Antigravity, Codex, Gemini, Grok or a
local model all follow the same rules. Python 3 standard library only.

## 60-Second Quick Start

```bash
git clone https://github.com/Joeythekidd/Nyxus-Control-Hub
cd Nyxus-Control-Hub
./install.sh
cd /path/to/your/repo && nyx-hub-init
nyxus-board-32 --here
```

- **`./install.sh`** copies the hub to `~/.local/share/nyxus-control-hub` and
  links its commands into `~/.local/bin`: `nyx-board` (control plane CLI and
  daemon), `nyx-board-mcp` (MCP server), `nyx-board-wait` (lane waiter),
  `nyxus-board-32` (the Cockpit), `nyxus-pocket` (phone companion) and
  `nyx-hub-init`. No sudo, no network, Linux or macOS, Python 3.11+.
  `--prefix DIR`, `--link` (developer mode), `--dry-run`, `--check` and
  `--uninstall` (removes only what it created; your board data in
  `~/.nyxus` stays). It never overwrites a command it did not install.
- **`nyx-hub-init`** registers the repo on your local board with generic
  starter locks (`secrets/**`, `security/**`, `infra/**`, `protected/**`,
  `.env` and key files, plus your own `~/.config/nyxus-board/locked-paths.list`),
  then prints the write-gate hook block for your agent program, the MCP
  server entry, and the exact commands to start. It edits no settings file
  for you. `--dry-run` registers nothing, and running it twice is safe.
- **`nyxus-board-32 --here`** opens the Cockpit in your terminal (`Q` quits).
  No `--project` needed: run from inside your repo (or any worktree of it),
  it opens that repo's project. Elsewhere it opens the project with an active
  Head, else the most recently active one, and with no projects yet a short
  how-to-start note. `--project <slug>` or `NYXUS_BOARD_PROJECT` overrides;
  `nyxus-board-32 --which-project` shows the choice and why. `nyxus-pocket`
  and `nyxus-wake` pick the same way.
- Then wire your agents: `nyx-board gate hooks --harness claude-code` (or
  `antigravity`, `codex`, `gemini`, `grok`, `all`) and
  `claude mcp add nyxus-board -- "$(command -v nyx-board-mcp)"`. Every
  session starts from `nyx-board boot --project <slug>`.

## How work gets verified: the 3-party commit pipeline

```
 Head (signed-in lease)             Builder                      Verifier                Head
 ──────────────────────    ─────────────────────────    ────────────────────    ─────────────────────
 task + scoped ticket  ──▶  own git worktree, only   ──▶  Stage 1: independent ──▶  Stage 2: re-checks the
 (model tier, write         the ticket's write globs      read-only check with      diff and live impact,
  globs, branch)            → commit → submit-build       real commands, PASS/FAIL  then lands it
```

1. **Scoped worktree tickets.** The Head (one signed-in lease per project,
   20 minutes, renewed by heartbeat) files each task with a model tier and
   issues a ticket: one git worktree, one branch, an allow-list of paths
   it may write. A builder can only take a ticket meant for its tier.
2. **Hard path locks and the write gate.** Locked zones such as `SECRETS`,
   `SYSTEM` and `PERSONAL` cannot be edited without an Owner unlock token.
   `SYSTEM` paths also need a flagship model. Deleting files or branches needs
   the Owner's per-item OK. The write gate (`nyx-board-gate`, a pre-tool hook)
   checks every edit an agent attempts, once you switch a project from `off`
   to `observe` and then `enforce`. The board's git hooks (`nyx-hub-init
   --git-hooks`) check every commit the same way.
3. **Stage 1: an independent, read-only verifier.** A different agent (not
   the builder, not the Head) re-runs real checks against the submitted
   commit. A PASS whose evidence hides stderr (`2>/dev/null`) is refused.
4. **Stage 2: Head review and land.** The Head re-verifies the diff and the
   live impact and checks ancestry (`git merge-base --is-ancestor`), so a
   stale branch can never revert newer work. Then `nyx-board merge-guard`
   re-runs the project's gates and lands it: by default it fast-forwards the
   ship branch (`--ff-only`); with `--no-ff` it records one "Land T-…: title"
   merge commit whose tree is exactly the verified tree, the convention this
   repo's own history follows. A Head can also make that merge by hand and run
   `nyx-board land`; the board's `pre-receive` hook accepts such a merge only
   when it adds nothing of its own. Either way the task is marked `LANDED` and
   the read-only snapshots are refreshed in the same step.
5. **2-strike escalation, and no silent `sudo`.** A first FAIL sends the task
   back through the whole chain. A second locks out that builder and its tier
   and moves the task up the ladder (`fast < mid < flagship`). Agents never
   run `sudo`, `pkexec` or `systemctl`. Root changes are staged as
   SHA-256-pinned scripts with `--dry-run`, `--apply` and `--undo` for the
   Owner to read and run.

Owner-only actions are confirmed with a one-time code typed on a real
terminal, on **Linux and macOS** alike. The daemon asks the kernel who is
calling (`SO_PEERCRED` on Linux; `LOCAL_PEERCRED` and `LOCAL_PEERPID` on
macOS) and checks that the caller's stdin and stdout are a real terminal
(`/proc/<pid>/fd` on Linux; `ps` and `lsof` on macOS), so an agent's piped
subprocess cannot pass for the Owner on either. The engine, its 12 house rules, MCP tools
and Queue Deck are documented in **[engine/README.md](engine/README.md)**. The
Cockpit, Pocket and the install details are in
**[docs/COCKPIT-V2.md](docs/COCKPIT-V2.md)**.

## The 32-inch Cockpit

The Nyxus Control Board for a 32-inch 1080p monitor: obsidian black, dark-plum
glass, white where it matters. One screen shows who holds the Head lease and
for how long, what each worker lane is doing, how far the pipeline has come,
the live feed, unlock-token timers, open alerts, and the machine's vitals,
around a live ASCII-art hero panel.

- **Showcase:** [joeythekidd.github.io/Nyxus-Control-Hub](https://joeythekidd.github.io/Nyxus-Control-Hub/) ([Nyxus Suxyn mirror](https://joeythekidd.github.io/Nyxus-Suxyn/control-hub/))
- **Watch it:** [Control Hub v2 60 FPS tour (0:44)](https://youtu.be/duV3TDRZ49k) · [Nyxus Suxyn v1.0 tour (1:07)](https://youtu.be/qmyNnICf97c) · [YouTube (@NyxusSuxyn)](https://www.youtube.com/@NyxusSuxyn)
- **Nyxus Suxyn OS:** [github.com/Joeythekidd/Nyxus-Suxyn](https://github.com/Joeythekidd/Nyxus-Suxyn)

> **v2 (branch `feat/cockpit-v2`) is the clickable Cockpit.** Projects
> sidebar, agent launcher with a bwrap jail, live message board, Owner
> actions, alerts and an agent watchdog, the Stage Queue, usage and budget
> tracking, a network and machine panel, and agents that survive a logout.
> The user guide, key and mouse cheatsheet, and the three-step cutover are
> in **[docs/COCKPIT-V2.md](docs/COCKPIT-V2.md)**. The rest of this file
> describes the ambient view (`V` on the board, or `--view ambient`) and
> the launcher, which v2 keeps.

It is **standalone**. It reads the board by running `nyx-board --json`
queries and never opens `board.db`, and it does not touch any Nyxus repo.
The board engine it talks to ships in this repository under
[`engine/`](engine/README.md); `./install.sh` puts both on your `PATH`.
The ambient view is read-only. In the cockpit, anything that changes the
board runs the real `nyx-board owner ...` command and you type the board's
one-time code yourself. Unlock-token strings are discarded as soon as they
are read; only what a token unlocks and when it lapses is shown.

## Use

```
nyxus-board-32               pin it, detached, onto HDMI-A-1 at 94% cover
nyxus-board-32 --here        run it in the current terminal (blocks; Q quits)
nyxus-board-32 --desk        park a copy on this machine, on workspace 9
nyxus-board-32 --show        show / hide the parked copy (H or Esc on it hides it)
nyxus-board-32 --library     your project list and artifacts, in this terminal
nyxus-board-32 --show library   the parked copy with the Library open (Super+Shift+F12)
nyxus-board-32 --stop        take the pinned board down (--stop desk, --stop all)
nyxus-board-32 --status      what is up, grid size, frame rate, board link
nyxus-board-32 --scene wave  change the art on every running board from any shell
nyxus-board-32 --autostart on|off|status
nyxus-board-32 --help        every option
```

The pinned board is a floating ghostty window, centred, opened without taking
keyboard focus, and owned by the compositor rather than the launching shell.
If HDMI-A-1 is not connected it says so and exits (it will not staple itself
over the laptop panel). `--monitor NAME` picks another output; `--if-present`
makes a missing monitor a silent no-op.

### Always on

`nyxus-board-32 --autostart on` starts a small watcher now and at every login
(an XDG autostart entry, `~/.config/autostart/nyxus-board-32.desktop`). The
watcher:

- parks one copy on this machine on **workspace 9**, where it stays (it
  never follows you across workspaces). `nyxus-board-32 --show` or
  **Super+F12** takes you to it. The watcher registers the hotkey with the
  running compositor (and again after every config reload), so no Hyprland
  config file is edited. `NYXUS_BOARD32_HOTKEY="SUPER, F11"` picks another
  key; `off` disables it. `--workspace N` parks it elsewhere.
- pins the board to HDMI-A-1 the moment that monitor is plugged in (and at
  login if it is already there), and takes the pinned board down when it is
  unplugged so it is not left stranded over the laptop screen.

A board you close yourself stays closed until the next plug-in or login.
`--autostart off` stops the watcher and disables the login entry (the file is
kept and marked `Hidden=true`; nothing is deleted). The watcher's log is
`$XDG_RUNTIME_DIR/nyxus-board-32/watch.log`.

| Setting | Flag | Environment | Default |
|---|---|---|---|
| Output | `--monitor` | `NYXUS_BOARD32_MONITOR` | `HDMI-A-1` |
| Cover | `--cover` | `NYXUS_BOARD32_COVER` | `0.94` |
| Font size | `--font` | `NYXUS_BOARD32_FONT` | 14 pt per 1080 lines |
| Opening scene | `--scene` | `NYXUS_BOARD32_SCENE` | `planet` |
| Auto-rotate scenes | `--cycle SECS` | `NYXUS_BOARD32_CYCLE` | off |
| Hero frame rate | `--fps` | `NYXUS_BOARD32_FPS` | `24` |
| Board project | `--project` | `NYXUS_BOARD_PROJECT` (`NYX_BOARD_PROJECT`, `NYXUS_BOARD32_PROJECT` also read) | this folder's project, else the most active one |
| Parked copy's workspace | `--workspace` | `NYXUS_BOARD32_DESK` | `9` (`off` = none) |

At the defaults a 1080p monitor gives a 160 × 39 grid. The layout adapts down
to 110 × 34 and up to any size; the hero and the alert list take the slack.

## Keys (when the board has focus)

| Key | Does |
|---|---|
| `1`–`9` | show that scene |
| `C`, `Space`, `→` | next scene |
| `B`, `←` | previous scene |
| `R` | refetch the board now and repaint |
| `O`, `/` | open the Library (your projects and artifacts) |
| `Q` | quit |

The pinned board never has focus, which is what `--scene` is for:
`nyxus-board-32 --scene next`, `--scene emblem`, `--scene 2`.

## Scenes are plugins

Each hero scene is one small file. Four ship with the board:

| Key | File | |
|---|---|---|
| 1 | `scenes/planet.py` | a banded, ringed giant turning under one light |
| 2 | `scenes/starfield.py` | twinkling stars, drifting dust, the odd meteor |
| 3 | `scenes/wave.py` | spectrum of what is playing; in silence, the machine's own pulse (CPU/GPU load, a ripple on each new feed message) |
| 4 | `scenes/emblem.py` | NYXUS over its reflection, SUXYN |

To add your own, drop a file into `~/.config/nyxus-board-32/scenes/` (or next
to the built-ins in `nyxus_board32/scenes/`). The board notices within a
second and gives it the next number key. Edit it while the board is running
and it reloads in place. A scene that raises shows its error in the hero
panel; it cannot take the board down.

**The quick way:** save any ASCII art as `something.txt`. It is centred and
given a slow sweep of light.

**The full way:** a `.py` with one class.

```python
from nyxus_board32 import theme
from nyxus_board32.scenes import Scene

class Rain(Scene):
    title = "Plum Rain"
    order = 50                      # built-ins are 10-40

    def setup(self, w, h):          # on show, and on resize
        ...

    def render(self, c, t, dt, ctx):
        # c: cleared View, c.w × c.h cells
        c.put(x, y, "#", theme.ramp(0.8))        # brightness 0..1 → palette
        c.text(2, 1, "hello", theme.WHITE, bold=True)
        # t: seconds on screen   dt: seconds since last frame
        # ctx.vitals, ctx.board: the latest live snapshots

    def teardown(self):             # on hide: stop anything you started
        ...
```

`examples/rain.py` is a complete working one. Preview a scene without
starting the board: `tests/preview_scene.py rain` (add `--png out.png` for a
picture).

## How it stays flicker-free

Every frame is drawn into a cell buffer; only cells that changed since the
last frame are sent, in a single write wrapped in a synchronized update
(DEC mode 2026). The terminal never sees an erase or a half-drawn frame. The
hero animates at 24 fps; the data panels are redrawn once a second or when
new data lands.

## Library: your project list

Like the project list in an editor: every project you have, one keystroke
away, and a way to start a new one. Press `O` on the board, **Super+Shift+F12**
from anywhere (while the watcher runs), or run `nyxus-board-32 --library` in
any terminal.

**Projects** lists every folder in `~/Projects`, every folder Claude Code has
saved sessions for, and git repos sitting directly in `~`. Pinned projects
come first, then the ones you opened from here most recently, then the rest
by last activity. Pick one and choose what to do with it:

| Action | Does |
|---|---|
| Terminal | a terminal in that folder |
| Claude | a new Claude Code session there |
| Resume | `claude --continue`: the most recent session in that folder |
| Run | the project's own start command: `bin/<name>`, `npm run dev` / `npm start`, `cargo run`, `make run`, or `docker compose up`, whichever is found first |
| Files | the folder in the file manager |

Each project remembers the action you last used on it; the first time it is
Terminal. The exact command is shown before you press Enter, and the new
window belongs to the desktop, not to the board.

**+ New project** (the first row, or `Ctrl-N`) asks for a name, shows the
folder it will create, and on Enter makes that one empty folder in
`~/Projects` with `mkdir` (no git init, no files, never over something that
exists) and opens it in a terminal or in Claude.

**Artifacts** lists your Claude artifacts; Enter opens one in the browser.
The list is a local index, shown with the date it was taken. To refresh it,
ask Claude in this project to "refresh the artifact list": it fetches the
list and runs `nyxus-board-32 --import-artifacts FILE`.

| Key | Does |
|---|---|
| type | search (every word must match) |
| `↑` `↓` `PgUp` `PgDn` `Home` `End` | move |
| `←` `→` | choose the action |
| `Enter` | do it |
| `Tab` | projects / artifacts |
| `Ctrl-N` | new project |
| `Ctrl-P` | pin or unpin the selected project |
| `F5`, `Ctrl-R` | rescan |
| `Esc` | clear the search, cancel naming, or close |

Finding projects only lists and stats; it never writes. Any folder matching a
word in your private lock list (`~/.config/nyxus-board-32/locked-words.list`,
one word per line, or `NYXUS_BOARD32_LOCKED_WORDS`) is shown by name only:
nothing inside it is read, and only Terminal and Files are offered.

Files it keeps, all private to you (mode 0600) under
`~/.local/share/nyxus-board-32/`: `artifacts.json` (the artifact index) and
`library-state.json` (pins, recents, last action). Optional settings, read
from `~/.config/nyxus-board-32/library.json` if you create it:

```json
{"roots": ["~/code"],
 "hide":  ["datasets", "~/Projects/flutter"],
 "run":   {"helm": "npm run dev"}}
```

`roots` adds more folders of projects, `hide` leaves names or paths out, and
`run` sets what Run means for a project. `NYXUS_BOARD32_LIBRARY_HOTKEY`
changes the hotkey (`off` disables it).

## Layout of the code

```
install.sh                  the drop-in installer (no sudo, no network)
bin/nyx-hub-init            register a repo on the board, print hook / MCP / launch snippets
engine/                     the nyx-board control plane: CLI, daemon, MCP server, hooks, tests
bin/nyxus-board-32          launcher shim (~/.local/bin/nyxus-board-32 links here)
nyxus_board32/
  launcher.py               --here / pin / --desk / --show / --stop / --status / --scene / --watch / --autostart / --library
  library.py                the Library: project list, new project, artifact index
  app.py                    layout, frame loop, keys, scene switching
  canvas.py  term.py        cell buffer + diff renderer; terminal session
  theme.py                  the palette
  board.py                  read-only board poller (allow-listed queries)
  vitals.py  audio.py       CPU/GPU/RAM/temps/fans; optional cava spectrum
  panels.py                 head, pipeline, tokens, vitals, alerts, lanes, feed
  scenes/                   the plugin loader and the four built-in scenes
examples/rain.py            template for a scene of your own
tests/run_pty.py            runs the real board in a pty and checks it
tests/preview_scene.py      one frame of one scene, as text or PNG
```

Python 3 standard library only. Optional: `nvidia-smi` (GPU vitals), `cava`
(audio spectrum), `hyprctl` + `ghostty` (pinning).

## Test

```
tests/run_all.sh                       every suite, the engine and the installer included
pytest engine/tests tests              the same suites through pytest
```

```
tests/run_pty.py --resize
tests/run_pty.py --resize --library /tmp/nb32-library   # plus the Library, as a dry run on made-up projects
```

runs the board in a pseudo-terminal, presses the keys, resizes it, and fails
if any frame was written outside a synchronized update, if the screen was
ever erased, if anything was drawn off-grid, if anything reached stderr, or
if it did not exit 0 with the terminal restored.
