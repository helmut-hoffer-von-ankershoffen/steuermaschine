"""The channels are Dev, Beta and Stable. The word that named Dev before is gone from the code, its file names, its texts and
its test data; this test fails when it comes back. "edge case" and the plural are ordinary English and stay free."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORD = re.compile(r"(?<![a-z])edge(?![a-z])(?![ _-]cases?)", re.IGNORECASE)
FIXTURES = "plugins/heinzel/tests/fixtures/"
ALLOWED = {  # path or directory: why the word stays there
    "CHANGELOG.md": "history",
    "tests/test_core_channel_words.py": "this test",
    "tests/recorded/queued-run-47899874103.json": "a recorded answer of GitHub about an old Core run",
    "plugins/heinzel/tests/test_native_channels.py": "tests the one reader of the old word",
    "plugins/heinzel/src/steuermaschine_heinzel/native/channels.py": "the one reader of the old word; its end is written there",
    FIXTURES + "admission/recorded/": "recorded and hashed answers of old Core runs",
    FIXTURES + "packet/recorded/": "recorded and hashed test lists of old Core runs",
    FIXTURES + "core_policy/ci.yml": "a pinned copy of Core's file, an ordinary word",
    FIXTURES + "gh_api_i_success.txt": "a header GitHub sends",
    "plugins/heinzel/tests/moved/fixtures/rejection-compose.yml": "a pinned copy of a released workflow, checked by its hash",
}


def holding() -> set[str]:
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True, check=True)
    files = [f for f in listed.stdout.splitlines() if (ROOT / f).is_file()]
    return {f for f in files if WORD.search(f) or WORD.search((ROOT / f).read_text(encoding="utf-8", errors="replace"))}


def test_the_old_channel_word_is_only_where_it_must_stay():
    found = holding()
    assert sorted(f for f in found if not f.startswith(tuple(ALLOWED))) == []
    assert [a for a in ALLOWED if not any(f.startswith(a) for f in found)] == []  # an entry without a hit goes away
