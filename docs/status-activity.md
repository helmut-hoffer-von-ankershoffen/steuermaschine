# `sm status --activity`: the bead part of the JSON contract

`sm --format json status --activity` answers pull requests, releases, a trend and `beads`, the figures of the bead
tracker; the heinzel-sm plugin's Quality card reads `beads`. Field names never change; new fields may be added.
`beads.contract` names the version of this part: absent before version 2.

| Field | Meaning |
| --- | --- |
| `contract` | 2: this table. |
| `tracker` | The tracker every bead figure comes from: `beads`. |
| `read` | `false` when the tracker could not be read or answered no bead at all; the reason is in the answer's `unknown`. Then `open_bugs_by_priority` and `bugs_by_status` are empty, `open_by_kind` has no `bug`, and every other bead figure is 0, not a count. |
| `open_bugs_by_priority` | The bugs not closed (status `open`, `in_progress` or `blocked`), by priority `P0` to `P3` (P4 counts as P3). |
| `bugs_by_status` | The same bugs split by status: `{"open": {"P0": n, ...}, "in_progress": {...}, "blocked": {...}}`. |
| `bug_history[]` | One row per local day, oldest first, the last 90 days: `date`, `P0` to `P3` (bugs not closed at the end of that day, rebuilt from created and closed times with each bug's current priority), `opened` and `closed` (bugs created and closed on that day). |
| `open_by_priority`, `open_by_kind` | Every bead not closed, by priority and by kind. |

The answer is kept for `status_activity_cache_seconds`; an answer with `unknown` (such as an unread tracker) is never kept,
and a kept answer without `beads.contract` (an older sm) is read again. The tracker's list is parsed from its stdout
alone: a warning on stderr does not make it unreadable.
