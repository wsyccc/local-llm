# -*- coding: utf-8 -*-
"""local_llm.serve.probe -- the three measurement tools (A/B runs, the vision probe and memory accounting all rely on them; ⛔ no ad-hoc scripts):

1. `digits_png(text)`: pure Python draws a PNG of "a string of black digits on white" (no PIL, runs on any interpreter).
   The vision probe uses random digits every time => the model **cannot guess**; a correct answer = it really saw the image.
2. `measure(url, key, body)`: sends one **streaming** request and measures time to first token / decode speed / usage (engine-agnostic:
   reads plain OpenAI SSE; if mlx-dspark's `x_mlx_dspark` chunk carries acceptance length, it is included).
3. `footprint_bytes(pid)` / `swap_snapshot()`: process physical memory (`phys_footprint` and `_peak`) + system swap
   (`vm.swapusage` used + the Swapouts counter from `vm_stat`). Anything unreadable is None (unknown, ⛔ not 0).
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import random
import re
import struct
import subprocess
import sys
import time
import zlib
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit


from local_llm._internal import memprobe

# ── 1. digit PNG ─────────────────────────────────────────────────────────────
#: 5×7 dot matrix (5 bits per row, 1 = ink).
_FONT: Dict[str, Tuple[str, ...]] = {
    "0": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),   # no slash (a slashed 0 was measured being read as 9)
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def digits_png(text: str, *, scale: int = 14, margin: int = 3) -> bytes:
    """A string of digits -> 8-bit grayscale PNG bytes (pure function). Non-digit characters are rejected (ValueError)."""
    if not text or any(ch not in _FONT for ch in text):
        raise ValueError("digits only")
    cols = len(text) * 6 - 1 + 2 * margin          # 5 columns per glyph + 1 column spacing
    rows = 7 + 2 * margin
    grid = [[0] * cols for _ in range(rows)]
    for i, ch in enumerate(text):
        for y, line in enumerate(_FONT[ch]):
            for x, bit in enumerate(line):
                if bit == "1":
                    grid[margin + y][margin + i * 6 + x] = 1
    w, h = cols * scale, rows * scale
    raw = bytearray()
    for r in range(rows):
        line = bytearray()
        for c in range(cols):
            line += (b"\x00" if grid[r][c] else b"\xff") * scale
        for _ in range(scale):
            raw += b"\x00" + line                    # one filter byte per row (0 = None)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)  # 8-bit, grayscale, no interlace
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _png_chunk(b"IEND", b""))


def random_digits(n: int = 6, rng: Optional[random.Random] = None) -> str:
    r = rng or random.SystemRandom()
    return "".join(r.choice("0123456789") for _ in range(n))


def vision_body(digits: str, *, model: str) -> dict:
    """Request body for the vision probe (OpenAI `image_url` + base64 data URL)."""
    url = "data:image/png;base64," + base64.b64encode(digits_png(digits)).decode("ascii")
    return {"model": model, "temperature": 0, "max_tokens": 64, "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "The image shows a string of digits. Reply with the digits only, nothing else. "
                                         "If you cannot see the image, reply only: NO_IMAGE"},
                {"type": "image_url", "image_url": {"url": url}}]}]}


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def vision_verdict(digits: str, answer: str) -> str:
    """-> "sees" (the exact digit string) / "partial" (edit distance ≤ 2: saw it, misread / dropped a digit or two -- measured on
    friday, the vision 27B reads a run of repeated digits one short, `327388`->`32788`; a blind guess of 6 digits averages edit distance ~5) / "blind"
    (no answer / NO_IMAGE). Only digits extracted from the answer count."""
    got = re.sub(r"\D", "", answer or "")
    if digits in got:
        return "sees"
    if got and _edit_distance(got, digits) <= 2:
        return "partial"
    return "blind"


# ── 2. measuring one streaming request ───────────────────────────────────────
def _sse_events(resp) -> "iter":
    """Yields `(arrival time, data string)` one by one."""
    buf = b""
    while True:
        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
        if not chunk:
            break
        t = time.monotonic()
        buf += chunk
        while b"\n\n" in buf:
            ev, buf = buf.split(b"\n\n", 1)
            for line in ev.split(b"\n"):
                if line.startswith(b"data:"):
                    yield t, line[5:].strip().decode("utf-8", "replace")


def measure(url: str, key: str, body: dict, *, timeout: float = 1800.0) -> dict:
    """POST `<url>/v1/chat/completions` (streaming), measuring:
    `ttft_s` (first delta with content), `wall_s`, `completion_tokens` / `prompt_tokens` / `cached_tokens`
    (from the last chunk with `usage`; none -> None), `decode_tps` = (completion_tokens − 1) / (last delta − first delta),
    `x` (mlx-dspark's `x_mlx_dspark` chunk as is), `text` (the joined answer), `status` / `error`."""
    u = urlsplit(url)
    body = dict(body)
    body["stream"] = True
    body.setdefault("stream_options", {"include_usage": True})
    data = json.dumps(body).encode("utf-8")
    out: dict = {"status": None, "error": "", "ttft_s": None, "wall_s": None, "decode_tps": None,
                 "prompt_tokens": None, "cached_tokens": None, "completion_tokens": None,
                 "x": None, "text": ""}
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request("POST", (u.path.rstrip("/") or "") + "/v1/chat/completions", body=data,
                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        resp = conn.getresponse()
        out["status"] = resp.status
        if resp.status != 200:
            out["error"] = resp.read(4096).decode("utf-8", "replace")
            return out
        first = last = None
        parts: List[str] = []
        for t, d in _sse_events(resp):
            if d == "[DONE]":
                break
            try:
                obj = json.loads(d)
            except ValueError:
                continue
            for ch in obj.get("choices") or []:
                delta = (ch.get("delta") or {})
                piece = (delta.get("content") or "") + (delta.get("reasoning_content") or delta.get("reasoning") or "")
                if piece:
                    parts.append(delta.get("content") or "")
                    first = t if first is None else first
                    last = t
            us = obj.get("usage")
            if isinstance(us, dict):
                out["prompt_tokens"] = us.get("prompt_tokens", us.get("input_tokens"))
                out["completion_tokens"] = us.get("completion_tokens", us.get("output_tokens"))
                det = us.get("prompt_tokens_details") or {}
                out["cached_tokens"] = det.get("cached_tokens") if isinstance(det, dict) else None
            if isinstance(obj.get("x_mlx_dspark"), dict):
                out["x"] = obj["x_mlx_dspark"]
        t_end = time.monotonic()
        out["wall_s"] = round(t_end - t0, 3)
        out["text"] = "".join(parts)
        if first is not None:
            out["ttft_s"] = round(first - t0, 3)
        n = out["completion_tokens"]
        if isinstance(n, int) and n > 1 and first is not None and last is not None and last > first:
            out["decode_tps"] = round((n - 1) / (last - first), 2)
        return out
    except (OSError, http.client.HTTPException) as e:
        out["error"] = f"{type(e).__name__}: {e}"
        out["wall_s"] = round(time.monotonic() - t0, 3)
        return out
    finally:
        conn.close()


# ── 3. memory / swap ─────────────────────────────────────────────────────────
FOOTPRINT_BIN = "/usr/bin/footprint"
_FP_RE = re.compile(r"^\s*(phys_footprint(?:_peak)?):\s*(\d+)\s*B\s*$", re.M)


def parse_footprint(text: str) -> Dict[str, Optional[int]]:
    """Output of `footprint -p <pid> --noCategories -f bytes` -> `{phys_footprint, phys_footprint_peak}` (pure function)."""
    got: Dict[str, Optional[int]] = {"phys_footprint": None, "phys_footprint_peak": None}
    for k, v in _FP_RE.findall(text or ""):
        got[k] = int(v)
    return got


def footprint_bytes(pid: int) -> Dict[str, Optional[int]]:
    try:
        r = subprocess.run([FOOTPRINT_BIN, "-p", str(pid), "--noCategories", "-f", "bytes"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return parse_footprint(r.stdout)
    except (OSError, subprocess.SubprocessError):
        return parse_footprint("")


_SWAPOUTS_RE = re.compile(r"^Swapouts:\s+(\d+)\.?\s*$", re.M)


def descendants(ps_text: str, pid: int) -> List[int]:
    """Output of `ps -A -o pid=,ppid=` -> all descendants of `pid` (pure function; excludes itself, breadth-first)."""
    kids: Dict[int, List[int]] = {}
    for line in (ps_text or "").splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(x.isdigit() for x in parts):
            continue
        kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    out: List[int] = []
    todo = list(kids.get(int(pid), []))
    while todo:
        p = todo.pop(0)
        if p in out or p == pid:
            continue
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


def tree_footprint_bytes(pid: int) -> Dict[str, Optional[int]]:
    """Sum of `phys_footprint` / `_peak` over `pid` and all its descendants (Strata: service process + `strata-inkling` engine child).
    If any process is unreadable -> that cell is None (⛔ not added as 0: missing an engine process is worse than reporting unknown)."""
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10)
        pids = [int(pid)] + descendants(r.stdout, int(pid))
    except (OSError, subprocess.SubprocessError):
        pids = [int(pid)]
    total: Dict[str, Optional[int]] = {"phys_footprint": 0, "phys_footprint_peak": 0}
    for p in pids:
        fp = footprint_bytes(p)
        for k in total:
            v = fp.get(k)
            total[k] = None if (total[k] is None or v is None) else total[k] + v
    return total


def parse_swapouts(vm_stat_text: str) -> Optional[int]:
    m = _SWAPOUTS_RE.search(vm_stat_text or "")
    return int(m.group(1)) if m else None


def _swap_used_mb(text: str) -> Optional[float]:
    m = re.search(r"used\s*=\s*([\d.]+)M", text or "")
    return float(m.group(1)) if m else None


def swap_snapshot() -> Dict[str, Optional[float]]:
    """-> `{swap_used_mb, swapouts}`; unreadable cells are None."""
    def _run(argv):
        try:
            return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    return {"swap_used_mb": _swap_used_mb(_run([memprobe.SYSCTL_BIN, "-n", "vm.swapusage"])),
            "swapouts": parse_swapouts(_run([memprobe.VM_STAT_BIN]))}


def mem_snapshot() -> Dict[str, Optional[float]]:
    """System memory: free (by `kern.memorystatus_level`, same basis as memprobe) / total + swap."""
    out = dict(swap_snapshot())
    out["mem_free_mb"] = memprobe.mem_free_mb()
    out["mem_total_mb"] = memprobe.mem_total_mb()
    return out
