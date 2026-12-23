"""A job's log is read in one way everywhere: gh 2.107 gives nothing for a log with colour codes unless it is told to."""

import ast
import re
from pathlib import Path

import pytest

from steuermaschine.github import logs

REPO = Path(__file__).parents[1]
SOURCES = [*(REPO / "src").rglob("*.py"), *(REPO / "plugins/heinzel/src").rglob("*.py")]
PATH = re.compile(r"actions/jobs/[^/]+/logs$")
ALLOWED = {"src/steuermaschine/github/logs.py": "the one place", "plugins/heinzel/src/steuermaschine_heinzel/native/kept.py": "a pattern that recognises such a call"}
FLAG = {"src/steuermaschine/github/logs.py": "the one place", "plugins/heinzel/src/steuermaschine_heinzel/native/kept.py": "recognises such a call",
        "plugins/heinzel/src/steuermaschine_heinzel/native/queue_lib/main_checkpoint_reader.py": "a program that runs beside Core's own code and imports nothing of sm"}


def written(node):
    """The text of a string or an f-string, `{}` for each value put into it."""
    if isinstance(node, ast.JoinedStr):
        return "".join(str(part.value) if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def own_readers(source):
    """The lines that spell a job log's path themselves, or put `job_log_path` into a gh call of their own."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if PATH.search(written(node)):
            found.append(node.lineno)
        if isinstance(node, ast.List | ast.Tuple | ast.Call):
            words = node.args if isinstance(node, ast.Call) else node.elts
            if any(written(word) == "api" for word in words) and "job_log_path" in ast.dump(node):
                found.append(node.lineno)
    return sorted(set(found))


def test_nobody_spells_the_path_or_the_flag_but_the_one_reader():
    names = {str(path.relative_to(REPO)): path.read_text(encoding="utf-8") for path in SOURCES}
    assert len(names) > 300
    assert {name: lines for name, text in names.items() if name not in ALLOWED and (lines := own_readers(text))} == {}, "use steuermaschine.github.logs.job_log(repo, job)"
    assert [name for name, text in names.items() if "--allow-escape-sequences" in text and name not in FLAG] == []


@pytest.mark.parametrize("line", [
    'done = wire.run(["gh", "api", f"repos/{hzlib.CORE}/actions/jobs/{job_id}/logs"], capture_output=True, check=False, timeout=60)',  # candidate_policy.py of 0.67.0
    'code, log = hzlib.gh("api", f"repos/{repo}/actions/jobs/{job}/logs")', 'read(f"actions/jobs/{job_id}/logs", MAX)', 'run(["gh", "api", f"repos/{r}/{logs.job_log_path(j)}"])',
    'URL = "repos/o/r/actions/jobs/" + str(job) + "/logs"\nPATH = "actions/jobs/7/logs"'])
def test_the_search_finds_a_reader_of_its_own(line):
    assert own_readers(line)


def test_the_words_ask_for_the_colour_codes_of_a_log_and_of_nothing_else():
    assert logs.job_log("o/r", 7) == ["api", "--allow-escape-sequences", "repos/o/r/actions/jobs/7/logs"]
    assert logs.api_words("repos/o/r/actions/artifacts/7/zip") == ["api", "repos/o/r/actions/artifacts/7/zip"]
