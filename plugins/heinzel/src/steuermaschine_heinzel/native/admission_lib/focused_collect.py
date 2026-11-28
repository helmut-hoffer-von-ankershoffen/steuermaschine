"""Collect the focused plan slots (pzos): drop registry entries no open head needs, as one reviewed, pinned write.

The registry is Core's (scripts/focused_plan.py): FOCUSED_CI_PLANS (plain JSON) and FOCUSED_CI_PLANS_V2_0..3 (each a
gzip+base64 envelope with its decoded length and sha256). Keys are `pull_request:HEAD` and `push-tree:TREE`.

An entry is KEPT when:
- its SHA is the head of an open PR of Core, or
- its SHA appears in the merge queue's state, the train or a release receipt (any 40-hex string there counts), or
- it is a `push-tree:` entry (this slice collects PR entries only: a tree's users are not read here), or
- PR state cannot be read (then every entry is kept and nothing is proposed).
Every other `pull_request:` entry (its head is merged, closed or gone) is REMOVED.

Dry run by default: the removals, the resulting sizes and a digest of (the exact values read, the exact values to
write). `--apply --expected-sha256 DIGEST` re-reads everything, recomputes the plan, refuses unless the digest is the
reviewed one, writes each changed variable and reads every variable back. Each step only removes entries, so every
intermediate state lies between the old and the new registry: no reader sees an entry appear or change.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import zlib
from collections.abc import Callable, Iterable
from typing import Any

from steuermaschine.hashing import canonical_sha256
from steuermaschine.models import Model

LEGACY = "FOCUSED_CI_PLANS"
SLOTS = tuple(f"FOCUSED_CI_PLANS_V2_{i}" for i in range(4))
NAMES = (LEGACY, *SLOTS)
MAX_VAR = 48 * 1024  # GitHub's limit of one variable
SHA = re.compile(r"\b[0-9a-f]{40}\b")
REFERENCE_STATE = ("queue.json", "release.json", "release-plugins.json", "train", "release", "focused-admission-receipts")
KEY = re.compile(r"^(pull_request|push-tree):([0-9a-f]{40})$")


class CollectError(ValueError):
    """The registry cannot be decoded or the write cannot be proven: nothing (more) is written."""


class Removal(Model):
    key: str
    var: str


class CollectPlan(Model):
    removals: list[Removal] = []
    kept: int = 0
    sizes_before: dict[str, int] = {}
    sizes_after: dict[str, int] = {}
    digest: str = ""
    note: str = ""
    applied: bool = False

    def render(self) -> list[str]:
        if self.note:
            return [self.note]
        lines = [f"remove {r.key} ({r.var})" for r in self.removals]
        sizes = ", ".join(f"{n.removeprefix('FOCUSED_CI_')} {self.sizes_before.get(n, 0)}->{self.sizes_after.get(n, 0)} B" for n in NAMES)
        verb = "removed" if self.applied else "would remove"
        lines += [f"{len(self.removals)} {verb}, {self.kept} kept; {sizes}",
                  f"digest {self.digest}" + ("" if self.applied or not self.removals else
                                             f"   (review, then: sm head slots collect --apply --expected-sha256 {self.digest})")]
        return lines


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def decode_slot(value: str) -> dict[str, Any]:
    if not value:
        return {}
    try:
        envelope = json.loads(value)
        if not (isinstance(envelope, dict) and envelope.get("codec") == "gzip+base64" and type(envelope.get("bytes")) is int
                and isinstance(envelope.get("data"), str) and isinstance(envelope.get("sha256"), str)):
            raise CollectError("invalid focused slot envelope")
        decoder = zlib.decompressobj(wbits=31)
        raw = decoder.decompress(base64.b64decode(envelope["data"], validate=True), envelope["bytes"] + 1)
    except (ValueError, zlib.error) as exc:
        raise CollectError(f"undecodable focused slot: {exc}") from None
    if len(raw) != envelope["bytes"] or not decoder.eof or hashlib.sha256(raw).hexdigest() != envelope["sha256"]:
        raise CollectError("focused slot length or digest mismatch")
    registry = json.loads(raw)
    if not isinstance(registry, dict):
        raise CollectError("focused slot is not an object")
    return registry


def encode_slot(registry: dict[str, Any]) -> str:
    """Core's transport bytes (encode_slot of scripts/focused_plan.py); an empty registry is an empty variable."""
    if not registry:
        return ""
    raw = canonical(registry)
    return canonical({"schema": 1, "codec": "gzip+base64", "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                      "data": base64.b64encode(gzip.compress(raw, compresslevel=9, mtime=0)).decode("ascii")}).decode()


def decode(values: dict[str, str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        legacy = json.loads(values.get(LEGACY) or "{}")
    except ValueError as exc:
        raise CollectError(f"undecodable {LEGACY}: {exc}") from None
    if not isinstance(legacy, dict):
        raise CollectError(f"{LEGACY} is not an object")
    out[LEGACY] = legacy
    for name in SLOTS:
        out[name] = decode_slot(values.get(name) or "")
    return out


def references(texts: Iterable[str]) -> set[str]:
    return {m.group(0) for text in texts for m in SHA.finditer(text)}


def plan(values: dict[str, str], open_heads: set[str] | None, referenced: set[str]) -> tuple[CollectPlan, dict[str, str]]:
    """The plan and the values it would write (only the changed variables)."""
    registry = decode(values)
    before = {n: len((values.get(n) or "").encode()) for n in NAMES}
    if open_heads is None:
        return CollectPlan(note="the open PRs of Core cannot be read: every entry is kept, nothing is proposed", sizes_before=before,
                           sizes_after=before, kept=sum(len(r) for r in registry.values())), {}
    removals, kept, writes = [], 0, {}
    for name in NAMES:
        keep = {}
        for key, entry in registry[name].items():
            m = KEY.match(key)
            if m and m.group(1) == "pull_request" and m.group(2) not in open_heads and m.group(2) not in referenced:
                removals.append(Removal(key=key, var=name))
            else:
                keep[key] = entry
                kept += 1
        if len(keep) != len(registry[name]):
            writes[name] = (canonical(keep).decode() if keep else "{}") if name == LEGACY else encode_slot(keep)
    after = {n: len((writes.get(n, values.get(n) or "")).encode()) for n in NAMES}
    if big := [n for n, size in after.items() if size > MAX_VAR]:
        raise CollectError(f"{', '.join(big)} would exceed {MAX_VAR} bytes")
    digest = canonical_sha256(json.dumps({"before": {n: values.get(n) or "" for n in NAMES}, "writes": writes}))
    return CollectPlan(removals=removals, kept=kept, sizes_before=before, sizes_after=after, digest=digest), writes


def apply(read: Callable[[], dict[str, str]], write: Callable[[str, str], None], open_heads: Callable[[], set[str] | None],
          referenced: Callable[[], set[str]], expected: str) -> CollectPlan:
    """Re-read, recompute, compare with the reviewed digest, write the changed variables, read every one back."""
    values = read()
    result, writes = plan(values, open_heads(), referenced())
    if result.note:
        raise CollectError(result.note)
    if result.digest != expected:
        raise CollectError(f"the registry or the open heads changed since the review: digest {result.digest}, reviewed {expected}; "
                           "nothing was written (run the dry run again and review it)")
    for name in NAMES:  # legacy first, then the slots: each write only removes entries
        if name in writes:
            write(name, writes[name])
    back = read()
    wanted = {n: writes.get(n, values.get(n) or "") for n in NAMES}
    if diff := [n for n in NAMES if (back.get(n) or "") != wanted[n]]:
        raise CollectError(f"readback differs for {', '.join(diff)}: inspect the registry by hand; nothing is rolled back")
    result.applied = True
    return result
