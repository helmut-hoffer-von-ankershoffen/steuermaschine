"""Exact Core heads retired by the durable release-drop archive."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DroppedRelease:
    version: str
    pr: int

    def reason(self) -> str:
        return f"Dropped release v{self.version} (PR #{self.pr}) cannot ship from its archived head"


def dropped_heads(state_dir: Path) -> dict[str, DroppedRelease]:
    """Read archived closed, unpublished candidate identities. Waivers are separate files."""
    found = {}
    for path in sorted((state_dir / "release-dropped").glob("v*.json")):
        if path.name.endswith(".waiver.json") or path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        version, opened, drop = data.get("version"), data.get("release_pr_opened"), data.get("drop")
        if (not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                or not path.name.startswith(f"v{version}-") or not isinstance(opened, dict)
                or not isinstance(drop, dict) or drop.get("version") != version
                or drop.get("token") != data.get("freeze_token")):
            continue
        pr, head, evidence = opened.get("pr"), opened.get("head"), drop.get("evidence")
        if (type(pr) is not int or pr <= 0 or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head)
                or not isinstance(evidence, dict) or type(evidence.get("recorded_pr")) is not int
                or evidence["recorded_pr"] != pr or not isinstance(evidence.get("closed_prs"), list)
                or not any(type(number) is int and number == pr for number in evidence["closed_prs"])
                or any(evidence.get(key) is not False for key in ("tag", "github_release", "merged_pr", "branch"))
                or evidence.get("pypi") != 404):
            continue
        found[head] = DroppedRelease(version, pr)
    return found
