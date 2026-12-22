# `sm status --performance`: the JSON contract

How fast is hz on every host, how much memory and processor time do its services use, and did a version change that?

```sh
sm status --performance
sm --format json status --performance
sm performance measure [--host NAME]      # one more sample now, by hand
```

## How samples are taken

The queue loop on the controller starts one detached measurement every `performance_interval_minutes` (default 30, at
least 10; 0 switches it off). It measures every host of `config/hosts.toml` at once: its own host directly, the others
over ssh. The loop never waits for it. A measurement of one host ends after at most 150 seconds, each hz command in it
after 20. It reads only: nothing on a host is restarted, installed or changed, and no credential is used. One sample
costs a host about 15 CPU seconds.

The controller keeps the samples in `performance.jsonl` in its state directory for `performance_keep_days` (default 90).
Another host asks the controller over ssh; when that fails, `problem` says why and `samples` is empty.

## Fields

`read_at`, `source` (the host that holds the history), `interval_minutes` (0: off), `days` (30: the samples listed),
`problem`, `hosts[]` (`host`, `attempted_at`, `error`: why the last try gave no sample) and `samples[]`, oldest first:

| Field | Meaning |
| --- | --- |
| `time`, `host` | when (ISO 8601, UTC) and where |
| `hz_version`, `channel` | the installed hz and its channel, `dev`, `beta` or `stable` |
| `load_1m`, `cores`, `high_load` | the 1-minute load before the measurement, the CPU cores, and whether load per core was at least `performance_high_load` (default 1.0) |
| `cli_start_ms`, `cli_start_cpu_ms` | wall and CPU time of `hz --version`, the faster of two runs |
| `cli_op_ms` | wall time of `hz system daemon status --json`, the faster of two runs |
| `api_p50_ms`, `api_p95_ms` | median and 95th percentile of 20 requests to the local web service's API without a credential. The answer is the API's refusal, so this is the response time of the web process, not of an operation |
| `web_rss_mb`, `daemon_rss_mb` | resident memory of the web and the daemon process (not of the jobs the daemon starts) |
| `web_footprint_mb`, `daemon_footprint_mb` | the memory footprint of the same processes (macOS `footprint`). It includes compressed memory: resident memory shrinks when macOS compresses an idle process, the footprint does not |
| `web_cpu_pct`, `daemon_cpu_pct` | mean CPU of that process since the previous sample, in percent of one core, from its total CPU time |
| `missing` | field name to the reason, for every figure above that is null |

A figure that could not be read is null, never 0. The mean CPU is null on the first sample and when the process
restarted since the previous one. A host that did not answer has no sample for that time. Field names never change; new
fields may be added.

## Memory leaks

`leaks[]` names each process that keeps growing now: `host`, `service` (`web`, `daemon`), `hz_version`, `measure`
(`footprint`, or `resident memory` when the life has no footprint), `mb_per_hour`, `since`, `hours`, `from_mb`, `to_mb`.
After each measurement the controller raises the ALERT `memory-leak:HOST:SERVICE` for it and clears it when it no longer
holds. File a bug with the figures before any restart: a restart hides the leak.

- One life of a process is judged: same start, same hz version. A restart or an update starts the judgement again.
- The first hour of a life does not count. Neither does a jump across a gap of more than two hours (sleep, host off), nor
  the hours of that gap. The footprint counts under high load too; resident memory does not.
- A leak is steady growth over 8 measured hours (at least 200 MB), 24 or 72 (100 MB), and at least 20 % of the
  start. Each quarter of that time must lie above the one before by more than the noise and by half of the mean rise, so a
  plateau, a single step, a cache that fills within a few hours or a moderate daily wave is none.
  A swing of some 240 MB and more within a day can still raise it. So 25 MB per hour shows after about 9 hours, 5 MB per
  hour after a day, 1.5 MB per hour after three.
- The alarm clears after three judgements in a row without the leak, and at once when another process or version runs. An
  acknowledgement holds as long as the same process runs; a leak in a new process needs a new one.
- A host without a sample for 24 hours, or whose samples of a day say too little about a running process (under eight
  measured hours), shows as the WARN `memory-watch-blind:HOST`.
- When four measurements in a row add no sample of any host, the ALERT `memory-watch-blind` says that nothing is watched.

This replaces the sampler `sm mini leakwatch sample` and its files (`samples.jsonl` of the leak watch state directory and
the job's log in `~/Library/Logs`): it ran on one Mac only, and it stopped unseen when the driver role moved. The old files
are history; nothing reads them for this. `sm mini leakwatch check` stays a look by hand at one Mac: file descriptors, sockets, children.
