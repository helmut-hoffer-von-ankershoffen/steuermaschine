"""What moved into this directory: the release train (the dispatcher tick, one release run, status, clear). The wiring
module finds a moved tool here by its old file name."""

# Whole files, moved verbatim: old file -> module in this directory.
MOVED: dict[str, str] = {
    "hz-train": "train",
}
EXTRACTS: dict[str, tuple[str, str, tuple[str, ...]]] = {}
