# Nyxus Pocket v2: diffs, proposals and sparklines on the phone

`nyxus_board32/pocket_rich.py` adds three read-only views to Nyxus Pocket:

- **Commit diffs.** Who, when, what, and every changed file as a card that
  folds, with line numbers, green and rose lines, and coloured code.
- **Proposals.** What the agents suggested, grouped by status, with the exact
  command that decides each one, ready to copy.
- **Vitals and velocity.** CPU, GPU, RAM and VRAM over the last few minutes,
  and tasks landed per day over the last 14.

It is one module: Python 3.11+ standard library, no packages, and a page that
loads nothing from the internet. `pocket.py` still owns the server, the PIN
and the page.

> **Status:** the module, its look and its script are finished and tested, but
> **not switched on**. `pocket.py` needs the lines under [Wire-in](#wire-in)
> first. Until then the running Pocket is unchanged.

## How it fits together

```
phone ── HTTPS (tailscale serve) ── pocket.py ── host, account and PIN checks
                                       │
                                       └─ handle_rich_route(path, query, ctx)
                                             │            └─ RichContext: four callables
                                             │                 repo_for      project → its folder
                                             │                 proposals_for nyx-board --json proposals
                                             │                 vitals        Vitals.snap
                                             │                 tasks         Board.snap["tasks"]
                                             ├─ read:   get_commit_diff · normalize_proposals · sparkline_data   → JSON
                                             └─ render: render_diff_html · render_proposals_html
                                                        · render_vitals_panel_html · render_sparkline_svg        → HTML
```

Reading and rendering are separate, so `/api/…` and `/fragment/…` always show
the same data. `context_for(desk)` builds the context from Pocket's own `Desk`
and samples the vitals every two seconds, because `vitals.py` keeps no memory
history. That thread ends when the context does.

## Endpoints

All are `GET`, and all need Pocket's signed-in session.

| Path | Parameters | Answer |
|---|---|---|
| `/api/diff` | `sha` (required), `project` | the commit as JSON |
| `/api/proposals` | `project`, `status`, `severity` | proposals as JSON, in groups |
| `/api/sparklines` | none | vitals and velocity as JSON |
| `/fragment/diff` | as `/api/diff` | the same, as HTML |
| `/fragment/proposals` | as `/api/proposals` | the same, as HTML |
| `/fragment/sparklines` | none | the same, as HTML |

- `project` is a project's name or its board id. Left out, it is the project
  that is open. Naming one does not switch the phone to it.
- `sha` is 7 to 40 hex digits. Branch names, ranges and paths are refused.
- `status` and `severity` take one or more names, separated by commas.
- An error is `{"error": "…"}`, or a card with the same words, with status 400
  (bad request), 403 (locked), 404 (no such thing), 502 to 504 (git or the
  board did not answer).
- Text in the JSON is **not** HTML-escaped. Put it on a page with
  `textContent`, or use the fragments, where everything is escaped.

**Status names.** The board has its own five; the phone uses plainer ones:

| Phone | Board | Meaning |
|---|---|---|
| `OPEN` | `HEAD_REVIEWED` | Head has looked at it; it waits for you |
| `NEW` | `NEW` | nobody has reviewed it |
| `DEFERRED` | `DEFERRED` | put off; can still be decided |
| `ACCEPTED` | `OWNER_APPROVED` | approved, and now a task |
| `REJECTED` | `DISMISSED` | dismissed |

`nyx-board proposals --status OPEN` means `NEW` and `HEAD_REVIEWED` together.
The same thing here is `status=NEW,OPEN`. Severity (`high`, `med`, `low`) is
the board's `impact`.

## On the phone

One column, sized for an iPhone held upright. Long paths and long code lines
wrap; nothing scrolls sideways.

```
┌───────────────────────────────┐  ┌───────────────────────────────┐
│ COMMIT                9f2c1ab │  │ (All 7) (Open 1) (New 3) …    │
│ Teach it to count             │  │ (Any severity) (high 3) …     │
│ Ada Example · Mar 4, 3:06 PM  │  │ Reviewed by Head, waiting   1 │
│ 2 files  +12 −3  ▇▇▇▇▇▁       │  │ ┃ PRP-0003             [low]  │
│ › Full message                │  │ ┃ Idea title                  │
├───────────────────────────────┤  │ ┃ builder-1 · model · T-0001  │
│ ⌄ app/main.py          +12 −3 │  │ ┃ The reasoning… Read all     │
│ line 14 · def count():        │  │ ┃ │ Head says: bring to you   │
│   14     total = 0            │  │ ┃ › Decide it on the computer │
│   15   − return None          │  │ ┃   nyx-board decide-… [Copy] │
│      15 + return total        │  ├───────────────────────────────┤
├───────────────────────────────┤  │ VITALS & VELOCITY  last 5 min │
│ › docs/notes.md         +1 −0 │  │ CPU  23% ╱╲__  GPU  41% __╱╲  │
└───────────────────────────────┘  │ Landed per day  4  ╱╲_╱╲╱     │
                                   └───────────────────────────────┘
```

- The first three files start open if they are short; the rest are folded.
- Decided proposals start folded, and at most 40 cards are drawn per group.
- The percentage curves always run from 0 to 100, so a quiet machine looks
  quiet. The velocity curve runs from 0 to its best day.
- **Decisions are not made from the phone.** The board takes
  `decide-proposal` only from the Owner at a real terminal, so the card gives
  you the command to run there. No command is offered for an id that is not
  exactly `PRP-` and digits.

## What it will not do

- **Run anything but git's own reader.** Git is started directly, never
  through a shell, only to `show` one commit whose name has been checked. The
  repository's config is overruled wherever it could start a program
  (external diff, textconv, pager, signature check, fsmonitor, hooks), and
  git may not use the network. `GIT_*` variables are dropped.
- **Send an endless diff.** It stops at 128 KB or 2,000 lines, a line at
  1,000 characters, and git at 10 seconds. The page says when it was cut. The
  totals and the list of files still cover the whole commit.
- **Trust what it shows.** Commit messages, names, paths, code and proposals
  are all escaped. Invisible characters and ones that reorder text appear as
  `‹U+202E›`, so code cannot look different from what it is.
- **Show private things.** A locked project is refused. A locked path inside
  an open project is listed without its contents. Unlock-token strings are
  replaced by `unlk_[hidden]`. Authors' e-mail addresses are not sent as part
  of the header, though a commit message is shown as written.
- **Search for passwords.** Apart from unlock tokens, a secret somebody
  committed is shown like any other line.
- **Loosen the page's security policy.** There is no inline style or script.

## Wire-in

Five lines in `pocket.py` turn on the endpoints, the look and the script:

```python
from . import pocket_rich                                             # 1  with the other imports

def make_handler(pk):
    cfg, desk, gate = pk.cfg, pk.desk, pk.gate
    rich = pocket_rich.context_for(desk)                              # 2

        # in do_GET, in the `static` table, instead of the plain APP_JS and APP_CSS:
        "/app.js": (APP_JS + pocket_rich.POCKET_RICH_JS, …),          # 3
        "/app.css": (APP_CSS + pocket_rich.POCKET_RICH_CSS, …),       # 4

        # in do_GET, AFTER the session check, just above the last "not found":
        if u.path in pocket_rich.RICH_ROUTES:                         # 5
            return self._send(*pocket_rich.handle_rich_route(u.path, q, rich))
```

The session check must come first: `handle_rich_route` does not know who is
asking.

Then place the views where they belong in `APP_JS`. `NyxRich.panel(path, every)`
returns a node that loads itself, and reads again when it is older than
`every` milliseconds. It is the same node on every redraw, so Pocket's
three-second refresh does not fold what you opened:

```js
NyxRich.panel('/fragment/sparklines', 3000)                                                 // in vNow
NyxRich.panel('/fragment/proposals?project=' + encodeURIComponent(st.project.name), 60000)  // a tab of its own
NyxRich.diff(st.project.name, sha)                                                          // in a sheet
```

`/api/state` does not send commit SHAs today, so the page needs one from
somewhere (a ticket's `commit_sha`, for example) before it can offer a diff.

## Tests

```
python3 tests/test_pocket_rich.py
```

Real throwaway git repositories, a stand-in `nyx-board`, and Pocket's real
handler on 127.0.0.1. It covers SHA checks, every kind of change, both caps, a
repository whose config tries to start programs, hostile text in every field,
locked paths, filters, the curve, and the sign-in in front of it all.

`tests/run_all.sh` does not run this suite yet. Add:

```
run "Nyxus Pocket v2 rich views"         python3 tests/test_pocket_rich.py
```
