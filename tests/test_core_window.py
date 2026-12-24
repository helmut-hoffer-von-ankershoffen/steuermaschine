"""Where a validation run may start: the rule against a PR head's own commit."""

from steuermaschine.window import sha_uses, throwaway_branch

A, B = "a" * 40, "b" * 40


def test_sha_uses_names_every_other_use_of_a_commit():
    assert sha_uses(A, "validation/x-aaaaaaaa", [], ["validation/x-aaaaaaaa"]) == []
    reasons = sha_uses(A, "fix/x", [(7, A), (8, B)], ["fix/x", "other"])
    assert reasons == ["it is the head of open PR #7", "it is the tip of the non-validation branch fix/x", "it is the tip of the non-validation branch other"]
    assert throwaway_branch("fix/e2e details", A) == "validation/fix-e2e-details-aaaaaaaa"
    assert throwaway_branch("validation/x", A) == "validation/x-aaaaaaaa"
