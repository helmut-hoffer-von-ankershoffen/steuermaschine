# Agent instructions for this repository

You work on `steuermaschine` (`sm`), a Typer CLI that steers changes from commit to live release. Where a rule here blocks
you, say so in your hand-over; do not work around it.

**Everything here is public at once**, what you commit, print or log: no names, emails, home paths (`~/...` instead),
machine names, tokens, configuration values or private repository names. CI scans every push. Commit with the GitHub
noreply identity. Push branches only, never a tag; the public history starts at `scripts/public-root`, and nothing from
the archived private history may be pushed.

## Layout

```
src/steuermaschine/      core: generic; names no project, person, company or private path
plugins/heinzel/         the large plugin: src/steuermaschine_heinzel/{plugin.py,native/,pipelines/}, tests/
examples/toy, layer/     small plugins: the quick start, and proof that plugins stack
tests/                   core tests (test_core_<module>.py), tests/projects
docs/                    README.md lists the pages; DESIGN.md says why it is built this way
bin/                     check, promote, rollback, sm-dev
```

Native commands live in `native/<area>.py`, their logic in `native/<area>_lib/`, their tests in
`plugins/heinzel/tests/test_native_<area>*.py` (basenames unique in the repository).

## Workflow

1. Branch from `origin/main` in your own worktree. Bring main in with `git merge origin/main`, never a rebase of a pushed
   branch. Never `git stash`: all worktrees share it.
2. Small commits, focused tests green. `bin/check --fast` while you work, `bin/check` once before you hand over (stricter
   than `make check`, which is what CI runs).
3. Hand over in your final message: branch, commits, test count, files outside your area, settings added, what you could
   not verify. The coordinator ships it and the queue merges it.

```sh
uv sync
uv run pytest plugins/heinzel/tests/test_native_<area>.py     # focused
bin/sm-dev ...                                                # run the development tree
sm gate run -- <command>                                      # full suite, type checks, builds: behind the run lock
sm gate run --bg -- <command>                                 # in the background, then `sm gate wait ID`; never nohup
```

Commits: Conventional Commits, one area each, subject at most 72 characters, the trailer of the model that wrote it.

Merged is not installed: CI on `main` starts `release.yml`, which publishes and marks Latest; on each host the follower
(`~/Library/Logs/sm-follow.log`) installs Latest after a canary. Check the log before you rely on a new command.

## Rules for code

- **Native only.** No command starts a script. A pipeline step calls a native command through `native.call`, which applies
  its gate; tests replace a step through `pipelines.common.OVERRIDE`, never the gate.
- **Narrow interfaces.** Processes through `providers.commands`, GitHub through `providers.forge` and `.ci` or
  `steuermaschine.github.Gh`, time through `providers.clock`, state through `providers.store`, digests through
  `steuermaschine.hashing.canonical_sha256`. No `subprocess`, `time.sleep`, `os.environ` or `fcntl` in native code.
- **Typed settings only.** A plugin field with a `description`, or `config.Environment`. No default points at a real path
  of a machine: it is `None`, and the command that needs it refuses and names the key. Secrets are `SecretStr`.
- **Help and output.** Help through `H(...)`, every argument and option with its own `help=`. Every command returns a
  typed model and prints exactly one JSON document with `--format json`. Errors are `Refuse` or `Wait`, never `sys.exit`.
  `sm self lint` stays clean.
- **Visible means declared** in `native/surface.py`; every other command is hidden. A visible name that moves gets a
  `Renamed` stub; a name that a job, hook or child process still runs keeps working (`stub=False`).
- **Write means write.** A command that changes anything outside the machine, or state another process acts on, is
  `writes=True`, and its help says what it changes. `sm self reviews` computes what a write path reaches; no command
  declares it.
- **Tests are sandboxed.** HOME, XDG and state directories are temporary; no network, no real `gh`, no sleep. Use
  `fake_providers()`, `FakeCommands` and `invoke(...)`.
- **The core stays clean:** ruff, mypy strict, pyright, 90 % line and branch coverage, no dead code. The plugin's debt in
  `docs/debt.json` may only fall.
- **No other repository's facts** (job names, counts, lanes, contexts, file bytes or digests). Read them from that
  repository's reviewed policy at the exact commit being checked (for Heinzel `scripts/release_policy.json`, through
  `queue_lib/core_policy.py`), never from a working tree, the environment or a copy here.

## Never

- Weaken a verdict: a pipeline stops at a digest of prepared bytes until a reviewer who is not the author has recorded
  `sm review verdict DIGEST --approve --reviewer NAME`. Never record one on your own commits, never edit its line by hand.
  What a verdict covers, also for `bin/promote`: [DESIGN.md](docs/DESIGN.md), "The review gate".
- Edit the stable install: only `bin/promote` and `bin/rollback` change it, and only the coordinator runs them, never
  during a running admission or release.
- Edit `tests/gate_known.json` by hand, or change release commands while a release is in flight.
- Rerun by hand what the queue repeats itself: a job no runner took (`sm queue why` lists them).
- Change repository settings, or open or merge a pull request, unless asked.
