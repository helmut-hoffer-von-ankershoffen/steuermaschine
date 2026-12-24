"""The contract of `sm status --releases` (docs/status-releases.md): results, levers, where the time goes, channels, marks.

A day without data has `value` null: a gap is a gap, never a zero. Every measure carries the cases behind its number.
"""

from __future__ import annotations

from steuermaschine.models import Model

BUILDS_PER_HOUR = 2.0  # the owner's goal per working hour (23 Dec 2026; 4 before): every surface and hz read it from here

SHOWN_CASES = 40


class DayValue(Model):
    date: str  # Europe/Berlin
    value: float | None = None
    n: int = 0


class Case(Model):
    id: str
    title: str = ""
    url: str = ""
    at: str = ""  # UTC
    value: float | None = None
    unit: str = ""  # of `value`, when it is not the unit of the measure
    note: str = ""
    figures: dict[str, float] = {}  # several numbers of one case (the samples of one hz version)
    worse: list[str] = []  # the figures that are worse than the release they are compared with


class Measure(Model):
    key: str
    name: str
    unit: str = ""
    better: str = "lower"  # lower | higher
    target: float | None = None
    window: str = ""  # what `value` covers: 24 h, 7 days, 14 days, today, now
    value: float | None = None
    slowest_tenth: float | None = None
    n: int = 0
    met: bool | None = None  # None: no target, or no value
    trend: str = "unknown"  # better | worse | flat | unknown: the last 7 days against the 7 before
    days: list[DayValue] = []  # oldest first
    cases: list[Case] = []
    note: str = ""
    gap: str = ""  # why there is no value
    next_step: str = ""

    def line(self) -> str:
        shown = f"no data: {self.gap}" if self.value is None else f"{self.value:g} {self.unit}".strip()
        tail = "" if self.slowest_tenth is None else f", slowest tenth {self.slowest_tenth:g}"
        target = "" if self.target is None else f"  target {'<=' if self.better == 'lower' else '>='} {self.target:g} {({True: 'MET', False: 'not met', None: ''})[self.met]}".rstrip()
        window = f" ({self.window}, n={self.n})" if self.value is not None else ""
        return f"{self.name}: {shown}{tail}{window}{target}  trend {self.trend}" + (f"  {self.note}" if self.note else "")


class Channel(Model):
    name: str  # Dev | Beta | Stable
    version: str = ""
    published_at: str = ""
    age_hours: float | None = None
    url: str = ""
    note: str = ""

    def line(self) -> str:
        return f"{self.name}: {self.version or 'nothing yet'}" + (f", {age(self.age_hours)} old" if self.age_hours is not None else "") + (f"  ({self.note})" if self.note else "")


class TimePart(Model):
    name: str
    minutes: float | None = None  # median; None: no build has it
    n: int = 0


class Mark(Model):
    date: str
    text: str
    at: str = ""  # UTC, when the minute is known: it then divides the list of versions too


class VersionCost(Model):
    """Weighted tokens of one version, in millions."""

    version: str
    kind: str  # build | candidate | release
    url: str = ""
    published_at: str = ""
    cutting: float | None = None  # coordination since the version before
    contents: float | None = None  # the pull requests in it whose cost is known, so at least this; None: fewer than half are known
    changes: int = 0
    changes_known: int = 0

    def line(self) -> str:
        inside = "not known" if self.contents is None else f"{'at least ' if self.changes_known < self.changes else ''}{self.contents:g} M"
        return f"{self.version}: cutting {'no data' if self.cutting is None else f'{self.cutting:g} M'}, contents {inside}, {self.changes} change{'' if self.changes == 1 else 's'}"


class BeadCost(Model):
    """Weighted tokens of one issue in the last 7 days, in millions."""

    id: str
    title: str = ""
    size: str = ""
    status: str = ""
    tokens: float = 0.0
    building: float = 0.0
    reviewing: float = 0.0
    other: float = 0.0

    def line(self) -> str:
        return f"{self.id} {self.title[:70]}: {self.tokens:g} M ({self.size or '?'}, {self.status}; building {self.building:g}, reviewing {self.reviewing:g})"


class TokenUse(Model):
    """What the work costs in tokens. Approximate: list-price weights, and only Claude Code's records on this Mac."""

    approximate: bool = True
    gap: str = ""  # why there is nothing
    since: str = ""  # the first recorded day
    weights: str = ""
    weighted: float | None = None  # millions, last 7 days, like all below
    plain: dict[str, float] = {}  # new input, cache writes, cache reads, output
    roles: dict[str, float] = {}  # percent of the weighted tokens
    unattributed: float | None = None  # percent of building and reviewing that names no issue and no pull request
    headline: list[Measure] = []
    measures: list[Measure] = []
    versions: list[VersionCost] = []  # newest first
    beads: list[BeadCost] = []

    def render(self) -> list[str]:
        if self.gap:
            return [f"TOKENS  no data: {self.gap}"]
        out = [f"TOKENS (approximate; {self.weights})", *(f"  {m.line()}" for m in self.headline)]
        out.append(f"  Last 7 days: {self.weighted:g} M weighted; plain: " + ", ".join(f"{k} {v:g} M" for k, v in self.plain.items()))
        out.append("  " + ", ".join(f"{k} {v:g} %" for k, v in self.roles.items()) + f"; {'?' if self.unattributed is None else f'{self.unattributed:g}'} % of the work names no issue or pull request")
        out += [f"  {m.line()}" for m in self.measures]
        return [*out, "  BY VERSION", *(f"    {v.line()}" for v in self.versions[:10]), "  MOST EXPENSIVE ISSUES, 7 DAYS", *(f"    {b.line()}" for b in self.beads)]


class ReleaseMeasurements(Model):
    """Builds, release candidates and releases in numbers: the one answer that every surface reads."""

    contract: int = 1
    read_at: str = ""
    since: str = ""
    builds_last_hour: int | None = None
    builds_target: float = BUILDS_PER_HOUR
    channels: list[Channel] = []
    results: list[Measure] = []
    levers: list[Measure] = []
    tokens: TokenUse | None = None
    time_parts: list[TimePart] = []  # where the time of a build goes, in order
    longest_part: str = ""
    marks: list[Mark] = []  # changes of the process, for the charts
    unknown: list[str] = []  # what could not be read

    def headline(self) -> str:
        """The one line for `sm status` and the Today card."""
        builds = "unknown" if self.builds_last_hour is None else str(self.builds_last_hour)
        by = {c.name: c for c in self.channels}

        def last(channel: str) -> str:
            c = by.get(channel)
            return "none yet" if c is None or not c.version else f"{c.version}" + (f", {age(c.age_hours)} ago" if c.age_hours is not None else "")

        return f"Builds last hour: {builds} (target {self.builds_target:g})   Last candidate: {last('Beta')}   Last release: {last('Stable')}"

    def render(self) -> list[str]:
        out = [self.headline(), "CHANNELS", *(f"  {c.line()}" for c in self.channels), "RESULTS", *(f"  {m.line()}" for m in self.results)]
        parts = ", ".join(f"{p.name} {'-' if p.minutes is None else f'{p.minutes:g}'}" for p in self.time_parts)
        out += ["LEVERS", *(f"  {m.line()}" for m in self.levers), f"WHERE THE TIME GOES (median min per build): {parts}" + (f"; longest: {self.longest_part}" if self.longest_part else "")]
        out += self.tokens.render() if self.tokens is not None else []
        out += [f"NEXT  {m.name}: {m.next_step}" for m in [*self.results, *self.levers] if m.met is False and m.next_step]
        return [*out, *(f"MARK  {m.date}  {m.text}" for m in self.marks), *(f"UNKNOWN  {u}" for u in self.unknown)]


def age(hours: float | None) -> str:
    if hours is None:
        return "?"
    return f"{hours * 60:.0f} min" if hours < 1 else f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.1f} days"
