"""A reviewed head carried to a new head with the same own change (the #1421 case, 2026-12-20/21).

#1421 was queued at its reviewed head b451f934; its branch got a merge of main (2d2cd2f2), the arm took it out ("head
moved ... ship it again") and it waited until the coordinator queued it again by hand at 09:55, noting "a main merge with
identical patch-id". The tick now does that itself when `git patch-id --stable` of the PR's own change is the same at
both heads, audit-logged; a different own change stays held."""

import json
import subprocess

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, overrides, own_diff, rebind

OLD, NEW = "b451f934" + "0" * 32, "2d2cd2f2" + "0" * 32
CORE = hzlib.CORE
CLEAN = "c" * 64


def item(**fields):
    return {"key": "1421", "repo": CORE, "pr": "1421", "status": "needs work", "reviewed_head": OLD, "guarded_head": OLD,
            "detail": f"head moved from {OLD[:8]} after the diff guard read it; ship it again", "guard_digest": "g" * 64, **fields}


OPEN = {"state": "OPEN", "isDraft": False, "isCrossRepository": False, "headRefOid": NEW}


def ids(old, new):
    return lambda repo, heads: [old, new]


def guard(found="g" * 64, at=NEW):
    return lambda: (found, at)


# ----------------------------------------------------------------------------- which rows
@pytest.mark.parametrize(("fields", "expected"), [
    ({}, True),
    ({"status": "queued", "detail": ""}, True),
    ({"detail": "checks failed: Test"}, False),  # taken out for another reason
    ({"reviewed_head": ""}, False),  # no review binds it
    ({"fix_forward": True}, False),
    ({"guard_authorization": {"own_diff": "d"}}, False),  # carried by `sm pr update` under its own rule
    ({"override": {"gate": "merge-freeze"}}, False),
    ({"diagnostics_main": "purpose"}, False),
    ({"status": "merged"}, False),
])
def test_candidates_are_rows_held_only_by_their_reviewed_head(fields, expected):
    assert rebind.candidate(item(**fields)) is expected


# ----------------------------------------------------------------------------- the decision
def test_the_same_patch_id_and_guard_rebinds():
    verdict, why = rebind.decide(item(), OPEN, ids("p" * 40, "p" * 40), guard(), CLEAN)
    assert verdict == "rebind" and "same patch-id pppppppppppp at b451f934 and 2d2cd2f2" in why


@pytest.mark.parametrize(("case", "info", "patch_ids", "read", "why"), [
    ("own change differs", OPEN, ids("p" * 40, "q" * 40), guard(), "the PR's own change differs"),
    ("patch-id unreadable", OPEN, ids("", "q" * 40), guard(), "cannot be read"),
    ("guard reads other findings", OPEN, ids("p" * 40, "p" * 40), guard("h" * 64), "other findings"),
    ("guard unreadable", OPEN, ids("p" * 40, "p" * 40), guard(None), "cannot read the new head"),
    ("head moved again under the guard", OPEN, ids("p" * 40, "p" * 40), guard(at="e" * 40), "cannot read the new head"),
    ("draft", {**OPEN, "isDraft": True}, ids("p" * 40, "p" * 40), guard(), "not an open, ready PR"),
    ("fork", {**OPEN, "isCrossRepository": True}, ids("p" * 40, "p" * 40), guard(), "not an open, ready PR"),
    ("closed", {**OPEN, "state": "CLOSED"}, ids("p" * 40, "p" * 40), guard(), "not an open, ready PR"),
    ("head unchanged", {**OPEN, "headRefOid": OLD}, ids("p" * 40, "p" * 40), guard(), "did not move"),
])
def test_anything_else_stays_held(case, info, patch_ids, read, why):
    verdict, reason = rebind.decide(item(), info, patch_ids, read, CLEAN)
    assert verdict == "hold" and why in reason, case


def test_a_row_queued_without_a_guard_digest_rebinds_only_to_a_clean_guard():
    assert rebind.decide(item(guard_digest=""), OPEN, ids("p" * 40, "p" * 40), guard(CLEAN), CLEAN)[0] == "rebind"
    assert rebind.decide(item(guard_digest=""), OPEN, ids("p" * 40, "p" * 40), guard("h" * 64), CLEAN)[0] == "hold"


# ----------------------------------------------------------------------------- the tick
class Queue:
    """The queue module as the tick passes it: rows, update, log and the reads rebind uses."""

    def __init__(self, rows, patch_ids):
        self.rows, self.lines, self.patch_ids = rows, [], patch_ids

    def load(self):
        return {"items": self.rows}

    def update(self, key, **fields):
        next(r for r in self.rows if r["key"] == key).update(fields)

    def log(self, text):
        self.lines.append(text)

    def guard_findings(self, repo, number):
        return ["finding"], "shown"

    def findings_digest(self, found):
        return "g" * 64 if found else CLEAN

    def pr_head(self, repo, number):
        return NEW


@pytest.fixture
def world(tmp_path, monkeypatch):
    views = []
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: views.append(args) or dict(OPEN))
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(overrides.statedir, "path", lambda name, under=None: tmp_path / name)
    return tmp_path, views


def test_identical_own_change_rebinds_requeues_and_audits(world):
    tmp_path, _ = world
    q = Queue([item()], ids("p" * 40, "p" * 40))
    rebind.tick(q)
    row = q.rows[0]
    assert row["status"] == "queued" and row["reviewed_head"] == NEW and row["guarded_head"] == NEW
    assert row["detail"].startswith("re-bound from the reviewed head b451f934 to 2d2cd2f2") and row["rebound"]["from"] == OLD
    assert q.lines == [f"1421: {row['detail']}"]
    [entry] = [json.loads(line) for line in (tmp_path / "auto-actions.jsonl").read_text().splitlines()]
    assert entry["action"] == "rebind-reviewed-head" and (entry["old"], entry["new"], entry["pr"]) == (OLD, NEW, "1421")


def test_a_different_own_change_stays_held_and_is_read_once_per_head(world):
    tmp_path, views = world
    q = Queue([item()], ids("p" * 40, "q" * 40))
    rebind.tick(q)
    row = q.rows[0]
    assert row["status"] == "needs work" and row["reviewed_head"] == OLD and row["rebind_checked"] == NEW
    assert "stays bound to the reviewed head b451f934" in q.lines[0] and not (tmp_path / "auto-actions.jsonl").exists()
    calls = []
    q.patch_ids = lambda repo, heads: calls.append(heads) or ["p" * 40, "q" * 40]
    rebind.tick(q)
    assert not calls and len(q.lines) == 1 and len(views) == 2  # the head is read again, its patch-ids are not


# ----------------------------------------------------------------------------- patch-id from Git
class Repo:
    def __init__(self, path):
        self.path = path
        self.git("init", "--quiet", "-b", "main")
        (path / "app.py").write_text("".join(f"line {i}\n" for i in range(30)))
        (path / "other.py").write_text("x = 1\n")
        self.base = self.commit("base")
        self.git("checkout", "--quiet", "-b", "pr")
        (path / "app.py").write_text((path / "app.py").read_text().replace("line 20\n", "line 20\nthe PR's line\n"))
        self.pr = self.commit("the PR's change")

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                               "-C", str(self.path), *args], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", subject)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def merge_main(repo, name, old, new):
    repo.git("checkout", "--quiet", "main")
    path = repo.path / name
    path.write_text(path.read_text().replace(old, new))
    main = repo.commit("main moves")
    repo.git("checkout", "--quiet", "pr")
    repo.git("merge", "--quiet", "--no-ff", "-m", "chore: merge origin/main", "main")
    return main, repo.git("rev-parse", "HEAD")


def test_a_main_merge_keeps_the_patch_id(repo):
    main, merged = merge_main(repo, "app.py", "line 2\n", "line 2\nmain's line\n")  # same file, lines above the PR's
    reviewed = own_diff.patch_id_in(repo.path, main, repo.pr)
    assert reviewed and own_diff.patch_id_in(repo.path, main, merged) == reviewed


def test_a_new_commit_changes_the_patch_id(repo):
    main, _merged = merge_main(repo, "other.py", "x = 1", "x = 2")
    (repo.path / "app.py").write_text((repo.path / "app.py").read_text().replace("the PR's line", "the PR's other line"))
    newer = repo.commit("more")
    assert own_diff.patch_id_in(repo.path, main, newer) != own_diff.patch_id_in(repo.path, main, repo.pr)
    assert own_diff.patch_id_in(repo.path, main, "0" * 40) == ""
