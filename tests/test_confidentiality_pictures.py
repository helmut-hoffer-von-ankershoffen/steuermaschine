"""Of a picture the confidentiality check reads its texts, not its compressed pixels, where chance letters match a short name.

The helpers and the cases are Core's, word for word.
"""

import importlib.util
import struct
import zlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_confidentiality.py"
spec = importlib.util.spec_from_file_location("confidentiality_pictures_fixture", SCRIPT)
confidentiality = importlib.util.module_from_spec(spec)
spec.loader.exec_module(confidentiality)


@pytest.fixture(autouse=True)
def fictional_term(monkeypatch):
    monkeypatch.setenv("CONFIDENTIAL_TERMS", "Acme")


def chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(pixels: bytes, *, before: bytes = b"", after: bytes = b"") -> bytes:
    head = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    return b"\x89PNG\r\n\x1a\n" + head + before + chunk(b"IDAT", pixels) + chunk(b"IEND", b"") + after


def stored(raw: bytes) -> bytes:
    """A zlib stream that keeps its bytes as they are, so a word stands in the packed pixels as if by chance."""
    return zlib.compress(raw, 0)


WORD = b"\x00acme\x01"


@pytest.mark.parametrize(
    ("content", "is_found"),
    [
        (png(stored(WORD)), False),
        (png(stored(WORD * 400_000)), False),  # more than one step of unpacking
        (png(stored(b"\x00"), before=chunk(b"tEXt", b"Comment\x00[Acme]")), True),
        (png(stored(b"\x00"), before=chunk(b"zTXt", b"Comment\x00\x00" + zlib.compress(b"[Acme]" * 9))), True),
        (png(stored(b"\x00"), before=chunk(b"iTXt", b"T\x00\x01\x00en\x00\x00" + zlib.compress(b"[Acme]"))), True),
        (png(stored(b"\x00"), before=chunk(b"acme", b"")), True),
        (png(stored(b"\x00"), after=b"[Acme]"), True),
        (png(stored(b"\x00") + WORD), True),  # something behind the pixels
        (png(WORD), True),  # no pixels at all
        (png(stored(WORD))[:-20], True),  # cut off
        (b"\x00\x01" + WORD, True),  # another binary file
    ],
)
def test_of_a_picture_only_what_can_be_read_is_checked(tmp_path, content, is_found):
    picture = tmp_path / "picture.png"
    picture.write_bytes(content)
    assert confidentiality.main([str(picture)]) == int(is_found)
