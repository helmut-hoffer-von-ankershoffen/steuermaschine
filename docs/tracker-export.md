# The tracker's export

`tracker.json` in sm's state directory (`sm self config` shows it as `state`) holds every bead. Each command that reads the
tracker reads this file, so none waits for the tracker's lock, which a sync with GitHub holds for minutes. The code is
`plugins/heinzel/src/steuermaschine_heinzel/native/tasks_lib/export.py`.

The file is private (mode 0600) and never leaves the Mac: it has the words of every bead. It is written beside its place and
renamed, so a reader sees a whole file or the one before.

## What is in it

| Key | What it is |
| --- | --- |
| `format` | 1. Another number: do not read it. |
| `taken_at` | When the tracker was asked (ISO 8601, UTC). Every write that ended before is in the file. |
| `state` | The state of the database it was made from: the root hash in Dolt's manifest. Every write changes it, also one by bd or by an older sm; no read does. |
| `tracker` | The directory of the tracker. A file of another one is not used. |
| `digest` | SHA-256 of the beads. The same digest, the same beads. |
| `beads` | Every bead as `bd export` prints it, closed ones and comments included, plus `parent`; in the order of `bd list`. |
| `ready` | The ids `bd ready` names: by priority, within one what the owner wants next (`next`, oldest `next_at` first), then in the tracker's order; `null` when that could not be read. |
| `remote`, `kv`, `unpushed` | Whether this copy syncs, each Mac's last sync, and the commits that the remote lacks (`null`: the tracker did not say). |

## When it is renewed

- After every write sm makes, so the next read shows it.
- After every pull, right before every push (the push holds the tracker, and the reads have what is new meanwhile) and after it.
- By the queue's tick, before its alarms, and by `sm daemon tick` on every Mac, when it is older than two minutes or something was
  written since.
- By a read that finds a newer state in the database.
- One process at a time renews it, within one limit for all its calls (60 seconds, for a read `coord_tracker_read_seconds`).

A renewal that fails leaves the last file. After a write that is said on stderr; the write itself is done.

## What a read does

| The file | The read |
| --- | --- |
| has the state of the database | uses it, whatever its age: nothing was written since |
| has another state | reads the database: renews the file, for at most `coord_tracker_read_seconds` (10). When the tracker does not answer, it uses the old file and says on stderr that the last write is missing |
| comes from a database whose state cannot be read (no embedded Dolt) | uses it and says its age from 5 minutes on; from 15 minutes on one read in two minutes tries to renew it |
| is missing, cannot be read, or is of another tracker | asks the tracker itself, for at most `coord_tracker_read_seconds` |
| does not have the bead asked for | asks the tracker for that bead, with the same limit |

A command that writes (`add`, `set`, `done`, ...) reads the tracker itself, under the lock, writes, renews the file and returns. `sm release promote` never
reads the file: it asks the tracker for the open bugs, or refuses.

## The sync with GitHub

The Mac that drives pulls and pushes by `sm daemon tick` (`tasks_lib/sync.py`); `sm work sync` is the same by hand. Every other
Mac sends its writes from the follower job (`bin/release_ci.py follow`, every five minutes): it runs `sm work sync --unsent`, which
does nothing at all, not even a pull, unless that copy holds writes the remote lacks.

- It pulls every `coord_tracker_sync_read_minutes` (5) and pushes what changed at most every `coord_tracker_push_minutes` (10). So a
  write is on another Mac after a quarter of an hour at the latest. Before you go on at another Mac: `sm work sync --now`.
- When a write or another push has the lock, the tick leaves it to the next one. A write that meets a push says so once, waits at most
  3 minutes, then exit 75.
- After a failed push the next one waits twenty minutes, then thirty: bd repeats a refused push for minutes and holds the tracker.
- The commits of a push name the owner's noreply address, whatever git is set to on this Mac: GitHub refuses a private one when the
  account says so (GH007). A `bd dolt push` by hand takes git's own setting.
- `The tracker has not reached GitHub since ...` is an alarm (`tracker:push`), on every read, in `sm status` and in `sm alarm`: three
  pushes failed in a row, a conflict stops them, or a write has waited an hour. It goes away with the next push.

- On a Mac where no tick has tried to sync for 15 minutes, a write says that it is only here.
- The driver copies its tracker to the Macs in `daemon_tracker_followers` (`tasks_lib/mirror.py`), but never over a write the driver has not
  got yet, pushed or not: it leaves the follower as it is and says that writes wait there, after half an hour as an alarm.

## bd's usage reports

bd reports to its maker which of its commands run. sm sets `BD_DISABLE_METRICS=1` for every call. For calls by hand, run
`bd metrics off` once on each Mac; `bd metrics` then says OFF.
