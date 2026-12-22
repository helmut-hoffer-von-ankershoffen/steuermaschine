"""No program of sm uses a fixed or guessable name in a folder every account may write to: another one can make it first."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = re.compile(r"(?:/tmp|/var/tmp)\\?[}\"']*/(?!\S*XXXXXX)")
QUOTED = "plugins/heinzel/src/steuermaschine_heinzel/native/release_lib/moved_map.py"  # quotes the source a tool had before it moved


def test_no_fixed_name_in_a_public_folder():
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "bin", "src", "plugins/heinzel/src", "examples"], cwd=ROOT,
                            capture_output=True, text=True, check=True)
    found = [f"{name}:{number}" for name in listed.stdout.splitlines() if name != QUOTED and (ROOT / name).is_file()
             for number, line in enumerate((ROOT / name).read_text(encoding="utf-8", errors="replace").splitlines(), 1) if PUBLIC.search(line)]
    assert found == []
