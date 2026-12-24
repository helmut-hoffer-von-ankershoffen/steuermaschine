"""The reviewed repository identities (`admission_lib/identity.py`)."""

import pytest

from steuermaschine_heinzel.native.admission_lib import identity


def test_the_repository_identity_is_the_reviewed_constant():
    assert identity.CORE == "helmut-hoffer-von-ankershoffen/heinzel"
    assert identity.SHORT == {"": identity.CORE, "core": identity.CORE, "plugins": identity.CORE + "-plugins",
                              "acme": identity.CORE + "-acme", "sf": identity.CORE + "-sf"}
    assert identity.split_key("393") == (identity.CORE, "393", "393") and identity.split_key("#393")[1] == "393"
    assert identity.split_key("plugins #38") == (identity.PLUGINS, "38", "plugins #38") and identity.split_key(["plugins", "38"])[2] == "plugins #38"
    for bad in ("x 1", "abc", "plugins x"):
        with pytest.raises(ValueError):
            identity.split_key(bad)
