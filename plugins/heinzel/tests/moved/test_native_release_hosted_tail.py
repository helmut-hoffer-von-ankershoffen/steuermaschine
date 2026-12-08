"""L14 (release 0.9.59): past the handoff, Core's hosted release tail (release-tail.yml at the tag) owns PyPI, compose
and acceptance; the driver never dispatches them, it reads the tail's run and verdict and waits (0.9.59 got two PyPI
publishers for one version, the owner token's and github-actions[bot]'s)."""

import json

import pytest

NOT_FOUND = json.dumps({"message": "Not Found", "status": "404"})


@pytest.fixture
def rel(tool, home):
    return tool("hz-release")


class Tail:
    """GitHub as the hosted tail sees it: release-tail.yml at the tag, its run, the acceptance.json it writes."""

    def __init__(self, hosted=True, ticks=2, conclusion="success", marker=None):
        self.hosted, self.ticks, self.conclusion, self.calls = hosted, ticks, conclusion, []
        self.marker = {"schema": 1, "project": "heinzel", "version": "1.2.4", "accepted": True, "acceptance_run": 77} if marker is None else marker

    def gh(self, *a):
        self.calls.append(a)
        if a[0] == "api" and "/contents/.github/workflows/release-tail.yml?ref=v1.2.4" in a[1]:
            return (0, "file\n") if self.hosted else (1, NOT_FOUND)
        if a[:2] == ("release", "download"):
            return (0, json.dumps(self.marker)) if self.marker and self.ticks <= 0 else (1, "")
        if a[:2] == ("workflow", "run"):
            raise AssertionError(f"the driver dispatched {a[2]} although the hosted tail owns it")
        return 1, ""

    def ghj(self, *a, default=None):
        self.calls.append(a)
        if a[:2] == ("run", "list") and "release-tail.yml" in a:
            self.ticks -= 1
            status = "completed" if self.ticks <= 0 else "in_progress"
            return [{"databaseId": 46309776662, "status": status, "conclusion": self.conclusion if status == "completed" else None,
                     "createdAt": "2026-11-29T20:00:00Z", "displayTitle": "Release tail v1.2.4", "headSha": "a" * 40},
                    {"databaseId": 1, "status": "completed", "conclusion": "failure", "createdAt": "2026-11-29T21:00:00Z",
                     "displayTitle": "Release tail v1.2.3", "headSha": "b" * 40}]
        return default


def drive(rel, monkeypatch, tail: Tail):
    tagged = {"v": False}
    monkeypatch.setattr(rel.hzlib, "gh", tail.gh)
    monkeypatch.setattr(rel.hzlib, "ghj", tail.ghj)
    monkeypatch.setattr(rel.hzlib, "sleep", lambda s: None)
    monkeypatch.setattr(rel, "next_version", lambda request: ("1.2.4", "patch"))
    monkeypatch.setattr(rel, "rejection_guard", lambda v: None)
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: tagged["v"])
    monkeypatch.setattr(rel, "main_candidate_gate", lambda v: True)
    monkeypatch.setattr(rel, "release_pr", lambda tag: {"state": "MERGED", "number": 5})
    names = []

    def fake_step(name, done, act, timeout, check=None):
        names.append(name)
        if name == "tag":
            tagged["v"] = True
    monkeypatch.setattr(rel, "step", fake_step)

    def never(*a, **k):
        raise AssertionError("the driver ran a tail stage of its own")
    for name in ("compose_beside_pypi", "pypi_dispatch", "pypi_step", "compose_step", "acceptance_step", "publish_acceptance",
                 "promote_release", "dispatch"):
        monkeypatch.setattr(rel, name, never)
    rel.paths()[0].touch()
    return names


def test_the_driver_waits_for_the_hosted_tail_and_records_its_verdict(rel, home, monkeypatch):
    tail = Tail()
    drive(rel, monkeypatch, tail)
    assert rel.release_core("1.2.4", "", 1, False, candidate_gate=True) == 0
    receipt = json.loads(rel.tail_receipt("1.2.4").read_text())
    assert receipt["finished"] is True and receipt["accepted"] is True and receipt["hosted_tail"] is True
    assert receipt["hosted_tail_run"] == 46309776662 and receipt["acceptance_run"] == 77
    assert not any(call[:2] == ("workflow", "run") for call in tail.calls)
    assert not rel.paths()[0].exists(), "the release's own hold is removed as on the driver's own tail"


def test_a_not_accepted_verdict_of_the_hosted_tail_is_recorded(rel, home, monkeypatch):
    tail = Tail(conclusion="failure", marker={"project": "heinzel", "version": "1.2.4", "accepted": False, "acceptance_run": 78})
    drive(rel, monkeypatch, tail)
    assert rel.release_core("1.2.4", "", 1, False, candidate_gate=True) == 1
    receipt = json.loads(rel.tail_receipt("1.2.4").read_text())
    assert receipt["finished"] is True and receipt["accepted"] is False


def test_a_hosted_tail_that_failed_without_a_verdict_stops_and_dispatches_nothing(rel, home, monkeypatch):
    tail = Tail(conclusion="failure", marker={})
    drive(rel, monkeypatch, tail)
    with pytest.raises(rel.Stop, match="without a verdict.*dispatch Release tail again"):
        rel.release_core("1.2.4", "", 1, False, candidate_gate=True)
    assert "finished" not in json.loads(rel.tail_receipt("1.2.4").read_text())


def test_replacing_an_acceptance_run_is_refused_with_the_way_to_run_the_tail_again(rel, home, monkeypatch):
    """0.9.75: `sm release resume X --replace-acceptance-run RUN --replace-reason R` had no visible effect: with the hosted
    tail the driver has no acceptance run, so the option was dropped without a word."""
    tail = Tail(conclusion="failure", marker={})
    drive(rel, monkeypatch, tail)
    again = "gh workflow run release-tail.yml -R helmut-hoffer-von-ankershoffen/heinzel --ref main -f version=1.2.4, then sm release resume 1.2.4"
    with pytest.raises(rel.Stop) as stopped:
        rel.release_core("1.2.4", "", 1, False, candidate_gate=True, replace_run=47844955408, replace_reason="infra only")
    assert "--replace-acceptance-run 47844955408 does not apply to v1.2.4" in str(stopped.value) and again in str(stopped.value)
    assert "up to 3 runs per version" in str(stopped.value) and not any(call[:2] == ("workflow", "run") for call in tail.calls)
    with pytest.raises(rel.Stop) as stopped:  # the tail that ended without a verdict names the same command
        rel.release_core("1.2.4", "", 1, False, candidate_gate=True)
    assert "without a verdict" in str(stopped.value) and again in str(stopped.value)


def test_an_unreadable_answer_stops_before_any_dispatch(rel, home, monkeypatch):
    tail = Tail()
    drive(rel, monkeypatch, tail)
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (1, "HTTP 502: Bad Gateway"))
    with pytest.raises(rel.Stop, match="cannot tell whether Core's hosted release tail owns v1.2.4"):
        rel.release_core("1.2.4", "", 1, False, candidate_gate=True)


def test_a_core_without_the_hosted_tail_keeps_the_drivers_own_tail(rel, home, monkeypatch):
    tail = Tail(hosted=False)
    drive(rel, monkeypatch, tail)
    ran = []
    for name in ("compose_beside_pypi", "pypi_step", "compose_step"):
        monkeypatch.setattr(rel, name, lambda *a, name=name: ran.append(name))
    monkeypatch.setattr(rel, "acceptance_step", lambda *a: 7)
    monkeypatch.setattr(rel, "verdict", lambda run: (True, []))
    monkeypatch.setattr(rel, "publish_acceptance", lambda *a: ran.append("marker"))
    monkeypatch.setattr(rel, "promote_release", lambda v: ran.append("promote"))
    assert rel.release_core("1.2.4", "", 1, False, candidate_gate=True) == 0
    assert ran == ["compose_beside_pypi", "pypi_step", "compose_step", "marker", "promote"]
