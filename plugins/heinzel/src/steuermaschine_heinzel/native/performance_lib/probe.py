"""What one performance sample measures on one host, and how its answer is read. Read-only toward hz: it restarts, installs
and changes nothing, and it uses no credential.

One `sh` script per host (here directly, elsewhere over the fleet's ssh route) prints marked lines:
- the 1-minute load and the core count, read BEFORE the measurements (the probe's own work must not count as load);
- `hz --version`, RUNS times: wall and CPU time of a command start (the faster run counts: other work only ever adds time);
- `hz system daemon status --json`, RUNS times: wall time of one read-only operation;
- API_CALLS requests to the local web's API without a credential. The answer is the API's own refusal (HTTP 401), so the
  figure is the response time of the web process and its API entry, not of an operation behind it;
- resident memory and total CPU time of the web and the daemon process that launchd runs (the process itself, not the jobs
  it starts). The mean CPU since the previous sample comes from two such totals of the same process;
- the memory footprint of the same processes (`footprint`, some 30 ms each): resident memory shrinks when macOS compresses
  idle memory, the footprint does not, so only it shows what a process really holds.

Every command has its own limit (perl's alarm: macOS has no `timeout`), so the script ends even when its ssh is gone.
A value that cannot be read is None with a reason in `missing`, never 0.
"""

from __future__ import annotations

import math
import re
from shlex import join
from typing import Any

from .. import channels
from ..mini_lib import host as fleet

RUNS = 2
API_CALLS = 20
COMMAND_SECONDS = 20  # one hz command
FOOTPRINT_SECONDS = 5  # one `footprint` of one process
API_SECONDS = 2  # one API request
HOST_SECONDS = 150  # the whole script on one host, ssh included; above the sum of its own limits
MB = 1024  # ps prints KiB
METRICS = ("cli_start_ms", "cli_start_cpu_ms", "cli_op_ms", "api_p50_ms", "api_p95_ms", "web_rss_mb", "daemon_rss_mb",
           "web_footprint_mb", "daemon_footprint_mb", "web_cpu_pct", "daemon_cpu_pct")
SERVICES = ("web", "daemon")

SCRIPT = fleet.SEARCH + r"""export LC_ALL=C
echo "@@load $(sysctl -n vm.loadavg)"
echo "@@cores $(sysctl -n hw.ncpu)"
echo "@@channel $(sed -n 's/^update_channel *= *"\([a-z]*\)".*/\1/p' "$HOME/Library/Application Support/hz/config.toml" 2>/dev/null | head -1)"
port=
for service in web daemon; do
  label=$1; [ "$service" = web ] && label=$2
  pid=$(launchctl print "gui/$(id -u)/$label" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\)$/\1/p' | head -1)
  [ -n "$pid" ] || continue
  echo "@@$service $pid $(date +%s) $(ps -o rss=,time=,lstart= -p "$pid")"
  echo "@@${service}_footprint $(perl -e 'alarm shift; exec @ARGV' $7 footprint -f bytes -p "$pid" 2>/dev/null | sed -n 's/.*Footprint: \([0-9][0-9]*\) B.*/\1/p' | head -1)"
  [ "$service" = web ] && port=$(ps -ww -o command= -p "$pid" | sed -n 's/.*--port[= ]\([0-9][0-9]*\).*/\1/p')
done
limited() { /usr/bin/time -p perl -e 'alarm shift; open STDERR, ">", "/dev/null"; exec @ARGV or exit 127' "$@"; }
n=0
while [ $n -lt $3 ]; do
  n=$((n+1)); said=$( { limited $4 hz --version; } 2>&1 ); code=$?
  echo "@@start $code"; printf '%s\n' "$said" | grep -E '^(hz|real|user|sys) '
  [ $code -eq 0 ] || break
done
while [ $code -eq 0 ] && [ $n -gt 0 ]; do
  n=$((n-1)); said=$( { limited $4 hz system daemon status --json >/dev/null; } 2>&1 ); code=$?
  echo "@@op $code"; printf '%s\n' "$said" | grep -E '^(real|user|sys) '
done
n=0
while [ -n "$port" ] && [ $n -lt $5 ]; do
  n=$((n+1)); said=$(curl -s -o /dev/null -m $6 -w '%{http_code} %{time_total}' "http://127.0.0.1:$port/api/health")
  echo "@@api $said"
  case "$said" in 000*|"") break;; esac
done
echo "@@end"
"""


def command(daemon_label: str, web_label: str) -> str:
    """The probe as one shell command line."""
    words = ["sh", "-c", SCRIPT, "sm-performance", daemon_label, web_label, str(RUNS), str(COMMAND_SECONDS), str(API_CALLS), str(API_SECONDS), str(FOOTPRINT_SECONDS)]
    return join(words)


def argv(line: str, destination: str) -> list[str]:
    """`line` for this host (no destination) or over ssh; the login shell there only starts `sh`."""
    return [*fleet.SSH, destination, line] if destination else ["sh", "-c", line]


def seconds(text: str) -> float | None:
    """The CPU time of `ps`: `[[D-]H:]M:SS.cc`."""
    found = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", text)
    if not found:
        return None
    days, hours, minutes, rest = found.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + float(rest)


def rank(values: list[float], share: float) -> float:
    """The nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def _blocks(text: str) -> list[tuple[str, str, dict[str, str]]]:
    """(mark, the rest of its line, the `name value` lines below it)."""
    out: list[tuple[str, str, dict[str, str]]] = []
    for line in text.splitlines():
        if line.startswith("@@"):
            mark, _, rest = line[2:].partition(" ")
            out.append((mark, rest.strip(), {}))
        elif out:
            name, _, value = line.partition(" ")
            out[-1][2].setdefault(name, value.strip())
    return out


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _timed(blocks: list[tuple[str, str, dict[str, str]]], mark: str) -> tuple[float | None, float | None, str]:
    """(wall ms, CPU ms, why not) of the faster good run."""
    runs, failed = [], ""
    for name, code, lines in blocks:
        if name != mark:
            continue
        real, user, system = (_number(lines.get(key, "")) for key in ("real", "user", "sys"))
        if code != "0":
            failed = f"no answer within {COMMAND_SECONDS} s" if code in ("142", "14") else f"exit {code or '?'}"
        elif real is None or user is None or system is None:
            failed = "its time could not be read"
        else:
            runs.append((real, user + system))
    if not runs:
        return None, None, failed or "not measured"
    best = min(runs)
    return round(best[0] * 1000), round(best[1] * 1000), ""


def parse(host: str, text: str, now: str, high_load: float) -> dict[str, Any]:
    """One sample from the script's output; `processes` holds the CPU totals the next sample needs."""
    blocks = _blocks(text)
    first = {mark: rest for mark, rest, _ in reversed(blocks)}
    sample: dict[str, Any] = {"time": now, "host": host, "hz_version": "", "channel": channels.current(first.get("channel") or "stable"), "load_1m": None, "cores": None, "high_load": None}
    sample.update(dict.fromkeys(METRICS))
    missing: dict[str, str] = {}
    load = re.search(r"\d+(?:\.\d+)?", first.get("load", ""))
    cores = _number(first.get("cores", ""))
    sample["load_1m"] = float(load.group()) if load else None
    sample["cores"] = int(cores) if cores else None
    if load and cores:
        sample["high_load"] = float(load.group()) / cores >= high_load
    version = next((lines["hz"] for mark, _, lines in blocks if mark == "start" and lines.get("hz")), "")
    sample["hz_version"] = version.split()[0] if version else ""
    wall, cpu, why = _timed(blocks, "start")
    sample["cli_start_ms"], sample["cli_start_cpu_ms"] = wall, cpu
    if why:
        missing["cli_start_ms"] = missing["cli_start_cpu_ms"] = f"hz --version: {why}"
    sample["cli_op_ms"], _, why = _timed(blocks, "op")
    if why:
        missing["cli_op_ms"] = f"hz system daemon status: {why}"
    calls = [rest.split() for mark, rest, _ in blocks if mark == "api"]
    good = [float(c[1]) * 1000 for c in calls if len(c) == 2 and c[0] != "000" and _number(c[1]) is not None]
    if len(good) == API_CALLS:
        sample["api_p50_ms"], sample["api_p95_ms"] = round(rank(good, 0.5), 1), round(rank(good, 0.95), 1)
    else:
        reason = f"{len(good)} of {len(calls)} API requests were answered" if calls else "the hz web service is not running"
        missing["api_p50_ms"] = missing["api_p95_ms"] = reason
    processes: dict[str, Any] = {}
    for service in SERVICES:
        words = first.get(service, "").split(maxsplit=4)
        used = seconds(words[3]) if len(words) == 5 else None
        rss = _number(words[2]) if len(words) == 5 else None
        if used is None or not rss:
            missing[f"{service}_rss_mb"] = missing[f"{service}_footprint_mb"] = missing[f"{service}_cpu_pct"] = f"the hz {service} service is not running"
            continue
        sample[f"{service}_rss_mb"] = round(rss / MB, 1)
        if held := _number(first.get(f"{service}_footprint", "")):
            sample[f"{service}_footprint_mb"] = round(held / MB / MB, 1)
        else:
            missing[f"{service}_footprint_mb"] = "macOS `footprint` gave no answer"
        processes[service] = {"id": f"{words[0]} {' '.join(words[4].split())}", "at": int(words[1]), "cpu_seconds": used}
    sample["missing"], sample["processes"] = missing, processes
    return sample


def cpu_since(sample: dict[str, Any], previous: dict[str, Any] | None) -> None:
    """Set the mean CPU of each service since the previous sample, in percent of one core; None with the reason otherwise."""
    for service, now in sample["processes"].items():
        key = f"{service}_cpu_pct"
        before = ((previous or {}).get("processes") or {}).get(service)
        if not before:
            sample["missing"][key] = "no previous sample to compare with"
        elif before["id"] != now["id"]:
            sample["missing"][key] = f"the hz {service} service restarted since the previous sample"
        elif now["at"] <= before["at"] or now["cpu_seconds"] < before["cpu_seconds"]:
            sample["missing"][key] = "the clock or the CPU time went backwards"
        else:
            sample[key] = round((now["cpu_seconds"] - before["cpu_seconds"]) / (now["at"] - before["at"]) * 100, 2)


def said(result: Any) -> str:
    """Why a host gave no sample, without quoting its address: the last words of ssh can hold one."""
    if result.rc == 124:
        return f"no answer within {HOST_SECONDS} s"
    return "not reachable over ssh" if result.rc == 255 else f"the probe ended early (exit {result.rc})"


__all__ = ["API_CALLS", "HOST_SECONDS", "METRICS", "RUNS", "argv", "command", "cpu_since", "parse", "said"]
