"""Digest the installed follower environment without running it."""

import hashlib
import json
import os
import stat
import sys
from pathlib import Path


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def environment_digest(release: Path) -> str:
    """Bind all installed files, modes and symlinks, including the managed interpreter's bytes."""
    env = release / "venv"
    if not stat.S_ISDIR(env.lstat().st_mode):
        raise ValueError("the installed environment is not a directory")
    digest = hashlib.sha256()

    def unreadable(error: OSError) -> None:
        raise error

    for root, directories, files in os.walk(env, onerror=unreadable):
        directories.sort()
        for name in sorted(directories + files):
            path = Path(root) / name
            relative = path.relative_to(env)
            mode = path.lstat().st_mode
            value: str | list[str] | None
            if stat.S_ISLNK(mode):
                target = path.resolve(strict=True)
                if target.is_relative_to(env):
                    value = os.readlink(path)
                elif relative.parent == Path("bin") and name.startswith("python") and target.is_file():
                    # uv venv uses links to its managed interpreter outside venv.
                    value = [os.readlink(path), str(target), file_digest(target)]
                else:
                    raise ValueError("installed filesystem link leaves the environment")
            elif stat.S_ISREG(mode):
                value = file_digest(path)
            elif stat.S_ISDIR(mode):
                value = None
            else:
                raise ValueError("unexpected entry in installed environment")
            digest.update(json.dumps([str(relative), mode, value]).encode("utf-8") + b"\n")
    return digest.hexdigest()


if __name__ == "__main__":
    try:
        release, expected = sys.argv[1:]
        sys.exit(0 if environment_digest(Path(release)) == expected else 1)
    except (OSError, RuntimeError, ValueError):
        sys.exit(1)
