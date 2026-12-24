# Where every change stands

`sm flow` shows each change on its way through eight stations: asked, building, review, checks, merge queue, main, release candidate,
released. It names what is held up and why, who works on it, what a release candidate holds and which station takes the most time.

It reads files of this Mac only. It asks neither GitHub nor the tracker, so it answers at once, offline too. What sm cannot know is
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
Together they stay under 5 MB: the oldest months go first, this one and the one before stay.

| Field | What it is |
| --- | --- |
| `at` | When the step happened, in seconds since 1970. |
| `step` | A station (`asked`, `building`, `review`, `checks`, `queue`, `main`), `closed`, a step of a version (`cut`, `published`, `accepted`, `rejected`, `promoted`), or `agent`. |
| `repo`, `pr`, `bead`, `branch`, `sha`, `title`, `folder` | What the writer of the line knows; the rest is left out. |
| `version`, `plugin`, `tagged`, `holds` | Of a version: what it holds, as numbers of pull requests, from git at the cut. |
| `members`, `titles` | Of a combined pull request: those it stands for. |
| `last` | `true`: no release will ever hold this change, main is its end. |
| `from` | `backfill`: found later, not written when it happened. |

Who writes it:

| Where | Step |
| --- | --- |
| `sm work add`, a claim or a phase set by hand, `sm work done` | `asked`, `building`, `review`, `closed` |
| `sm ship` | `review`, with issue, branch, head and pull request together: from here on the issue travels along |
| the merge queue | `checks`, `queue` (green, waits for its turn), `main` with the commit |
| the command guard (`sm guard git`) | `agent`, when an agent begins, comes back after 15 minutes or changes its folder |
| the queue's tick, every two minutes | what git and the answers kept of GitHub say and the record does not: merges past the queue, versions and what they hold |

The guard sees every command of an agent. It keeps the session, the agent, its role, the folder and the branch, at most once a minute
in `flow/agents/`, and never the command.

## The JSON, format 1

Fields may be added. None changes its meaning; a change that breaks a reader gets another `format`.

- `as_of`, `since`: the window. Times are ISO 8601 in UTC.
- `stations[]`: the eight in order, each with `id`, `title`, `count`, `oldest_minutes`, `median_minutes` (the usual time there, of what left
  in the window), `median_before` (the same over the seven days before) and `left`. A time counts only when both ends are known.
- `items[]`, at most 200: `key` (stays the same while the change travels), `title`, `station`, `since`, `trail[]` of `{station, at}`, oldest
  first; the last entry is the present station with the time of `since`. Also `kind`, `priority`, `repo`, `stuck` (why it is held up), `bead`,
  `branch`, `pr`, `sha`, `version`, `worker` (a key of `workers[]`) and `asked_by`.
- `workers[]`: `key`, `kind` (`agent`, `machine`, `vm`, `loop`), `title`, `state` (`busy`, `idle`, `off`), `doing` (the key of a change), `place`,
  `since`, `note`, and for a machine `places`, the virtual machines it can run now.
- `candidates[]`: `version`, `state` (`building`, `published`, `accepted`, `rejected`), `at` (when it reached that state), `began`, `published`
  and `holds[]`, keys of changes. A rejected one keeps what it held; its changes go back to main and into the next one.
- `hours[]`: `at`, `merged`, `candidates`, `bugs_opened`, `bugs_closed`.
- `measures`: each `{now, before, target, unit}`: `lead_time` and `ask_to_candidate` (`min`), `candidates_per_hour` (`per hour`), `first_try_green`
  (`share`), `reruns_per_merge` (`per merge`), `bugs_open` and `bugs_found_by_owner` (`bugs`), `agents_busy` (`agents`), `vms_busy` (`VMs`).
- `slowest`: `station` and its `share` of the usual time. `gaps[]`: what is not known, one sentence each.

## What it cannot know

- `reruns_per_merge` is always empty: nothing on this Mac counts how often a run was started again.
- Runners of GitHub do not appear as workers: sm keeps only the jobs of our own machines.
- An agent on another Mac is seen only there.
- The machines are as old as the last `sm status --runners`, the issues as old as the copy of the tracker; past a quarter of an hour
  the text says so.
