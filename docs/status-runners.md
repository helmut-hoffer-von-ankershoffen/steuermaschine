# `sm status --runners`: the JSON contract

`sm status --runners` shows the Core repository's self-hosted runners and their jobs; the heinzel-sm plugin's Runners
tab reads it. Every VM host registers `heinzel-mac-ci` (Core's CI jobs ask for it), and each release host (the Mac mini,
the Mac mini Pro and the MacBook Air) also `heinzel-mac-release` (the release jobs ask for it) and, until the rename is
done, the old `heinzel-mac`, plus a host label such as `mini-pro`; runner names are `ghr-HOST-SLOT-YYYYmmdd-HHMMSS`, so each runner and job names its `host`. Each
`--host NAME` (up to 4) adds one VM host over one read-only call of the supervisor's
`~/Library/Application Support/gh-vm-runner/bin/runner-status --host-json` plus `df` (over `ssh -o BatchMode=yes`; the
setting `status_runner_hosts` maps NAME to its SSH destination, or to `localhost` for this Mac). `--md` renders Markdown
tables.

Without `--host`, every host with role `runner-ci` or `runner-release` in `config/hosts.toml` of the management
checkout (the setting `queue_records_dir`) is read, all at once; a host whose `hostname` is this Mac is read locally.
Each host also answers one gate line from its supervisor's own functions (`memory_ok`, AC power and idle time when
`POWER_GATE=1`, softnet, drain), from which sm computes its availability: `offline` (not reachable, or the supervisor
is down), `gated` with the reasons (no VM waits and a gate holds), `busy` (a VM runs a job) or `idle`. The library is
the public plugin steuermaschine-runners (its own `runners status` command, with its own `[runners]` settings); this command calls
it with Core's labels.

```sh
uvx --from steuermaschine --with steuermaschine-heinzel sm status --runners
uvx --from steuermaschine --with steuermaschine-heinzel sm --format json status --runners --host mini-pro --host localhost
```

It changes nothing on GitHub or a host. The jobs of a finished run never change, so they are kept in the state
directory (`status-runner-jobs.json`); a later call reads only new and unfinished runs. The first call reads about one
GitHub API call per run of the last 7 days.

`--format json` is a stable contract that other tools read. Field names never change; new fields may be added.
Times are ISO 8601 UTC, durations are minutes. `host` and `hosts` are present with `--host` or a hosts file. `unread` names what
GitHub did not answer (listing runners and reading variables need admin rights on the repository); the other fields
are partial then. A macOS job is self-hosted when it asked for `heinzel-mac`, `heinzel-mac-release`, `heinzel-mac-ci` or a host label, hosted when it asked for a
`macos-*` image.

| Field | Meaning |
| --- | --- |
| `runners[]` | every self-hosted runner: `name`, `labels`, `status` (`online` or `offline`), `busy`, `host` (from the name, else empty) |
| `self_hosted_mac` | the repository variable `SELF_HOSTED_MAC` (null when not read) |
| `jobs_now[]` | self-hosted jobs running now: `run`, `job`, `repo`, `label`, `started`, `workflow`, `branch`, `pr` (or null), `actor`, `elapsed_minutes`, `runner`, `host` |
| `jobs_waiting[]` | self-hosted jobs that wait for a runner, the oldest first, with the fields of `jobs_now[]`: `started`, `runner` and `host` are empty, `elapsed_minutes` is the wait so far |
| `jobs_24h` | `total`, `succeeded`, `failed`, `cancelled` count the self-hosted jobs finished in the last 24 h; `jobs[]` lists them and the hosted macOS ones, newest first: `job`, `repo`, `label`, `conclusion`, `started`, `minutes`, `wait_minutes` (created to started), `runner`, `hosted`, `run`, `workflow`, `branch`, `host` |
| `hosted_macos` | hosted macOS: `queued` now, `wait_minutes_median` and `wait_minutes_max` over 24 h (null without a job) |
| `waits` | `hosted` and `self_hosted`, macOS jobs started in 7 days: `median_minutes`, `p90_minutes`, `jobs` |
| `speed_7d` | `hosted` and `self_hosted`: `wait_median_minutes`, `run_median_minutes` and `runs` over the green jobs whose name also ran green on the other side (like against like) |
| `hosts[]` | one object per host, in the order given: with `--host`, else every host with role `runner-ci` or `runner-release` in the hosts file; besides the fields of `host`: `label` (the host's runner label), `roles` (from the hosts file), `slots`, `release_host`, `gate` (`memory` `ok`/`low`, `power_gate`, `ac_power`, `idle_seconds`, `idle_min_seconds`, `softnet` `ok`/`absent`/`not-setuid`, `drain`; null from a host without the gate line), `availability` (`offline`, `gated`, `busy`, `idle`, or `online` when the gates are unknown), `reasons[]` (why offline or gated), `warnings[]` (softnet), `busy_slots`, `runners_online`, `jobs_24h`, `failed_24h`, `minutes_24h` |
| `host` | with `--host`: the first of `hosts` (kept for readers of the first contract): `name`, `vms[]` (`name`, `age_minutes`, `job`), `disk_gb` (free on the system volume), `vm_disk_gb` (used by VMs and images), `supervisor` (`up`, `down`, or empty when not read), `ledger_tail[]` (the last ledger lines as written), `error` (why the host was not read, else empty) |
| `hosts[].reasons[]` | On a low memory gate, shows the current macOS pressure level (1 normal, 2 warning, 4 critical), swap used, the memory that is available (empty or not used lately, as the supervisor adds it up) and the host’s configured limits in MB when known. A zero available-memory floor is disabled. Only the supervisor decides whether to start a VM. |
| `hosts[].cores`, `mem_gb`, `vm_cpu`, `vm_mem_gb` | the host's and one VM's cores and memory, from the newest sample of the host's sampler; null without one |
| `hosts[].history[]` | the 24 h before the newest sample, one point per quarter hour with a sample, oldest first: `at` (its start), `slots` (VMs the host runs at once), `available` (all while no gate holds, else the ones up), `used` (VMs up), `busy` (VMs in a job), each the mean of the samples in it; `cpu_busy` (the host's CPU busy %, mean; null when no sample records it) and `cpu_from` (`idle`: 100 minus the sampler's `cpu_idle`; `load`: older samples, 1-minute load per core capped at 100; `mixed`), `pressure_warn` and `pressure_critical` (shares 0 to 1 of the samples at macOS memory pressure warn and critical, `kern.memorystatus_vm_pressure_level` 2 and 4; null when not recorded) |
| `hosts[].usage` | the same 24 h in numbers, over every sample (null without one): `samples`, `slots_open`, `vms_up`, `vms_busy` (means), `cpu_busy_avg`, `cpu_busy_p95`, `cpu_from`, `pressure_normal`, `pressure_warn`, `pressure_critical`; null too when the newest sample is over 15 minutes old (the sampler stopped; `warnings` says so). `cpu_idle` is a 1-second reading each minute, so the p95 reads higher and noisier than a minute mean; load per core counts runnable threads and is only a stand-in. The text prints it under each host as `24 h: ... slots open, ...; CPU busy avg .. %, p95 .. %; memory pressure normal .. %, warn .. %, critical .. %` |
| `golden_latest` | the newest VM image version: `GOLDEN_VERSION` of the checked-in host config; null when not read |
| `hosts[].golden`, `hosts[].vms[].golden` | the image version the host clones new VMs from (null from a host without the gate line), and the one a running VM was cloned from (null when the host does not record it) |
| `hosts[].image`, `hosts[].vms[].image` | Cache fill stamp (`vN@YYYYmmddTHHMMZ`, UTC) for new clones and each running VM respectively. Empty on older hosts. The text views show the date for a matching version, mark fills at least 48 hours old as stale and show the newest reported fill of `golden_latest`. |
| `unread[]` | what could not be read |

```json
{
  "runners": [
    {"name": "ghr-mini-pro-1-20261209-231500", "labels": ["self-hosted", "macOS", "ARM64", "heinzel-mac", "mini-pro"], "status": "online", "busy": true,
     "host": "mini-pro"}
  ],
  "self_hosted_mac": "on",
  "jobs_now": [
    {"run": 48390000001, "job": "macOS smoke", "repo": "OWNER/heinzel", "label": "heinzel-mac", "started": "2026-12-09T22:16:02Z",
     "workflow": "CI", "branch": "feat/example", "pr": 1150, "actor": "OWNER", "elapsed_minutes": 4.2,
     "runner": "ghr-mini-pro-1-20261209-231500", "host": "mini-pro"}
  ],
  "jobs_waiting": [
    {"run": 48390000004, "job": "macOS smoke", "repo": "OWNER/heinzel", "label": "heinzel-mac", "started": "",
     "workflow": "CI", "branch": "fix/example", "pr": 1152, "actor": "OWNER", "elapsed_minutes": 7.5, "runner": "", "host": ""}
  ],
  "jobs_24h": {
    "total": 1, "succeeded": 0, "failed": 1, "cancelled": 0,
    "jobs": [
      {"job": "macOS-specific tests", "repo": "OWNER/heinzel", "label": "heinzel-mac", "conclusion": "failure",
       "started": "2026-12-09T21:40:11Z", "minutes": 12.5, "wait_minutes": 0.3, "runner": "ghr-mini-1-20261209-213900", "hosted": false,
       "run": 48380000002, "workflow": "CI", "branch": "main", "host": "mini"}
    ]
  },
  "hosted_macos": {"queued": 0, "wait_minutes_median": 1.4, "wait_minutes_max": 9.0},
  "waits": {"hosted": {"median_minutes": 6.5, "p90_minutes": 17.0, "jobs": 64},
            "self_hosted": {"median_minutes": 0.3, "p90_minutes": 1.2, "jobs": 212}},
  "speed_7d": {"hosted": {"wait_median_minutes": 6.5, "run_median_minutes": 24.0, "runs": 31},
               "self_hosted": {"wait_median_minutes": 0.3, "run_median_minutes": 11.0, "runs": 148}},
  "host": {
    "name": "mini-pro",
    "vms": [{"name": "ghr-mini-pro-1-20261209-231500", "age_minutes": 6, "job": "CI / macos-smoke  pull_request feat/example  by OWNER  run 48390000001"}],
    "disk_gb": 212.0, "vm_disk_gb": 61.2, "supervisor": "up",
    "ledger_tail": [{"time": "2026-12-09T21:52:40Z", "vm": "ghr-mini-pro-2-20261209-213900", "run_id": "48380000002", "result": "failure", "duration_s": 750}],
    "error": ""
  },
  "unread": []
}
```

A missing option exits 2; in JSON format the error is `{"code": 2, "error": "No such option: --runners", ...}`, so a
reader can tell an `sm` older than this view from a failure.
