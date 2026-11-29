"""e1jq: when the cohort grows after the train started (repair PRs joined), the release runs with the intro of the final
cohort; a hand-given intro always wins."""

from steuermaschine_heinzel.native.train_lib import train


def resume(tmp_path, monkeypatch, subjects, **state):
    monkeypatch.setattr(train, "STATE_DIR", tmp_path / "train")
    train.save_state({"phase": "release", "version": "0.9.28", "previous": "0.9.27", "intro": "Thin scrollbars; Clear button.",
                      "tip": "abc", "start": 1, "last_start": 1, "attempts": 0, "token": "t", **state})
    w = train.Fake(subjects=subjects)
    train.run_version(w, "0.9.28")
    return w, [c for c in w.calls if c[0] == "release"]


GROWN = ["fix(web): thin scrollbars (#566)", "docs: x", "feat(web): clear button (#561)",
         "fix(web): login retry (#570)", "fix(desktop): tray icon (#571)", "fix(web): toast spacing (#572)"]


def test_a_grown_cohort_recomputes_the_intro_before_the_release_runs(tmp_path, monkeypatch):
    w, calls = resume(tmp_path, monkeypatch, GROWN)
    fresh = train.intro_from([s for s in GROWN if not train.NOT_RELEASABLE.match(s)])
    assert fresh.endswith("and 1 more.") and calls and calls[0][2] == fresh
    assert any("intro" in n and "0.9.28" in n for n in w.notes)


def test_an_unchanged_cohort_keeps_the_intro(tmp_path, monkeypatch):
    subjects = ["fix(web): thin scrollbars (#566)", "docs: x", "feat(web): clear button (#561)"]
    _w, calls = resume(tmp_path, monkeypatch, subjects)
    assert calls[0][2] == "Thin scrollbars; Clear button."


def test_after_the_tag_the_intro_is_never_recomputed(tmp_path, monkeypatch):
    monkeypatch.setattr(train, "STATE_DIR", tmp_path / "train")
    train.save_state({"phase": "release", "version": "0.9.28", "previous": "0.9.27", "intro": "Old.", "tip": "abc", "start": 1,
                      "last_start": 1, "attempts": 0, "token": "t"})
    w = train.Fake(subjects=GROWN, tags={"v0.9.28"})
    train.run_version(w, "0.9.28")
    assert next(c for c in w.calls if c[0] == "release")[2] == "Old."


def test_a_hand_given_intro_is_kept(tmp_path, monkeypatch):
    _w, calls = resume(tmp_path, monkeypatch, GROWN, intro="What the owner wrote.", intro_given=True)
    assert calls[0][2] == "What the owner wrote."
