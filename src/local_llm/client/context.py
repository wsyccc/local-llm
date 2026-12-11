# -*- coding: utf-8 -*-
"""local_llm.client.context -- context budget / token estimation / trimming / chunking (pure functions, zero IO).

Principle: every call is **stateless** -- no ever-growing conversation is kept on the model side; each request has a hard cap; a task's material is trimmed first, feeding only
the minimum needed for that task.

## Budget (`input_budget`)
    context window (`model.context_window` from the server's `/v1/capabilities`, ⛔ never hard-coded by callers)
      - this call's output cap (the caller's `max_tokens`)
      - `SAFETY_TOKENS` (margin for chat template / role markers + estimation error)
    = the most **input** tokens this request may have (images included). Over it -> the client does not send (`context_overflow`); the caller chunks first.
Do not pack material up to the engine window: the fuller it is, the longer prefill takes (slower with length: 14.6K 391 tok/s -> 42.7K 307 tok/s), and the caller's wall-clock budget
would have to be recomputed -- the caller picks its own packing window (`pack_budget(max_tokens, pack_window=…, window=…)`, the smaller of the two wins).

## Token estimation (`estimate_tokens`)
The caller's machine has no tokenizer for the model => estimate by character class, **erring high**. Coefficients were calibrated with the real tokenizer on the host against real material (Qwen3.8, table in
`docs/pitfalls/client/token-estimate-not-bytes-over-4.md`): each CJK / fullwidth char counts 1, each digit counts 1 (Qwen splits numbers digit by digit),
each punctuation / symbol counts 1, every `LETTERS_PER_TOKEN` consecutive letters count 1, each newline counts 1, other whitespace counts 0.
⛔ Do not switch to "bytes / 4": logs / JSON / hashes are dense in digits and punctuation, measured 1 byte ~= 0.44-0.73 tokens, so /4 underestimates by more than half.

## Images (`image_tokens`)
Same formula as Qwen3.8 VL preprocessing (`smart_resize`: sides aligned to 32 px, total pixels clamped to [`IMAGE_MIN_PIXELS`, `IMAGE_MAX_PIXELS`])
=> tokens = (h/32) x (w/32) + 2. A 2880x1800 retina screenshot is about 5,000 tokens; the cap is 16,384 tokens per image -- images eat the budget fast.
"""
from __future__ import annotations

import math
import re
import struct
from typing import List, Optional, Sequence, Tuple

# ── Budget ─────────────────────────────────────────────────────────────────────
#: Margin for template / role markers + estimation error (tokens).
SAFETY_TOKENS = 1024


def input_budget(max_tokens: int, *, window: int) -> int:
    """The most input tokens this request may have (pure; `max_tokens` = this call's output cap, `window` = context window from the server).
    <= 0 = the output cap alone does not fit. This is a **hard cap** (the client does not send beyond it)."""
    return int(window) - int(max_tokens) - SAFETY_TOKENS


def pack_budget(max_tokens: int, *, pack_window: int, window: int) -> int:
    """Max input when packing material to the brim = `input_budget` computed over the smaller of "the caller's packing window" and "the engine window" (pure)."""
    return input_budget(max_tokens, window=min(int(pack_window), int(window)))


# ── Token estimation ─────────────────────────────────────────────────────────────────
#: How many consecutive letters count as 1 token (errs high; calibration in the design doc §4.1).
LETTERS_PER_TOKEN = 3
#: CJK / kana / hangul / fullwidth ranges (each char counts as 1 token).
_CJK = "\u2e80-\u2fff\u3000-\u303f\u3040-\u30ff\u3100-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef"
_PIECE = re.compile(r"[%s]|[0-9]|[A-Za-z]+|\n|[^\S\n]+|." % _CJK, re.S)
_CJK_RE = re.compile(r"[%s]" % _CJK)


def estimate_tokens(text: str) -> int:
    """Token count, erring high (pure). See the module docstring."""
    n = 0
    for m in _PIECE.finditer(text or ""):
        g = m.group()
        c = g[0]
        if c.isspace() and c != "\n":
            continue
        if c.isascii() and c.isalpha():
            n += -(-len(g) // LETTERS_PER_TOKEN)
        else:
            n += 1
    return n


# ── Images ─────────────────────────────────────────────────────────────────────
#: Qwen3.8 VL preprocessing (friday `~/models/Qwen3.8-27B-8bit/preprocessor_config.json`: patch_size 16 x merge_size 2;
#: size.shortest_edge = min pixels, size.longest_edge = max pixels -- in the Qwen2VL processor these two keys are the pixel-count bounds).
IMAGE_FACTOR = 32
IMAGE_MIN_PIXELS = 65536
IMAGE_MAX_PIXELS = 16777216
#: Extra marker tokens per image (vision_start / vision_end).
IMAGE_EXTRA_TOKENS = 2


def smart_resize(height: int, width: int, *, factor: int = IMAGE_FACTOR, min_pixels: int = IMAGE_MIN_PIXELS,
                 max_pixels: int = IMAGE_MAX_PIXELS) -> Tuple[int, int]:
    """Resize used by Qwen2-VL / Qwen3-VL image preprocessing (pure; same formula as transformers `Qwen2VLImageProcessor.smart_resize`)."""
    if height <= 0 or width <= 0:
        raise ValueError("invalid image size")
    h = max(factor, round(height / factor) * factor)
    w = max(factor, round(width / factor) * factor)
    if h * w > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h = max(factor, math.floor(height / beta / factor) * factor)
        w = max(factor, math.floor(width / beta / factor) * factor)
    elif h * w < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h = math.ceil(height * beta / factor) * factor
        w = math.ceil(width * beta / factor) * factor
    return h, w


def image_tokens(height: int, width: int) -> int:
    """How many tokens a `height x width` image takes in Qwen (pure)."""
    h, w = smart_resize(height, width)
    return (h // IMAGE_FACTOR) * (w // IMAGE_FACTOR) + IMAGE_EXTRA_TOKENS


def image_size(data: bytes) -> Optional[Tuple[int, int]]:
    """PNG / JPEG / GIF / WebP bytes -> `(height, width)`; unrecognized -> None (pure, reads only the header)."""
    b = data or b""
    if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) >= 24:
        w, h = struct.unpack(">II", b[16:24])
        return int(h), int(w)
    if b[:6] in (b"GIF87a", b"GIF89a") and len(b) >= 10:
        w, h = struct.unpack("<HH", b[6:10])
        return int(h), int(w)
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP" and len(b) >= 30:
        kind = b[12:16]
        if kind == b"VP8X":
            w = 1 + int.from_bytes(b[24:27], "little")
            h = 1 + int.from_bytes(b[27:30], "little")
            return h, w
        if kind == b"VP8 " and len(b) >= 30:
            w, h = struct.unpack("<HH", b[26:30])
            return int(h & 0x3FFF), int(w & 0x3FFF)
        if kind == b"VP8L" and len(b) >= 25:
            bits = int.from_bytes(b[21:25], "little")
            return ((bits >> 14) & 0x3FFF) + 1, (bits & 0x3FFF) + 1
        return None
    if b[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(b):
            if b[i] != 0xFF:
                i += 1
                continue
            marker = b[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg = struct.unpack(">H", b[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", b[i + 5:i + 9])
                return int(h), int(w)
            i += 2 + seg
        return None
    return None


# ── Messages -> estimate ───────────────────────────────────────────────────────────────
#: Chat-template overhead per message (`<|im_start|>user\n … <|im_end|>\n` + answer prefix); measured 2026-10-21: a 9-char question
#: got prompt_tokens = 17 from the engine with the body estimated at 9 => template ~8.
MESSAGE_OVERHEAD_TOKENS = 8


def message_tokens(messages: Sequence[dict]) -> Tuple[int, List[str]]:
    """OpenAI-shaped messages -> `(input tokens erring high, problems)`. Image sizes come from the bytes in the data URL;
    images with unrecognizable size / not a data URL count at the cap (tokens for `IMAGE_MAX_PIXELS`) and a problem says so."""
    import base64  # noqa: PLC0415
    total, problems = 0, []
    worst = (IMAGE_MAX_PIXELS // (IMAGE_FACTOR * IMAGE_FACTOR)) + IMAGE_EXTRA_TOKENS
    for m in messages or ():
        total += MESSAGE_OVERHEAD_TOKENS
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
            continue
        for part in content or ():
            kind = part.get("type")
            if kind == "text":
                total += estimate_tokens(part.get("text") or "")
            elif kind == "image_url":
                url = str((part.get("image_url") or {}).get("url") or "")
                size = None
                if url.startswith("data:") and "," in url:
                    try:
                        size = image_size(base64.b64decode(url.split(",", 1)[1][:65536], validate=False))
                    except (ValueError, TypeError):
                        size = None
                if size is None:
                    problems.append("an image's size could not be read (only data-URL PNG / JPEG / GIF / WebP), counted at the cap of %d tokens" % worst)
                    total += worst
                else:
                    total += image_tokens(*size)
            else:
                total += estimate_tokens(str(part))
        if m.get("tool_calls"):
            total += estimate_tokens(str(m.get("tool_calls")))
    return total, problems


# ── Trimming / chunking ───────────────────────────────────────────────────────────────
ELISION = "\n…[{n} lines / ~{t} tokens elided here -- the original is intact; re-read the source to see them]…\n"


def fit_head_tail(text: str, max_tokens: int, *, head_share: float = 0.3) -> Tuple[str, int]:
    """Whole text does not fit -> keep the first `head_share` and the rest from the end (cut by line, never mid-line), replacing the middle with one elision line (pure).
    -> `(trimmed text, lines elided)`; fits already -> unchanged, 0. Logs / timelines have "most recent last", so by default more of the end is kept."""
    if estimate_tokens(text) <= max_tokens:
        return text, 0
    lines = (text or "").splitlines(keepends=True)
    marker_budget = estimate_tokens(ELISION.format(n=len(lines), t=estimate_tokens(text)))
    room = max(0, max_tokens - marker_budget)
    head_room = int(room * head_share)
    head, used = [], 0
    for ln in lines:
        t = estimate_tokens(ln)
        if used + t > head_room:
            break
        head.append(ln)
        used += t
    tail, used_t = [], 0
    for ln in reversed(lines[len(head):]):
        t = estimate_tokens(ln)
        if used + used_t + t > room:
            break
        tail.append(ln)
        used_t += t
    tail.reverse()
    dropped = lines[len(head):len(lines) - len(tail)]
    mid = ELISION.format(n=len(dropped), t=estimate_tokens("".join(dropped)))
    return "".join(head) + mid + "".join(tail), len(dropped)


def chunk_lines(text: str, max_tokens: int, *, overlap_lines: int = 0) -> List[str]:
    """Split by line into chunks of <= `max_tokens` each (pure; for "summarize per chunk, then combine"). A single line over the cap -> that line is hard-split by characters.
    `overlap_lines` = how many lines adjacent chunks share (context is not lost across chunks)."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be > 0")
    out: List[str] = []
    cur: List[str] = []
    cur_t = 0
    for ln in (text or "").splitlines(keepends=True):
        t = estimate_tokens(ln)
        if t > max_tokens:
            if cur:
                out.append("".join(cur))
                cur, cur_t = [], 0
            piece = ""
            for ch in ln:
                if estimate_tokens(piece + ch) > max_tokens:
                    out.append(piece)
                    piece = ""
                piece += ch
            if piece:
                out.append(piece)
            continue
        if cur_t + t > max_tokens and cur:
            out.append("".join(cur))
            keep = cur[-overlap_lines:] if overlap_lines else []
            cur, cur_t = list(keep), sum(estimate_tokens(x) for x in keep)
            if cur_t + t > max_tokens:
                cur, cur_t = [], 0
        cur.append(ln)
        cur_t += t
    if cur:
        out.append("".join(cur))
    return out
