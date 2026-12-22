# Agent instructions for this repository

You work on `steuermaschine` (`sm`), a Typer CLI that steers changes from commit to live release. Where a rule here blocks you, say so in your hand-over; do not work around it.

## One repository

All work happens here, in the public `steuermaschine` repository: branch from `origin/main`, open a pull request,
merge after CI and review. The earlier private history is archived and never comes back: the public history starts at
the commit in `scripts/public-root`, and both the pre-push hook and CI refuse any commit that does not descend from it
(`scripts/check_public_root.py`). Push branches only; tags come from releases.

Everything you commit is public at once. Write nothing that must stay private: no names, emails, home paths
(`~/...` instead), machine names or private repository names. `scripts/check_confidentiality.py` (tree and
`--messages`) and gitleaks run in CI on every push and pull request. Commit with the GitHub noreply identity.

## Layout

```
src/steuermaschine/      core: generic; names no project, person, company or private path
plugins/heinzel/         the large plugin: src/steuermaschine_heinzel/{plugin.py,native/,pipelines/}, tests/
examples/toy, layer/     small plugins: the quick start, and proof that plugins stack
tests/                   core tests (tests/test_core_<module>.py), tests/projects
docs/                    DESIGN.md and the runbooks
bin/                     check, promote, rollback, sm-dev
```

Native commands live in `native/<area>.py` with their logic in `native/<area>_lib/`. Their tests are `plugins/heinzel/tests/test_native_<area>*.py`, with basenames unique in the repository.

## Workflow

1. Branch from `origin/main` in your own worktree: `git worktree add ../sm-<topic> -b <branch> origin/main`.
2. Small commits, focused tests green; bring main in with `git merge origin/main`, never a rebase of a pushed branch.
3. Run `bin/check --fast` while you work, and `bin/check` once before you hand over.
4. Hand over in your final message: branch, commit range, test count, files outside your area, settings added, what you could not verify. The coordinator merges.

```sh
uv sync
uv run pytest plugins/heinzel/tests/test_native_<area>.py     # focused
bin/sm-dev ...                                                # run the development tree
bin/check --fast      # tests, help lint, typos, ruff, mypy strict and pyright (core), dead code
bin/check             # the same plus coverage >= 90 % (core, plugin) and the plugin's debt ratchet
make check            # what hosted CI covers (there in four shards): lint, type check, tests with coverage, secret scan
```

`bin/check` is stricter than `make check`.

## How a change goes live

Merged is not published is not installed. A merge to `main` whose CI passes starts `.github/workflows/release.yml`: it
publishes the next version to GitHub and PyPI, verifies the published bytes and marks it Latest. The Mini's follower
(launchd `sm-follow`, log `~/Library/Logs/sm-follow.log`) installs Latest into its own stable directory after a canary.
Check the log and the stable pointer before relying on a new command. `bin/promote` and `bin/rollback` remain the
manual route for a local build; only the coordinator uses them, never during a running admission or release.

## Review

Two different things carry the word.

**Verdicts on a run** are product behaviour. A pipeline stops at a digest of prepared bytes; a reviewer who is not the author records `sm review verdict DIGEST --approve --reviewer NAME`; the apply step refuses without it. Do not weaken this.

**Verdicts on code** decide whether a commit of sm may go live. `bin/promote` switches only a commit with one
independent verdict on that exact commit, recorded outside the tree (`$SM_STABLE/verdicts/<commit>`) by
`bin/promote_verdict.py record`, run by the reviewer as itself (`STEUERMASCHINE_AGENT`, when set, must equal `--reviewer`). The
verdict names the commit and the base the reviewer diffed from (the live release). Both the candidate's checker and
the live release's checker must accept it. All agents share one git identity, so independence also rests on the
coordinator dispatching a different agent. Write commands check nothing at run time. `sm self reviews` lists the gate
code first, then the write paths the diff since the live release reaches.

- Never record a verdict on your own commits.
- No command declares a review file or its files: `@native` takes `writes=`, `tick=` and `replaces=` only. `sm self reviews` computes what a write path reaches from its imports, and takes a `*_lib` package whole.

## Hard rules

- **No wrappers.** A command exists only when it is native. No command starts a script.
- **Pipelines compose.** A pipeline step calls a native command through `native.call`, which applies that command's gate. Tests replace a step through `pipelines.common.OVERRIDE`, never the gate.
- **Narrow interfaces.** Processes through `providers.commands`, GitHub through `providers.forge` and `.ci` or `steuermaschine.github.Gh`, time through `providers.clock`, state through `providers.store`, digests through `steuermaschine.hashing.canonical_sha256`. No `subprocess`, `time.sleep`, `os.environ` or `fcntl` in native code.
- **Typed settings only.** A plugin field with a `description`, or `config.Environment` for a process variable. No default points at a real path of a machine: a per-machine value defaults to `None`, and the command that needs it refuses and names the key. Secrets are `SecretStr`.
- **Help and output.** Help in contract form through `H(...)`; every argument and option has its own `help=`. Every command returns a typed model and prints exactly one JSON document with `--format json`. Errors are `Refuse` or `Wait`, never `sys.exit`. `sm self lint` must stay clean.
- **Visible means declared.** The Heinzel plugin's `native/surface.py` lists the visible commands (twelve verbs); a new
  command is hidden unless it is listed there. A visible name that moves gets a `Renamed` stub; a name that a job, hook
  or child process still runs keeps working (`stub=False`). NEXT names visible commands only (`test_native_surface.py`).
- **Write means write.** A command that changes anything outside the machine, or local state another process acts on, is `writes=True`, and its help says what it changes.
- **Tests are sandboxed.** HOME, XDG and state directories are temporary; no network, no real `gh`, no sleep. Use `fake_providers()`, `FakeCommands` and `invoke(...)`.
- **The core stays clean.** ruff, mypy strict, pyright, 90 % line and branch coverage, no dead code. The plugin's debt in `docs/debt.json` may only fall.
- **Privacy.** Never print, log or commit a configuration value, a home path, a person's or company's name, a token or a private repository name. `scripts/check_confidentiality.py` and gitleaks gate the tree and the commit messages.
- **Heavy runs go through the run lock:** `sm gate run -- <command>` for the full suite, type checks, builds and pushes.
  In the background: `sm gate run --bg -- <command>`, then `sm gate wait ID`; never `nohup sh -c "... &"` (such a job
  starts with SIGINT ignored, and tests that stop their children with it hang).
- **Never `git stash`.** The stash is shared by all worktrees. Commit a WIP instead.

## CI and the queue

- The queue loop merges a shipped, green sm PR. CI jobs no runner took (not acquired, abandoned, queued past 45 min)
  are rerun by the loop, at most twice per run; `sm queue why` lists them (`infra-rerun`). Do not rerun them by hand.
- A diff guard flag on an open PR: `sm queue add steuermaschine N --expected-head SHA --authorize-guard "REASON"` (the
  repository is the word before N; there is no `--repo`). `sm ship N` takes no `--authorize-guard`.
- Behind main: `sm pr update N --repo sm`; it queues the new head again with its flags.

## Commits

Conventional Commits, one area per commit, subject at most 72 characters. End the message with the trailer of the model that wrote it.

## Never

- Push to `main` (only the integrator does, after CI and review), push a tag, or push anything from the archived private history (the hooks refuse it).
- Edit the stable install; it changes only through `bin/promote` and `bin/rollback`.
- Edit a verdict line or `tests/gate_known.json` by hand.
- Change release commands while a release is in flight.
- Change repository settings, or open or merge a pull request, unless asked.
- Hard-code another repository's facts (job names, counts, lanes, contexts, file bytes or digests). Read them from that repository's reviewed policy at the exact commit being checked (for Heinzel: `scripts/release_policy.json`, through `queue_lib/core_policy.py`), never from a working tree, the environment or a copy here. The commit and its review verdict bind them, not a checksum; a CI change is judged by the not-CI paths of the base (`core_policy.ci_changes`).
