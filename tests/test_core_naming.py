"""The naming check (naming.py): banned synonyms in help texts, the scope of a term, allow rows and the ratchet."""

from pathlib import Path

import pytest
import typer

from steuermaschine import naming
from steuermaschine.helpdoc import H

GLOSSARY = """
[[term]]
concept = "alert"
canonical = "alert"
banned = ['\\balarms?\\b']

[[term]]
concept = "change"
canonical = "change"
banned = ['\\bpackets?\\b']
scope = "visible"

[[term]]
concept = "production host"
canonical = "production host"
banned = ['\\bthe Mini\\b']
case = true
"""


def tree():
    app = typer.Typer()

    @app.command("watch", help=H("Watch for an alarm.", "Use when testing.", "nothing (read-only).", "sm watch", "sm next"))
    def watch(key: str = typer.Option("", "--key", help="The packet to watch.")) -> None: ...

    @app.command("plumbing", hidden=True, help=H("Build the packet.", "Use when testing.", "nothing (read-only).", "sm plumbing", "sm next"))
    def plumbing() -> None: ...

    @app.command("old", hidden=True, help="Renamed: sm watch (was: sm old). An alarm.")
    def old() -> None: ...

    @app.command("host", help=H("What runs on the mini host.", "Use when testing.", "nothing (read-only).", "sm host", "sm next"))
    def host() -> None: ...

    return typer.main.get_command(app)


def load(tmp_path: Path, extra: str = "") -> naming.Glossary:
    path = tmp_path / "naming.toml"
    path.write_text(GLOSSARY + extra)
    return naming.load(path)


def test_a_banned_word_in_help_or_an_option_is_a_finding_and_scope_and_stubs_are_kept(tmp_path):
    rows = naming.texts(tree(), "sm")
    assert {r[0] for r in rows} == {"", "watch", "plumbing", "host"}  # the Renamed stub is skipped
    found = naming.scan(rows, load(tmp_path))
    assert found == ["sm watch: says 'alarm'; the glossary term is 'alert' (alert)",
                     "sm watch: says 'packet'; the glossary term is 'change' (change)"]  # hidden plumbing may say packet; `mini` is case-sensitive


def test_an_allow_row_exempts_its_paths_and_fails_once_it_matches_nothing(tmp_path):
    rows = naming.texts(tree(), "sm")
    allow = '\n[[allow]]\npath = "wat*"\nterm = "alert"\nreason = "the group itself"\nuntil = "C1"\n'
    allow += '[[allow]]\npath = "watch"\nterm = "change"\nreason = "an option"\nuntil = "keep"\n'
    assert naming.scan(rows, load(tmp_path, allow)) == []
    stale = allow + '[[allow]]\npath = "host"\nterm = "alert"\nreason = "gone"\nuntil = "C9"\n'
    assert naming.scan(rows, load(tmp_path, stale)) == ["naming allow row 'host' / alert (C9) matches nothing any more: delete it"]


@pytest.mark.parametrize("bad", [
    '\n[[allow]]\npath = "x"\nterm = "nope"\nreason = "r"\nuntil = "u"\n',
    '\n[[allow]]\npath = "x"\nterm = "alert"\nreason = ""\nuntil = "u"\n',
    '\n[[term]]\nconcept = "x"\ncanonical = "x"\nbanned = []\n',
    '\n[[term]]\nconcept = "x"\ncanonical = "x"\nbanned = ["y"]\nscope = "some"\n',
])
def test_a_bad_row_is_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        load(tmp_path, bad)


def test_the_repository_glossary_loads():
    glossary = naming.load(Path(__file__).resolve().parents[1] / "docs" / "naming.toml")
    assert glossary.terms and all(a.until for a in glossary.allow)
