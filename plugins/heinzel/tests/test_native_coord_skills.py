"""`sm doc skills check` and the core's skillgen: the role skills against the command tree. The assertions of the former
skills tests that still apply (front matter, description, line limit) moved here."""

import json

from coord_kit import app_runtime

from steuermaschine import PROG, helpdoc, skillgen
from steuermaschine.app import command_tree
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import skills as mod

GOOD = """---
name: coordinate
description: Run the loop. Use when a tick starts or before an agent is messaged.
---
At every tick run bare `sm`, then `sm note "what happened"` and `sm alarm list`.

```
sm work sweep --all --propose-close
sm --format json alarm list
```
"""


def skills_of(tmp_path, text=GOOD, name="coordinate"):
    root = tmp_path / "skills"
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text(text)
    return root


def run(tmp_path, *args, **over):
    return invoke(app_runtime(tmp_path, skills_dir=str(tmp_path / "skills"), **over), ["doc", "skills", *args])


def test_check_passes_when_every_other_command_is_exempt(tmp_path):
    skills_of(tmp_path)
    tree = helpdoc.tree(command_tree(app_runtime(tmp_path)), PROG)  # every first word: other areas add commands at any time
    exempt = sorted({row["path"].split()[1] for row in tree if len(row["path"].split()) > 1})
    done = run(tmp_path, "check", skills_unlisted_ok=exempt)
    assert done.exit_code == 0 and done.stdout == "OK\n"


def test_check_lists_every_kind_of_drift(tmp_path):
    bad = GOOD.replace("name: coordinate", "name: other").replace("Use when a tick starts or before an agent is messaged.", "x" * 1030)
    bad += "Type `sm work fly 12`, `sm nope`, `sm doc`, and never `hz-queue add` or `hz-builder`.\n" + "line\n" * 150
    root = skills_of(tmp_path, bad)
    (root / "plain").mkdir()
    (root / "plain" / "SKILL.md").write_text("no front matter\n")
    (root / "empty").mkdir()  # no SKILL.md: not a skill
    doc = mod.SkillCheck.model_validate(json.loads(invoke(app_runtime(tmp_path, skills_dir=str(root)), ["--format", "json", "doc", "skills", "check"]).stdout))
    text = "\n".join(doc.problems)
    for want in ("coordinate: frontmatter name 'other' != directory", "coordinate: description missing or over 1024 chars",
                 "coordinate: description must say when to use it", "coordinate: SKILL.md over 150 lines", "coordinate: names `sm work fly`, which is no command",
                 "coordinate: names `sm nope`, which is no command", "coordinate/SKILL.md: names the old tool hz-queue (now: sm queue list)", "plain: no frontmatter",
                 "no skill names `sm why`"):
        assert want in text, want
    assert "hz-builder" not in text and "no skill names `sm self lint`" not in text and "no skill names `sm note`" not in text
    assert doc.exit_code == 1 and doc.render()[-1].endswith("problem(s)")


def test_the_skills_directory_defaults_to_the_tracker_repository_and_must_exist(tmp_path):
    done = invoke(app_runtime(tmp_path), ["doc", "skills", "check"])
    assert done.exit_code == 2 and f"{tmp_path}/skills does not exist" in done.stderr
    skills_of(tmp_path)
    assert "no skill names" in invoke(app_runtime(tmp_path), ["doc", "skills", "check"]).stdout


def test_mentions_are_read_from_code_only_and_resolve_to_the_longest_path():
    text = "Prose about sm queue add is ignored. `sm queue add 12 --bead x`; `cd x && sm go`; bare `sm`; `smx go`; `sm-tool`.\n```\n(sm queue list)\n```\n"
    assert skillgen.mentions(text, "sm") == [["queue", "add"], ["go"], [], ["queue", "list"]]
    rows = {"": {}, "queue": {"group": True}, "queue add": {}, "go": {}}
    assert skillgen.resolve(["queue", "add", "now"], rows, {"queue"}) == ("queue add", "")
    assert skillgen.resolve(["queue", "fly"], rows, {"queue"}) == ("queue", "fly") and skillgen.resolve(["nope"], rows, {"queue"}) == ("", "nope")
    assert skillgen.resolve([], rows, {"queue"}) == ("", "") and skillgen.resolve(["go", "fast"], rows, {"queue"}) == ("go", "")
