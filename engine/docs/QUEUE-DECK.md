# Queue Deck

The Queue Deck lets Head lay out a whole project in advance and then get out of the way. Tasks say what
they depend on, each task belongs to a lane (a group of builders such as `opus`, `fable` or `codex`), and
Head can hand every lane its next ticket before the work it waits for has landed. From then on the board
moves the work by itself:

- when a task lands, everything that was waiting on it unlocks in the same database transaction;
- a builder that submits a build asks for its next job and gets it at once;
- the verifier is woken the moment a build is submitted, and Head the moment Stage 1 passes.

Nothing about the gates changes. A ticket handed out early is still taken under the 3-party rule, the hard
locks, specialist isolation, the 2-strike lockout and the model tier checks.

Schema version: **6** (was 5). Branch: `feat/queue-deck`.

## The pieces

### `STAGED` and `depends_on`

A task may list other tasks of the same project that must be `LANDED` first:

```bash
nyx-board task create --project my-app --title "Theme tokens" --evidence "..." \
  --agent-id head-1 --depends-on T-0001 --depends-on T-0002
```

- With no dependencies, or when every dependency has already landed, the task starts `QUEUED` exactly as
  before.
- Otherwise it starts `STAGED`: created, waiting on its dependencies.

```
STAGED -> QUEUED -> BUILDING -> STAGE_1_VERIFY -> STAGE_2_HEAD -> LANDED
```

The board refuses a dependency that does not exist, belongs to another project, is the task itself, would
close a loop (`DEPENDENCY_CYCLE`, with the loop in the error), or is already `SUPERSEDED`.

**Unlocking.** The moment a task becomes `LANDED`, inside the landing's own transaction, every `STAGED`
task of that project whose dependencies have now all landed becomes `QUEUED`. Each one gets a
`TASK_UNSTAGED` audit event naming the landing that unlocked it, and a line on the board feed. If the
unlock cannot be written, the landing is rolled back with it: the two never disagree.

**A superseded dependency does not unlock anything.** If a task is closed `SUPERSEDED` while others still
depend on it, they stay blocked. Head is told three ways: a `DEPENDENCY_SUPERSEDED` event on each blocked
task, an open alert of the same name (it shows in `boot` and the dashboard), and `blocked_by` on
`task show` and `queue show`. Head then decides: point the blocked task at the replacement, drop the
dependency, or close the blocked task too.

```bash
nyx-board task depends T-0004 --depends-on T-0009 --agent-id head-1   # replace the list
nyx-board task depends T-0004 --clear --agent-id head-1               # no dependencies: unlocks at once
```

Dependencies can be changed while a task is `STAGED`, `QUEUED` or `HELD`, by Head or the Owner. A `QUEUED`
task that gains an unmet dependency goes back to `STAGED`. A `HELD` task that is released goes to `STAGED`
if its dependencies are still open, and to `QUEUED` otherwise.

### Lanes

A lane is a free-form lowercase name (1 to 32 of `a-z 0-9 - _`). Every task has one:

1. the `--lane` it was created with, else
2. its specialist tag (a task tagged `fable` is in lane `fable`), else
3. `opus`, the generic lane, whatever the task's tier.

Rule 2 and 3 are how `nyx-board-wait` has always mapped lanes, so tasks created before the Queue Deck keep
the lane their workers already wait on. Three names are not builder lanes and cannot be given to a task:
`verifier` (Stage 1 verifiers), `head` (the Head) and `any` (the wait helper's wildcard).

```bash
nyx-board queue lane T-0007 codex --agent-id head-1    # move a task (STAGED / QUEUED / HELD only)
nyx-board queue lane T-0007 auto  --agent-id head-1    # back to the derived lane
```

A lane is not a permission. Specialist isolation still comes from the specialist tag: putting a `fable`
task in lane `codex` does not let a non-fable worker take it.

### Pre-staged tickets

Head may issue a builder ticket while the task is `STAGED` or `QUEUED`:

```bash
nyx-board ticket issue --task T-0004 --role builder --worktree ~/wt/t4 \
  --head-id head-1 --write-glob 'theme/**'
```

For a `STAGED` task the ticket is `ISSUED` but **not takeable**: `ticket take` answers `TASK_STAGED` and
names what it waits on. It becomes takeable in the instant the last dependency lands. Its time-to-live
clock does not run while it sleeps; it starts when the task unlocks, so `--ttl 60m` means sixty minutes of
being takeable. (A ticket for a task that is already `QUEUED` is takeable right away, so its clock runs
from the start as it always did. Give it a longer `--ttl` if the lane will be busy for a while.)

Head may also issue the **verifier** ticket ahead of time with `--prestage`:

```bash
nyx-board ticket issue --task T-0004 --role verifier --worktree ~/wt/t4 --head-id head-1 --prestage
```

It sleeps until the builder submits, then is takeable (clock starts then). Without `--prestage` the old
rule stands: a verifier ticket only for a task in `STAGE_1_VERIFY`. With both tickets pre-staged, a task
goes from unlock to Stage 2 without Head touching it.

Everything is checked at take time, as before:

| Rule | Still enforced on a pre-staged ticket |
| --- | --- |
| 3-party gate | The Stage 1 verifier must differ from the builder and from Head (Owner waiver token aside). |
| Hard locks | Checked when the build is submitted and again when it lands. |
| Specialist isolation | The worker must declare the ticket's specialist tag; an untagged task takes no specialist. |
| 2-strike lockout | Locked-out agents and tiers cannot take the ticket. A failed cycle fails its tickets. |
| Model tiers | The worker's model must meet the task's minimum tier. |
| Lane pause | A paused lane hands out nothing (below). |
| One open ticket | Still one open builder and one open verifier ticket per task. |

### Pausing a lane (Owner only)

```bash
nyx-board queue pause  --project my-app --lane fable --owner --reason "5-hour budget nearly spent"
nyx-board queue resume --project my-app --lane fable --owner
```

Both ask for the same typed confirmation code on a real terminal that `owner unhold` asks for. A caller
without a terminal (an agent shell, a script, the MCP server) is refused with `OWNER_TTY_REQUIRED`. The
`--owner` flag is accepted for clarity; the check happens with or without it.

While a lane is paused:

- its tickets cannot be taken or assigned (`LANE_PAUSED`), and `nyx-board-wait` hands nothing out;
- Head can still create tasks and pre-stage tickets in it, ready for the resume;
- work already being built is not interrupted, and its verification and landing carry on;
- Head cannot move a task out of or into the paused lane (that needs the Owner).

Pausing lane `verifier` holds Stage 1 verifier tickets. The `head` lane cannot be paused. Resume takes
effect at once: a worker waiting on the lane gets its ticket within milliseconds.

### Priority

```bash
nyx-board queue priority T-0007 1 --owner              # Owner, on a terminal
nyx-board queue priority T-0007 1 --agent-id head-1    # or the signed-in Head
```

`1` urgent, `2` normal, `3` low. Within a lane, ready tickets are offered retries first (a cycle 2 fix
before fresh work), then by priority, then oldest task first.

### `queue show`

```bash
nyx-board --json queue show --project my-app
```

```json
{
  "project_id": "my-app",
  "lanes": [
    {"lane": "fable", "paused": true, "pause_reason": "5-hour budget nearly spent",
     "paused_at": "2026-12-20T16:08:47+00:00", "staged": 1, "ready": 0, "building": 0,
     "paused_by": "owner"}
  ],
  "tasks": [
    {"id": "T-0004", "state": "STAGED", "lane": "fable", "priority": 1,
     "depends_on": ["T-0001"], "waiting_on": ["T-0001"],
     "ticket": "TK-0009", "worktree": "/srv/wt/t4",
     "title": "Theme tokens", "blocked_by": [], "ticket_ready": false, "active_ticket": null}
  ]
}
```

- `lanes`: every lane that has an unfinished task, plus any paused lane. `staged`, `ready` and `building`
  count that lane's `STAGED`, `QUEUED` and `BUILDING` tasks. `paused_by` is an extra field.
- `tasks`: every `STAGED`, `QUEUED` and `BUILDING` task (add `--all` for tasks in verification and `HELD`
  ones), most urgent first.
  - `waiting_on`: dependencies that have not landed.
  - `ticket`: the pre-staged `ISSUED` builder ticket, or `null`. A task that is being built has
    `ticket: null`; its ticket is in `active_ticket`.
  - `worktree`: the worktree of that ticket (or of the active ticket while building), or `null`.
  - Extra fields: `title`; `blocked_by` (dependencies that are `SUPERSEDED`); `ticket_ready` (the ticket
    can be taken right now); `active_ticket`.

`task list` and `task show` rows carry `depends_on` (list) and `lane` (string); `task show` adds
`waiting_on` and `blocked_by`. `boot` counts `STAGED` in `pipeline_counts`. The MCP server has
`board_queue` (the same answer), and `board_create_task` takes `depends_on` and `lane`.

## `nyx-board-wait`

```bash
bin/nyx-board-wait --lane <lane> [--project P] [--timeout 420]
                   [--claim --agent-id A --model M [--specialist TAG] [--waiver-token TOKEN]]
                   [--since CURSOR]
```

It blocks until the lane has something to do, prints one JSON object and exits 0. There is no polling
gap: the daemon holds the request open and answers on the commit that changes things. Measured on this
machine, a waiter comes back about 30 ms after the build is submitted, Stage 1 passes, or a landing
unlocks its ticket.

It talks to the `nyx-board` beside it (through a symlink too), or to the one named in `NYX_BOARD_CLI`, and
to whichever board that CLI resolves, so `NYX_BOARD_HOME` is honoured. The default project is
`NYX_BOARD_PROJECT`, else the project the current git repo is bound to
(its `nyxus-board.json`); otherwise pass `--project`.

| `--lane` | Returns when |
| --- | --- |
| a builder lane (`opus`, `fable`, `codex`, ...) | the lane has a READY pre-staged ticket: `ISSUED`, its task `QUEUED`, lane not paused |
| `verifier` | a build was submitted and awaits Stage 1 |
| `head` | a task passed Stage 1 and awaits Stage 2 review and landing |
| `any` | any lane that is not paused has a ready builder ticket |

With `--claim` the ticket is taken for `--agent-id` / `--model` in the same step, under every rule
`ticket take` enforces. Two waiters racing for one ticket: exactly one gets it. If the best ticket is not
for this agent (locked out, wrong specialist, tier too low, or it is the builder trying to verify its own
build), it is skipped and the next one is tried; the skipped ones are listed under `skipped`. A specialist
lane needs the worker to say so: `--lane fable --claim ... --specialist fable`.

One job at a time: an agent that calls `--claim` while it still holds an open ticket in the lane (a build
not yet submitted, a verdict not yet given) gets that same ticket back, marked `"resumed": true`, and
nothing new is taken. This also makes a claim safe to repeat when its answer was lost. A waiter that is
killed is noticed by the daemon within a moment, and no ticket is claimed for it.

### Statuses

| `status` | Meaning | What to do |
| --- | --- | --- |
| `TICKET_READY` | A ticket to work on, in `recommended_ticket`. `claimed: true` means `--claim` already took it. | Start work (take it first if `claimed` is false). |
| `VERIFY_READY` | `verifier` lane: a build awaits Stage 1 but Head has not issued a verifier ticket for it. | Ask Head for the ticket. Call again with `--since <cursor>` so the same build is not reported twice. |
| `HEAD_REVIEW_READY` | `head` lane: a task awaits Stage 2. | Review, sign Stage 2, land. |
| `ALL_DONE` | Every task of the lane is `LANDED` or `SUPERSEDED` (as before: also when the lane never had a task). | Stop. |
| `LANE_PAUSED` | The Owner paused the lane. It waited the whole timeout and handed out nothing. | Call again; it returns the moment the lane is resumed. |
| `WAIT_AGAIN` | Nothing yet when the timeout ran out. | Call again. |
| `ERROR` | The board refused the request (unknown project, unknown model). Exit code 1. | Fix the call. |

Every answer has `lane`, `project_id` and `cursor` (the newest event id it saw).

```json
{"status": "TICKET_READY", "lane": "opus", "project_id": "my-app", "cursor": 7, "claimed": true,
 "recommended_ticket": {"id": "TK-0001", "task_id": "T-0001", "role": "builder", "status": "ACTIVE",
                        "assigned_agent_id": "opus-1", "worktree_path": "/work/wt-a",
                        "allowed_write_globs": ["src/api/**"], "...": "the full ticket"},
 "task": {"id": "T-0001", "title": "API schema", "state": "BUILDING", "lane": "opus", "priority": 2,
          "cycle_number": 1, "specialist_tag": null, "depends_on": []},
 "all_matching_tickets": ["TK-0001"], "recent_messages": []}
```

```json
{"status": "VERIFY_READY", "lane": "verifier", "project_id": "my-app", "cursor": 9,
 "task": {"id": "T-0001", "state": "STAGE_1_VERIFY", "...": "..."}, "commit_sha": "1f3a9c2d7b10",
 "builder_agent_id": "opus-1", "all_ready_tasks": ["T-0001"], "recent_messages": [],
 "note": "A build was submitted and awaits Stage 1, but no verifier ticket is issued for it yet. ..."}
```

```json
{"status": "HEAD_REVIEW_READY", "lane": "head", "project_id": "my-app", "cursor": 11,
 "task": {"id": "T-0001", "state": "STAGE_2_HEAD", "...": "..."}, "commit_sha": "1f3a9c2d7b10",
 "stage1_verification": {"id": "VER-0001", "verifier_agent_id": "ver-1", "verdict": "PASS", "...": "..."},
 "all_ready_tasks": ["T-0001"], "recent_messages": [],
 "note": "Stage 1 passed. Review the diff, sign the Stage 2 verdict, then land it."}
```

```json
{"status": "LANE_PAUSED", "lane": "fable", "project_id": "my-app", "cursor": 16, "paused": true,
 "paused_lanes": ["fable"], "pause_reason": "5-hour budget nearly spent",
 "paused_at": "2026-12-20T16:08:47+00:00", "held_back_tickets": ["TK-0002"],
 "remaining_lane_tasks": 1,
 "note": "The Owner paused this lane: no ticket is handed out until it is resumed. Call nyx-board-wait again."}
```

```json
{"status": "WAIT_AGAIN", "lane": "fable", "project_id": "my-app", "cursor": 7,
 "remaining_lane_tasks": 1, "note": "Nothing ready in this lane yet. Call nyx-board-wait again."}
```

```json
{"status": "ALL_DONE", "lane": "opus", "project_id": "my-app", "cursor": 17}
```

```json
{"status": "ERROR", "lane": "opus", "error": {"code": "NOT_FOUND", "message": "Project 'x' not found."}}
```

The same thing without the wrapper: `nyx-board --json queue wait --project P --lane L [...]` (waits) and
`nyx-board --json queue next --project P --lane L [...]` (one look, never waits).

**Against an older board.** If the `nyx-board` it runs has no `queue wait` verb, the script falls back to
the old 5-second polling of `ticket list` and marks its answer `"legacy_polling": true`. `--claim`,
`--since` and `--lane head` are refused there (`QUEUE_DECK_UNAVAILABLE`), never faked.

## New audit events

| Event | On | When |
| --- | --- | --- |
| `TASK_UNSTAGED` | task | `STAGED` to `QUEUED`. Payload: `reason` (`DEPENDENCIES_MET`), `unlocked_by` (the landed task, or `null` after a dependency edit or a janitor repair), `depends_on`, `lane`, `prestaged_ticket_id`. |
| `TASK_STAGED` | task | A `QUEUED` task went back to `STAGED` because a dependency was added. |
| `TASK_DEPENDENCIES_CHANGED` | task | `task depends`. Payload: `previous`, `depends_on`, `waiting_on`. |
| `DEPENDENCY_SUPERSEDED` | task | A dependency of this task was closed `SUPERSEDED`. Payload: `superseded_task_id`. |
| `TASK_LANE_CHANGED` | task | `queue lane`. |
| `TASK_PRIORITY_CHANGED` | task | `queue priority`. |
| `LANE_PAUSED`, `LANE_RESUMED` | lane | `queue pause`, `queue resume`. |

`TASK_CREATED` now also records `state`, `lane`, `depends_on` and `waiting_on`; `TICKET_ISSUED` records
`task_state` and `prestaged`; `BUILD_SUBMITTED` records `prestaged_verifier_ticket_id`. Alerts gain the
type `DEPENDENCY_SUPERSEDED`.

## Worked example: one project, three lanes

A settings-page redesign, split so that three kinds of worker can run side by side and nobody waits for
Head between steps.

```
T-0001  API schema            lane opus    (no dependencies)
T-0002  Theme tokens          lane fable   after T-0001        specialist fable
T-0003  CLI wiring            lane codex   after T-0001
T-0004  Settings page         lane fable   after T-0002        specialist fable
T-0005  End-to-end tests      lane opus    after T-0003, T-0004
```

**1. Head files the plan.** Only T-0001 starts `QUEUED`; the rest start `STAGED`.

```bash
B="nyx-board"; P="--project my-app --agent-id head-1"
$B task create $P --title "API schema"       --evidence "..." --path 'src/api/**'
$B task create $P --title "Theme tokens"     --evidence "..." --specialist fable --depends-on T-0001
$B task create $P --title "CLI wiring"       --evidence "..." --lane codex       --depends-on T-0001
$B task create $P --title "Settings page"    --evidence "..." --specialist fable --depends-on T-0002
$B task create $P --title "End-to-end tests" --evidence "..." --depends-on T-0003 --depends-on T-0004
```

**2. Head pre-stages a builder and a verifier ticket for each task**, each in its own worktree.

```bash
for n in 1 2 3 4 5; do
  $B ticket issue --task T-000$n --role builder  --worktree ~/wt/t$n --head-id head-1 --write-glob '...'
  $B ticket issue --task T-000$n --role verifier --worktree ~/wt/t$n --head-id head-1 --prestage
done
$B queue show --project my-app      # opus: 1 ready, 1 staged · fable: 2 staged · codex: 1 staged
```

**3. Each worker runs one loop.** The builder's loop is: wait and claim, build, submit, repeat.

```bash
nyx-board-wait --project my-app --lane opus  --claim --agent-id opus-1  --model claude-opus-5-5
nyx-board-wait --project my-app --lane fable --claim --agent-id fable-1 --model <fable model> --specialist fable
nyx-board-wait --project my-app --lane codex --claim --agent-id codex-1 --model gpt-5-codex
nyx-board-wait --project my-app --lane verifier --claim --agent-id ver-1 --model claude-sonnet-5-5
nyx-board-wait --project my-app --lane head
```

`--model` must be a name the board can place in a tier (`nyx-board models list`); a model it does not
know is refused with `ERROR` until it is registered with `nyx-board models set`.

**4. What happens, with no Head step in between:**

1. `opus-1` gets T-0001 at once. `fable-1` and `codex-1` wait: their tickets exist but their tasks are
   `STAGED`.
2. `opus-1` submits. `ver-1` returns within milliseconds holding T-0001's verifier ticket. `opus-1` calls
   `nyx-board-wait` again and waits (T-0005 is still `STAGED`).
3. `ver-1` passes Stage 1. Head's waiter returns `HEAD_REVIEW_READY`.
4. Head signs Stage 2 and lands T-0001. In that same transaction T-0002 and T-0003 become `QUEUED`;
   `fable-1` and `codex-1` return with their tickets already taken.
5. T-0002 lands and unlocks T-0004 for `fable-1`. T-0003 lands; T-0005 stays `STAGED` until T-0004 lands
   too, then `opus-1` gets it.
6. When a lane has nothing left, its waiter answers `ALL_DONE`.

**If the Owner wants fable to stop for a while:** `nyx-board queue pause --project my-app --lane fable
--owner --reason "..."`. `fable-1` finishes what it is building; its next `nyx-board-wait` reports
`LANE_PAUSED` and hands out nothing. `opus` and `codex` carry on. `queue resume` and `fable-1` has its
ticket again.

**If a build fails Stage 1:** as before, the cycle's tickets are failed and the task returns to `QUEUED`
(or is held after two strikes). Head issues the next cycle's tickets; the lane's waiter picks the retry up
ahead of fresh work.

## Adopting it on the live board (for the Owner and Head)

These are instructions. Nothing here has been run against the live board.

**Before the day**

1. Have this branch verified and landed through the normal gate (Stage 1 verifier, Stage 2 Head). It
   changes `src/nyxus_board/` and adds `bin/nyx-board-wait`.
2. Find how the live commands are installed. `~/.local/bin/nyx-board`, `nyx-board-mcp`, `nyx-board-daemon`
   and `nyx-board-wait` are either links into `~/Projects/nyxus-board` or copies. Links follow the repo;
   copies must be replaced by the Owner. `nyx-board-wait` must sit beside a Queue Deck `nyx-board`, or
   have `NYX_BOARD_CLI` point at one.

**Cutover (a few minutes, at a quiet moment)**

1. Let running work reach a resting point: no build half-submitted, no landing in progress.
2. Back up the database (the Owner runs this; agents do not). This form is safe while the daemon is
   running, which matters because the daemon cannot be relied on to stay stopped: any `nyx-board` call,
   MCP server or `nyx-board-wait` loop starts it again by itself.

```bash
python3 - <<'PY'
import sqlite3, time, pathlib
src = pathlib.Path.home() / ".nyxus/control/board.db"
dst = src.with_name("board.db.pre-queue-deck-" + time.strftime("%Y%m%d-%H%M"))
a = sqlite3.connect(f"file:{src}?mode=ro", uri=True); b = sqlite3.connect(dst)
a.backup(b); b.close(); a.close(); print("backup written:", dst)
PY
```

3. Put the new code in place (update the live repo checkout, or replace the copies in `~/.local/bin`).
   A running daemon keeps the old code in memory until it is restarted.
4. Restart the daemon: `nyx-board daemon stop`, then `nyx-board daemon start` (or let the next call start
   it). The first new daemon to open the database upgrades it to schema 6: the `tasks` table is rebuilt
   in one transaction to allow `STAGED` and to add `depends_on_json` and `lane`, and the `lane_pauses`
   table is created. Every existing row is kept. Existing tasks get no dependencies and the lane their
   specialist tag implies (else `opus`). If the copy fails, the transaction is rolled back, the old table
   is left as it was, and the daemon does not start.
   If the daemon is managed by a systemd user unit, restart it the way that unit is normally restarted.
5. Check:

   ```bash
   nyx-board daemon status
   nyx-board boot --project my-app            # Pipeline line now starts with STAGED=0
   nyx-board --json queue show --project my-app
   nyx-board task list --project my-app       # same tasks, same states as before
   ```

6. Restart every long-running client so it loads the new code: each agent's MCP server
   (`nyx-board-mcp`, restarted with its agent session), the dashboard, and any `nyx-board-wait` still
   running from before (stop and start it; the new one answers on events).
7. Head signs in again if the lease lapsed during the stop.

**Rolling back**

- Before any task has been `STAGED`: put the old code back and restart the daemon. The old code runs on
  the upgraded database (the extra columns and table are ignored) and writes the version marker back to
  5. This was tried on a temporary copy: the base commit read, listed and created tasks on a schema 6
  file.
- After `STAGED` tasks exist, the old code must not be used on this database: it does not unlock anything
  when a task lands. Either go forward again, or stop every client, stop the daemon and put the backup
  from step 2 back in place of `board.db` (losing what happened since).

**Using it gradually**

Nothing changes for a project until Head uses `--depends-on`, `--lane`, a pre-staged ticket or
`--prestage`. Existing runbooks keep working: `nyx-board-wait --lane opus|fable|verifier|any` returns the
same statuses as before, only sooner, and always exits 0 for them.

Things to tell the agents once it is live:

- Builders: after `ticket submit-build`, call `nyx-board-wait --lane <yours> --claim --agent-id <you>
  --model <model>` (plus `--specialist fable` in the fable lane) to go straight to the next job.
- Verifier: `nyx-board-wait --lane verifier --claim --agent-id <you> --model <model>`.
- Head: `nyx-board-wait --lane head` between reviews, and pre-stage tickets as in the worked example.

## Limits and behaviours worth knowing

- **One process owns the database.** Waiters are woken by commits made through the daemon. A write made
  by another process on the same file is still noticed, within about 0.15 s. If an older `nyx-board`
  lands a task on an upgraded database, nothing unlocks at that moment; the daemon's janitor releases any
  task left `STAGED` with all dependencies landed on its next sweep (every 15 s).
- **A long wait is a chain of short ones.** The daemon holds one request for at most 25 s; the CLI strings
  them together until `--timeout`. A daemon restart during a wait is retried until the timeout.
- **Ticket time-to-live for `QUEUED` tasks** is unchanged: it runs from issue. A ticket pre-staged for a
  lane that stays busy longer than its `--ttl` expires and must be issued again.
- **Head still dispatches retries.** After a failed cycle the next builder and verifier tickets are
  issued by Head; they can be pre-staged again as soon as the task is back in `QUEUED`.
- **`VERIFY_READY` without a ticket** means Head did not pre-stage a verifier ticket. The verifier still
  needs one (or an Owner waiver) to submit a verdict.
- **`ALL_DONE` for an empty lane.** As with the old helper, a lane in which no unfinished task exists
  answers `ALL_DONE`, including a lane no task was ever filed under. Start workers after Head has filed
  the plan.
- **The dashboard** shows `STAGED` tasks as `[STAGED]` rows; it has no lane or pause controls yet.
