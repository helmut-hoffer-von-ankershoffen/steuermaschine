"""The document `sm flow` prints, format 1 (docs/flow.md): fields may be added, none changes its meaning. Unknown is None, never 0."""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field

from steuermaschine import models

StationId = Literal["asked", "building", "review", "checks", "queue", "main", "candidate", "released"]


class Model(models.Model):
    model_config = ConfigDict(defer_build=True)  # built when used: the guard of every agent's command loads this file, and prints none


class Station(Model):
    id: StationId
    title: str
    count: int | None = None
    oldest_minutes: int | None = None
    median_minutes: int | None = Field(default=None, description="Usual time here, of what left in the window and is known on both ends.")
    median_before: int | None = Field(default=None, description="The same for the seven days before the window.")
    left: int | None = Field(default=None, description="How many left in the window.")


class Stop(Model):
    station: StationId
    at: str


class Item(Model):
    key: str
    title: str
    kind: Literal["bug", "feature", "chore", "release"] | None = None
    priority: int | None = None
    repo: Literal["core", "plugins", "sm", "apple", "management"] | None = None
    station: StationId
    since: str
    stuck: str | None = None
    bead: str | None = None
    branch: str | None = None
    pr: int | None = None
    sha: str | None = None
    version: str | None = None
    worker: str | None = None
    asked_by: Literal["owner", "agent"] | None = None
    trail: list[Stop] = []


class Worker(Model):
    key: str
    kind: Literal["agent", "machine", "vm", "hosted", "loop"]
    title: str
    place: str | None = None
    state: Literal["busy", "idle", "off"]
    doing: str | None = None
    since: str | None = None
    note: str | None = None
    places: int | None = Field(default=None, description="Of a machine: the virtual machines it can run now.")


class Candidate(Model):
    version: str
    state: Literal["building", "published", "accepted", "rejected"]
    at: str
    began: str | None = None
    published: str | None = None
    holds: list[str] = []


class Hour(Model):
    at: str
    merged: int = 0
    candidates: int = 0
    bugs_opened: int | None = None
    bugs_closed: int | None = None


class Measure(Model):
    now: float | None = None
    before: float | None = None
    target: float | None = None
    unit: str


class Measures(Model):
    lead_time: Measure = Measure(unit="min")
    ask_to_candidate: Measure = Measure(unit="min")
    candidates_per_hour: Measure = Measure(unit="per hour")
    first_try_green: Measure = Measure(unit="share")
    reruns_per_merge: Measure = Measure(unit="per merge")  # never filled: nothing on this machine counts reruns
    bugs_open: Measure = Measure(unit="bugs")
    bugs_found_by_owner: Measure = Measure(unit="bugs")
    agents_busy: Measure = Measure(unit="agents")
    vms_busy: Measure = Measure(unit="VMs")


class Slowest(Model):
    station: StationId
    share: float


class Flow(Model):
    format: int = 1
    as_of: str
    since: str
    stations: list[Station]
    items: list[Item] = []
    workers: list[Worker] = []
    candidates: list[Candidate] = []
    hours: list[Hour] = []
    measures: Measures = Measures()
    slowest: Slowest | None = None
    gaps: list[str] = []

    def render(self) -> list[str]:
        from .text import page

        return page(self)


class Filled(Model):
    """What `--backfill` added to the record."""

    added: int
    steps: dict[str, int] = {}
    days: int

    def render(self) -> list[str]:
        if not self.added:
            return [f"The record already has every step of the last {self.days} days."]
        return [f"{self.added} steps of the last {self.days} days added: " + ", ".join(f"{count} {step}" for step, count in self.steps.items())]
