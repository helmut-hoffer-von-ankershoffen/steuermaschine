# steuermaschine

[![CI](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/actions/workflows/ci.yml/badge.svg)](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/actions/workflows/ci.yml)
[![Coverage](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/raw/badges/coverage.svg)](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/actions/workflows/ci.yml)
[![CodeQL](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/actions/workflows/codeql.yml/badge.svg)](https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine/actions/workflows/codeql.yml)
[![PyPI](https://img.shields.io/pypi/v/steuermaschine)](https://pypi.org/project/steuermaschine/)
[![Python](https://img.shields.io/badge/python-3.15%2B-blue)](pyproject.toml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=helmut-hoffer-von-ankershoffen_steuermaschine&metric=alert_status)](https://sonarcloud.io/summary/overall?id=helmut-hoffer-von-ankershoffen_steuermaschine)
[![Maintainability](https://sonarcloud.io/api/project_badges/measure?project=helmut-hoffer-von-ankershoffen_steuermaschine&metric=sqale_rating)](https://sonarcloud.io/summary/overall?id=helmut-hoffer-von-ankershoffen_steuermaschine)
[![Security](https://sonarcloud.io/api/project_badges/measure?project=helmut-hoffer-von-ankershoffen_steuermaschine&metric=security_rating)](https://sonarcloud.io/summary/overall?id=helmut-hoffer-von-ankershoffen_steuermaschine)
[![Reliability](https://sonarcloud.io/api/project_badges/measure?project=helmut-hoffer-von-ankershoffen_steuermaschine&metric=reliability_rating)](https://sonarcloud.io/summary/overall?id=helmut-hoffer-von-ankershoffen_steuermaschine)

`sm` steers a change from commit to live release in projects where AI agents do the work. It keeps resumable state for each head (a commit on a work branch) and each release, always names the one next command, and stops where only an independent reviewer or the owner may continue.

The name: not a Steuermann, a human helmsman, but a Maschine that steers. The owner sets the destination.

## Why

An agent that ships a change has to remember a pipeline: which check comes first, which run to wait for, what must never be done twice. It forgets this at every context reset. `sm` holds that knowledge instead:

- **One next command.** `sm next` prints where the project stands, the command to type now, and the mistake most likely at this step. Bare `sm` lists the commands.
- **Resumable.** State lives per head and per release. The same command continues where it stopped.
- **Dry by default.** A step that writes outside the machine runs only with `--live`.
- **Review stops.** A pipeline halts at a digest until someone other than the author records a verdict.
- **Built for agents.** Every command has help in one fixed form and prints exactly one JSON document with `--format json`.

The core knows no project. Pipelines, providers, gates and traps come from plugins.

## Install

Supported on macOS and Linux with Python 3.15 and newer.

```sh
uv tool install steuermaschine     # puts `sm` and `steuermaschine` on your PATH
```

This installs the core. A project needs a plugin and a `steuermaschine.toml` that names it.

## Try it

The toy plugin simulates a forge and CI in one JSON file, so this needs no account. Its pipeline is called `head ship`, and it merges
by itself instead of using a queue. It lives in this repository:

```sh
git clone https://github.com/helmut-hoffer-von-ankershoffen/steuermaschine && cd steuermaschine
uv sync && export PATH="$PWD/.venv/bin:$PATH"

mkdir /tmp/toy && cd /tmp/toy && git init -q -b main && git commit -q --allow-empty -m init
printf '[project]\nname = "toy-demo"\nplugin = "toy"\n' > steuermaschine.toml
git checkout -q -b feat/hello && echo hi > hello.txt && git add hello.txt && git commit -q -m hello

sm next                    # PHASE idle
sm head ship .             # dry run: prints what it would do
sm head ship . --live      # pushes, opens the PR, then waits for CI
sm sim ci green .          # play the outside world: CI turns green
sm head ship . --live      # continues: merge, tag, finished
```

## The commands

What you type on a working day, in the order of `sm -h`. This is the set of the Heinzelmännchen project (`plugins/heinzel`); another
plugin brings its own.

| Command | What it answers or does |
|---|---|
| `sm` | The commands, grouped, and which machine this is |
| `sm next` | Where things stand and the one next command. Read-only |
| `sm check WORKTREE` | The cheap checks of a change before it goes out: READY, or every failure with its fix |
| `sm ship WORKTREE` or `PR` | Push the change, open its pull request and queue it for merge (`--live`) |
| `sm review next`, `sm review verdict` | What waits for an independent review; record a verdict on an exact digest |
| `sm release drive VERSION` | Release a version and follow it until it is accepted |
| `sm why SUBJECT` | Why something does not move: a pull request, a version, a run, `main`, a branch, an issue |
| `sm status` | Every open pull request with its action and owner; `--releases`, `--runners` and others show one subject |
| `sm flow` | Where every change stands from the ask to the release, and which station is slow |
| `sm work add`, `list`, `show`, `note`, `done` | The issues |
| `sm alarm list`, `ack` | Stalls and failures that need someone now |
| `sm self ...` | The tool itself: settings, all commands, use counts, help lint |

The core alone, or with a small plugin like the toy, has the generic part:

| Command | What it answers or does |
|---|---|
| `sm next` | As above, from the runs, the review stops and the alarms |
| `sm head ...`, `sm release ...` | Take one head or one version through the pipeline the plugin defines |
| `sm review ...`, `sm focus ...`, `sm alarm ...` | Verdicts, the declared critical path, what needs someone now |
| `sm pr ...`, `sm ci ...` | One pull request, the CI runs, and why something does not merge |
| `sm gate run -- CMD` | Run a heavy local command under the machine's run lock; `--bg` starts it in the background, `sm gate wait ID` returns its exit code, `sm gate status` shows who holds the lock |
| `sm lim CMD` | Run a command and print only what matters |

Every command explains itself with `--help`: purpose, when to use it, what it changes, an example, what comes next. `sm self tree --all` prints the whole tree, also the hidden commands that jobs, hooks and repairs call.

`sm next` prints `PHASE`, `NEXT` and `TRAP`, and `WAITING` when the run waits on CI or a reviewer.

Exit codes: 0 done or a planned stop, 1 refused, 2 usage, 3 alarm, 70 tool error or plugin not loaded, 75 waiting (run the same command again).

## Heinzelmännchen

`sm` was built to run the delivery of Heinzelmännchen (`heinzel` on PyPI): the check of a change, a merge queue, release candidates and the checks after a release. That logic is the plugin in `plugins/heinzel`. It is the reference for a large plugin and is not published as a package of its own.

### One sm per Mac

Every Mac runs the same `sm` (`sm daemon install` writes one launchd job that runs `sm daemon tick` every 5 minutes: it
installs new sm releases and runs `git pull --ff-only` in the management checkout). Minimal `~/.config/steuermaschine/config.toml`
on a Mac that only reads (no Core checkout needed; main's head, branches and history come from the GitHub API, and `gh` must be signed in):

```toml
[project]
name = "heinzel"
plugin = "heinzel"

[heinzel]
queue_records_dir = "~/Code/heinzel-management"
```

`config/hosts.toml` in that checkout has `driver = "NAME"` and one `[[host]]` (`name`, `hostname` as `hostname -s` prints it, `ssh`,
`roles`) per Mac. Only the driver runs the writing loops (queue, releases); `sm release drive` on any other Mac refuses with
"driver is NAME". Taking over: edit the `driver` line, commit and push. Commands that build or ship need `core_repo_dir`
(a Core checkout) and say so.

## Write a plugin

A plugin is an object with functions marked `@hookimpl`. The core calls the ones it implements: settings, pipelines, gates, traps, providers for the forge and CI, and native commands that return a typed result model. Register it as an entry point in the group `steuermaschine.plugins` and name it in `steuermaschine.toml`. Several plugins stack as layers.

Start from `examples/toy` (a whole plugin in one file) and `examples/layer` (a second plugin on top of the first). `sm self hooks` lists the hook specifications. `steuermaschine.testing` has fakes and a conformance kit. The plugin API (`steuermaschine.API_VERSION`) may still change before 1.0.

## Links

- [docs/README.md](docs/README.md): the documents; start with [docs/DESIGN.md](docs/DESIGN.md) for why it is built this way.
- [AGENTS.md](AGENTS.md): how to work on this repository.
- [CHANGELOG.md](CHANGELOG.md)
- [LICENSE](LICENSE): MIT.
