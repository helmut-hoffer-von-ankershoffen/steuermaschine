"""moebg: `sm self doc-lint PATH...`: the handover documents' lint, in sm (size cap, unknown `sm` commands, skill size)."""


from steuermaschine import doclint

PATHS = {("go",), ("self",), ("self", "tree"), ("self", "lint"), ("head",), ("head", "ship"), ("note",)}


def test_a_known_command_passes_and_an_unknown_one_is_named_with_its_line(tmp_path):
    doc = tmp_path / "CLAUDE.md"
    doc.write_text("Run `sm self tree` and `sm head ship WT`.\nThen `sm self nope` and `sm nothing`.\nPlain sm self nope is prose.\n")
    assert doclint.lint(doc, PATHS) == [f"{doc}:2: `sm self` has no subcommand `nope`", f"{doc}:2: unknown command `sm nothing`"]


def test_quoted_arguments_and_leaf_arguments_are_not_commands(tmp_path):
    doc = tmp_path / "x.md"
    doc.write_text('`sm note "sm nothing here"` and `sm head ship wt-name`\n')
    assert doclint.lint(doc, PATHS) == []


def test_agents_md_over_the_cap_fails(tmp_path):
    doc = tmp_path / "AGENTS.md"
    doc.write_text("x" * (doclint.MAX_BYTES + 1))
    assert doclint.lint(doc, PATHS) == [f"{doc}: {doclint.MAX_BYTES + 1} bytes; the limit is {doclint.MAX_BYTES} (move old checkpoints to an archive)"]
    doc.write_text("x" * doclint.MAX_BYTES)
    assert doclint.lint(doc, PATHS) == []


def skill(hand: int, generated: int = 30) -> str:
    front = "---\nname: x\ndescription: y\n---\n"
    block = "\n".join([doclint.START, *(f"- `sm self tree` {n}" for n in range(generated)), doclint.END])
    return front + "\n".join(f"line {n}" for n in range(hand)) + "\n" + block + "\n"


def test_a_skill_has_at_most_40_hand_written_lines_and_the_generated_block_is_not_counted(tmp_path):
    path = tmp_path / "skills" / "hz-x" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(skill(40))
    assert doclint.lint(path, PATHS) == []
    path.write_text(skill(41))
    assert doclint.lint(path, PATHS) == [f"{path}: 41 hand-written lines; a skill has at most 40 (put the command list between the generated markers)"]


def test_a_broken_generated_block_fails(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text(f"{doclint.START}\n- a\n")
    assert doclint.lint(path, PATHS) == [f"{path}: the generated block has no end marker ({doclint.END})"]


def test_the_command_runs_on_files_and_exits_1_on_a_finding(tmp_path):
    from test_core_cli import rt

    from steuermaschine.testing import invoke

    good, bad = tmp_path / "good.md", tmp_path / "bad.md"
    good.write_text("`sm self tree`\n")
    bad.write_text("`sm nothing`\n")
    assert invoke(rt(), ["self", "doc-lint", str(good)]).exit_code == 0
    out = invoke(rt(), ["self", "doc-lint", str(good), str(bad)])
    assert out.exit_code == 1 and f"{bad}:1: unknown command `sm nothing`" in out.stdout
    assert invoke(rt(), ["self", "doc-lint", str(tmp_path / "missing.md")]).exit_code == 2
