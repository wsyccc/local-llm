# -*- coding: utf-8 -*-
"""Small measurement helpers (`serve/probe.py`): the vision-probe PNG really decodes back to its digits, vision verdicts, memory / swap output parsing. Expected values are hand-written."""
from __future__ import annotations

import os
import sys
import zlib

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from local_llm.serve import probe as P  # noqa: E402


def _decode_gray_png(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, w = 8, b"", 0
    while pos < len(data):
        n = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w = int.from_bytes(body[:4], "big")
        if kind == b"IDAT":
            idat += body
        pos += 12 + n
    raw = zlib.decompress(idat)
    return [raw[i * (w + 1) + 1:(i + 1) * (w + 1)] for i in range(len(raw) // (w + 1))]


def test_digits_png_really_draws_the_glyph():
    """Name the Break: wrong dot-matrix table / rows and columns swapped -> the ink dots of the "1" column come out wrong."""
    rows = _decode_gray_png(P.digits_png("1", scale=1, margin=0))
    ink = ["".join("1" if px == 0 else "0" for px in row) for row in rows]
    assert ink == ["00100", "01100", "00100", "00100", "00100", "00100", "01110"]


def test_digits_png_refuses_non_digits():
    for bad in ("", "12a", "-1"):
        with pytest.raises(ValueError):
            P.digits_png(bad)


def test_vision_verdict_needs_the_exact_digits():
    assert P.vision_verdict("975783", "图里是 975 783") == "sees"     # Chinese model answer on purpose: the verdict must find digits inside any text
    assert P.vision_verdict("975783", "NO_IMAGE") == "blind"
    assert P.vision_verdict("327388", "32788") == "partial"          # measured on friday: a run of repeated digits is read one short
    assert P.vision_verdict("770788", "779788") == "partial"         # measured on friday: one digit misread
    assert P.vision_verdict("770788", "123456") == "blind"
    assert P.vision_verdict("770788", "NO_IMAGE 0") == "blind"


def test_vision_body_is_a_streaming_image_url_request():
    body = P.vision_body("42", model="/h/m")
    assert body["model"] == "/h/m" and body["stream"] is True
    parts = body["messages"][0]["content"]
    assert parts[1]["type"] == "image_url" and parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_parse_footprint_and_swapouts():
    fp = P.parse_footprint("Auxiliary data:\n    phys_footprint: 32801320 B\n    phys_footprint_peak: 33554984 B\n")
    assert fp == {"phys_footprint": 32801320, "phys_footprint_peak": 33554984}
    assert P.parse_footprint("") == {"phys_footprint": None, "phys_footprint_peak": None}
    assert P.parse_swapouts("Swapins:   108.\nSwapouts:                                        108.\n") == 108
    assert P.parse_swapouts("") is None



def test_descendants_walks_the_whole_tree_from_ps_output():
    """Strata: pm2 tracks the service process; the model lives in its child process strata-inkling. Name the Break: looking only at direct children / counting itself / being thrown off
    by ps's header or blank lines -> the measured peak misses an engine -> red."""
    ps = "  PID  PPID\n 100     1\n 200   100\n 201   100\n 300   200\n 400     1\n\n junk line\n"
    assert P.descendants(ps, 100) == [200, 201, 300]
    assert P.descendants(ps, 300) == [] and P.descendants("", 100) == []
