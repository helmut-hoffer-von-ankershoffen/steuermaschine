"""A reviewed head carried to a new head that only merged main and keeps the reviewed own change (the #1421 case).

#1421 was queued at its reviewed head b451f934; its branch got a merge of main (2d2cd2f2), the arm took it out ("head
moved ... ship it again") and it waited until the coordinator queued it again by hand at 09:55. The tick now does that
itself, audit-logged, when only merges of main follow the reviewed head and the byte-exact own change is the same. A
re-indent after the review (Python, YAML: whitespace is meaning) or any commit of its own stays held."""

import json
import subprocess

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, overrides, own_diff, rebind

OLD, NEW = "b451f934" + "0" * 32, "2d2cd2f2" + "0" * 32
CORE = hzlib.CORE
CLEAN = "c" * 64
NOW = 1_797_900_000.0


def item(**fields):
    return {"key": "1421", "repo": CORE, "pr": "1421", "status": "needs work", "reviewed_head": OLD, "guarded_head": OLD,
            "detail": f"head moved from {OLD[:8]} after the diff guard read it; ship it again", "guard_digest": "g" * 64, **fields}


OPEN = {"state": "OPEN", "isDraft": False, "isCrossRepository": False, "headRefOid": NEW}


def carried(why=""):
    return lambda repo, old, new: why


def guard(found="g" * 64, at=NEW):
    return lambda: (found, at)


# ----------------------------------------------------------------------------- which rows, how often
@pytest.mark.parametrize(("fields", "expected"), [
    ({}, True),
    ({"status": "queued", "detail": ""}, False),  # the arm reads a queued PR anyway; a moved head comes here next tick
    ({"detail": "checks failed: Test"}, False),  # taken out for another reason
    ({"reviewed_head": ""}, False),  # no review binds it
    ({"fix_forward": True}, False),
    ({"guard_authorization": {"own_diff": "d"}}, False),  # carried by `sm pr update` under its own rule
    ({"override": {"gate": "merge-freeze"}}, False),
    ({"diagnostics_main": "purpose"}, False),
    ({"status": "merged"}, False),
])
def test_candidates_are_rows_held_only_by_their_moved_reviewed_head(fields, expected):
    assert rebind.candidate(item(**fields)) is expected


def test_a_held_row_is_read_every_15_min_for_a_day_and_never_once_closed():
    assert rebind.due(None, NOW)
    assert not rebind.due({"at": NOW - 600, "first": NOW - 600}, NOW)
    assert rebind.due({"at": NOW - 900, "first": NOW - 900}, NOW)
    assert not rebind.due({"at": NOW - 3600, "first": NOW - 25 * 3600}, NOW)
    assert not rebind.due({"at": NOW - 3600, "first": NOW - 3600, "closed": True}, NOW)


# ----------------------------------------------------------------------------- the decision
def test_a_carried_own_change_and_the_same_guard_rebind():
    verdict, why = rebind.decide(item(), OPEN, carried(), guard(), CLEAN)
    assert verdict == "rebind" and "only main merged in after b451f934" in why


@pytest.mark.parametrize(("case", "info", "carry", "read", "why"), [
    ("own change differs", OPEN, carried("the PR's own change differs"), guard(), "the PR's own change differs"),
    ("a commit of its own", OPEN, carried("x is a commit of its own"), guard(), "a commit of its own"),
    ("guard reads other findings", OPEN, carried(), guard("h" * 64), "other findings"),
    ("guard unreadable", OPEN, carried(), guard(None), "cannot read the new head"),
    ("head moved again under the guard", OPEN, carried(), guard(at="e" * 40), "cannot read the new head"),
    ("draft", {**OPEN, "isDraft": True}, carried(), guard(), "not an open, ready PR"),
    ("fork", {**OPEN, "isCrossRepository": True}, carried(), guard(), "not an open, ready PR"),
    ("closed", {**OPEN, "state": "CLOSED"}, carried(), guard(), "not an open, ready PR"),
    ("head unchanged", {**OPEN, "headRefOid": OLD}, carried(), guard(), "did not move"),
])
def test_anything_else_stays_held(case, info, carry, read, why):
    verdict, reason = rebind.decide(item(), info, carry, read, CLEAN)
    assert verdict == "hold" and why in reason, case


def test_a_row_queued_without_a_guard_digest_rebinds_only_to_a_clean_guard():
    assert rebind.decide(item(guard_digest=""), OPEN, carried(), guard(CLEAN), CLEAN)[0] == "rebind"
    assert rebind.decide(item(guard_digest=""), OPEN, carried(), guard("h" * 64), CLEAN)[0] == "hold"


# ----------------------------------------------------------------------------- the tick
class Queue:
    """The queue module as the tick passes it: rows, update, log and the reads rebind uses."""

    def __init__(self, rows, why=""):
        self.rows, self.lines, self.why, self.asked = rows, [], why, 0

    def load(self):
        return {"items": self.rows}

    def update(self, key, **fields):
        next(r for r in self.rows if r["key"] == key).update(fields)

    def log(self, text):
        self.lines.append(text)

    def own_change_carried(self, repo, old, new):
        self.asked += 1
        return self.why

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


def test_a_main_merge_rebinds_requeues_and_audits(world):
    tmp_path, _ = world
    q = Queue([item()])
    rebind.tick(q, NOW)
    row = q.rows[0]
    assert row["status"] == "queued" and row["reviewed_head"] == NEW and row["guarded_head"] == NEW
    assert row["detail"].startswith("re-bound from the reviewed head b451f934 to 2d2cd2f2") and row["rebound"]["from"] == OLD
    assert q.lines == [f"1421: {row['detail']}"]
    [entry] = [json.loads(line) for line in (tmp_path / "auto-actions.jsonl").read_text().splitlines()]
    assert entry["action"] == "rebind-reviewed-head" and (entry["old"], entry["new"], entry["pr"]) == (OLD, NEW, "1421")


def test_a_different_own_change_stays_held_and_github_is_read_sparingly(world):
    tmp_path, views = world
    q = Queue([item()], why="the PR's own change differs: digest a at b451f934, b at 2d2cd2f2")
    rebind.tick(q, NOW)
    row = q.rows[0]
    assert row["status"] == "needs work" and row["reviewed_head"] == OLD and row["rebind_seen"]["head"] == NEW
    assert "stays bound to the reviewed head b451f934" in q.lines[0] and not (tmp_path / "auto-actions.jsonl").exists()
    rebind.tick(q, NOW + 60)
    assert len(views) == 1  # not again within 15 min
    rebind.tick(q, NOW + 15 * 60)
    assert len(views) == 2 and q.asked == 1 and len(q.lines) == 1  # the same head is not judged again
    rebind.tick(q, NOW + 25 * 3600)
    assert len(views) == 2  # a day after the head moved: no more reads


def test_an_unreadable_judgement_is_tried_again(world):
    q = Queue([item()], why="the commits cannot be read")
    rebind.tick(q, NOW)
    q.why = ""
    rebind.tick(q, NOW + 15 * 60)
    assert q.asked == 2 and q.rows[0]["status"] == "queued"


# ----------------------------------------------------------------------------- the own change, from Git
class Repo:
    """A real Git repository: main, and a PR branch that adds a guarded call and a YAML key."""

    def __init__(self, path):
        self.path = path
        self.git("init", "--quiet", "-b", "main")
        (path / "app.py").write_text("".join(f"line_{i} = {i}\n" for i in range(30)) + "if x:\n    pass\n")
        (path / "ci.yml").write_text("jobs:\n  test:\n    steps:\n      - run: make\n")
        (path / "other.py").write_text("x = 1\n")
        self.base = self.commit("base")
        self.git("checkout", "--quiet", "-b", "pr")
        self.edit("app.py", "if x:\n    pass\n", "if x:\n    pass\n    delete_all()\n")
        self.edit("ci.yml", "      - run: make\n", "      - run: make\n        continue-on-error: false\n")
        self.reviewed = self.commit("the PR's change")

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                               "-C", str(self.path), *args], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def edit(self, name, old, new):
        path = self.path / name
        path.write_text(path.read_text().replace(old, new))

    def merge_main(self, name="other.py", old="x = 1", new="x = 2"):
        self.git("checkout", "--quiet", "main")
        self.edit(name, old, new)
        main = self.commit("main moves")
        self.git("checkout", "--quiet", "pr")
        self.git("merge", "--quiet", "--no-ff", "-m", "chore: merge origin/main", "main")
        return main, self.git("rev-parse", "HEAD")

    def carried(self, main, new):
        return own_diff.carried_in(self.path, main, self.reviewed, new)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_a_merge_of_main_carries_the_own_change(repo):
    main, merged = repo.merge_main("app.py", "line_2 = 2\n", "line_2 = 2\nmain = True\n")  # same file, above the PR's lines
    assert repo.carried(main, merged) == ""


def test_a_python_reindent_after_the_review_stays_held(repo):
    """Review B1: delete_all() moved out of its `if` gives the same `git patch-id`; the byte-exact digest differs."""
    main, _merged = repo.merge_main()
    repo.edit("app.py", "    delete_all()\n", "delete_all()\n")
    reindented = repo.commit("tidy")
    repo.git("merge", "--quiet", "--no-ff", "-m", "chore: merge origin/main", "main")  # a merge on top hides nothing
    assert "a commit of its own" in repo.carried(main, repo.git("rev-parse", "HEAD"))
    assert "a commit of its own" in repo.carried(main, reindented)


def test_a_yaml_key_moved_levels_inside_a_merge_stays_held(repo):
    """Review B1: the key moved one level inside the merge commit itself (no commit of its own): held by the tree check,
    and the digest differs too."""
    repo.git("checkout", "--quiet", "main")
    repo.edit("other.py", "x = 1", "x = 2")
    main = repo.commit("main moves")
    repo.git("checkout", "--quiet", "pr")
    repo.git("merge", "--quiet", "--no-ff", "--no-commit", "main")
    repo.edit("ci.yml", "        continue-on-error: false\n", "    continue-on-error: false\n")
    repo.git("add", "-A")
    repo.git("commit", "--quiet", "-m", "chore: merge origin/main")
    merged = repo.git("rev-parse", "HEAD")
    assert "is a hand-made merge" in repo.carried(main, merged)
    assert own_diff.digest_in(repo.path, main, merged) != own_diff.digest_in(repo.path, main, repo.reviewed)  # the second lock


def test_a_merge_of_something_not_on_main_stays_held(repo):
    main, _merged = repo.merge_main()
    repo.git("checkout", "--quiet", "-b", "side", repo.base)
    repo.edit("other.py", "x = 1", "x = 3")
    repo.commit("side")
    repo.git("checkout", "--quiet", "pr")
    repo.git("merge", "--quiet", "--no-ff", "-m", "merge side", "side", "-X", "ours")
    assert "which is not on main" in repo.carried(main, repo.git("rev-parse", "HEAD"))


def test_a_head_that_does_not_descend_from_the_review_stays_held(repo):
    repo.git("checkout", "--quiet", "-b", "rewritten", repo.base)
    repo.edit("app.py", "if x:\n    pass\n", "if x:\n    pass\n    delete_all()\n")
    rewritten = repo.commit("the same change, rebased")
    assert "does not descend from" in repo.carried(repo.base, rewritten)
    assert own_diff.carried_in(repo.path, repo.base, repo.reviewed, "0" * 40) != ""


def test_a_hand_made_merge_that_moves_the_prs_line_to_a_twin_place_stays_held(tmp_path):
    """Review B2 (7daaefea): two jobs with the same steps; a merge of main puts the PR's added line under the other job.
    The own-change digest drops positions and is equal; the merge's tree is not the mechanical merge: held."""
    steps = "    steps:\n      - uses: checkout\n      - run: setup\n      - run: make\n      - run: lint\n      - run: done\n"
    repo = Repo.__new__(Repo)
    repo.path = tmp_path
    repo.git("init", "--quiet", "-b", "main")
    (tmp_path / "ci.yml").write_text("jobs:\n  test:\n" + steps + "  deploy:\n" + steps)
    (tmp_path / "other.py").write_text("x = 1\n")
    repo.commit("base")
    repo.git("checkout", "--quiet", "-b", "pr")
    text = (tmp_path / "ci.yml").read_text()
    test_job = text.index("      - run: setup\n") + len("      - run: setup\n")  # the same 3 lines around it in both jobs
    (tmp_path / "ci.yml").write_text(text[:test_job] + "        continue-on-error: true\n" + text[test_job:])
    repo.reviewed = repo.commit("the PR's change")
    main, clean = repo.merge_main()
    assert repo.carried(main, clean) == ""  # the mechanical merge re-binds
    repo.git("reset", "--quiet", "--hard", repo.reviewed)
    repo.git("merge", "--quiet", "--no-ff", "--no-commit", "main")
    deploy = text.rindex("      - run: setup\n") + len("      - run: setup\n")
    (tmp_path / "ci.yml").write_text(text[:deploy] + "        continue-on-error: true\n" + text[deploy:])
    repo.git("add", "-A")
    repo.git("commit", "--quiet", "-m", "chore: merge origin/main")
    moved = repo.git("rev-parse", "HEAD")
    assert own_diff.digest_in(tmp_path, main, moved) == own_diff.digest_in(tmp_path, main, repo.reviewed)  # the hole
    assert "is a hand-made merge" in repo.carried(main, moved)


def test_a_merge_with_a_conflict_resolved_by_hand_stays_held(repo):
    repo.git("checkout", "--quiet", "main")
    repo.edit("app.py", "if x:\n    pass\n", "if x:\n    pass\n    main_line()\n")
    main = repo.commit("main touches the PR's spot")
    repo.git("checkout", "--quiet", "pr")
    with pytest.raises(subprocess.CalledProcessError):  # the identity is the test's own: no machine's git config decides
        repo.git("merge", "--quiet", "main")
    assert (repo.path / ".git" / "MERGE_HEAD").exists() and "<<<<<<<" in (repo.path / "app.py").read_text()
    (repo.path / "app.py").write_text((repo.path / "app.py").read_text().split("<<<<<<<")[0] + "if x:\n    pass\n    delete_all()\n    main_line()\n")
    repo.git("add", "-A")
    repo.git("commit", "--quiet", "-m", "chore: merge origin/main")
    assert "not a clean merge" in repo.carried(main, repo.git("rev-parse", "HEAD"))
