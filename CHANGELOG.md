# Changelog

All notable changes to this project are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow [Semantic Versioning](https://semver.org).
Entries are generated from [Conventional Commits](https://www.conventionalcommits.org) by
[commitizen](https://commitizen-tools.github.io/commitizen/) (`make release`); edit wording by hand before tagging if needed.

## v0.0.2 (unreleased)

### Added

- `sm flow` shows where every change stands, from the ask to the release: how many are at each of eight stations and for how long, what is
  held up and why, who works on what, what each release candidate holds and which station is the slowest. It asks neither GitHub nor the
  tracker, so it answers at once, offline too, and names what it does not know. The steps are noted where they happen (`sm work`, `sm
  ship`, the merge queue); an agent is seen through the command guard, its folder and branch only, never a command. `sm flow
  --backfill` fills in the last 14 days once. `--format json` is a stable contract: docs/flow.md.
  Each change also has `says`: what it does, in one line for a person. That is the first sentence of the description of its pull request,
  noted when `sm ship` opens it, or the title of what the owner asked for. A sentence with an address, a login, a path or code is left out.
- `sm flow --history` shows how those numbers went: for each day of the last 7, 30 or up to 90 days, or with `--days 1` for each hour. The
  last value is always the one `sm flow` shows, by the same functions. A day nobody recorded is a gap, never a zero. How many agents and
  virtual machines were at work is noted from now on. Each measure also says how many changes or checks it is made of (`cases`).
- `sm flow` ties a helper to the change it works on. Each command of a helper starts in the folder of its session again, so `sm flow` put
  many helpers there, on no change at all. Now a helper stays for up to an hour in the worktree a command of it named; a look at main, at
  a scratch folder or at a file of another worktree does not move it.
  A branch with a helper on it is a change being built, also before an issue or a pull request names it. Its title is its newest commit,
  else the name of the branch. Until now such a helper stood on no change: on 26 December 25 of 28 did.
- `sm status --runners` says how much memory a Mac has when it starts no further virtual machine for want of it: "available memory
  6246 MB (floor 8192 MB)". Until now only the floor stood there.
- `sm status --runners --format json` lists the jobs that wait for one of our own runners as `jobs_waiting`, the oldest first, in the
  shape of `jobs_now`. Until now only waiting jobs of hosted runners were counted. It takes no further call to GitHub.
- What is written into the tracker on a Mac that does not drive now reaches GitHub by itself, within about five minutes: its follower job
  runs `sm work sync --unsent`, which does nothing when nothing waits. Until now such a write stayed on that Mac until somebody ran
  `sm work sync` there.
- A command that reads the tracker no longer waits for it. A sync with GitHub holds the tracker's lock for minutes, and every
  `sm work list`, `sm status` and alarm stood behind it. sm now keeps one private file with every bead, `tracker.json` in its state
  directory, renewed after each write, right before each push and by the ticks. It names the state of the database it was made from: a read that
  finds a newer one reads the database, and says so when that does not answer. What a command writes, and whether a release may be
  promoted, is still decided on the tracker itself. `sm work show` prints the comments too.
  How it works and what is in the file: docs/tracker-export.md.
- One place syncs the tracker with GitHub: the service's tick (`sm daemon tick`). It pushes what changed, at most every ten minutes. No
  read and no write pulls or pushes any more. A write that meets a push says what it waits for, at most 3 minutes, then exit 75.
  `sm work sync` pulls at once, and `sm work sync --now` pushes too. On a Mac where no tick syncs, a write says that it is only there.
  The copy of the tracker for another Mac never goes over a write that has not reached the driver yet.
- A tracker that stays on one Mac is an alarm: after three failed pushes in a row, a conflict, or when a write has waited an hour. It
  names the reason in plain words and the fix, and goes away with the next push. GitHub had refused every push for four hours because
  their commits carried a private address, and sm showed a hint of bd about something else. The pushes now name the
  noreply address.
- sm switches bd's usage reports to its maker off for every call it makes.
- An alarm ends with its cause: one about a pull request goes when that leaves the queue, one about a failed build when a newer build is out.
  Incomplete beads are one line, not one alarm each.
- The build timer cuts no second candidate while the Publish of one still runs that somebody cut by hand in Core's own workflow.
- `sm ship WORKTREE --fixes-main`, for the change that makes a red main green. While it is checked and pushed, no other gate, check or
  suite starts on this machine; what runs already goes on, and no process is stopped. The hold ends with the command, also when that
  is killed, and after 30 minutes at the latest. The PR is queued as the one that fixes main. Refused while main is not red.
- A check that ran out of its time with nothing failed goes on where it stopped. What passed for this very commit does not run again
  for 35 minutes, unless the base, the tools, what is installed, a variable the tests read or a file changed. The receipt and
  `sm review verdict` name what was taken over and since when; `sm check --fresh` runs everything. On a Mac loaded by our own work
  each such check had begun from the start again, ten minutes each time.
- A push no longer repeats its check when another version of sm went live in between: what counts is the commit, its base, uv and
  the way the record is written, not the release.
- No test can end a process that it did not start. On macOS every test run locks itself in before it imports anything, and the kernel
  refuses each signal to a process outside; a run that cannot lock itself stops. A faulty test had ended the whole desktop of an
  account.
- The queue no longer stands still while main's Mac lane runs. As soon as a PR has merged, the next green one takes in main's new
  tip, or a batch forms on it (at most two before the tip is proven), and a PR is armed beside the lane when all of this holds:
  main's own push run on the tip is green, the lane is on its first attempt and at most an hour old, the commit below is fully
  proven, the PR contains the tip and is green itself, its Mac jobs too, and no failure of main is recorded. One Core PR goes per
  tick, and main is read again right before. A PR that changes anything in `.github`, `scripts`, `apple/scripts` or `desktop/ci`
  waits as before, and so do the candidate, the promotion and the final.
  `queue_beside_lane = false` switches it off.
- A red Mac lane of main names the commits it can come from.
- A slow tracker no longer costs the build timer its decision: the queue reads the tracker after it.
- A candidate that is public is never signed a second time, however many drafts Core has. GitHub shows a token that may write all
  drafts before the first published release, so from 30 on `sm` saw no published one. It now asks for the one tag, drafts included,
  and signs nothing without a clear answer. A draft that was public before (Core hides superseded candidates) counts as public: it
  is never signed again, and `--republish` never proposes to delete it. The same reading is corrected where a tag is replaced or a Publish repeated, where
  the newest version is looked up, in the release counts, in `sm release verify` and in the live check of the Mini.
- The queue names an unresolved review thread that holds a PR ("1 unresolved review thread holds the merge, every check is green:
  CodeQL src/a.py:12 ...") and raises an ALERT at once, not after 15 minutes. `sm why` says it in its first line, also while checks run.
- `sm check` runs the tests closest to a change for up to five minutes, by the times Core has measured, instead of at most 40
  files. Before, a wider selection ran only the tests named after the changed module, and a change with one file nobody can map
  (a workflow, test data, an app source) ran none. Now Core's `related_tests.py --closest` is asked: changed tests first, then
  unit and integration tests by their distance to the change. What does not fit is left to the pull request's CI and named in
  the receipt (`tests_left_out`). A test that already ran among the standards tests does not run twice. With an older Core
  the old question is asked as before.
- `sm check` judges a test the same on every core. Beside runner VMs it still starts its commands below them, but pytest no longer:
  on an efficiency core a test needs half as much CPU time again, and good tests failed Core's rule on it. Instead pytest gets at
  most 4 workers while a VM works; that costs the VMs no more than the clamp did.
- The log of a CI job is read in one way everywhere. gh 2.107 prints nothing for a log with colour codes unless it is told that
  they are wanted; two of nine places did not say so, and a good release candidate was refused ("candidate job log unavailable").
- The queue does not sleep on what it waits for. While its loop waits, it looks every 20 seconds at exactly that: CI OK of a queued
  PR that waits for its checks alone, then its other checks, and CI OK of main when the build timer waits for main alone. When it
  has happened the next tick starts at once, and the log says `woke: CI OK of #1480 is green after 60 s`. An unchanged answer
  costs nothing of GitHub's limit; each look has one try of 10 seconds, and an error brings the normal beat back. The build timer decides again within its slot of 15
  minutes when only main had held it.
- A PR whose required check comes last is no longer sent to the RCA trap: "CI OK has not run yet (macOS tests still running)".
- No push of sm carries a credential, in any repository. Before anything leaves, gitleaks scans exactly the commits the remote does
  not have, with the repository's own configuration: every kind of merge, the messages, binary files, text in UTF-16, a symlink
  that becomes a file, and files that an attribute calls binary. A finding, a
  missing gitleaks or a scan that did not happen stops the push; sm names the commit, file, line and rule, never the value, and
  a false alarm's fingerprint for `.gitleaksignore`. Before a gitleaks and a git are trusted for the first time they have to
  find an invented credential in every kind of commit.
- `sm ship` looks for confidential terms also in the names and the contents of the files a push brings, binary ones too, and in
  every commit, also when a later one removes them. Until now it read the authors and the messages.
- `sm check` repeats a test that only waited. Core's time guard says "Waits too long" when a test was over its limit in wall time
  with little CPU time; such an error counts as failed by the load. Too much CPU time never does. Below the runner VMs half a
  load per core is enough for a repeat.
- A push of sm itself (`sm ship`) no longer repeats what is proven. After a green check of exactly this commit and base, at most an
  hour ago and with the same sm and uv, the pre-push check leaves out the commands and test files that check ran, compared word
  for word, and the steps that the PR's CI runs in a job without which it can never be green: whole-repository types, format,
  contracts, but never a look for secrets or confidential terms. Both are read from the head itself (Core's script, `make -n`,
  the CI file), never listed in sm. A push by hand and every doubt run the whole hook as before.
- `main-sonar` is a new alert: Core's job "Sonar ratings" is red on main. It comes while the rest of the run still goes, names the
  rule, the file, the line and whether the line is new, and the two ways out: a fix, or a written closure of a false alarm and
  then the scan of that run again. The build timer cuts nothing while the ratings are red.
- `sm release resume X.Y.ZrcN --republish --reason R` also publishes a build again that `sm release build` or the timer cut on its
  release branch: the same tag, only the failed jobs of its Publish run, then the follower with every check of origin and
  signing as the first time. The alarm of a failed build names this way and `sm release build`.
- The build timer counts what was merged since the last version that came out: a tag whose Publish failed is no longer the last one,
  a build that a person withdrew still is. The second start of a cut that had to wait respects red Sonar ratings too.
- `sm release promote X.Y.Z` runs Core's workflow "Promote" for a candidate on Beta: without `--live` its dry run, which judges
  every proof and writes nothing, with `--live` the promotion with the very same files. It reads the open P0 and P1 bugs of the
  product from the tracker: one that Stable does not have holds the candidate back, the others are named in the output and in
  Core's record (a P0 needs `--despite-p0 REASON`). A fix counts when its merged pull requests are in the candidate's commit,
  and a version only when somebody named it: `sm work add --found-in` and `sm work set ID found_in=V` now keep that as `named_in`,
  apart from the newest release that sm fills in. It follows the run and names each missing proof with what brings it. The same command resumes a
  promotion that stopped. `sm release verify X.Y.Z` expects a candidate on Beta nowhere on PyPI.
- `sm release after X.Y.Z` prints no checklist while nobody can say what the version is: GitHub does not answer, or the facts
  contradict each other (exit 75). `--live` stops then too, the owner update names candidates as candidates, and with `beta` in
  RELEASE_CHANNELS the local train cuts nothing from main, not even with `--now`.
- The Bash hook no longer reads the text a command writes into a file (a here-document with a quoted end word) as commands. When
  the same command line starts a shell, a script or ssh, everything is still read; the rule against `--no-verify` and force
  pushes reads the whole text as before.
- `sm why X.Y.Z` says first what the number is: a release candidate and since when it is on Beta, the release and when it was
  promoted, or a release cut from main. A stage that GitHub does not tell is said to be unknown. `sm status --releases` counts
  both ways of numbering side by side: a promoted candidate is a release from its promotion on (channels, tokens per release),
  Beta keeps it until the next one comes, and a bug met on a candidate did not reach Stable. A new issue, the sweep, the released
  stamps and the checklist after a publication take no candidate for a release.
- A candidate with a plain number goes to the internal TestFlight group like any other, and `beta` in `RELEASE_CHANNELS` counts as
  ready. After its promotion the same build stays: the follower uploads no second one.
- A candidate with a plain number is followed like any other: the origin of its tag is proven before anything of it is built or
  signed, its signing is approved only while it is not public, and a plain tag off main that nobody here asked for raises
  `rc-tag-unasked`. The release watch reads the runs of such tags too.
- `sm release build` and the build timer can cut a candidate with a plain number: the next X.Y.Z above every number a tag or a
  release branch used up, never while the last rcN has no final release. The readiness then asks the rules of every `v*` tag. A
  signing environment that admits a wider tag pattern counts only when nobody but the deploy key can make such a tag. With
  `beta` in `RELEASE_CHANNELS`, `sm release X.Y.Z` no longer cuts a new version from main.
- Whether a Core version is a build, a candidate or a release is read from GitHub, no longer from its number: where its tag was
  cut, the pre-release flag, the promotion record. So a candidate with a plain number X.Y.Z counts as a candidate, is stable only
  from its promotion on, never goes live on the Mini, is made Stable by Core's `promote.yml` only, and stamps no issue as
  released. `sm status --activity` names the `stage` of each release and, for a promoted one, `promoted_at`.
- A main run that ended because GitHub cut a job off (the job's own time limit, or a fault of GitHub's machines) is rerun once by
  the queue itself, also during a release, when the job's log shows no failure before the end and did not go silent long before
  it. Otherwise, and when it is cut off again, it is at once the alert `main-cut-off:RUN` with the job, its time, the reason
  and the command. A run that a person cancelled or a newer commit replaced stays as it is.
- `queue-standstill` is a new alert: queued Core pull requests wait for more than 15 minutes because of main's state or a merge
  freeze, and no unfinished run of main or of a release will change that. Both alerts wake the coordinator.
- The queue loop no longer uses a whole processor core while it is idle. It compared every queue item with its journal after each
  pass of a second, and read and parsed the journal of main (98 MB) nine times for it. A process now reads each part of a
  journal once, and an idle pass only looks at the times of the files. `sm status` and every other command that reads the
  journals start faster too. Each alarm has its own event in that journal, written when it changed; the switch to this version
  turns the 3027 copies of the whole alarm list into those events (102 MB become 10 MB) and keeps the old file compressed.
- The standards step of `sm check` runs in sessions of 55 files with four workers, and a check has 120 s in total (it had 90): Core's list
  `scripts/preflight_standards.txt` names every test that only reads the repository, which no selection finds.
- `sm check` on a loaded machine: a test file that the full suite of this very tree ran is not run again; tests that
  failed by their time limit or a crashed worker, at a load over one per core, run once more by themselves when the load is
  lower, and are named in the output, the receipt and the ledger of flaky tests; one failure for another reason, and nothing
  runs again; checks of Core worktrees run one after another. `sm ship` starts its check with
  the extended budget, so does `--rerun-flaky`, and the last line of a refused ship names `--rerun-flaky` where it can help.
- A GitHub run that has been queued for more than a day and has no job is left out wherever `sm` lists runs, and named once on
  stderr. GitHub never starts such a run and refuses to cancel it; `sm self runners apply` waited two weeks for one of 7 Dec 2026.
- `sm ship` no longer runs the full local suite before every push: the pull request's own full CI run is the proof. When Core's
  selector narrows that run to the tests a small change can affect, or the suite of this tree was red here, it still runs here
  first. `--suite local` runs it by choice; `--suite ci --suite-reason REASON` leaves it to CI in every case, as before.
- `sm release X.Y.Z` without `--dry-run` refuses at once and names `sm release drive X.Y.Z`, the command that cuts a release; it
  dispatched Core's workflow before, which refuses every real run. The help, the runbook and `sm why X.Y.Z` name the driver too.
- A pull request whose diff guard findings the operator read (`sm queue add N --expected-head SHA --authorize-guard REASON`) joins a
  batch: one CI run for up to five of them. The batch is queued only when every finding of the combined diff is one of those, in
  a file that is byte for byte the one that was read; the findings are read again right before the merge.
- A full pull request run that was green only after a rerun counts as evidence: the queue takes the head's newest green run with its
  latest attempt, and Core's own judge on main decides what of the earlier attempts may count.
- The live sm can be switched while a full suite runs, and nobody is refused while a switch only waits. A suite, a ship that
  waits for its merge and the follower of a release candidate (until its TestFlight step begins) hold the writers' lock only
  while they write, and take it again only when no switch is announced. The switch looks for a quiet moment first (2 minutes, or
  `bin/promote --wait-idle`) and announces itself only then, for at most 20 seconds for each of its two moves of the state; a
  write command that meets it waits it out. A ship or a follower that finds another version live ends with exit 75; the suite's
  receipt and the candidate's request stay. A copy that a switch which gave up left behind no longer replaces a newer state.
- A write command that starts while the live sm is being switched ends with exit 75 instead of running on in the old version: the
  launcher now says which release was live when it started the command (`STEUERMASCHINE_LIVE`).
- The default of `release_dir` is `release-work/heinzel` in the project's state directory, a folder only this account may open. It
  was a fixed name under `/private/tmp`, which another program could make first. The setting and `HZ_RELEASE_DIR` are unchanged;
  whoever used the default clones Core at the new place. `bin/promote` and `bin/merge-slice` no longer use guessable names either.
- A full suite (`sm check --suite`, `sm ship`) waits for a TestFlight step only while it archives, no longer through its wait
  for the publish, its upload and its questions to Apple, nor for the lock of a cut; an exclusive run still holds it back.
- A release candidate is no longer refused while main's flaky run has its retry: sm gives Core's base rule as long as Core's own
  `BASE_WAIT` allows (at most 40 minutes), says in the log what it waits for, and raises `rc-branch-refused` only for a refusal
  or the end of that wait. An approval that follows clears the alarm.
- Without `alarm_notify` or `release_train_notify` an alarm is a notification on this Mac, without a delivery error. The
  Telegram bridge's send script is no longer picked up by itself.
- The old name of the Dev channel is gone from the code, the files' names, the texts and the test data; a test fails when it
  comes back. sm reads hz's old stored value (`edge`, up to 0.9.99rc32) in one place and shows `dev`. The readiness of
  release candidates accepts `rc`, `beta` or, for now, `edge` in Core's variable `RELEASE_CHANNELS`. The release watch and the
  rejection check no longer know Core's switched-off workflow `edge.yml`; the agent report activities are now `dev` and `beta`.
- `sm status --releases` says what the work costs in tokens, approximately: per closed issue, pull request, build, release
  candidate and release, coordination per build, by model and role, per review round, from cache, and the ten most expensive
  issues. Each version shows what cutting it and what its contents cost. Source are the numbers in Claude Code's local records
  (setting `asks_transcripts_dir`), weighted by list price; never what was said. Contract: `docs/status-releases.md`.
- One word per thing in what sm says: a build is every version cut from main, a release candidate is a plain number on its
  way to Stable, a release is a promoted candidate; the channels are Dev, Beta and Stable. `sm release build [COMMIT]` is the
  new name of `sm release rc`; the old name does the same for one version and says the new one on stderr. The alarm texts,
  `sm status`, `sm why` and the help texts follow; the names of settings, alarm keys and JSON fields are unchanged.
  `sm self lint --naming` checks the words.
- Memory leak watch on the performance history of every host, instead of a sampler on one Mac: a web or daemon process that
  keeps growing over 8, 24 or 72 measured hours of one life raises the ALERT `memory-leak:HOST:SERVICE` with the growth per
  hour and since when; `sm status --performance` lists it in `leaks`. Samples now hold the footprint too (`web_footprint_mb`,
  `daemon_footprint_mb`). Four measurements in a row without any sample raise `memory-watch-blind`.
  An alarm clears after three judgements without its finding and keeps its acknowledgement while the same process runs; a
  host that cannot be watched shows as `memory-watch-blind:HOST`.
- `sm release resume X.Y.ZrcN --republish --reason R`: a tagged release candidate whose Publish failed is published again
  by the run that made its tag (failed jobs only, the same tag and finished artifacts, at most Core's 3 attempts). Only when
  no surface has it and every answer is readable; a public release, a draft and a version on PyPI are refused with the next
  step. `--replace-tag` names this route for a tagged candidate, and a drive waiting for the release stops with it as soon as
  the Release tag run ended without publishing (it waited two hours).
- `sm status --performance`: hz on every host over 30 days (command start, one operation, API response, memory and mean
  CPU of the web and daemon services, with version, channel and load). The queue loop on the controller starts a
  detached, read-only `sm performance measure --due` every `performance_interval_minutes` (default 30; 0: off) and keeps
  the samples `performance_keep_days` (default 90). A figure that cannot be read is null with its reason; a host that is
  off has a gap. Contract: `docs/status-performance.md`.
- Stall predicates on the queue tick, from files only: `rc-due` (the RC timer said `would-cut` on the same commit for
  30 min, no release step runs: release lock, RC dispatch or drive, unfinished RC receipt) and `coordinator-idle` (a
  fresh unacknowledged stall ALERT holds and no top-level transcript in `asks_transcripts_dir` moved for 20 min).
  Setting `stall_wake`: off (nothing raised), shadow (default: both WARN, never pushed; "would wake" with the reason
  goes to the queue log, the day's log and `auto-actions.jsonl`, and counts against the rationing, so a switch to live
  right after a shadow wake waits for the next stall set), live (`rc-due` is an ALERT; one headless coordinator:
  `claude -p` on `stall_wake_model`, permission mode dontAsk with only `stall_wake_tools` (commands of sm and reads; git,
  gh, uv, python and shells always denied), the project's settings only, no MCP servers, in the required `stall_wake_dir`, a minimal environment, stopped after `stall_wake_minutes`). Rationing: one per hour, one
  per stall set, 4 per night, 8 per day, a lock file, never during a release step. The owner gets ALERT
  `stall-wake-failed` after two failed wakes of one set and `stall-unresolved` when a set outlives a good wake by 2 h.
  `rc-due` wakes an agent only with `stall_wake_rc_due` (owner decision). `rc-timer.json` keeps `since`.
- A queue row held only by its moved reviewed head is queued at the new head when every commit after the reviewed head
  is a clean, unmodified merge of main (its tree is `git merge-tree` of its parents), the PR's own change is byte-identical (whitespace counts) and the diff guard reads the recorded
  findings (the #1421 case), audit-logged; the PR is read at most every 15 min for a day.

- Batch queue: a PR whose operator guard authorization covers its head (bound to the guarded head and the PR's own
  diff, given over no diff guard findings, no independent review required) joins a batch instead of going alone. The
  batch records the members' protected files (path and blob) and merges, like an authorized single PR, only while every
  protected file of the combined diff is byte-identical to an authorized one; audit-logged. The authorization carries
  to a new head when only clean merges of main follow (each merge tree is `git merge-tree` of its parents) and the own
  and protected diff are byte-identical, audit-logged (also `sm pr update`'s carry). With batching on and a ruleset that
  does not require an up-to-date branch, a member only diverged from main waits up to 30 min for the next batch instead
  of a branch update and CI run of its own.

- The RC timer, in shadow mode only: on the queue tick, once per 15 minutes inside `rc_timer_hours`, it logs
  `would cut X.Y.ZrcN on <sha>: <reason>` or `skipped: <reason>` (queue log, `rc-timer.json`, a note when it changes) and
  cuts nothing. `sm release rc-timer` shows the decision now. Setting `rc_timer`: off, shadow (default); live is refused
  until the owner decides, after release-branch RCs exist.

- Setting `rc_timer_hours`: the hours of the RC timer's slots, `OPEN-CLOSE` in Europe/Berlin, default `0-24` (round the
  clock; before, the timer paused at night). `7-23` pauses at night, `22-6` runs over midnight. `sm release rc-timer`
  shows it, and `rc-due` lets the timer's last row stand for the closed hours and one hour.

- `sm status --runners`: each host's history point carries the host's CPU busy % (`cpu_busy`, `cpu_from`) and the
  shares of memory pressure warn and critical; `hosts[].usage` sums up the 24 h (slots, CPU busy mean and p95,
  pressure shares), and the text prints it under each host. Samples without CPU idle fall back to load per core.

### Changed

- A new version of sm goes live as soon as its canary time is over. Until now the switch waited for a moment in which no command wrote,
  and `sm check`, `sm ship` and the follower of a candidate left none for hours. A running command ends normally in the version it began
  with; `sm ship` no longer stops with exit 75 because of a switch. Only a version that moves state files to other names still waits for
  the commands that write, and says which files.
- One word for the tracker: `work`. Everything `sm beads` and `sm work tasks` did is under `sm work` (`sm work add`, `sm work list`,
  `sm work lint`). The old names are gone; `sm` answers them with `sm work`.
- `sm next` prints about ten lines on a healthy day. It leaves out what nobody can act on: a release older than the newest final, a focus
  entry whose worktree is gone, the count of builders, runs that GitHub never starts. It names the open candidate and the first ready work.
- Bare `sm` and `sm status` say how many bugs are open and name those of priority 0 and 1. `sm work list bugs` lists them, and
  `features`, `epics` and the other kinds do too. An unknown word is refused.
- The labels `from-hz`, `wish` and `next` and the key `next_at` belong to the bead schema. What the owner wants next goes before everything
  else of its priority. What the owner sent is never called stale and never closed by a sweep.
- A command that waits holds no lock. `sm release rc-follow`, `sm release ios` and `sm self runners apply` kept a new sm from going live
  for as long as they waited. `sm work backfill --apply` plans without the tracker's lock and reads again only the beads it changes.
- `sm status --runners` calls a runner slot busy whichever repository its job is from, and names the job.
- An alarm goes to `alarm_notify`, else to a notification on this Mac. The setting `release_train_notify` is read and
  ignored; `sm self config` says so.
- `sm why main` says "not judged yet, the macOS run N is still going" where it said "red" although nothing had failed. The queue holds as before;
  with `--format json` the reason is in the new field `not_judged`.
- Commands that had a second name keep one: `sm review next` (was also `review list`), `sm release build` (`release rc`), `sm review sonar`
  (`ci sonar-close`), `sm why main` (`ci main`), `sm self runners apply` (`runners apply`). `sm` answers an old name with the new one.
- Commands that no person, agent or program uses are gone: `sm timing gate`, `hosted` and `stages`, `sm ci classify`,
  `sm ci import-hosted`, `sm ci triage`, `sm ci quarantine`, `sm doc skills generate` and `link` (`sm self doc` prints every command
  with its help; no file stores it a second time), `sm doc section`, `sm doc checkpoint`, `sm doc velocity` and `velocity-record`,
  `sm head preflight` (`sm check` is the local check), `sm head coverage`, `sm head junit`, `sm head review-brief`,
  `sm alarm check` (`sm alarm list --check`), `sm alarm asks` (the queue tick records that alarm),
  `sm release train next`, `sm release train plan`, `sm release assets`. Who types one reads which command does it today, if one does.
- `sm release cut` and what only it needed are gone: `sm release admit prepare|apply`, `sm release replan`,
  `sm release notes-audit`, `sm head manifest`, `sm head nonconsumers`, `sm head hash`. A release goes out with
  `sm release drive VERSION`; the ways out of a stuck one are in `docs/RUNBOOK-release-cut.md`.
- The command guard no longer looks for the scripts sm replaced: they are deleted. The rule stopped texts that only named one. No other rule changed.
- `sm ci one rerun` works in every repository of the project (`--repo plugins`, `--repo sm`), for the runs that hold a merge; a release
  is never repeated from there. A red run on main is repeated also when all job slots are taken: GitHub queues it.
- `sm gate run` gives each command a temporary folder of its own for pytest. All runs of a user shared one, and a run that cleared it made
  another fail after all its tests had passed. The folder of a red run stays a day.
- The README shows the commands of `sm -h`, `docs/README.md` lists the documents, and a page that nothing needed is gone.
- `sm next` sees a `sm ship` that runs its suite or waits for the review of protected files. It took such a run for one of the old
  admission and left it out.
- `sm next` no longer looks for admission packets, receipts, rehearsals and the processes of the old tools, and its traps no longer warn of
  them. A focus head that is only local gets `sm ship WORKTREE` as its next command. One GitHub read less each time.
- The settings of these commands are read and ignored, such as `queue_service_label`; `sm self config` lists the ones a file still names.

### Fixed

- The merge queue reruns a run that it cancelled because a job found no runner also when other jobs of that run had really failed. Until now
  it cancelled such a run and nobody started it again. The failed jobs go along once; the next attempt is judged as before.
- The jobs of a run are read 30 at a time. GitHub answers a request for 100 jobs of a repeated run with an error, so the queue and the
  release commands could not read such a run at all. A list with a page missing counts as unread, never as complete.
- `sm flow` counts a released change of `sm` as released also when its tag reached this machine before main did, and a change of a plugin's
  tests alone no longer waits for a release. `sm flow --backfill` corrects the last 14 days.
- `sm check` splits new test files, for which Core has no measured time yet, over more commands: up to 40 of them went into one, which was
  cut off after 150 s. On a Mac it runs mypy and pyright a second time as on Linux, so what only CI's Linux shows is found before the push.
  A full run leaves the desktop test to CI by name; the run lock refused the whole suite for it.
- When the command guard refuses a line with a search in it (`grep`, `rg`, `git grep`, `git log`), it now says what to do: use your own
  search tool, or put the text into a file and use `grep -f`. It refuses the same lines as before.
- The queue puts green pull requests of Core into one batch again, and brings a branch up to date again. GitHub refuses a noreply address in its
  call for a merge into a branch, so every batch failed with "Unverified email address" and each pull request was tested once more alone.
  sm now works the merge out itself and writes the commit with its author named; a private address can't get into it.
- A release push waiting for an idle machine (`sm gate run --exclusive`) no longer gives up while gated runs drain:
  its 1800 s limit counts only time no gated run holds a slot (4 h in all at most). `sm ci backfill` holds and cancels
  its runs while such a push waits for this host or holds it: backfill VMs kept the load above the start bar.

- The TestFlight step reads App Store Connect from the end of the upload on, not from the publish: while it waits for
  the published release it reads processing, group and beta state every 15 s (read only; the group is asked after the
  publish), so `valid` is Apple's time. Every read is in the running receipt (`polls`: state, group, beta, the group
  request's answer, errors; repeated reads counted with `reads` and `last`, each entry names its `run`), and a retry
  keeps the runs before it and their `listed` and `valid` stamps. The running receipt carries a `heartbeat` (every
  30 s, from its own thread): a step without one for 2 min is dead for the follower, which tries again, and for the
  alarm. A 429 or 5xx `Retry-After` (ASCII delay seconds up to 6 digits or an HTTP date; anything else is ignored) is
  honoured within the bound, also by the back-off of the reads before the publish. Tests for the 300 s back-off cap, the reset after a
  good read and the 10-min bound of What to Test (bead gxtue).
- An operator guard authorization (`sm queue add N --expected-head SHA --authorize-guard R`) is bound to the PR's own
  change, not its head: it records the digest of the PR's diff against its merge base with main, read by Git
  (`git diff --no-renames --full-index --binary`, mode lines included; only hunk line numbers and index blob names are
  normalized). When main moves, the queue updates the PR itself (`sm pr update`), which carries the authorization to
  its merge only while that digest and the diff guard's findings are unchanged; a new commit, a mode change, a rename,
  a binary change or a conflict resolution that changes the PR's lines drops it (bead u4fit). Authorizations recorded
  before have no digest: the queue does not update them, and `sm pr update` drops them instead of carrying them.
- The TestFlight confirmation reads App Store Connect every 15 s (was 30), asks the internal group for the build at
  the first VALID read (no 120 s grace) and logs each change of state, group and internal beta state with its time in
  the receipt (`polls`), so a slow leg of G1 names its cause (bead gxtue). App Store Connect not answering (429, 5xx,
  timeout) is waited out with a back-off within the bound instead of ending the step NOT-CLEAN; `ios_wait_minutes`
  is 120 (was 30: Apple took 70 min for 0.9.99rc1), and the stuck alarm and the follower's "running elsewhere" follow it.
- A release candidate X.Y.ZrcN gets its iOS build (bead muuat): the driver's follower (`sm daemon train`) starts the
  TestFlight step of the newest candidate at its tag and confirms it once the pre-release is published (3 attempts);
  `sm release VERSION` no longer skips a candidate. TestFlight gets X.Y.Z with the next build number (a later final
  gets a higher one), internal group only. The receipt records `marketing`; `sm release ios`, `sm why` and the RC
  view of `sm status --metrics` show `X.Y.ZrcN = TestFlight X.Y.Z (N)`; the archive carries `HEINZEL_RELEASE_VERSION`
  so the app shows the full version (Core: Info.plist `HeinzelReleaseVersion`).
  `sm release rc` no longer requires `HEINZEL_IOS_TESTFLIGHT` or the app-store-connect environment (that variable
  would turn on Core's own final upload beside sm's). A step running elsewhere or a wait for the publish uses no
  attempt; the candidate's step runs only on the driver (`ios=drives`), an error in it keeps the Latest's result.
- The queue updates a queued sm, plugins or other non-Core PR whose checks are green and that is only BEHIND main
  (`sm pr update N --repo WORD`, queued again at the new head with its flags) instead of holding it as "checks not
  settled": once per PR per main tip, at most 2 updates in flight, never on a red PR; a failed update takes the row
  out as needs work naming the conflict; a head-bound guard authorization is not updated and its line names the
  command. `sm why sm N` finds the queue entry `sm #N` (it said "not queued").
- The queue state keeps `main_rerun_green` through `load()`: a main run green on a later attempt is recorded once, not
  on every tick and every `sm why` (state file rewritten, a queue.log line, the loop woken).
- `sm status --activity` says whether the bead tracker was read (`beads.read`; false means the zeros are no count),
  names it (`beads.tracker`), splits the bugs not closed by status (`beads.bugs_by_status`: open, in progress, blocked)
  and counts the bugs opened and closed per day in `beads.bug_history`. The bead part is versioned
  (`beads.contract` 2, docs/status-activity.md).
- An unread tracker (or one that answers no bead at all) sends no bug counts, so an older reader shows none instead of
  zeros; a cached answer of an older sm is read again; the tracker's bead list is parsed from stdout alone, so a
  warning bd prints on stderr no longer makes the list unreadable.
- The merge queue judges main's push run by its latest attempt (owner rule 12-02): a push run green only on a rerun is
  green and arms the queue, instead of red until a first-attempt green run. The failed jobs of its earlier attempts stay
  visible as evidence (`sm queue why`: "on attempt 2 (rule 12-02 ...): run N attempt 1 failed JOB"; once in the queue log
  and the queue state `main_rerun_green`). Still red or no evidence: a failed, running or cancelled latest attempt
  (red after a timeout), a dispatched run's rerun off the merge tier, any scheduled rerun, a macOS-lane run alone.
- The iOS step of `sm release VERSION` / `sm release resume VERSION --live` starts when the release tag exists on its
  merge commit, not at the publish (about 9 minutes earlier): it archives and uploads the tag's commit while the Mac
  release is signed, then waits; processing, the internal group and What to Test are confirmed only once the signed
  release is published and origin's tag still peels to the archived commit. A release this call does not publish, or a
  tag moved or deleted meanwhile, leaves the build NOT-CLEAN (a later `sm release ios` resumes or supersedes it as
  before). The step marks no release. The internal group takes builds by itself (only the owner's devices; owner
  decision 2026-12-15): until the publish confirms it, the receipt, `sm release status` and `sm why` say "build N of an
  unpublished tag, internal group only". While waiting the step reads App Store Connect only (the listing time and
  the ASC ID). `--replace-tag` treats such an unconfirmed build of the old tag as no release surface: it records it
  under `tag_replacement.original.ios_unconfirmed` and marks the receipt NOT-CLEAN, superseded (the receipt is kept
  under `ios/history/`, the submission ledger untouched). New setting `ios_publish_wait_minutes` (45, from the tag);
  the stuck alarm counts each part (build, wait, confirm) on its own. A failing TestFlight hook never stops a release.
- The iOS receipt records `phases` (lock, checkout, archive, upload, wait for publish, ASC listing, processing VALID,
  internal group, What to Test) and `sm why VERSION` shows one `ios` row per phase under the iOS row.
- `sm release VERSION` and `sm release resume VERSION --live` start the iOS step (`sm release ios`, internal TestFlight
  group only) when the signed GitHub release is published, beside PyPI, compose and acceptance, instead of after
  ACCEPTED and the Mini update. Neither waits for the other: a NOT-CLEAN build stays an alarm and never holds the
  verdict or the Mini update. Nothing wider than the internal group is done by this step.
- The iOS receipt's `at` is the end of the step (new fields `ended` and `delivered`: when testers got the build), not
  its start, and G1 of `sm status --metrics` stops its clock there. A later verify-only run keeps `delivered`; receipts
  written before this change are read as before.
- The merge queue judges Core's main by main's current tip: green only when every required cell, Linux and the macOS
  lane, has a completed green run there (a docs-only tip is judged by its parent). A failure on an older commit no
  longer pins the queue, a run that skipped every cell is no evidence, and no evidence on the tip counts as red.
- A queued PR that diverged from main stays queued with its flags: the queue runs `sm pr update N` for it, one update
  at a time, only on a green tip with no Core PR armed, once per head and at most twice an hour; a failed update raises
  an ALERT instead of a retry. Before, the PR fell out of the queue and waited for someone to queue it again.
- A green queued PR that the queue does not arm raises an ALERT after 10 minutes (was 15), with the reason and the
  command that clears it.

- The release follower (`sm daemon train`) records LIVE-OK and closes the release window when its own proof succeeds,
  as `sm mini update` does. Before, the "Mini follow" stage of `sm why VERSION` ran until someone typed that command.
- The release follower (`sm daemon train`) only proves a release live; it no longer runs `hz system update` and
  restarts on the Mini over ssh every tick. Each Mac's own automatic updater installs the release. The ssh updates
  raced that updater, left change gates behind and held it off for six hours at a time.

### Changed

- `sm check` waits in process, first come first served, for a check slot, the load bar and the run lock, up to 540 s,
  instead of exit 75 after 60 s or at once over the load bar. It holds no check slot while a command queues, and queue
  time does not count against the 90 s budget. `--no-wait` gives the old answer at once.
- The run lock has a long lane: `bin/check`, or a command whose green p50 is over 300 s, takes one slot of its own
  (load bar 40) and never a fast slot. `bin/check` runs its tests on pytest-xdist workers, within the lock's cap.
- The fast lane follows the machine like the check slot pool (it was 3 slots); `lock_fast_slots` may only lower it.
- The check slot pool of `sm check` follows the machine: max(4, min(cores // 2, memory GB // 5)) checks at once (9 on 18
  cores and 48 GB, never under 4), and no check starts at a 1-minute load over max(30, 2 * cores). Both were fixed at 4
  and 30. A run without a slot or over the bar exits 75, never READY.

### Fixed

- A waiting exclusive run (`--exclusive`, a release) is no longer starved: while it waits for the running work to end or
  for the load to fall, no new fast, long or heavy run without a priority starts.
- `sm ship WORKTREE --plan` prints the route of a head (main, check, protected paths, push and PR, merge tier, release)
  and checks it without running a step; a route that cannot be taken is refused (bead 32mg).
- `sm status --activity` lists the merged pull requests of 14 days (`prs.merged_list`) and each repository's
  published GitHub releases (`releases`, back 90 days; pages beyond the newest 100 are read at most once an hour),
  so a dashboard can show events, release history and merge-to-release time.
- `sm status --runners` reports each runner host's real sizes (`hosts[].cores`, `mem_gb`, `vm_cpu`, `vm_mem_gb`) and
  its VM slots over the last 24 h (`hosts[].history`, quarter hours), from the host's own sampler; no new GitHub call.
- `sm status --runners` reports the VM image version of each runner host (`hosts[].golden`) and running VM
  (`hosts[].vms[].golden`), and the latest one (`golden_latest`); unknown stays null.
- The release follower (`sm daemon train`, and the loop of `sm daemon tick`) runs on the Mac whose roles in
  `config/hosts.toml` name `release-test`, driver or not, so the Mac with the live service keeps following accepted
  releases while another Mac drives. Without that role it runs on the driver, as before.
- `sm why X.Y.Z` shows result and time of PyPI, compose and acceptance for a release whose tail Core's hosted
  `release-tail.yml` ran (0.9.83 showed `?`). Without run ids of the local driver the three stages and the shard rows are
  read from that one run's publish steps and acceptance jobs. Read only; what publishes is unchanged.
- A promote no longer makes `sm status` (`--runners`, `--activity`, `--prs`, ...) answer "busy" while it waits for running
  steps and switches: a native command can say `writes_if="write"`, and a run without that option is a read (no writers'
  lock, no wait for the switch). `sm status --write` and every other write command still wait for the switch.
- `sm release ios` no longer adds a build by hand to a TestFlight group that has access to all builds: App Store Connect
  answers that POST with an error (0.9.83 builds 58 and 59: HTTP 404) and lists the build by itself some minutes later.
  The step waits for that membership.
- A Core release whose tag `--replace-tag` replaced now reaches TestFlight from the replaced tag (0.9.83 build 58 was
  archived from the old commit). The route force-fetches the verified new tag into the release checkout before the tail
  reads it. `sm release ios` refuses before archiving when the local tag does not peel to the commit origin's tag peels
  to, and names the fetch. A replacement upload accepts Core's hosted release tail as acceptance authority when the
  release's acceptance.json names it, it is a successful `Release tail vX.Y.Z` dispatch on main at the tag's commit and
  the verdict pins the published wheel and profile. `--supersede-build-id` with the ASC ID recorded in a receipt from
  another revision, and `--expected-revision` set to the tag's commit, replaces that receipt and keeps the old one under
  `ios/submissions/history/`.

### Changed

- `sm release plugin` reads the publish job log again (5 tries, about 60 s) when GitHub has not served it yet, instead of stopping
  with "released no readable RELEASE_TAG". Any other error, and a log that stays unavailable, still stops as before.
- Tests start with the text output format (a pytest plugin resets `OUT`), so a test that left json on cannot fail the next test
  in a sharded or parallel run.
- Pull request CI runs the tests in 4 parallel shards (pytest-xdist inside), merges their coverage, enforces the same floor and
  feeds that coverage.xml to the Sonar gate instead of running the suite twice. Required check `check` is unchanged.
- The PyPI job of an sm release survives a Sigstore outage (69jp7): when an upload step fails and Fulcio or Rekor answer
  HTTP 5xx, the job waits with backoff (at most 10 minutes) and the same upload runs again, twice at most,
  with attestations on; each wait and retry is written to the job summary. Any other failure, or an outage that outlasts
  the budget, still fails the release.

### Added

- The batch queue, off by default: with `queue_batch_max` 2 to 5 the queue merges up to that many ready, plain Core PRs
  onto main in one `batch/*` PR and one CI run. A red batch of three or more is split in two halves once; a member that
  conflicts with main goes alone. PRs with a guard authorization, expected head, review pin, override, main lane, a
  protected path or a release branch never join. Each member's bead is stamped `merged_in: PR #N via #B`, and the
  release notes get one entry per member. `sm queue batch` shows what it would combine now and starts nothing. `sm queue add` keeps the `--expected-head`
  pin on a row only where a guard authorization, an override or diff guard findings are bound to that head.
- Bare `sm` lists the commands, grouped, with this Mac's role on top (`THIS MAC  air: runner-ci; driver is mini`, from the new
  hook `sm_banner`); `sm --command-tree` is `sm self tree --json`. The dashboard that bare `sm` printed is `sm next` (`sm go` still
  works). On a Mac that is not the driver `sm next` never names a writing command: it says the driver handles it.
- One driver at a time: `driver` in the management checkout's `config/hosts.toml`. `sm daemon tick` / `sm daemon install` (one
  launchd job per Mac) follow sm releases, pull the checkout and run the writing loops only on the driver; the queue loop, the
  release follower and `sm release drive` refuse elsewhere with "driver is NAME". Bare `sm` and `sm status` show `THIS MAC`
  (JSON `this_host`). Read-only `sm` works without `core_repo_dir` (main, branches and history from the GitHub API); an
  unreadable Core fact in `sm status` is an UNKNOWN line, not a traceback.
- `sm status --runners` is host first: one line per Mac of `config/hosts.toml` (name, roles, slots, state with its reason:
  `busy 2/2: JOB (#PR) 4 min`, `waiting: memory ...`, `offline (...)`), then what runs now with its Mac, a one-line summary of the
  last 24 h (jobs, failed, cancelled, median and p90 wait) and the 7-day waits and speed. `--jobs` adds the full job tables,
  VMs and ledgers; JSON is unchanged.
- `sm release resume VERSION --replace-tag --reason TEXT [--candidate-gate] [--live]`: a Core release whose Publish
  failed after its tag, with nothing published, gets its tag replaced. It records the original annotated tag object,
  peeled commit, failed run and reason; refuses a version that any surface has (GitHub release or draft, PyPI, Standard
  app, acceptance marker or tail, iOS build); cuts a notes-only candidate on current main and needs its first attempt
  green; re-checks just before the merge that the old tag is still the recorded object; then verifies that Core's
  Release tag run replaced exactly that object on the merge of the tested tree, and continues the normal tail. A failed
  candidate is closed and the freeze lifted; the same command continues after a fix on main.
- `sm status --runners` reads every runner host of `config/hosts.toml` in the management checkout (`queue_records_dir`;
  one `[[host]]` per machine: name, ssh alias, hostname, roles) at once when no `--host` is given; a host whose
  hostname is this Mac is read locally, an unreachable one is `offline`. Each host gets its availability, computed by
  sm from its supervisor's own gate functions: `offline`, `gated` with the reasons (memory, AC power, idle user, drain),
  `busy` or `idle`, plus slots, runners online, jobs, failures and minutes of 24 h; softnet without setuid root is a
  warning. The runner library moved into the core (`steuermaschine.runners`, generic: labels, gate variable and host
  folder are a `Profile`); the heinzel plugin passes Core's values (`status_runner_labels`, `status_runner_gate`).
- `sm daemon export-state` and `sm daemon import-state`: the driver's state (queue state, the release in flight, holds,
  merge freeze, overrides, alarm state, the iOS upload record and the untracked notes of the day) moves through the
  orphan branch `driver-state` of the management repository. Export refuses when the branch on origin is not what this
  Mac last wrote or imported, so there are never two writers. The release follower makes a release live on every Mac and
  leaves the iOS upload to the driver (`follow(ios=False)`); the iOS record is now the state file `ios-upload.json`.
- `sm queue list` and `sm queue why` (and `sm why`) show an estimate of when each queued PR and the whole queue merge
  (`eta`, text and JSON), with what it is based on: 7 days of the queue log's merges (cadence, idle gaps left out) and the
  runner jobs cache's PR and main macOS lane durations and runner concurrency, under the serial merge rule (one update
  and CI cycle per PR and repository). While a blocker holds the minutes count from when it clears. `stats`: queued,
  needs work, merges in 24 h and 7 days, median queued to merged, current blockers. Local files only, no GitHub call.
- `sm queue add PR --expected-head SHA --override main-red --reason TEXT`: one green Core PR at its pinned head is armed
  while main's latest run is red for an unrelated reason. Its own required checks and the merge rule still hold, a ready
  `--fixes-main` PR goes first, release PRs and the publication path are refused, and the audit entry records main's
  failing run id and failed jobs and the advice. `sm queue why` shows the override on the item and, for a PR only a red
  main holds, advises (`advice: main-red override fits: ...` with the exact command, or `advice: no override: ...`).
- The operator's recorded override: `sm release resume VERSION --override GATE --reason TEXT` (first-attempt,
  waiver-attempt, settle-timeout) and `sm queue add PR --expected-head SHA --override merge-freeze --reason TEXT`. Each
  skips one named gate, once, and is written to the receipt or the queue entry and to the append-only audit log
  `overrides.jsonl` with the reason, the time and the exact identities. Tag and tree binding, signing, PyPI hash
  verification and acceptance have no gate in the table.
- The visible surface: twelve verbs (`sm`, check, ship, review, release, why, status, work, mini, alarm, note, self);
  everything else is hidden and keeps its path for jobs and hooks. Old visible names are stubs (`Renamed: sm NEW`):
  read-only ones run the new command, writing ones exit 2. `sm -h` is one page in the order of a working day.
- The unknown-command resolver: `sm sonar-close` answers `Did you mean: sm review sonar PR` and exits 2.
- One rule for list options: `--issue A,B` and a repeated `--issue` mean the same everywhere.
- `sm why SUBJECT` for a PR, a version, a run id, `main`, a branch or a bead; bare `sm why` for the queue and the release.
- `sm review sonar PR`, `sm ship PR`, `sm ship` for worktrees of other repositories, `sm release VERSION`,
  `sm status --write` (caps the tracking document), `sm alarm list --check` (absorbs `tick` and the asks).
- Trusted call counts (`sm self stats --calls`), `sm self doc`, `sm self tokens`, `sm self tree --all`.
- One journal per subject (PR, version, branch, bead) under `journals/`: pipeline runs, the focus list and the alarm
  acknowledgements live there; the commands that run the queue, the train and the release driver mirror their working
  files into them, and `sm` computes NEXT from GitHub and the journals only. `sm self migrate-state` moves today's
  state files in (`--back` writes them out again). Runs that are history never produce a NEXT.
- `sm note` writes the log of the day (`research/log/YYYY-MM-DD.md`); `sm status --write` renders the state section of
  the tracking document and caps its size.
- `sm release VERSION` refuses a mistyped version and one that is neither in flight, the latest nor the next.
- MIT license.
- PyPI metadata like heinzel's: a PyPI README, keywords, classifiers (Python 3.15, macOS and Linux, typed) and
  project links.
- Python 3.15 or newer is required.
- CI tests Python 3.15 on Linux, and on macOS on main.

### Changed

- README and AGENTS.md rewritten for the public repository; public SonarQube Cloud badges (quality gate,
  maintainability, security, reliability) without a token.
- The release runbook follows `sm release cut VERSION`, with the hand steps as a repair appendix.
- Internal port and migration notes left `docs/`.

### Fixed

- A failed candidate is rerun by sm once, at attempt 1; a resume never reruns again (two resumes took a candidate to
  attempt 3). A resume whose release PR checks are still running only waits: nothing is rerun and the stop says so.
- A Core merge freeze no longer holds the tools' own pull requests (steuermaschine, the management repository): a fix
  of the release tool can land during the release that needs it. The follower still swaps only outside a release window.
- `sm ship` shows a failed check in full (the refusal was cut at 500 characters and hid the finding), and a branch whose
  PR is open ships under that PR's title, not the subject of its newest commit.
- `sm work add --owner` prints the new bead's id when the tracking document has no asks table (it refused after
  creating the bead). `--candidate-capacity` without its identities prints each one with its current value.
- `sm release resume VERSION --withdraw --reason TEXT` takes back an unpublished, untagged release after its release
  PR opened, also while the candidate runs: it comments the reason, cancels the candidate's runs, closes the PR,
  deletes the remote and local branch at the recorded head, lifts the freeze, archives the receipt and closes the
  release window, so a later resume cuts again from main. It refuses once a tag, a GitHub release, a PyPI release or a
  merged release PR exists. The pause refusal names it.
- A pause before the release PR deletes the local-only release branch of the release checkout at its exact head (clean
  checkout, no remote branch), so the next resume no longer stops at "release branch already exists".
- A successful `sm release resume VERSION --pause` closes the Core release window, so the follower can swap to a newer
  sm while a release is paused (the swap waited on a release that only the newer sm could pause).
- `sm release resume VERSION --pause` lifts the merge freeze of a default-path driver that stopped before its release
  PR: it had no hold identity, so the pause refused and nothing else could lift the freeze. Only an empty sentinel
  newer than the receipt is removed, after the tag, branch, PR and PyPI are proven absent; `sm queue why` names it.
- CI: every curl is HTTPS-only, and the deny-list script runs with `--no-build`.
- Regex alternatives grouped explicitly in the CI cause and preflight readers (no behavior change).
- The standard-library-only test of the guard hook ignores `sitecustomize`, which some Python builds load at start.

## v0.0.1 (2026-11-14)

First public release: the `sm` core, the heinzel plugin and the toy and layer examples.
