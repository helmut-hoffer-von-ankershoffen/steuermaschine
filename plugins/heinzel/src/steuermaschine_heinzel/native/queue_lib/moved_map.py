"""Which module of this directory holds what an old tool file held: the moved code and its tests load each other by the
old file name, and `wire.py` answers here."""

# Whole files: old file -> module in this directory.
MOVED: dict[str, str] = {
    "hzlib.py": "hzlib",
    "hz-queue": "queue_daemon",
    "hz_combine_notes.py": "combine_notes",
    "known_main_infra.py": "known_main_infra",
    "main_batch.py": "main_batch",
    "release_flow.py": "release_flow",
    "release_candidate.py": "release_candidate",
    "hz-merge-train": "merge_train",
    "hz-merge-gate": "merge_gate",
    "hz-diff-guard": "diff_guard",
}
# Files of which only a part is here.
EXTRACTS: dict[str, str] = {
    "hz_alarm.py": "stall",
    "hz_digest.py": "known_failures",
    "hz-flakes": "flakes_read",
    "hz-stamp": "bead_stamp",
}
