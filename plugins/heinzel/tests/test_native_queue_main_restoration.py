"""Prove a retained incident can progress past a later, capacity-only schedule."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import main_checkpoint, main_lanes, main_restoration, queue_daemon

OLD, TIP = "a" * 40, "b" * 40
PIN, PUSH, MAC, SCHEDULE = 20, 21, 22, 23
CI, LINUX, MACOS, WEB = "CI OK", "Test (Linux)", "Test (macOS)", "Web (macOS)"
DISPATCH = main_lanes.DISPATCH_JOB
CREATED = datetime(2026, 1, 1, tzinfo=UTC)
DEPENDENCY = "Fail if any required job failed, naming each with its verdict"
DIRECT = "Require the complete direct CI workload"
FOCUSED = "Require successful focused workload and all owning checks"
COMMAND = "jq -r 'to_entries[] | select(.value.result != \"success\" and .value.result != \"skipped\")"
WORKFLOW = r'''name: CI
jobs:
  test:
    name: Test (${{ matrix.os }})
  e2e:
    name: Web (${{ matrix.os }})
  ci-ok:
    name: CI OK
    needs: [test, e2e]
    steps:
      - name: Fail if any required job failed, naming each with its verdict
        env:
          NEEDS: ${{ toJSON(needs) }}
        run: |
          jq -r 'to_entries[] | select(.value.result != "success" and .value.result != "skipped")
            | "::error::Required job \(.key) ended with \(.value.result)"' <<< "$NEEDS"
          for result in $RESULTS; do
            *) echo "A required job ended with: $result"; exit 1 ;;
      - name: Require successful focused workload and all owning checks
      - name: Require the complete direct CI workload # the nightly too
'''


def aggregate_log(*keys):
    needs = {key: {"result": status} for key, status in {"test": "success", "e2e": "success", **dict(keys)}.items()}
    lines = [f"##[group]Run {COMMAND}", "  NEEDS: " + json.dumps(needs, indent=2), "##[endgroup]"]
    lines += [f"##[error]Required job {key} ended with {verdict}" for key, verdict in keys]
    lines += [f"A required job ended with: {keys[0][1]}", "##[error]Process completed with exit code 1."]
    return "\n".join(f"2026-11-24T16:29:52.0496149Z {line}" for line in lines).encode()


def row(identifier, event, attempt, head=TIP, conclusion="success"):
    return {
        "databaseId": identifier, "event": event, "headSha": head, "attempt": attempt,
        "status": "completed", "conclusion": conclusion,
        "displayTitle": "CI macOS main" if event == "workflow_dispatch" else "CI",
    }


def jobs(run, attempt, values, head=TIP):
    return [
        {
            "id": run * 100 + attempt * 10 + number, "name": name, "status": "completed", "conclusion": conclusion,
            "run_id": run, "run_attempt": attempt, "head_sha": head,
            "runner_id": 0 if conclusion == "cancelled" else 123,
            "runner_name": None if conclusion == "cancelled" else "Runner",
            "steps": [] if conclusion == "cancelled" else [{"conclusion": "success"}],
        }
        for number, (name, conclusion) in enumerate(values.items(), 1)
    ]


@pytest.fixture
def evidence(monkeypatch):
    pin = row(PIN, "push", 1, OLD, "failure")
    push, mac, schedule = row(PUSH, "push", 1), row(MAC, "workflow_dispatch", 1), row(SCHEDULE, "schedule", 4)
    snapshot = {
        run["databaseId"]: (42, run["event"], run["attempt"], run["status"], run["conclusion"], CREATED + timedelta(seconds=index))
        for index, run in enumerate((push, mac, schedule))
    }
    inventories = {
        (PIN, 1): jobs(PIN, 1, {CI: "failure", LINUX: "failure"}, head=OLD),
        (PUSH, 1): jobs(PUSH, 1, {CI: "success", LINUX: "success", DISPATCH: "success", MACOS: "skipped"}),
        (MAC, 1): jobs(MAC, 1, {CI: "success", MACOS: "success", WEB: "success", LINUX: "skipped"}),
    }
    final = {CI: "success", LINUX: "success", MACOS: "success", WEB: "success", DISPATCH: "skipped"}
    inventories[SCHEDULE, 4] = jobs(SCHEDULE, 4, final)
    logs = {}
    for attempt in (1, 2, 3):
        inventories[SCHEDULE, attempt] = jobs(SCHEDULE, attempt, {
            **final, CI: "failure", WEB: "cancelled", MACOS: "cancelled" if attempt == 1 else "success",
        })
        aggregate = inventories[SCHEDULE, attempt][0]
        aggregate["steps"] = [
            {"name": name, "number": number, "status": "completed", "conclusion": verdict}
            for number, (name, verdict) in enumerate((
                ("Set up job", "success"), (DEPENDENCY, "failure"), (FOCUSED, "skipped"),
                (DIRECT, "skipped"), ("Complete job", "success"),
            ), 1)
        ]
        logs[aggregate["id"]] = (aggregate_log(("test", "abandoned"), ("e2e", "abandoned")) if attempt == 1
                                 else aggregate_log(("e2e", "cancelled")))
    calls = []

    def read(run, attempt):
        calls.append((run, attempt))
        return inventories.get((run, attempt))

    observations = [schedule, mac, push]
    heads = iter((TIP, TIP))
    monkeypatch.setattr(main_checkpoint, "actual_main_ci", lambda *_: dict(snapshot))
    monkeypatch.setattr(main_restoration.core_policy, "at_commit_api",
                        lambda _api, _head: SimpleNamespace(aggregate=CI, test_jobs=frozenset((LINUX, MACOS)),
                                                            workflow=".github/workflows/ci.yml"))

    def api(path):
        if path == "git/ref/heads/main":
            return {"object": {"sha": next(heads)}}
        assert path == f"contents/.github/workflows/ci.yml?ref={TIP}"
        return {"type": "file", "encoding": "base64", "content": base64.b64encode(WORKFLOW.encode()).decode()}

    def verify():
        return main_restoration.after_capacity_rerun(
            pin, schedule, observations, read, lambda *_: "ahead",
            api, logs.get,
        )

    return SimpleNamespace(pin=pin, push=push, mac=mac, schedule=schedule, snapshot=snapshot,
                           inventory=inventories, logs=logs, calls=calls, observations=observations, verify=verify)


def test_accepts_bounded_capacity_only_rerun_and_retains_pin(evidence):
    pin = evidence.pin.copy()
    assert evidence.verify()
    assert evidence.pin == pin
    assert set(evidence.calls) == {(PIN, 1), (PUSH, 1), (MAC, 1), *((SCHEDULE, n) for n in range(1, 5))}


@pytest.mark.parametrize("mutation", [
    "linux skipped", "mac skipped", "no dispatch", "missing attempt", "runner", "steps", "missing runner field",
    "executed failure", "renamed failed job", "unbound job", "wrong attempt", "duplicate job",
    "later observation", "competing tip", "attempt cap", "missing expected job", "unexplained skip", "bad aggregate",
    "aggregate setup failure", "aggregate additional failure", "aggregate steps truncated", "aggregate wrong step",
    "aggregate missing log", "aggregate wrong dependency", "aggregate duplicate annotation", "aggregate extra error",
    "aggregate truncated needs", "aggregate contradictory needs",
])
def test_refuses_unproven_restoration(evidence, mutation):
    inventory = evidence.inventory
    if mutation == "linux skipped":
        inventory[PUSH, 1][1]["conclusion"] = "skipped"
    elif mutation == "mac skipped":
        inventory[MAC, 1][1]["conclusion"] = "skipped"
    elif mutation == "no dispatch":
        del inventory[PUSH, 1][2]
    elif mutation == "missing attempt":
        del inventory[SCHEDULE, 2]
    elif mutation == "runner":
        inventory[SCHEDULE, 2][3]["runner_id"] = 123
    elif mutation == "steps":
        inventory[SCHEDULE, 2][3]["steps"] = [{}]
    elif mutation == "missing runner field":
        del inventory[SCHEDULE, 2][3]["runner_id"]
    elif mutation == "executed failure":
        inventory[SCHEDULE, 2][3]["conclusion"] = "failure"
    elif mutation == "renamed failed job":
        inventory[PIN, 1][1]["name"] = "Retired check"
    elif mutation == "unbound job":
        inventory[MAC, 1][1]["head_sha"] = OLD
    elif mutation == "wrong attempt":
        inventory[SCHEDULE, 2][1]["run_attempt"] = 1
    elif mutation == "duplicate job":
        inventory[PUSH, 1].append(inventory[PUSH, 1][1].copy())
    elif mutation == "later observation":
        evidence.snapshot[24] = (42, "schedule", 1, "completed", "failure", CREATED)
    elif mutation == "competing tip":
        evidence.observations.insert(1, row(24, "push", 1, OLD, "failure"))
    elif mutation == "attempt cap":
        evidence.schedule["attempt"] = 5
    elif mutation == "missing expected job":
        del inventory[SCHEDULE, 2][3]
    elif mutation == "unexplained skip":
        inventory[SCHEDULE, 2][1]["conclusion"] = "skipped"
    elif mutation == "bad aggregate":
        inventory[SCHEDULE, 2][0]["conclusion"] = "success"
    elif mutation.startswith("aggregate "):
        job = inventory[SCHEDULE, 2][0]
        if mutation == "aggregate setup failure":
            job["steps"][0]["conclusion"] = "failure"
        elif mutation == "aggregate additional failure":
            job["steps"][3]["conclusion"] = "failure"
        elif mutation == "aggregate steps truncated":
            job["steps"].pop()
        elif mutation == "aggregate wrong step":
            job["steps"][1]["name"] = DIRECT
        elif mutation == "aggregate missing log":
            del evidence.logs[job["id"]]
        elif mutation == "aggregate wrong dependency":
            evidence.logs[job["id"]] = aggregate_log(("test", "cancelled"))
        elif mutation == "aggregate duplicate annotation":
            evidence.logs[job["id"]] = aggregate_log(("e2e", "cancelled"), ("e2e", "cancelled"))
        elif mutation == "aggregate extra error":
            evidence.logs[job["id"]] += b"\n2026-11-24T16:29:52.0496149Z ##[error]Unexpected execution error."
        elif mutation == "aggregate truncated needs":
            evidence.logs[job["id"]] = evidence.logs[job["id"]].replace(b"\n}\n", b"\n")
        elif mutation == "aggregate contradictory needs":
            evidence.logs[job["id"]] = evidence.logs[job["id"]].replace(b'"result": "success"', b'"result": "failure"')
    assert not evidence.verify()


def test_refuses_when_history_changes_during_verification(evidence, monkeypatch):
    observations = iter((evidence.snapshot, {**evidence.snapshot, 24: ("new",)}))
    monkeypatch.setattr(main_checkpoint, "actual_main_ci", lambda *_: next(observations))
    assert not evidence.verify()


def test_later_main_passes_uses_capacity_path_for_a_scheduled_rerun(evidence, monkeypatch):
    rows = [evidence.schedule, evidence.mac, evidence.push]
    monkeypatch.setattr(queue_daemon, "load", lambda: {"main_failure": evidence.pin})
    monkeypatch.setattr(queue_daemon, "ci_workflow", lambda: "ci.yml")
    monkeypatch.setattr(queue_daemon.hzlib, "ghj", lambda *_, **__: rows)
    monkeypatch.setattr(queue_daemon.hzlib, "resolve_main_runs", lambda rows, **_: rows)
    monkeypatch.setattr(main_restoration, "after_capacity_rerun",
                        lambda pin, schedule, observations, *_: (pin, schedule, observations) ==
                        (evidence.pin, evidence.schedule, evidence.observations))
    assert queue_daemon.later_main_passes()
