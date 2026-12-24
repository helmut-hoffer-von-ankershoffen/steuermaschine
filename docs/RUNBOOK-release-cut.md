# Runbook: releasing Core with the heinzel plugin

Every line is taken from the `--help` of the command it names; when they disagree, `--help` wins. Placeholders are in
CAPITALS. Exit 75 means a fact is not true yet: type the same command again.

## The way in

1. `sm release` shows where the recent releases stand. It reads only.
2. `sm release build --dry-run` prints the plan and what is ready. Without `--dry-run` it requests a build
   `X.Y.ZrcN` from main (or from COMMIT on main). Core's cut job takes the newest tested base at or before that
   commit. A build stays a pre-release: never Latest. NOT-READY (exit 75) names what is missing and dispatches
   nothing.
3. `sm release drive VERSION` releases a stable version, on the driver: cut, merge, tag, publish, accept. VERSION is `X.Y.Z`
   or `patch`, and must be the release in flight, the latest release or the next patch or minor after it. `sm release
   VERSION --dry-run` checks the cut and the tail in Core's workflow "Release" and publishes nothing; without `--dry-run`
   it refuses, because that workflow refuses every real run.
4. While it runs, `sm why VERSION` says what blocks it, and `sm why X.Y.ZrcN` shows a build's stages. Read the
   failures there. Fix them forward in one head, then ask again.

The iOS build for the internal TestFlight group starts at publish. A failure there is an alarm, never an
un-publish.

## Plugins

`sm release plugin NAME` reads whether the version on the plugins repository's main is on PyPI. The plugins CI
publishes it on merge. `--redispatch` runs the release once more after a recorded run has completed. `--forget-run`
clears a recorded run when the version is on PyPI.

## Hidden commands for repair

`sm release resume VERSION` is what the workflow calls. `release verify`, `after`, `train`, `pr`, `drop` and
`recovery-*` run too but are not in `sm -h`. Type one only when `sm why` prints it, and read its `--help` first: it
names its inputs and what it changes.

| A release is stuck because | Type |
|---|---|
| its candidate is red (first attempt) | fix main, then `sm release resume VERSION --recut --reason TEXT`; or `sm release drop VERSION --close-pr --reason TEXT` and `sm release drive VERSION` |
| main moved before the release PR | `sm release drive VERSION` again: it cuts anew from the new main |
| the release PR is open and must not go out | `sm release resume VERSION --withdraw --reason TEXT` |
| the notes leave out a combined PR | the cut refuses before it pushes: fix the `Combines #N` lines of that PR's body, then `sm release drive VERSION` again |
| it is tagged, and nothing is public | `sm release resume VERSION --replace-tag --reason TEXT`; for a build `X.Y.ZrcN`: `--republish --reason TEXT` |
| it is half published | `sm release resume VERSION` goes on with the first step that is not done |

## Rules

- A review stop waits for a different agent to approve an exact digest: `sm review verdict SHA256 --approve`.
  Never write a verdict for your own work.
- Never move release state files by hand.
- `sm release status` shows the chain's run, the train's release, its PR, the candidate CI and the freeze.
