# The documents

Every command explains itself: `sm X -h`. `sm self doc` prints all of them. These pages hold what a command cannot say.

**For people**

- [DESIGN.md](DESIGN.md): why `sm` is built this way; pipelines, providers, plugins, the help contract, output, the review gate.
- [RUNBOOK-release-cut.md](RUNBOOK-release-cut.md): a release of Core, and the way out when one is stuck.
- [bead-schema.md](bead-schema.md): what an issue must say, who writes which field, and the rules of `sm work lint`.

**Contracts: programs read these answers, so a field keeps its name and meaning**

The status page of Heinzelmännchen (the plugin heinzel-sm) reads the first six with `--format json`.

- [flow.md](flow.md): `sm flow`
- [status-activity.md](status-activity.md): `sm status --activity`
- [status-metrics.md](status-metrics.md): `sm status --metrics`
- [status-performance.md](status-performance.md): `sm status --performance`
- [status-releases.md](status-releases.md): `sm status --releases`
- [status-runners.md](status-runners.md): `sm status --runners`
- [tracker-export.md](tracker-export.md): `tracker.json`, the file with every issue that the commands of `sm` read

**Data that a gate reads**

- `naming.toml`: the glossary; `sm self lint --naming docs/naming.toml` checks every help text against it.
- `debt.json`: the plugin's known debt, which may only fall (`bin/debt.py`).
