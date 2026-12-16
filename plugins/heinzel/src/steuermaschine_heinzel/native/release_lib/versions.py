"""Core release versions: a final X.Y.Z or a release candidate X.Y.ZrcN (bead 9z155, RCs on the existing release path).

Every module keeps its own final pattern, unchanged, and appends RC_SUFFIX, so a final version matches exactly what it
matched before. An rc is spelled one way only: lower-case `rc`, N from 1, no leading zero (never rc0, RC1, rc01,
X.Yrc1 or .devN). Order is PEP 440 (packaging): X.Y.ZrcN sorts below X.Y.Z and above X.Y.(Z-1).

An rc is a normal release whose GitHub release (and its plugins app release) stays a pre-release: it is never marked
Latest, never promoted, and never handed to the live Mini (it follows the stable channel).
"""

from __future__ import annotations

import re

from packaging.version import InvalidVersion, Version

__all__ = ["RC_SUFFIX", "RC_VERSION", "Version", "base", "is_rc", "key"]

RC_SUFFIX = r"(?:rc[1-9][0-9]*)?"
"""Appended to a module's own final pattern: the optional release-candidate part."""
RC_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)rc([1-9][0-9]*)")


def is_rc(version: object) -> bool:
    """True for a well-formed X.Y.ZrcN only."""
    return isinstance(version, str) and RC_VERSION.fullmatch(version) is not None


def key(version: str) -> Version:
    """The PEP 440 order of a release version; never int() per part (it crashes on `99rc1`). ValueError when unparsable."""
    try:
        return Version(version)
    except InvalidVersion as exc:
        raise ValueError(f"{version!r} is no release version") from exc


def base(version: str) -> str:
    """X.Y.Z of X.Y.ZrcN (the final it is a candidate of); a final is its own base."""
    return ".".join(map(str, key(version).release))
