# Where every change stands

`sm flow` shows each change on its way through eight stations: asked, building, review, checks, merge queue, main, release candidate,
released. It names what is held up and why, who works on it, what a release candidate holds and which station takes the most time.

It reads files of this Mac only. It asks neither GitHub nor the tracker (only `--backfill` asks GitHub, for verdicts), so it answers at once, offline too. What sm cannot know is
empty in the JSON and named under `Not known` in the text. It is never a guess and never a 0.

```sh
sm flow                      # the last 24 hours
sm flow --hours 72           # another window for times, counts and finished changes
sm --format json flow        # the contract below
sm flow --history            # the same numbers for each of the last 7 days; --days 30 or 90 for more, --days 1 for each hour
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
| `says` | Of `review`, when `sm ship` opened the pull request: the first sentence of its description (see `items[]`). |
| `folder` | The worktree the work is in, only one that is on this disk; for any other folder `outside a worktree`, never its name. |
| `version`, `plugin`, `tagged`, `holds` | Of a version: what it holds, as numbers of pull requests, from git at the cut. Empty: nothing. Left out: git could not say it; a later line can. |
| `members`, `titles` | Of a combined pull request: those it stands for. |
| `last` | `true`: this change waits for no release, main is its end: of the plugins' repository what changes no plugin, or only the tests of one. |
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
- `items[]`, at most 200: `key` (stays the same while the change travels; a branch an agent works on before an issue or a pull request
  names it has a key of its own, `w:BRANCH`, until then; its title is its newest commit), `title`, `station`, `since`, `trail[]` of `{station, at}`, oldest
  first; the last entry is the present station with the time of `since`. `says` is what the change does in a person's words, at most 140
  characters: the first sentence of the pull request's description as `sm ship` published it, without Markdown and without lines that only
  name other pull requests; else the title of an issue the owner asked for himself. It is left out when there is neither, and when the
  sentence names an address, a login, a link, a path, a commit or code. No request to GitHub is made for it. Also `kind`, `priority`, `repo`, `stuck` (why it is held up), `bead`,
  `branch`, `pr`, `sha`, `version`, `worker` (a key of `workers[]`) and `asked_by`. `author_is_bot` is a boolean
  for the item's pull request when the activity cache knows its GitHub author type, otherwise `null`.
- `workers[]`: `key`, `kind` (`agent`, `machine`, `vm`, `loop`), `title`, `state` (`busy`, `idle`, `off`), `doing` (the key of a change), `place`,
  `since`, `note`, and for a machine `places`, the virtual machines it can run now.
- `candidates[]`: `version`, `state` (`building`, `published`, `accepted`, `rejected`), `at` (when it reached that state), `began`, `published`
  and `holds[]`, keys of changes. A rejected one keeps what it held; its changes go back to main and into the next one.
  One that failed and is published after all is `published`. A combined pull request is not listed: its members are the changes.
- `hours[]`: `at`, `merged`, `candidates`, `bugs_opened`, `bugs_closed`.
- `measures`: each `{now, before, target, unit, cases}`; `before` is the same over the seven days before the window, `cases` how many changes or
  checks `now` is made of. `candidates_per_hour` (`per hour`, only the hours from 7 to 23 in Berlin), `first_try_green` (`share`, whole days: yesterday and
  today), `reruns_per_merge` (`per merge`), `bugs_open` and `bugs_found_by_owner` (`bugs`; its `before` is the average for a window as long as this one),
  `agents_busy` (`agents`), `vms_busy` (`VMs`).
- Two of them are medians in `min` until a change could be installed first, in a release candidate or a release. `lead_time` begins with the work on it,
  `ask_to_candidate` with the ask. They are not made of the same changes: a pull request without an issue was never asked for, so it is only in the first.
- `slowest`: `station` and its `share` of the usual time. Only a station that at least 5 changes left in the window can be named; with none, `slowest` is
  empty and the text has no such line. `gaps[]`: what is not known, one sentence each. `unlisted`: how many changes `stations` count and `items`, at
  most 200, leave out.

## The history, `sm --format json flow --history --days 30`

The same numbers over time, by the same functions; nothing is computed twice in two ways. The last value of every list is now, the one `sm flow` shows.

- `days` (1 to 90) and `bucket`: `day`, or `hour` with `--days 1`. `slots[]`: `{since, until}` of each point, the oldest first. A day is a calendar day
  in Berlin; the last slot is the 24 hours up to now, or the hour that is not over. `since`: when the record of the changes begins.
- `measures`: each `{unit, target, since, values[], cases[]}` with one value per slot. `since`: from when on there are records of this one.
  `reruns_per_merge` is not there: nobody measures it.
- `stations[]`: `id`, `title`, `counts[]` (how many changes were there, on average over the slot; of `released` how many were released), `minutes[]` (the
  usual time there) and `left[]` (how many changes that is made of).
- With `hour`, a time, a rate or a sum is that of the 24 hours before the end of the slot: what `sm flow` said then. An hour alone has too few changes.
  `first_try_green` is counted by the day and has only its last value there.
- A slot that nobody recorded, or not from its beginning, is `null`, and so is a median of nothing. It is never 0 and never a guess.
- Bugs come from the tracker, which knows them from its beginning. An issue that is put off now counts at no time, nobody notes since when it is.
  A pull request the backfill found closed counts nowhere after its last step: it was closed by then, nobody knows when.
- What needs a release candidate (`lead_time`, `ask_to_candidate`, `candidates_per_hour`, the stations `main` and `candidate`) begins with the first
  candidate the record knows, which can be later than `since` of the record.
- How many agents and virtual machines were at work is kept only since sm notes it: `flow/at-work-YYYY-MM.jsonl` gets a line from the queue's loop when a
  number changed, at most every five minutes, else once an hour. The value of a slot is the average; `null` when less than half of it is known.

## What it cannot know

- `reruns_per_merge` is always empty: nothing on this Mac counts how often a run was started again.
- How many agents and virtual machines were at work before sm noted it.
- Runners of GitHub do not appear as workers: sm keeps only the jobs of our own machines.
- An agent on another Mac is seen only there.
- The machines are as old as the last `sm status --runners`, the issues as old as the copy of the tracker; past a quarter of an hour
  the text says so.
