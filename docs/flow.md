# Where every change stands

`sm flow` shows each change on its way through eight stations: asked, building, review, checks, merge queue, main, release candidate,
released. It names what is held up and why, who works on it, what a release candidate holds and which station takes the most time.

It reads files of this Mac only. It asks neither GitHub nor the tracker (only `--backfill` asks GitHub, for verdicts), so it answers at once, offline too. What sm cannot know is
empty in the JSON and named under `Not known` in the text. It is never a guess and never a 0.

```sh
sm flow                      # the last 24 hours
sm flow --hours 72           # another window for times, counts and finished changes
sm --format json flow        # the contract below
sm flow --backfill           # once: fill the record from the last 14 days; a second time adds nothing
```

## The record

`flow/YYYY-MM.jsonl` in sm's state directory: one line per step, only ever added to. A crash in the middle of a line costs that line. The
step itself goes on when its line cannot be written, with one line on stderr. The files are private (0600).
The oldest months go when all together pass 5 MB. This month and the one before always stay: a month that has reached 1.5 MB takes no more
lines about agents, only steps, which are about 1 MB a month. Steps are never dropped, so two very busy months can pass 5 MB.

| Field | What it is |
| --- | --- |
| `at` | When the step happened, in seconds since 1970. |
| `step` | A station (`asked`, `building`, `review`, `checks`, `queue`, `main`), `closed`, a step of a version (`cut`, `published`, `accepted`, `rejected`, `promoted`), or `agent`. |
| `repo`, `pr`, `bead`, `branch`, `sha`, `title` | What the writer of the line knows; the rest is left out. |
| `folder` | The worktree the work is in, only one that is on this disk; for any other folder `outside a worktree`, never its name. |
| `version`, `plugin`, `tagged`, `holds` | Of a version: what it holds, as numbers of pull requests, from git at the cut. Empty: nothing. Left out: git could not say it; a later line can. |
| `members`, `titles` | Of a combined pull request: those it stands for. |
| `last` | `true`: no release will ever hold this change, main is its end. |
| `verdict`, `failed_cut` | `true`: of `accepted` and `rejected`, the verdict of the release tail, or of `rejected` a cut that failed. Without one such a line does not count (see below). |
| `from` | `backfill`: found later, not written when it happened. |

Who writes it:

| Where | Step |
| --- | --- |
| `sm work add`, a claim or a phase set by hand, `sm work done` | `asked`, `building`, `review`, `closed` |
| `sm ship` | `review`, with issue, branch, head and pull request together: from here on the issue travels along |
| the merge queue | `checks` (again with every new head), `queue` (green, waits for its turn), `main` with the commit |
| the command guard (`sm guard git`) | `agent`, when an agent begins, comes back after 15 minutes or changes its folder |
| the queue's loop, after a tick, at most every two minutes | what git and the answers kept of GitHub say and the record does not: merges past the queue, versions and what they hold; the verdicts of new candidates |

The look of the queue's loop never delays a merge: it comes after the tick and without its lock, takes at most 10 seconds and ends at once
when the queue has work. The next one goes on where it stopped and does not ask git again about what the record has.

`accepted` and `rejected` are only the verdict of the candidate's release tail, as its first attempt wrote it to `acceptance.json` on the
release, at the time that file names. TestFlight taking the upload is no verdict. A look of the queue's loop reads the file for at most
2 published candidates without a verdict, the newest first, only within 24 hours of publication; `sm flow --backfill` reads it once for
those of its 14 days, within 90 seconds. What sm reads elsewhere (`sm why VERSION`, `sm status`) is kept in `flow/verdicts/` and used too.
Until a verdict is read, the candidate stays `published`, in the text of `sm flow` "being tested". `sm flow` itself asks GitHub nothing.
`rejected` with `failed_cut: true` is a candidate whose cut failed and that never became a release: its changes go to the next one.
Lines of these two steps with neither mark, which an earlier sm wrote, stay in the file and do not count.

The guard sees every command of an agent. It keeps the session, the agent, its role, the folder and the branch, at most once a minute
in `flow/agents/`, and never the command.

## The JSON, format 1

Fields may be added. None changes its meaning; a change that breaks a reader gets another `format`.

- `as_of`, `since`: the window. Times are ISO 8601 in UTC.
- `stations[]`: the eight in order, each with `id`, `title`, `count` (empty when its source could not be read, never 0 then),
  `oldest_minutes`, `median_minutes` (the usual time there, of what left in the window), `median_before` (the same over the seven days
  before) and `left`. A time counts only when both ends are known.
- `items[]`, at most 200: `key` (stays the same while the change travels), `title`, `station`, `since`, `trail[]` of `{station, at}`, oldest
  first; the last entry is the present station with the time of `since`. Also `kind`, `priority`, `repo`, `stuck` (why it is held up), `bead`,
  `branch`, `pr`, `sha`, `version`, `worker` (a key of `workers[]`) and `asked_by`.
- `workers[]`: `key`, `kind` (`agent`, `machine`, `vm`, `loop`), `title`, `state` (`busy`, `idle`, `off`), `doing` (the key of a change), `place`,
  `since`, `note`, and for a machine `places`, the virtual machines it can run now.
- `candidates[]`: `version`, `state` (`building`, `published`, `accepted`, `rejected`), `at` (when it reached that state), `began`, `published`
  and `holds[]`, keys of changes. A rejected one keeps what it held; its changes go back to main and into the next one.
  One that failed and is published after all is `published`. A combined pull request is not listed: its members are the changes.
- `hours[]`: `at`, `merged`, `candidates`, `bugs_opened`, `bugs_closed`.
- `measures`: each `{now, before, target, unit}`: `lead_time` and `ask_to_candidate` (`min`), `candidates_per_hour` (`per hour`), `first_try_green`
  (`share`), `reruns_per_merge` (`per merge`), `bugs_open` and `bugs_found_by_owner` (`bugs`), `agents_busy` (`agents`), `vms_busy` (`VMs`).
- `slowest`: `station` and its `share` of the usual time. Only a station that at least 5 changes left in the window can be named; with none, `slowest` is
  empty and the text has no such line. `gaps[]`: what is not known, one sentence each.

## What it cannot know

- `reruns_per_merge` is always empty: nothing on this Mac counts how often a run was started again.
- Runners of GitHub do not appear as workers: sm keeps only the jobs of our own machines.
- An agent on another Mac is seen only there.
- The machines are as old as the last `sm status --runners`, the issues as old as the copy of the tracker; past a quarter of an hour
  the text says so.
