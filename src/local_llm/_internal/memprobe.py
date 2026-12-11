# -*- coding: utf-8 -*-
"""Local memory probing (macOS sysctl / vm_stat; Linux /proc/meminfo). Anything unreadable is None (unjudgeable, ⛔ not 0).

⚠ macOS `kern.memorystatus_level` **does not count Metal (IOAccelerator) dirty memory as used**: on friday with a resident 32GB engine it reports 93% free.
"Would loading another model squeeze the resident one" must use the smaller of `mem_free_mb` and `mem_uncommitted_mb` (`available_mb`).
Pitfall `docs/pitfalls/internal/macos-memory-level-misses-metal.md`.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Optional

SYSCTL_BIN = "/usr/sbin/sysctl"
VM_STAT_BIN = "/usr/bin/vm_stat"
_MB = 1024 * 1024


def _run_text(argv: list) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace")
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def parse_int(text: str) -> Optional[int]:
    t = (text or "").strip()
    return int(t) if t.isdigit() else None


def free_mb_from_level(level: Optional[int], total_mb: Optional[int]) -> Optional[int]:
    if level is None or total_mb is None or not (0 <= level <= 100) or total_mb <= 0:
        return None
    return int(total_mb) * int(level) // 100


def _vm_counts(text: str):
    page, counts = 4096, {}
    for line in (text or "").splitlines():
        if "page size of" in line:
            m = re.search(r"(\d+) bytes", line)
            if m:
                page = int(m.group(1))
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip().rstrip(".")
        if v.isdigit():
            counts[k.strip().strip('"')] = int(v)
    return page, counts


def vm_stat_available_mb(text: str) -> Optional[int]:
    """`vm_stat` -> free + speculative + inactive + purgeable (MB); no line recognized -> None. Must include inactive (only the first two underreports by 2.7x)."""
    page, c = _vm_counts(text)
    keys = ("Pages free", "Pages speculative", "Pages inactive", "Pages purgeable")
    if not any(k in c for k in keys):
        return None
    return sum(c.get(k, 0) for k in keys) * page // _MB


def vm_stat_uncommitted_mb(text: str, total_mb: Optional[int]) -> Optional[int]:
    """Total memory - (anonymous pages - purgeable pages) - wired pages - compressor pages (= Activity Monitor's "physical memory - memory used"). Unreadable -> None."""
    page, c = _vm_counts(text)
    if total_mb is None or total_mb <= 0 or not all(k in c for k in ("Anonymous pages", "Pages wired down")):
        return None
    used = (c["Anonymous pages"] - c.get("Pages purgeable", 0) + c["Pages wired down"]
            + c.get("Pages occupied by compressor", 0)) * page // _MB
    return max(0, int(total_mb) - used)


def _meminfo() -> dict:
    mi = {}
    with open("/proc/meminfo", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                mi[parts[0].rstrip(":")] = int(parts[1])
    return mi


def mem_total_mb() -> Optional[int]:
    try:
        if sys.platform == "darwin":
            b = parse_int(_run_text([SYSCTL_BIN, "-n", "hw.memsize"]))
            if b:
                return b // _MB
            pages, size = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
            mb = pages * size // _MB if pages > 0 and size > 0 else 0
            return mb if mb > 0 else None
        v = _meminfo().get("MemTotal")
        return v // 1024 if v else None
    except Exception:  # noqa: BLE001
        return None


def mem_free_mb() -> Optional[int]:
    """Available memory per the memory-pressure measure (macOS `kern.memorystatus_level` x total; falls back to vm_stat; Linux `MemAvailable`)."""
    try:
        if sys.platform == "darwin":
            got = free_mb_from_level(parse_int(_run_text([SYSCTL_BIN, "-n", "kern.memorystatus_level"])), mem_total_mb())
            if got is not None:
                return got
            return vm_stat_available_mb(_run_text([VM_STAT_BIN]))
        mi = _meminfo()
        v = mi.get("MemAvailable", mi.get("MemFree"))
        return v // 1024 if v is not None else None
    except Exception:  # noqa: BLE001
        return None


def mem_uncommitted_mb() -> Optional[int]:
    try:
        if sys.platform == "darwin":
            return vm_stat_uncommitted_mb(_run_text([VM_STAT_BIN]), mem_total_mb())
        return mem_free_mb()
    except Exception:  # noqa: BLE001
        return None


def available_mb() -> Optional[int]:
    """What to look at before loading a new model, "how much is really usable right now" = the smaller of the two measures (see module docstring); both unreadable -> None."""
    xs = [x for x in (mem_free_mb(), mem_uncommitted_mb()) if x is not None]
    return min(xs) if xs else None
