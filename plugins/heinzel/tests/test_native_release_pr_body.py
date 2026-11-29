"""The release PR body is shortened when the notes are over GitHub's 65536-character limit (L5, bead g66wj)."""

from steuermaschine_heinzel.native.release_lib import pr_body

REPO = "owner/core"
TAG = "v1.2.3"


def notes(entries: int, width: int = 400) -> str:
    rows = "".join(f"- entry {i} {'y' * width}\n  - nested detail\n" for i in range(entries))
    return f"Version 1.2.3 brings things.\n\nSecond intro paragraph.\n\n### ✨ Features\n\n{rows}\n### 🐛 Bug fixes\n\n- a fix\n* another\n\n### 🧹 Maintenance\n"


def test_notes_within_the_limit_are_the_body_unchanged():
    text = notes(3)
    assert pr_body.release_pr_body(text, REPO, TAG) == text


def test_notes_over_the_limit_become_intro_counts_and_the_changelog_link():
    text = notes(300)
    assert len(text) > pr_body.LIMIT
    body = pr_body.release_pr_body(text, REPO, TAG)
    assert body == (
        "Version 1.2.3 brings things.\n\nSecond intro paragraph.\n\n"
        "### ✨ Features (300)\n### 🐛 Bug fixes (2)\n### 🧹 Maintenance (0)\n\n"
        "The full release notes, every change by section, are in "
        "[CHANGELOG.md](https://github.com/owner/core/blob/release/v1.2.3/CHANGELOG.md) on this branch; "
        "they are too long for a pull request body and become the GitHub release notes.\n"
    )


def test_the_summary_stays_under_the_limit_even_with_a_huge_intro():
    text = "word " * 20000 + "\n### Features\n- x\n"
    body = pr_body.release_pr_body(text, REPO, TAG)
    assert len(body) < pr_body.LIMIT - pr_body.MARGIN and body.endswith("release notes.\n") and "### Features (1)" in body


def test_a_body_at_the_margin_is_kept_and_one_over_is_summarised():
    keep = "a" * (pr_body.LIMIT - pr_body.MARGIN)
    assert pr_body.release_pr_body(keep, REPO, TAG) == keep
    assert pr_body.release_pr_body(keep + "a", REPO, TAG) != keep + "a"
