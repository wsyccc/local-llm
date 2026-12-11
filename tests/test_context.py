# -*- coding: utf-8 -*-
"""`local_llm.client.context` (pure: budget / token estimate / images / trimming / chunking) -- ported from the context part of the dev harness's `tests/test_localllm.py`
(new API: the window is fetched by the caller from server capabilities and passed in, ⛔ never hard-coded in the module). Expected values are always hand-written / hand-computed."""
from __future__ import annotations

import base64
import os
import struct
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

from local_llm.client import context as X  # noqa: E402
from local_llm.client import core as CL  # noqa: E402


def _png(w: int, h: int) -> bytes:
    """Hand-build a PNG header (signature + IHDR width/height), enough for `image_size` to read."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00"


# ══════════════════════ Budget ══════════════════════

def test_budgets_follow_the_window_the_caller_passes_in():
    """Hand-computed (output 1500, margin 1024, correction note 512):
    engine window 65536 -> hard cap 63012; packing window 32768 -> 30244; `run` round one subtracts another output + correction note -> 28232.
    engine set to 131072 -> hard cap 128548, packing unchanged; engine set to 16384 (smaller than the packing window) -> packing follows the engine, 13860.
    Goes red if: `pack_budget` uses the engine window (packs to 64K, first byte exceeds the caller's budget) / is not clamped within the engine window (packed input cannot be sent) /
    `run_input_budget` leaves no room for the correction round (observed: the correction round overflowed the window, 100 seconds wasted)."""
    assert X.input_budget(1500, window=65536) == 63012
    assert X.pack_budget(1500, pack_window=32768, window=65536) == 30244
    assert CL.run_input_budget(1500, window=32768) == 28232
    assert X.input_budget(1500, window=131072) == 128548
    assert X.pack_budget(1500, pack_window=32768, window=131072) == 30244
    assert X.input_budget(1500, window=16384) == 13860
    assert X.pack_budget(1500, pack_window=32768, window=16384) == 13860
    assert X.input_budget(70000, window=65536) < 0                    # the output cap alone does not fit


# ══════════════════════ Token estimate ══════════════════════

#: Counts measured with the real Qwen3.8 tokenizer on the host (2026-10-21, `AutoTokenizer.encode`) -- an independent source.
#: The Chinese sample is intentional: it calibrates the CJK per-character estimate.
REAL_COUNTS = [
    ("你好世界,这是一个测试。" * 10, 60),
    ("hello world this is a test of the tokenizer. " * 10, 101),
    ("2026-10-21T12:55:29Z [pod-watcher] p1 tick ok sha=3acbd37e" * 10, 370),
    ('{"a": 1, "b": [1,2,3]}' * 10, 160),
]


@pytest.mark.parametrize("text,real", REAL_COUNTS)
def test_estimate_never_undercounts_real_tokens(text, real):
    """Goes red if: switched to a "bytes / 4" estimate (the log line: 580 bytes / 4 = 145 < real 370) / digits not counted one by one."""
    est = X.estimate_tokens(text)
    assert real <= est <= 2 * real, (est, real)


def test_estimate_counts_by_character_class():
    """Hand-computed: every 3 consecutive letters count 1 (rounded up), digits one each, CJK / fullwidth one per char, punctuation one each, newline one each, other whitespace 0."""
    assert X.estimate_tokens("") == 0
    assert X.estimate_tokens("abc") == 1 and X.estimate_tokens("abcd") == 2
    assert X.estimate_tokens("123") == 3
    assert X.estimate_tokens("a b") == 2
    assert X.estimate_tokens("\n\n") == 2
    assert X.estimate_tokens("你好,") == 3                            # CJK on purpose; the fullwidth comma is in the fullwidth range
    assert X.estimate_tokens("x=1;") == 4


# ══════════════════════ Images ══════════════════════

def test_image_tokens_follow_the_qwen_vl_resize():
    """Hand-computed: a 994x1464 screenshot -> aligned to 32 -> 992x1472 -> 31x46 = 1426 + 2 = 1428 (observed: this image + a short note, engine reported prompt_tokens 1541).
    Huge 8000x8000 -> clamped to 16777216 pixels = 4096x4096 -> 128x128 + 2 = 16386; tiny 10x10 -> scaled up to at least 65536 pixels = 256x256 -> 66."""
    assert X.smart_resize(1464, 994) == (1472, 992)
    assert X.image_tokens(1464, 994) == 1428
    assert X.image_tokens(8000, 8000) == 16386
    assert X.image_tokens(10, 10) == 66
    with pytest.raises(ValueError):
        X.smart_resize(0, 10)


def test_image_size_reads_png_gif_webp_and_jpeg_headers():
    assert X.image_size(_png(238, 182)) == (182, 238)
    assert X.image_size(b"GIF89a" + struct.pack("<HH", 300, 200)) == (200, 300)
    vp8x = (b"RIFF" + b"\x00" * 4 + b"WEBP" + b"VP8X" + b"\x00" * 8
            + (640 - 1).to_bytes(3, "little") + (480 - 1).to_bytes(3, "little"))
    assert X.image_size(vp8x) == (480, 640)
    sof = b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 4) + b"JF" + b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 600, 800)
    assert X.image_size(sof + b"\x00" * 16) == (600, 800)
    assert X.image_size(b"not an image") is None and X.image_size(b"") is None


def test_message_tokens_count_template_text_and_images():
    """Hand-computed: message template 8 each; "look" 2; a 238x182 PNG -> aligned 192x224 = 43008 pixels < 65536 -> scale up:
    beta = sqrt(65536 / 43316) ~= 1.2300, height ceil(182*beta/32) = ceil(6.996) = 7, width ceil(238*beta/32) = ceil(9.148) = 10 -> 70 + 2 = 72 => 8 + 2 + 72 = 82.
    External-link image size cannot be read -> counted at the cap 16386 with a note => 8 + 2 + 16386 = 16396."""
    url = "data:image/png;base64," + base64.b64encode(_png(238, 182)).decode("ascii")
    msgs = [{"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": url}}]}]
    assert X.message_tokens(msgs) == (82, [])
    ext = [{"role": "user", "content": [{"type": "text", "text": "look"},
                                        {"type": "image_url", "image_url": {"url": "https://example.invalid/a.png"}}]}]
    total, probs = X.message_tokens(ext)
    assert total == 16396 and len(probs) == 1 and "16386" in probs[0]
    assert X.message_tokens([{"role": "user", "content": "hello"}, {"role": "assistant", "content": None}]) == (18, [])


# ══════════════════════ Trimming / chunking ══════════════════════

def test_fit_head_tail_keeps_both_ends_and_says_what_was_cut():
    lines = ["line %04d tick ok\n" % i for i in range(1000)]
    text = "".join(lines)
    out, dropped = X.fit_head_tail(text, 2000)
    assert X.estimate_tokens(out) <= 2000
    assert out.startswith(lines[0]) and out.endswith(lines[-1])
    assert dropped > 0 and ("%d lines" % dropped) in out
    assert out.count("tick ok") == 1000 - dropped
    same, d0 = X.fit_head_tail("short", 100)
    assert same == "short" and d0 == 0


def test_chunk_lines_respects_the_cap_and_loses_nothing():
    text = "".join("line %03d ok\n" % i for i in range(300))
    parts = X.chunk_lines(text, 200)
    assert len(parts) > 1 and all(X.estimate_tokens(p) <= 200 for p in parts)
    assert "".join(parts) == text
    ov = X.chunk_lines(text, 200, overlap_lines=2)
    assert ov[1].splitlines()[:2] == ov[0].splitlines()[-2:]
    long_line = "数" * 25 + "\n"                                      # CJK on purpose: a 26-token line (1 per char), cap 10 -> hard-split by characters
    hard = X.chunk_lines(long_line, 10)
    assert "".join(hard) == long_line and all(X.estimate_tokens(p) <= 10 for p in hard)
    with pytest.raises(ValueError):
        X.chunk_lines("x", 0)
