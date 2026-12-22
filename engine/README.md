# Nyxus Control Board (`nyxus-board`)

Standalone, model-agnostic **Agent Control Plane** enforcing one SQLite source of truth, signed Head leases, scoped worker tickets, strict 3-party two-stage verification, 2-strike escalation, hard path/deletion locks, a UNIX domain socket daemon, CLI (`nyx-board`), and local MCP server (`nyx-board-mcp`).

Works identically across Antigravity (Gemini/Claude), Claude Code, Grok CLI, Codex, local Ollama, or any future agent client—with **zero external Python dependencies** for the core daemon, CLI, hooks, and MCP server.

> **Bundled in the Nyxus Control Hub.** From the hub's root, `./install.sh`
> puts `nyx-board`, `nyx-board-mcp`, `nyx-board-wait` and the rest on your
> `PATH` (no sudo, no network), and `nyx-hub-init` registers a repo in one
> command. Everything below also works straight from this folder
> (`./bin/nyx-board ...`): the launchers find `src/` beside themselves, through
> symlinks too.

---

## Starter locks, machine name, board home

- **Starter path locks.** `nyx-board project add <folder>` (what `nyx-hub-init`
  runs) files the new project together with a small generic set of hard locks,
  in the same transaction: `secrets/**`, `**/.env`, `**/.env.*`, `**/*.pem`,
  `**/*.key` (zone `SECRETS`), `security/**` (`SECURITY`), `infra/**`
  (`INFRA`, flagship tier), `protected/**` (`PROTECTED`). Your own entries come
  first, from `${XDG_CONFIG_HOME:-~/.config}/nyxus-board/locked-paths.list`
  (one `[ZONE] pattern [# note]` per line; a bare pattern goes under
  `PROTECTED`) or `NYXUS_BOARD_LOCKED_PATHS` (`;`-separated). Keep private
  folder names there, never in a repo. `nyx-board locks defaults` shows the
  list. `--no-default-locks` skips it, `NYXUS_BOARD_NO_BUILTIN_LOCKS=1` keeps
  only your own entries, and `project create ... --default-locks` opts in.
- **Machine name.** New projects record `$NYXUS_MACHINE`, else this host's
  short hostname (`--machine` overrides).
- **Board home.** `~/.nyxus/control` unless `NYX_BOARD_HOME` (or its alias
  `NYXUS_BOARD_HOME`) says otherwise; `NYX_BOARD_DB` / `NYX_BOARD_SOCKET` move
  single files.
- **Platforms.** Linux and macOS, Python 3.11+, everything included: Owner
  TTY confirmations work on both (see the daemon below). CI runs the suites on
  `ubuntu-latest` and `macos-latest`.

---

## Architecture (Phase 1)

- **One SQLite DB (`~/.nyxus/control/board.db`, overridable via `NYX_BOARD_HOME`/`NYX_BOARD_DB`):**
  - Append-only `events` audit log protected by SQLite triggers (`UPDATE`/`DELETE` aborted).
  - Tables for `projects`, `rules` (seeded with the 12 curated house rules), `model_tiers` (`fast < mid < flagship`), `locks`, `unlock_tokens`, `leases`, `tasks`, `tickets`, `verifications`, `messages`, `drift_alerts`, and `staged_root_scripts`.
- **UNIX Domain Socket Daemon (`nyx-board-daemon`):**
  - Owns `board.db` behind a `0600` UNIX socket (`board.sock`) from Phase 1 onward so Phase 2b dedicated-user privilege separation drops in without rewriting clients.
  - Verifies caller identity with kernel peer credentials plus a real-terminal check, so interactive Owner-only controls (`claim-head --force-owner`, unlock tokens, disabling locks, global core rule changes) cannot be forged by non-interactive agent shells or MCP clients:
    - **Linux:** `SO_PEERCRED` (`pid`, `uid`, `gid`); `/proc/<pid>/fd/{0,1}` must be terminal devices.
    - **macOS:** `LOCAL_PEERCRED` (`struct xucred`: `uid`, effective `gid`) and `LOCAL_PEERPID` (`pid`); `ps -o uid=,tty= -p <pid>` must show the same `uid` and a real controlling terminal (`ttys003`, never `??`), and `lsof -a -p <pid> -d 0,1` must show stdin and stdout on terminal devices. A missing tool or any answer that does not parse exactly fails closed.
    - The uid must be the daemon's own, and the one-time code is bound to that `pid` and `uid`. The write gate's session tracking walks the caller's ancestry from `/proc/<pid>/stat` on Linux and `ps -o ppid=,lstart=,comm=` on macOS.
- **Hard State Machine & 3-Party Gate:**
  - `QUEUED -> BUILDING -> STAGE_1_VERIFY -> STAGE_2_HEAD -> LANDED` (with the Queue Deck, a task that waits on dependencies starts in `STAGED`)
  - Stage 1 Verifier `agent_id` **must differ from BOTH Builder and Head** by default (waivable only via interactive Owner TTY `waive_stage1_3party` token).
  - Rule 10 check validation requires real command execution output and rejects `PASS` verdicts containing stderr suppression (`2>/dev/null`, `2>&-`, `&>/dev/null`, `>/dev/null 2>&1`).
  - Strike #1 returns to `QUEUED` and restarts the chain; Strike #2 locks out the previous builder agent & tier and escalates up `fast < mid < flagship` while **never** auto-escalating into or out of specialist lock tags (e.g., `fable`).
- **Head Leases:**
  - 20-minute default TTL, automatic heartbeat renewal on board commands and MCP calls, automatic expiry on missed heartbeats, single active Head per project enforced by a SQLite partial unique index.

## Phase 2a — Hooks, `aw-merge` Guard, Read-Only Snapshots & Reconciler

- **Git Hooks & Safe Installer (`nyx-board install-hooks <repo> --project <id>`):**
  - Installs managed `pre-commit` / `post-merge` (working repo + all linked worktrees via `--git-common-dir`) and `pre-receive` (bare/remote repo) shims while archiving any pre-existing hooks safely (Rule 5).
  - `pre-commit` blocks direct commits on protected `live`/`ship` branches, enforces hard path locks, Rule 5 deletions, automatic worktree-to-ticket write boundaries, and configured project gates.
  - `pre-receive` blocks unverified pushes to protected branches (requiring signed Stage 1 + Stage 2 PASS in `board.db`), blocks non-fast-forward history rewrites (Rule 12), and blocks branch/file deletions lacking Owner `approve_delete` tokens (Rule 5).
- **`aw-merge` Guard (`./bin/nyx-aw-merge` / `nyx-board merge-guard`):**
  - Verifies active Head lease, clean target checkout, `git merge-base --is-ancestor`, signed Stage 1 + Stage 2 ticket & lock clearance, runs configured project gates in an isolated verification worktree, advances `ship_branch` (optionally syncing live + pushing to remote), marks the task `LANDED`, and refreshes read-only snapshots atomically in the same turn. Any failure after the branch moves rolls every branch back.
  - Two landing modes, same checks: `--ff-only` (the default) fast-forwards `ship_branch` to the verified commit; `--no-ff` records one merge commit `Land T-XXXX: <task title>` (`-m` sets your own message) with parents (old ship tip, verified commit) and **exactly the verified tree**, then advances `ship_branch` to it (compare-and-swap `update-ref`, or `--ff-only` in a checked-out ship worktree). The task's landed commit stays the verified one; the live/local/GitHub sync SHAs are the merge commit.
  - `pre-receive` accepts a merge commit on a protected branch only when it is such a pure land (two parents, the first an ancestor of the second, tree identical to the second) and the second parent has Stage 1 + Stage 2 PASS, so a Head's hand-made `git merge --no-ff` lands too and nothing can ride along inside a merge.

    ```bash
    nyx-board merge-guard --project my-app --source build/t0042 --agent-id head-1 --dry-run --no-ff
    nyx-board merge-guard --project my-app --source build/t0042 --agent-id head-1 --no-ff --push
    ```
- **Auto-Rendered Read-Only Snapshots (`nyx-board render-snapshots`):**
  - Generates `0444` read-only `MASTER-TODO.md` and `SESSION-BRIEF.md` strictly from `board.db` with 12-hour AM/PM timestamps and redacted unlock token prefixes.
- **Self-Reconciler Watcher (`nyx-board reconcile` & `--reconcile-interval`):**
  - Compares 3-way `LIVE / SHIP / GITHUB` SHAs (and subdir/scrubbed public tree parity via `--live-subdir`, `--public-compare-mode tree`, `--public-exclude-glob`), flags unmerged branches, forgotten stashes, dirty/stale worktrees, orphaned scratch artifacts, and failing health probes—auto-resolving alerts once clean.
  - Reviewable `systemd --user` unit generator: `nyx-board systemd-units --out-dir <dir> [--scheduler timer|daemon]` (single scheduler only, quoted `ExecStart=`, never auto-installs or invokes `systemctl`).

## Phase 3 — Live Minimal Dark Stacked Textual TUI (`nyx-board ui`) & Hyprland Toggle

- **Zero-impact separation:** Core daemon, CLI, hooks, and MCP remain 100% pure Python stdlib. The Textual dashboard runs from a local `.venv` beside `bin/` (or the Control Hub installer's `--with-tui` venv) via `./bin/nyx-board-ui` (or `./bin/nyx-board ui`) and talks exclusively over the UNIX domain socket (`board.sock`).
- **AGY `/swarm`-Inspired Solid-Black Layout (`#000000` pure black ground, `#27272a` hairline rules, zero boxes):**
  - **Masthead (`dock: top`):** Centered 3-line `NYXUS SUXYN` ASCII banner + `Model-Agnostic Agent Control Plane` subtitle + 1-line flex status strip (`<project> · SYNC OK · locks N` | `coordinator (<ttl>) · alerts N · <12h clock>`).
  - **AGY Roster Tile Grid:** Multi-column tile roster featuring `coordinator ♛` (active Head + lease TTL), `monitor` (live reconciler/drift status), and every active/staged/waiting builder & verifier with live status dot, task ID, and model/tier.
  - **Urgency Board + Plain-English Detail:** Single-line rows (`[ALERT] -> [HELD] -> [STAGE 2] -> [STAGE 1] -> [BUILD] -> [QUEUE] -> [DONE]`) with a progress bar and 2-line plain-English active detail strip (zero raw JSON).
  - **AGY Single-Line Posts Table:** `#N  4:41 PM  handle  @task  ✓ done ...` with `Tab` to switch focus between `Board` and `Posts` (and `Enter` for full modal details).
  - **Responsive (`>= 110` cols 62/38 split with `Locks & Controls` panel; `< 110` cols balanced stacked view tested at `95×30`)** + **Pinned Bottom Dock (`dock: bottom`)** keeping `> message…` and the hotkey bar always visible.
  - **Shortcuts:** `tab` (switch pane), `r` (12 House Rules & Model Tier Ladder), `a` (Owner Approvals & 4-char TTY challenge), `s` (live Reconcile), `p` (switch project), `m` (focus feed prompt), `↑`/`↓` or `j`/`k` (inspect), `Enter` (full detail), `R` (refresh), `q` (quit).
- **Hyprland 0.56.x `Super+Shift+B` Instant Toggle:**
  - Launcher script: `./bin/nyx-board-ui-toggle` (uses `special:nyx-board` + `ghostty` with `dev.nyxus.board` class and terminal fallbacks).
  - Reviewable Hyprland 0.56.x snippet: `contrib/hyprland-nyx-board.conf` (not auto-installed into `~/.config/hypr/`).
- **Isolated Demo:** `./bin/nyx-board-demo` launches `nyx-board ui` with rich sample data in gitignored `.nyxus-dev/demo`.
- **Future Swappable Frontend (e.g. Rust `ratatui`):**
  - Because `nyx-board-daemon` speaks newline-delimited JSON (`{"id","method","params","meta"}\n` -> `{"id","ok","result"|"error"}\n`) over `board.sock`, any native Rust (`ratatui`) or Quickshell frontend can connect directly to the exact same daemon without changing a single line of `board.db`, hooks, or MCP.

---

## Write Gate (branch `feat/board-gate`)

A sign-in that delivers a brief short enough to arrive (at most 1,800 characters), and a check before every
agent file edit and shell command: ticket scope, path locks and the house rules are enforced when the write is
attempted, not only at commit time. Every project starts with the gate `off`; the Owner turns on `observe`, then
`enforce`. Full description, decision table, rollout steps and limits: [docs/write-gate.md](docs/write-gate.md).

```bash
nyx-board gate hooks              # the Claude Code settings block (SessionStart / PreToolUse / SessionEnd)
nyx-board gate hooks --harness all    # the same for Antigravity, Codex, Gemini CLI and Grok
nyx-board gate mode <project> observe     # Owner TTY only
nyx-board gate log                # what was (or would have been) refused
nyx-board session list            # who is signed in, in which role
nyx-board owner gate-off --for 30m --reason "..."   # the Owner's way out
```

## Queue Deck (branch `feat/queue-deck`)

Head lays out a whole project in advance: tasks name what they depend on (`--depends-on`), belong to a lane
(`--lane`, else the specialist tag, else `opus`), and can be handed a ticket before the work they wait for has
landed. A task with open dependencies starts `STAGED` and becomes `QUEUED` in the same transaction that lands
its last dependency. `bin/nyx-board-wait` returns on the event itself (about 30 ms, no polling gap): the
verifier on a submitted build, Head on a Stage 1 PASS, a builder on its next ready ticket, which `--claim`
takes in the same step. The Owner can pause and resume a lane. Schema version 6. Full description, the JSON
contract, a worked example and the cutover steps: [docs/QUEUE-DECK.md](docs/QUEUE-DECK.md).

```bash
nyx-board task create --project my-app --title "..." --evidence "..." --agent-id head-1 \
  --depends-on T-0001 --lane fable            # STAGED until T-0001 lands
nyx-board task depends T-0004 --clear --agent-id head-1     # change or drop dependencies
nyx-board ticket issue --task T-0004 --role builder ...     # allowed while STAGED: takeable on unlock
nyx-board ticket issue --task T-0004 --role verifier ... --prestage   # sleeps until the build is submitted
nyx-board queue show --project my-app         # lanes, pauses, what waits on what (--json for the UI)
nyx-board queue pause --project my-app --lane fable --owner --reason "..."   # Owner TTY only
nyx-board queue resume --project my-app --lane fable --owner                 # Owner TTY only
nyx-board queue priority T-0004 1 --owner     # or --agent-id <active Head>
nyx-board-wait --project my-app --lane opus --claim --agent-id opus-1 --model claude-opus-5-5
nyx-board-wait --project my-app --lane verifier     # also: --lane head
```

## Quick Start (Zero-Install Wrappers)

```bash
# 1. Register a project
./bin/nyx-board project create my-app --name "My App" --repo /path/to/repo \
  --machine "$(hostname)" --restart-cmd "systemctl --user restart my-app" \
  --gate-cmd "make test" --gate-cmd "gitleaks detect --no-git"

# 2. Sign in as Head (20m default TTL)
./bin/nyx-board claim-head --project my-app --agent-id head-session-1 --model "gemini-4-neon"

# 3. Boot session brief (12 curated rules, Head lease in 12-hour AM/PM time, locks, pipeline)
./bin/nyx-board boot --project my-app --agent-id head-session-1

# 4. Inspect or configure model tier ladder in board.db
./bin/nyx-board models list
./bin/nyx-board models set "my-local-model" fast --project my-app --agent-id head-session-1
```

---

## MCP Configuration (Antigravity / Claude Code / Codex)

Point any MCP client at `nyx-board-mcp` over `stdio` (on `PATH` after `./install.sh`; otherwise use the absolute path of `engine/bin/nyx-board-mcp`):

```json
{
  "mcpServers": {
    "nyxus-board": {
      "command": "nyx-board-mcp",
      "args": []
    }
  }
}
```

Exposed MCP tools: `board_boot`, `board_claim_head`, `board_release_head`, `board_list`, `board_create_task`, `board_issue_ticket`, `board_take_ticket`, `board_submit_build`, `board_submit_verdict`, `board_post`, `board_check_locks`, `board_land`, `board_close_superseded`, `board_stage_root_script`, and `board_queue` (read-only Queue Deck view). `board_create_task` accepts `depends_on` and `lane`; `board_issue_ticket` accepts `prestage`.

Owner-only commands (`--force-owner`, `owner unlock`, `owner disable-lock`, `owner decide-root`, global core rule edits) are intentionally excluded from MCP and enforced via interactive TTY + kernel peer verification in the CLI and daemon.

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v   # inside engine/
pytest engine/tests                                       # from the hub root (tests/conftest.py adds src/)
```
