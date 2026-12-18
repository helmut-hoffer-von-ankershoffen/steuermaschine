"""The retired-tool rule of the guard floor, as a table of allowed and blocked command lines (bead n73mp).

Allowed: a temp directory whose name starts with the old prefix in a script body, a quoted program with semicolons, a cd,
a grep. Blocked: every way of running a retired tool by hand. The names come from the table `sm tools map` prints."""

import pytest

from steuermaschine_heinzel import guard_floor, toolmap

P = "hz" + "-"  # the old prefix, spelled apart
TMP = f"/private/tmp/{P}rev-1337"
TOOL = P + "queue"
OLD_DIR = "heinzel-management" + "/tools"
BLOCKED = guard_floor.OLD_TOOL_BLOCKED

ALLOWED = [
    # the real false positives: a temp directory whose name starts with the old prefix
    f"python3 - <<'EOF'\nimport sys\nsys.path.insert(0, '{TMP}')\nprint(1)\nEOF",
    f"python3 - <<EOF\nimport sys; sys.path.insert(0, '{TMP}')\nEOF",
    f"python3 <<-'EOF'\n\tsys.path.insert(0, '{TMP}')\n\tEOF\nls",
    "awk 'BEGIN { x = 1; print x } END { print 2 }' file",
    f"cd {TMP}",
    f"cd {TMP} && ls",
    f"cd {TMP}/sub && git status",
    f"grep -rn foo {TMP}",
    f"grep -n tick {TMP}/x",
    f"ls {TMP}",
    f"mkdir -p {TMP}",
    f"python3 script.py {TMP}",
    f"PYTHONPATH={TMP} python3 -c 'import x'",
    f"git -C {TMP} log",
    f"uv run pytest {TMP}",
    f"python3 {TMP}/check.py",
    f"{P}rev-1337",
    f"./{P}rev-1337/run.sh",
    # a word that starts with the prefix but is not a retired tool, also in quoted text
    f"git commit -m 'install with {P}install; then run'",
    f"echo '{P}install' | cat",
    f"awk '{{ a = 1; print $1 ; {P}install }}' file",
    f"cat > /tmp/x.py <<'EOF'\n{P}install run\nEOF",
    # other things the rule always allowed
    f"cat {TOOL}",
    "sm tools where " + TOOL,
]

BLOCKED_CASES = [
    TOOL + " run",
    f"./{TOOL} run",
    f"~/.local/bin/{TOOL} status",
    f"/Users/x/Code/{OLD_DIR}/{TOOL} run",
    f"python3 ~/Code/{OLD_DIR}/hz_digest.py",
    f"python3 /x/{P}preflight-head 3",
    f"FOO=1 {TOOL} list",
    f"env FOO=1 {TOOL} list",
    f"sudo {TOOL} run",
    f"timeout 60 {TOOL} run",
    f"nohup {TOOL} run >/dev/null &",
    f"xargs {TOOL} < list",
    f"sh -c '{TOOL} run'",
    f"bash -c \"cd x; {TOOL} run\"",
    f"eval {TOOL} run",
    f"sm gate run -- {TOOL} run",
    f"cd x && {TOOL} run",
    f"cd x; {TOOL} run",
    f"true | {TOOL} run",
    f"echo hi\n{TOOL} run",
    f"(cd x && {TOOL} run)",
    f"echo \"$({TOOL} run)\"",
    f"echo $({TOOL} run)",
    f"echo `{TOOL} run`",
    f"bash <<'EOF'\n{TOOL} run\nEOF",
    f"sh <<EOF\ncd x\n{TOOL} run\nEOF",
    f"cat <<EOF\n$({TOOL} run)\nEOF",
    f"python3 - <<'EOF'\nx = 1\nEOF\n{TOOL} run",
    f"awk 'BEGIN {{ x = 1 }}' f; {TOOL} run",
    f"echo 'unclosed ; {TOOL} run",
    f"echo 'a; {TOOL} b | c'",  # a real retired name inside quoted text stays refused: the guard splits everywhere (fails closed)
    f"awk '{{ a = 1; {TOOL} }}' file",
    "python3 ~/Code/x/hz_unlisted_module.py",  # a module file of the old tools directory that is not a row of the table
    f"cd {TMP} && {TOOL} run",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_a_command_that_only_mentions_an_old_prefix_or_name_is_allowed(command):
    assert guard_floor.old_tool_refusal(command) is None, command


@pytest.mark.parametrize("command", BLOCKED_CASES)
def test_every_way_of_running_a_retired_tool_by_hand_is_refused(command):
    assert guard_floor.old_tool_refusal(command) == BLOCKED, command


def test_the_retired_names_are_the_rows_of_the_tool_table():
    table = {row.tool for row in toolmap.ROWS if row.tool.startswith(P)}
    assert table and guard_floor.retired_names() == table


def test_the_fallback_without_the_table_is_the_broad_prefix(monkeypatch):
    monkeypatch.setattr(guard_floor, "retired_names", lambda: None)
    assert guard_floor.old_tool_refusal(f"cd x && {P}whatever") == BLOCKED
    assert guard_floor.old_tool_refusal(f"python3 /x/{P}rev-1337") == BLOCKED
