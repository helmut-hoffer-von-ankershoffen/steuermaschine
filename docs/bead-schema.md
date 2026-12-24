# Bead schema

The vocabulary below is `plugins/heinzel/src/steuermaschine_heinzel/native/tasks_lib/bead-schema.toml` (package data,
versioned with `schema = N`; `sm work schema --export PATH` writes it for other readers such as the hz Issues plugin).
The rules are `tasks_lib/schema.py`, the repairs `tasks_lib/repair.py`, the commands `sm work add|set|triage|confirm|
verify|lint|backfill|schema`. A bead whose metadata `schema` is older than the file's fails lint (rule `schema`).

Implementation notes (where the code differs from or adds to the design below)
- Labels `merged-N` and `released-vX.Y.Z` (written by `sm work stamp`) are allowed besides the Issues label.
- `-TAG` arguments of `sm work set` and `sm work triage` follow `--` (`sm work set ID -- +ui -web`).
- The agent name is `--as NAME` or `SM_AGENT`; `coordinator` may set `phase=ready`. Codex agents pass `--by codex`.
- A human on a terminal is refused like an agent (no prompts yet).
- `sm work done` removes the phase and closes; it does not run the rules yet (most open beads fail them until the
  sweep), nor does `sm work brief` refuse a bead that is not `ready` (section 7 step 6).
- For a verified group, use `sm work done-batch evidence.json` to preview a local read, then
  `sm work done-batch evidence.json --apply` to check and close the group under one tracker lock and sync.
  The file is a JSON list such as `[{"bead":"abc","evidence":"Verified the gallery in build 9 on the tablet."}]`.
  Give each issue its own verification or reason it is obsolete. The command never chooses issues for you.
  It validates the entire list before the first close and rechecks each record just before writing.
  The individual writes are not atomic as a group. If a write fails, inspect the reported issue with
  `sm work show ID` and rerun the same file. It preserves open records when closing fails. For matching prior closures it finishes any remaining
  phase or worktree cleanup, and it refuses conflicting reasons.
- The cut-over is `limits.cutover` in the vocabulary file.
- `sm work stats [--by FIELD] [--release X] [--json]` counts open and closed beads, the open ones by priority, phase,
  kind, severity, size, repo, area (top 10), tags and target, and the lint errors, from the tracker's export (docs/tracker-export.md).
- Lint and stats judge the same beads: every bead that is not closed, pinned ones included (plain `bd list` leaves
  pinned beads out, so both read `bd list --all`). A pinned bead keeps any phase, like a deferred one.
- The agent command guard (`sm-guard`, the Bash hook's floor) refuses a raw `bd create`, `bd new`, `bd q`,
  `bd create-form` and `bd todo add` and names `sm work add`; it also refuses removing a size, severity or phase label
  without adding another of its group in the same command line. Reads and other bd writes pass.
- The net for what still slips through: every queue tick runs `sm work lint --errors --since DATE --fix` (setting
  `alarm_lint_since`, default 2026-11-29) when the beads changed since the last lint, and records one ALERT `lint:ID` per
  bead still failing, with its fix command (`alarm_lib/beadlint.py`).


Changelog
- Round 2 (2026-11-29, independent critic): put back what the owner asked for in his own words and round 1 had cut
  or hidden. Kind is a tag again (`bug`, `feature`, `documentation`, ...; bd type follows from it). Findings go to
  comments starting `Triage <date>:` again (AGENTS.md rule 11-29), not to notes. Every classifying field is required
  at creation, size included (round 1 allowed a four-field idea). New tag `confirmed` so unconfirmed bugs can be
  listed. `by` is the kind of author only, so it filters; the agent name goes into bd's own `created_by`.
  `owner-report` and `owner-ask` became `via=owner` (the kind says which). `confirmed_in` is one version, so it
  filters. Lint needs no text parsing of logs. Eight new `sm` commands became four. Headings follow what bd 1.3.4
  itself validates. Added: the requirement table (section 1), the sweep procedure (5), the filter list (8).
- Round 1 (2026-11-29): rewritten for one place per fact; 22 metadata keys became 9, 41 lint rules 20; severity
  added; only the coordinator sets `phase:ready`; an owner report counts as confirmed.

Status: accepted 2026-11-29; replaces the tracker repository's former `bead-labels.md`. Checked against bd 1.3.4 with help texts and
`bd create --dry-run`; nothing was written to the tracker. The tracker on 2026-11-29: 534 beads not closed (466
open, 51 in progress, 17 deferred), 372 of type `task`, 125 bugs, 191 without description, 172 without label, 36
with a size, 0 with metadata, 336 with a `Triage` comment from the running sweep, 61 with a `due-*` label.

## 1. What the owner asked for, and where it is

| Asked | Home | Filter |
| --- | --- | --- |
| Creation date | native `created_at` | `bd list --created-after 2026-11-01` |
| Which agent created it | metadata `by`: `human`, `claude`, `codex`, `heinzel`, `script` | `bd list --metadata-field by=codex` |
| How it was created | metadata `via`: `owner`, `hz-issues`, `work`, `review`, `sweep`, `ci` | `bd list --metadata-field via=hz-issues` |
| Priority | native `priority` 0-3, required, no default | `bd list -p 0` |
| Version it refers to | metadata `found_in` (bug: is in it; feature: is missing in it) | `bd list --metadata-field found_in=0.9.58` |
| T-shirt size on every bead | label `size:xs|s|m|l|xl` | `bd list -l size:s` |
| Several tags | labels: kind, repo, area, trait | `bd list -l bug,ui,security` |
| Flaky is a tag | label `flaky` | `bd list -l flaky` |
| Maturity | label `phase:idea|clarified|ready|...` | `bd list -l phase:idea` |
| Bug confirmed, and where | label `confirmed` + metadata `confirmed_in` | `bd list -l bug --exclude-label confirmed` |
| Bug severity, apart from priority | label `sev:critical|major|minor|trivial` | `bd list -l sev:critical` |
| Every field mandatory at creation | `sm work add` refuses (4.1) | `sm work lint` |
| No bead stays unclear | `phase:idea` older than 7 days is a lint error (rule 12) | `bd list -l phase:idea --created-before ...` |
| Checkers persist findings | fields + one comment `Triage <date>:` (2.6, 5) | `bd comments ID` |

## 2. Fields

One home per fact. Native field: what bd validates and sorts. Label: everything you filter, exclude or count by
(`-l`, `--exclude-label`, `bd count --by-label`). Metadata: who filed it and which versions (exact match only, so
each key holds one value). Comment: the evidence for a finding. Notes stay what they are today: the builder's
working log and the `PR #N` lines `sm` writes.

### 2.1 Native

| Field | Meaning | Values |
| --- | --- | --- |
| `title` | What is wrong or wanted: one sentence, capital first letter, no prefix (`ui:`), no version, date or priority | 12-110 characters |
| `priority` | How soon (2.3) | 0-3; bd also accepts 4, we do not |
| `description` | The reporter's words, then the headings the kind needs (2.2) | text |
| `acceptance_criteria` | Statements answered yes or no by looking at the product or a test | lines starting `- ` |
| `created_at` | Creation date | set by bd |
| `created_by` | The author as `<by>/<agent>`: `claude/coordinator`, `codex/builder-ios`, `human/owner`. Never a personal name. | set by `sm` through `bd --actor` |
| `assignee` | Who is on it now | agent name |
| `due_at` | Deadline (replaces the `due-*` labels); `due=` takes `HH:MM` (today), `YYYY-MM-DD` (end of day) or `YYYY-MM-DD HH:MM`, local | date-time |
| `parent`, dependencies | Epic or split origin; `blocked-by`, `discovered-from`; `bd duplicate`, `bd supersede` | bead ids |
| `close_reason` | Evidence at close; `Not fixed: duplicate of ID | not reproducible | obsolete | too vague` when nothing shipped | text |
| `issue_type`, `status` | Follow from the kind (2.2) and the phase (2.5); nobody types them | set by `sm` |

### 2.2 Labels

Lowercase. Every label belongs to one group; anything else is a lint error.

| Group | Count | Values |
| --- | --- | --- |
| Kind | exactly 1 | below |
| Phase | exactly 1 while not closed | 2.5 |
| Size | exactly 1 | `size:xs` under an hour; `size:s` half a day, about 60 lines; `size:m` a day; `size:l` several days; `size:xl` a week or more (epics only: anything else that big is split) |
| Severity | exactly 1 on bugs, none elsewhere | 2.3 |
| Repo | 1 or more | `core`, `plugin`, `sm`, `apple`, `desktop`, `site`, `management` |
| Area | 1 or more | `cli`, `ui`, `web`, `ios`, `macos`, `electron`, `widget`, `player`, `audio`, `browser`, `chat`, `calendar`, `connectors`, `settings`, `onboarding`, `notifications`, `push`, `mcp`, `api`, `updater`, `daemon`, `release`, `ci`, `queue`, `copy`, `design`, `architecture`, `kernel`, `install`, `icloud`, `auth`, `plugin-api`, `process` |
| Trait | any | below |
| Waiting | any | below |

Kind (take the first row that fits; `sm` sets the bd type from it):

| Tag | Meaning | bd type | Description must contain | Acceptance criteria |
| --- | --- | --- | --- | --- |
| `bug` | The product does something other than intended or documented | bug | `## Steps to Reproduce`, `## Expected`, `## Actual` | yes |
| `feature` | A user can do something new, or something existing gets better | feature | - | yes |
| `documentation` | Only text for readers changes: docs, help, README, ADR | task | - | yes |
| `test` | Only tests or test tools change | task | - | yes |
| `refactor` | Structure changes, behaviour does not | task | - | yes |
| `chore` | Housekeeping and operations: dependencies, cleanup, settings, a release step | chore | - | no |
| `decision` | A choice somebody has to make; closed with the choice | decision | `## Alternatives Considered` (ranked, recommendation first); `## Decision`, `## Rationale` at close | no |
| `spike` | A timeboxed question; closed with the finding | spike | `## Goal`; `## Findings` at close; `due_at` is the timebox | no |
| `epic` | Several beads under one goal; has children, no code of its own | epic | - | yes |

There is no plain `task` kind: a bead that fits none of the rows is not understood yet. The headings are the ones
bd 1.3.4 checks itself (`bd create --validate`), plus `Expected` and `Actual` through
`bd config set lint.sections.bug "Expected, Actual"`; the acceptance field satisfies bd's "Acceptance Criteria".

Traits (cross-cutting):

| Tag | Meaning |
| --- | --- |
| `flaky` | A test or check passes and fails on the same code (bugs only) |
| `confirmed` | Somebody made the bug happen (bugs only; written only by `sm work confirm`, 2.5) |
| `regression` | It worked in an earlier release (bugs only) |
| `security` | A weakness somebody could exploit |
| `privacy` | Personal data shown, stored or sent where it should not be |
| `a11y` | Keyboard, screen reader, contrast, motion |
| `perf` | Speed, memory, battery, CI duration; acceptance criteria carry a number |
| `i18n` | Language, locale, time zone |
| `breaking` | Changes a public contract: CLI, plugin API, config, data format |

Waiting (why it does not move; removed when no longer true):

| Tag | Meaning |
| --- | --- |
| `needs-owner` | Waits for an owner answer; the question is the newest `Triage` comment; `due_at` set |
| `needs-design` | Needs a screen, wording or architecture sketch first |
| `needs-device` | Needs real hardware to reproduce or verify |
| `needs-screenshot` | Needs a picture before or after |
| `blocked` | Blocked by something that is not a bead: vendor, App Review, outage. Bead-to-bead blocking is a dependency. |

Not labels, because the fact lives elsewhere: release (`target`), owner ask or report (`via=owner`), parked
(`bd defer`), deadline (`due_at`), merged and waiting for release (`phase:shipped`). The extra labels allowed are the
Issues plugin's own (`heinzel-issues` by default) and the three of the owner's board in hz:

| Label | Meaning |
| --- | --- |
| `from-hz` | Sent from hz. Never called stale, never closed by a sweep. What it lacks (kind, size, area, ...) is one warning for all such beads together, not a finding per bead: the owner writes a sentence, the coordinator fills in the fields. |
| `wish` | A wish of the owner, not a bug |
| `next` | The owner wants this one next. Within its priority it goes before everything else, the oldest `next_at` first (`sm work list ready`, `sm work refill`, `sm next`, the export's `ready`). |

### 2.3 Priority (all beads) and severity (bugs)

Severity is the impact when it happens; a fact that changes only when we learn more. Priority is how soon we act; a
decision that may change every day. Neither has a default.

Severity: take the first row whose test is true. "User" is whoever uses that repo's product: a person for hz, the
agents and the owner for `sm` and CI.

| Severity | Test |
| --- | --- |
| `sev:critical` | Data is lost, corrupted or exposed; or a security hole; or the user cannot use the product at all (does not start, cannot sign in, cannot update, release train blocked) |
| `sev:major` | A main function fails or gives a wrong result and there is no workaround a user would find |
| `sev:minor` | A function fails or is wrong but a workaround exists, or only a secondary function is affected |
| `sev:trivial` | Nothing fails: wording, alignment, a visual glitch, a noisy log |

| P | Meaning | Reaction |
| --- | --- | --- |
| P0 | Now | Started at once; nothing else is handed out before it |
| P1 | Next release | `target` is set |
| P2 | Soon | Planned for one of the next releases |
| P3 | Sometime | Done when nearby work touches it |

`sm` shows the severity row as the suggested priority of a bug (critical P0, major P1, minor P2, trivial P3); the
filer still states `-p`. A gap of two or more is a lint warning, answered in the `Triage` comment.

### 2.4 Metadata

The editable keys each hold one value. SM also records the assignment time automatically. Versions are `0.9.58`, with a build `0.9.58+37`, or `main@<sha7>` before a release.

| Key | Question it answers | Values | Written by |
| --- | --- | --- | --- |
| `by` | What kind of author | `human`, `claude`, `codex`, `heinzel` (an agent inside hz), `script` | `sm work add`, detected |
| `via` | Through which channel | `owner` (an owner message), `hz-issues` (the Issues plugin in hz), `work` (found while building, testing or using it), `review` (a PR review), `sweep` (a planned audit), `ci` (a detector, gate or release check) | filer |
| `source` | Where a reader can open the origin | URL, bead id, `path:line`, ADR id, or `owner 2026-11-28 20:52` | filer; required unless `via` is `hz-issues` |
| `next_at` | When the owner asked for it next | UTC time, `2026-12-24T15:40:00Z` | the board; `sm work set ID +next` fills it in, `-next` removes it |
| `found_in` | The version it refers to. Bug: seen in it. Anything else: missing in it. | one version | filer; default the newest release, printed; never changed |
| `confirmed_in` | Bugs: the newest version it was made to happen in | one version | `sm work confirm` |
| `target` | Where we plan to ship it | one version; absent = unscheduled | coordinator |
| `fixed_in` | Which release contains the change | one version | `sm` at merge |
| `verified_in` | Where the fix or feature was seen working after release | one version, not before `fixed_in` | `sm work verify` |
| `inferred` | Which fields the backfill or the hz form guessed | comma list of field names, or `incomplete` (4.3) | backfill, plugin; shortened as a checker confirms |
| `worktree` | Where the bead is being worked on: machine and directory | `<host>:<absolute path>`, host the short hostname (`mini:/Users/me/Code/heinzel-logo`); only in phase `building` and `review` | `sm work brief TOPIC BRANCH --bead ID`, `sm work claim ID AGENT --worktree PATH`, `sm ship WORKTREE --live` (bead in `building` or `review`), by hand `sm work set ID worktree=HOST:/PATH`; cleared by every move out of `building`/`review` (merged -> `shipped`, a move back, verify, done, a closing triage) |

`worktree` never goes stale: only the two phases in which somebody works on the bead keep it (`worktree_phases`
in the vocabulary), and each command that moves the bead elsewhere unsets it in the same `bd update`.
`sm work show ID` prints it as the second line; `sm work stats --by worktree` counts the beads in `building` and
`review` per host and lists each with its assignee and worktree.

#### Worktree assignment times

`sm work stats --by worktree --format json` includes the 100 most recent recorded assignments, newest first,
one per bead. The `assignments` rows contain only `bead` (short ID), `created_at` (tracker UTC), `assigned_at`
(SM UTC) and `branch_key` (the [public-repository branch identifier](status-activity.md#timing-from-assignment-to-pr)
or an empty string). Assignment time measures when SM named the checkout on the bead. Git may have created
the directory earlier. Closed and shipped beads retain that observation after their path is removed.

Brief, claim, set, triage and live ship write the internal metadata `worktree_assigned` with the assignment
in the same tracker update. It holds a UTC timestamp and, when live ship identifies a public branch, a
vertical bar and its digest. A different branch in the same checkout marks the key ambiguous (`-`).
A retry keeps the original time. A different checkout starts a fresh observation. There is no backfill
from edit times or directory dates, so old assignments without a recorded clock are absent.

Affected versions are computed, not stored: every release from `found_in` up to, not including, `fixed_in`.

### 2.5 Maturity (label `phase:`)

The phase says what has to happen next. It is the only workflow state anyone sets; bd `status` follows from it.

| Phase | Meaning | To enter | Set by | bd status |
| --- | --- | --- | --- | --- |
| `idea` | Filed, complete, not yet checked; may be ambiguous | everything `sm work add` requires (2.7) | `sm work add`, always | open |
| `clarified` | One reading only, still valid in the current release | a checker's `Triage` comment with evidence; no open duplicate | `sm work triage` (anyone but the filer) | open |
| `ready` | A builder can start without asking anyone | acceptance criteria (where the kind needs them); bug: `confirmed`; no waiting tag; no open blocker | **coordinator only**: `sm work set ID phase=ready` | open |
| `building` | Somebody is on it | assignee, `worktree` | `sm work brief` | in_progress |
| `review` | A PR is open | `PR #N open` in notes | `sm` when the PR opens | in_progress |
| `shipped` | Merged; waits for the release and the live check | `fixed_in` | `sm` at merge | in_progress |

- A closed bead has no phase: closed is bd's status. `sm work verify` and `sm work done` remove the label.
- `building`, `review` and `shipped` are set only by the `sm` command that does the thing, so they cannot drift.
- Anyone may move a bead back with `sm work set ID phase=<earlier> "why"`; the why becomes a comment.
- Waiting is a tag, not a phase: "blocked on the owner" is `idea` or `clarified` plus `needs-owner`.
- `bd defer` and dependency blocking keep the phase.
- An idea does not stay: within 7 days a checker clarifies it, closes it, or turns it into one concrete owner
  question (`needs-owner`, `due_at`). A bead too vague to ask about is closed `Not fixed: too vague`.
- `bd ready -l phase:ready` is the work that can be handed out.

Bugs and confirmation:
- `sm work confirm ID HOW REF [--in V]` sets `confirmed`, `confirmed_in` and writes the comment. HOW, strongest
  first: `test` (a test that fails because of it), `repro` (somebody followed the steps on a running build), `ci`
  (failing runs; for `flaky` two or more on unrelated changes: REF names two distinct run ids or run URLs, else it refuses), `owner` (**an owner report counts as confirmed**,
  decided; `sm work add` does this itself when `via=owner`), `screenshot` or `log` that shows the defect. Reading
  the code and believing it is wrong does not count.
- A bug becomes `ready` only when confirmed. Exception: the coordinator may make a `sev:critical` bug ready
  unconfirmed and says why.
- Tried and failed: `sm work confirm ID --not "what was tried"` writes the comment and sets `needs-owner` with one
  question. A second failed try, or no answer by `due_at`, closes it `Not fixed: not reproducible`.
- After release the verifier repeats the steps on the released build. Gone: `sm work verify` writes `verified_in`
  and closes. Still there: `sm work verify --still` sets `confirmed_in` to that version, clears `fixed_in`, phase
  back to `ready`. Same bead.
- A closed bug that returns is reopened at `clarified` with `regression`.

### 2.6 Findings (comments)

Every check leaves two things on the bead: the fields it established, and one comment that carries the evidence.
bd stores author and time of a comment itself and never rewrites it.

`Triage <YYYY-MM-DD>: <verdict>. <evidence>. Remains: <what is still open, or nothing>.`

| Written by | Verdict words |
| --- | --- |
| `sm work triage` | `valid`, `fixed in <version>`, `duplicate of <ID>`, `not a bug`, `obsolete`, `too vague`, `ask: <one question, options ranked>` |
| `sm work confirm` | `confirmed in <version> by <how>`, `not reproduced in <version>` |
| `sm work verify` | `verified in <version> by <how>`, `still there in <version>` |
| `sm work set` | `phase <from> -> <to>`, or the reason for a waiting tag or a priority gap |

Evidence is something a reader can open: `repo@sha path:line`, a URL, a run id, a test name, a screenshot path.
Lint never reads comment text; it reads the fields the same command wrote, and `comment_count`.

### 2.7 Required when

C = required at creation (`sm work add` refuses without it), R = required to become `ready`, S = set by `sm` on
the way, - = not allowed, O = optional.

| | bug | feature | documentation, test, refactor | chore | decision | spike | epic |
| --- | --- | --- | --- | --- | --- | --- | --- |
| title, kind, priority, size, repo, area, description, `by`, `via`, `source`, `found_in` | C | C | C | C | C | C | C |
| severity, repro headings | C | - | - | - | - | - | - |
| the kind's other headings (2.2) | - | - | - | - | C | C | - |
| `due_at` | O | O | O | O | C | C | O |
| acceptance criteria | R | R | R | O | O | O | R |
| `confirmed`, `confirmed_in` | R | - | - | - | - | - | - |
| `target` (until `fixed_in`) | R at P0, P1 | R at P0, P1 | O | O | O | O | O |
| `fixed_in`, `verified_in` | S | S | S | O | - | - | - |

Size at creation is the filer's estimate; the checker corrects it. Acceptance criteria and confirmation are not
asked at creation because they are the work of clarifying, not a property the filer can know.

## 3. Lint rules

`sm work lint` reads one `bd list --json --limit 0` (every bead not closed, with labels, metadata, notes,
dependencies, parent and `comment_count`; verified) and the vocabulary file. Output per finding:
`ID RULE message -> fix command`.

1. **title**: 12-110 characters, one line, no prefix matching `^\[?[A-Za-z0-9 ./+-]{1,24}\]?:\s`.
2. **labels**: every label is in the vocabulary (or is the Issues label); the counts of 2.2 hold.
3. **kind**: `issue_type` is the type the kind implies.
4. **priority**: 0-3.
5. **phase**: `status` is the one the phase implies, allowing `deferred`; the phase's "to enter" column holds.
6. **origin**: `by` and `via` are in their lists; for beads created after cut-over `source` is
   present when required and `created_by` starts with `<by>/`.
7. **versions**: every version key is well-formed and names a published release (or `main@sha`); `found_in`
   present; `verified_in` not before `fixed_in`; `target` not an already published release while `fixed_in` is
   unset (once set, `fixed_in` is the version fact).
8. **description**: present, with the kind's headings.
9. **bug**: `sev:*` on every bug and only there; `confirmed` exactly when `confirmed_in` is set; `flaky`,
   `regression`, `confirmed` only on bugs.
10. **ready**: from `ready` on: acceptance criteria where the kind needs them; no open blocking dependency. At
    `ready` only (the entry criteria of 2.5; later phases may wait for a post-release check, and a bug fixed from
    a review finding may never be confirmed): a bug is `confirmed` or `sev:critical`; no waiting tag; P0 and P1
    bugs and features have `target` unless `fixed_in` is set.
11. **checked**: from `clarified` on `comment_count` is at least 1; `needs-owner` has `due_at`; decision and spike
    have `due_at`.
12. **unclear**: `phase:idea` older than 7 days without `needs-owner`; `needs-owner` past its `due_at`.
13. **epic**: `size:xl` only on epics; an epic has children; nothing else has.
14. **stale** (warning): a waiting tag over 14 days; `review` over 3 days; `shipped` more than 2 days after its
    release went live; `inferred` not empty; priority and severity two or more apart.
15. **worktree**: a bead in `building` has `worktree` (error; a warning for a bead created before
    `worktree_cutover` in the vocabulary's limits); a `worktree` is `<host>:<absolute path>` (error); a `worktree`
    on a bead outside `building` and `review` is a warning, fixed with `sm work set ID worktree=`.

That only the coordinator set `phase:ready`, and that the filer did not triage their own bead, is enforced by the
command at write time; lint cannot see it.

## 4. Creation

One validator (`tasks_lib/schema.py`, new) serves `add`, `set`, `lint` and `backfill`. It reads the vocabulary
(label groups, kind-to-type map, renames, prefix map, `via` list) from `bead-schema.toml`, package data of the
plugin; the Issues plugin vendors an exported copy with the same schema version.

### 4.1 `sm work add`

Today `Tracker.add` in `tasks_lib/beads.py` is the only `bd create` in `sm`: every flag is optional, priority defaults to 2, type to `task`, `--ask` adds the
label `owner-ask`, `--due` writes a `due-*` label.

```
sm work add TITLE -k KIND -p 0-3 --size S --repo R[,R] --area A[,A] -d TEXT | --body-file F
    [--sev S --repro STEP.. --expected T --actual T]      bug
    [--options TEXT | --goal TEXT] [--due WHEN]           decision | spike
    [--tag T,..] [--accept T].. [--found-in V] [--target V] [--via CHANNEL] [--source REF] [--from ID]
    [--parent ID] [--blocked-by ID] [-a AGENT] [--owner] [--new] [--dry-run]
```

| Input | Rule |
| --- | --- |
| `-k`, `-p`, `--size`, `--area`, `-d` | always required; no defaults. For a bug the refusal shows the priority its severity suggests. |
| `--sev`, `--repro`, `--expected`, `--actual` | required for a bug; `sm` writes the three headings |
| `--repo` | required; taken from the current worktree when there is one, and printed |
| `by` | detected and printed: `CLAUDECODE` set -> `claude`; the Codex host's marker -> `codex`; neither on a terminal -> `human`; detectors pass `script`. The agent name comes from the `sm` agent registry; together they are bd's `--actor`. |
| `via`, `source` | `--owner` -> `via=owner`, `source=owner <now>`, replaces today's `--ask` (the ask row in the tracking document stays); for a bug it also runs `confirm ... owner`. `--from ID` -> `via=work`, `source=ID` and the `discovered-from` link. Otherwise both are required. |
| `found_in` | the newest release, printed; `--found-in main` for unreleased code |
| phase | never a flag: always `idea` |
| type, status | never flags: from kind and phase |

- One `bd create` with `--type --priority --labels --metadata --acceptance --due --actor`; all verified with
  `--dry-run` on bd 1.3.4. bd's own priority default (2) is never reached because `-p` is always passed.
- Agents get no prompts: a refusal lists every missing or invalid field at once, with the allowed values and the
  corrected command. A human on a terminal is prompted, suggestion first.
- Before writing, open beads are searched for the same normalized title; a hit refuses and shows it; `--new`
  overrides.
- A quick capture of an owner message is still one command; the coordinator estimates size and area in the same
  breath, and the checker corrects them.
- `bd create` directly still works (bd cannot be told to refuse); such a bead fails lint the same minute.

Other commands, each the single writer of its facts:

| Command | Writes |
| --- | --- |
| `sm work set ID [+tag] [-tag] [key=value] [WHY]` | any label or key through the validator; `phase=ready` only for the coordinator and only when rule 10 passes; a move back, a waiting tag or a priority gap needs WHY, which becomes the comment |
| `sm work triage ID VERDICT --evidence E [--remains R] [set arguments]` | the `Triage` comment; on `valid` phase `clarified`; on `ask:` the tag `needs-owner` and `due_at`; on the closing verdicts the close; removes confirmed names from `inferred` |
| `sm work confirm ID HOW REF [--in V]` / `--not TRIED` | `confirmed`, `confirmed_in`, the comment / the comment and `needs-owner` |
| `sm work verify ID HOW REF [--in V]` / `--still` | `verified_in`, the comment, the close / back to `ready` |
| `sm work brief`, `note`, `done` (exist) | `brief`: `building`, assignee, status; PR open and merge: `review`, `shipped`, `fixed_in`; `done`: close with evidence, phase removed |

### 4.2 `sm work lint`

`sm work lint [ID...] [--rule NAME] [--format json] [--summary] [--fix]`

- Read-only; no model; one `bd list` call. `--summary` prints counts per rule and nothing when the counts did not
  change since the last run.
- `--fix` repairs only what needs no judgment: label renames, type from kind, status from phase, `due-*` label to
  `due_at`, the `confirmed` tag from `confirmed_in`.
- Gates: `sm work brief` hands out only compliant `phase:ready` beads; `set phase=ready`, `verify` and `done` run
  the rules first; the management repo's check fails on any non-compliant bead created after cut-over.
- `bd lint` stays usable as a second opinion on headings; it knows nothing of labels or metadata.

### 4.3 Issues plugin

Today (`heinzel-plugins`, branch `feat/issues-plugin`, `plugins/heinzel-issues`): one textarea;
`TaskTracker.submit(title, body, attachments)` in `_contract.py`; `_beads.py` runs
`bd create TITLE --body-file - --labels heinzel-issues --type task` and appends attachment notes.

A person sees at most three things (decided: never size, never tags):
1. "What happened, or what would you like?" (as now), attachments as now.
2. "Something is wrong" / "I would like something" (bug or feature; preselected from the text).
3. For a bug: "Can you still use it?" Not at all / with a workaround / it only looks wrong (`sev:critical`,
   `sev:minor`, `sev:trivial`; `sev:major` is for the checker to assign).

Everything else is filled without asking, in two steps:
- Known: `by=human`, `via=hz-issues`, actor `human/user`, `found_in` = the running version and build, repo and
  area of the surface it was sent from, `phase:idea`.
- Guessed by the Heinzel agent that receives the report, and named in `inferred`: size, further areas, traits,
  priority (the severity suggestion, never above P1; P2 for a feature), a title from the first sentence, the three
  bug headings from the person's words.
- If no agent is available the report is still filed (a person's report is never refused) with what is known, and
  `inferred=incomplete`. This is the one way an incomplete bead may be created; lint lists it first and the next
  sweep completes it.

A Heinzel agent filing on its own finding fills the whole schema through structured arguments with
`by=heinzel`, actor `heinzel/<agent>`, `via=work`; it confirms a bug (`repro`) only if it made it happen itself.

Code:
- Plugin contract: `submit(title, body, attachments, fields: ReportFields | None = None)`. `ReportFields`: kind,
  priority, labels, metadata, acceptance, actor. A connector for another tracker may ignore it.
- `_beads.py` passes `--type --priority --labels --metadata --acceptance --actor` in the one `bd create`.
- `_service.py` builds the fields and validates them against `bead-schema.toml` when the tracker folder has one,
  so the plugin keeps working on a tracker without this schema.
- Core: `Tracker.create(project, title, body, reporter, labels)` in `heinzel/kernel/_protocols.py` (ADR 0141)
  gets an optional keyword `fields: Mapping[str, str] | None = None` (ADR 0178), passed through to the adapter;
  adapters that do not know a key ignore it.
- Fallback: on a core whose `create` has no `fields` (checked once with `inspect.signature`), the plugin creates
  with title, body and labels, then updates the new item with the rest (for Beads: `bd update ID --type
  --priority --add-label --set-metadata --acceptance`; all flags exist). If the update fails the bead exists
  with `inferred=incomplete`; the person still gets the receipt.
- `views/index.js` gets questions 2 and 3. The three states people see (received, being worked on, done) keep
  working because bd status still follows the phase.

## 5. Sweep procedure for checkers

One pass per bead, one command at the end, findings on the bead. Order: lint errors first, then `phase:idea` by
priority, then anything with `inferred`. A checker never triages a bead it filed.

1. Read: `sm work show ID`, `bd comments ID`, and the code, release or PR the bead names. Use
   `bd find-duplicates` when the title sounds familiar.
2. Decide the verdict, first match:
   - It is done, gone or a repeat -> `fixed in V`, `obsolete`, `duplicate of ID` or `not a bug`. The bead closes.
   - You cannot say in one sentence what will be different when it is done, or two readings are possible:
     if the bead's own text, the code or the owner's earlier words settle it, rewrite title and description and
     continue; otherwise `ask:` with one question and ranked options (`needs-owner`, `due_at`); if not even a
     question can be asked, `too vague`. The bead closes.
   - Otherwise `valid`.
3. For `valid`, correct every field: kind (first fitting row of 2.2), severity (first true row of 2.3), size,
   repo, area, traits, the kind's headings, acceptance criteria. For a bug, try to make it happen:
   `sm work confirm`.
4. Write once: `sm work triage ID valid --evidence "core@1a2b3c4 web/src/Pane.tsx:88" --remains "nothing"
   size=s +ui -web`. The command sets the fields, writes `Triage <date>: valid. ...`, moves the bead to
   `clarified` and drops the confirmed names from `inferred`.
5. If nothing is missing for `ready`, end the comment's remains with `propose ready`; the coordinator sets it.
6. `sm work lint ID` must print nothing.

A checker that can only say "unclear" has not finished: the outcome is always a close, a question or `clarified`.

## 6. Backfill

`sm work backfill` (dry run by default; `--apply` writes after `bd backup`). Every guessed field is named in
`inferred`. It never changes description or priority.

| What | Rule |
| --- | --- |
| kind | label `bug`, `feature`, `improvement` (-> `feature`), `refactor`, `test`, `documentation`/`docs`, `chore`, `decision`, `research` (-> `spike`); else bd type when it is not `task`; else title prefix (`flaky`, `bug` -> `bug`; `feat` -> `feature`); the rest waits for the sweep (most of the 372 `task` beads) |
| `by` | bd has no record (`created_by` is the owner's git name on every bead). Label `flaky` -> `script`; label `heinzel-issues` -> `human`; everything else `claude`, inferred (decided: accept). `created_by` of old beads cannot be changed and stays. |
| `via`, `source` | label `owner-report`, `owner-ask`, `owner`, `owner-decision` or a description starting `Owner` -> `owner`; `heinzel-issues` -> `hz-issues`; `flaky` -> `ci`; `review-followup` -> `review`; `sonar`, `old-asks-audit` -> `sweep`; else `work`. `source` = the first PR, run URL, ADR, bead id or `owner <date time>` in the text; else none (rule 6 asks for `source` only on beads created after cut-over). |
| `found_in` | a version in title, description or a version label (`0.9.46`) wins; else the newest core release at or before `created_at` |
| `confirmed`, `confirmed_in` | bugs with `via=owner` -> `found_in`; nothing else (the sweep confirms by trying) |
| `target`, `fixed_in` | from `059`, `release-0.9.58`, `rel-0.9.57`; a target already published is dropped; `in-059` and merged `PR` lines in notes set `fixed_in` |
| size, repo, waiting tags | from the 336 existing `Triage` comments: `Size: L`, `size:s`, `[core]`, `(core)`, `NEEDS-SCREENSHOT`, `NEEDS-DEVICE`; `small-fix` -> `size:xs` |
| phase | merged PR -> `shipped`; open PR -> `review`; in progress with assignee -> `building`; else `idea`. Only the sweep raises it. The 7-day clock of rule 12 starts at cut-over for these. |
| labels | renames (`plugins` -> `plugin`, `steuermaschine` -> `sm`, `hz` -> `core`, `arch` -> `architecture`, `update` -> `updater`, `accessibility` -> `a11y`, `performance` -> `perf`, `e2e`/`testing` -> `ci`, `ux` -> `design`, `handover`/`prs` -> `process`); `backlog`/`deferred` -> `bd defer`; `due-*` -> `due_at`; labels whose fact moved (`059`, `owner-ask`, `owner-report`, `0.9.46`) removed; one-off labels (`step14`, `arch-wave2`) go into `source` |
| title prefix | the text before the first `: `, up to 24 characters, word by word through the prefix map; stripped only if every word mapped; first letter capitalised (234 open titles have one) |

Prefix map: `flaky` -> tag and kind bug; `ui`, `web`, `ios`, `macos`/`mac`, `ci`, `calendar`, `player`, `audio`,
`browser`, `daemon`, `queue`, `release` -> that area; `core`, `sm`, `apple`, `plugin`/`plugins` -> that repo;
`swift`, `native` -> repo `apple`; `heinzel-<name>` -> repo `plugin`, area `connectors`; `handover` -> area
`process`, repo `management`; `adr NNNN`, `arch step N` -> area `architecture` and `source`. Anything else stays
for the sweep.

After the backfill every open bead has the fields a script can know; what is left for the sweep of section 5 is
judgment: kind for plain tasks, severity, missing descriptions (191), size where no comment gave one.

## 7. Migration order

1. Vocabulary into `bead-schema.toml`; the old label list becomes a pointer; AGENTS.md section 4 names this
   file; `bd config set lint.sections.bug "Expected, Actual"`.
2. Validator and `sm work lint`, read-only. The first run is the baseline.
3. `sm work backfill --apply`, then `sm work lint --fix`. The `sm` alert that counts label `owner-ask` switches to
   `via=owner` in the same release.
4. `sm work add` with required fields and `--actor`; the flaky detector passes its fields; `set`, `triage`,
   `confirm`, `verify`; `brief` and the PR steps write the phase. From here every new bead is compliant.
5. The sweep continues with section 5, P0 and P1 first; the skills name the commands.
6. The `brief` gate (`phase:ready` only) is switched on when open P0 and P1 are swept, so builders are not starved.
7. Core ADR 0178 and the `fields` keyword; Issues plugin with `ReportFields`, the two questions and the fallback;
   plugin release.

## 8. Everyday filters

| Question | Command |
| --- | --- |
| What can be handed out | `bd ready -l phase:ready` |
| What is still unclear | `bd list -l phase:idea` |
| What waits for the owner | `bd list -l needs-owner` |
| Unconfirmed bugs, worst first | `bd list -l bug --exclude-label confirmed --sort priority` |
| Critical bugs | `bd list -l sev:critical` |
| Flaky tests | `bd list -l flaky` |
| Small things for a cheap builder | `bd list -l phase:ready --label-any size:xs,size:s` |
| Everything the owner asked or reported | `bd list --metadata-field via=owner` |
| Everything filed inside hz | `bd list --metadata-field via=hz-issues` |
| Everything Codex filed | `bd list --metadata-field by=codex` |
| Planned for a release | `bd list --metadata-field target=0.9.59` |
| Bugs seen in a version | `bd list -l bug --metadata-field found_in=0.9.58` |
| Where each bead in work is built | `sm work stats --by worktree` |
| Counts per tag | `bd count --by-label` |

## 9. Decisions

Decided (owner or coordinator, 2026-11-29):
- Priority is required at creation; no silent default.
- `by` on old beads stays inferred.
- The hz form asks a person at most three things and never shows size or tags.
- Only the coordinator sets `phase:ready`; checkers propose.
- An owner report counts as a confirmed bug.
- The maturity label stays `phase:` (coordinator; the owner may rename it later with one lint-fix run).
- An idea fails lint after 7 days without an owner question (coordinator).
- hz form question 2 shows "Something is wrong / I would like something", preselected from the text (coordinator).
- ADR 0178 (Core, optional `fields` on `Tracker.create`) is reserved; Core's last ADR on integrate/059 is 0177.

Limits of bd 1.3.4 that shaped this:
- Metadata filters match one exact value and cannot be negated, grouped or used in `bd query`; so anything you
  exclude or count by is a label, and every metadata key holds one value.
- `bd list --json` carries no comment text (only `comment_count`); `bd export` does, in one call of about a second,
  if a later rule needs it.
- bd cannot refuse a bare `bd create` and has no hook to require fields; lint is the net.
- `created_by` cannot be changed after creation.

Not verified:
- The environment marker the Codex host sets.
- That `sm` can tell the coordinator from other agents reliably (it depends on the agent registry).
- ADR 0178: reserve the number before writing.
- Whether bd refuses an unknown type at create (a dry run does not); `sm` never passes one.
- The Issues plugin code (section 4.3) does not exist yet.
