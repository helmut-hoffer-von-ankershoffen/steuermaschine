"""The help of this project names each concept by its glossary term (docs/naming.toml, the sm glossary): `sm self lint
--naming` passes on the tree, and a banned synonym planted in any help text fails it."""

from pathlib import Path

from coord_kit import app_runtime

from steuermaschine import PROG, naming, surface
from steuermaschine.app import command_tree
from steuermaschine.testing import invoke

GLOSSARY = Path(__file__).resolve().parents[3] / "docs" / "naming.toml"


def test_self_lint_naming_passes_on_the_tree(tmp_path):
    out = invoke(app_runtime(tmp_path), ["self", "lint", "--naming", str(GLOSSARY)])
    assert out.exit_code == 0, out.stdout
    assert "(naming too)" in out.stdout


def test_a_planted_banned_word_fails(tmp_path):
    root = command_tree(app_runtime(tmp_path))
    note = surface.find(root, "note")
    note.help += "\nFile a ticket when the alarm fires."
    found = naming.scan(naming.texts(root, PROG), naming.load(GLOSSARY), PROG)
    assert found == ["sm note: says 'ticket'; the glossary term is 'issue' (issue)",
                     "sm note: says 'alarm'; the glossary term is 'alert' (alert)"]


def test_an_unreadable_glossary_is_a_usage_error(tmp_path):
    bad = tmp_path / "naming.toml"
    bad.write_text('[[allow]]\npath = "x"\nterm = "nope"\nreason = "r"\nuntil = "u"\n')
    out = invoke(app_runtime(tmp_path), ["self", "lint", "--naming", str(bad)])
    assert out.exit_code == 2 and "cannot read the naming glossary" in out.stderr
