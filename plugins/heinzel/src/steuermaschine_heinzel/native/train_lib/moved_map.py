"""What moved into this directory: the release train (the dispatcher tick, one release run, status, clear), the N+1
batch view at the cut (next) and the candidate table (plan) with the digest definitions it needs. The wiring module
finds a moved tool here by its old file name."""

DIGEST = "./hz_digest.py"  # the same old file as queue_lib's extract, under another key: this area needs other definitions of it
# Whole files, moved verbatim: old file -> module in this directory.
MOVED: dict[str, str] = {
    "hz-train": "train",
    "hz_next.py": "batch_next",
    "hz_plan.py": "plan",
}
# Parts of files other slices own: old file -> (module, one-line purpose, root names).
EXTRACTS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    DIGEST: (
        "digest",
        "How the candidate table classifies a PR's checks, and the registry of KNOWN failures it names beads from.",
        ("REAL_BAD", "is_focused", "classify_pr", "load_known", "known_bead"),
    ),
}
