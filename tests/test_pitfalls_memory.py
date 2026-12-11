# -*- coding: utf-8 -*-
"""Locks for the pitfall card `docs/pitfalls/internal/macos-memory-level-misses-metal.md` (`local_llm._internal.memprobe`).

Three pitfalls hit together around "how much memory is left" on macOS: system commands need absolute paths (PATH under pm2 / launchd / `ssh host '...'` often lacks `/usr/sbin`),
unreadable must stay None all the way (⛔ not 0: downstream would read 0 as the hardware fact "not enough memory"), and the vm_stat fallback must count inactive pages.
Expectations hand-written; `sys.platform` is switched to darwin only inside memprobe's own namespace (global state untouched).
"""
from __future__ import annotations

import os
import sys
import types

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from local_llm._internal import memprobe as MP  # noqa: E402

_VM_16K = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
           "Pages free:                                64000.\n"
           "Pages speculative:                         64000.\n"
           "Pages inactive:                           128000.\n"
           "Pages purgeable:                           64000.\n")


def _darwin(monkeypatch, outputs):
    """Every command memprobe runs -> record argv, answer with fake output from `outputs` by command name (missing = unreadable, "")."""
    seen = []

    def fake_run(argv):
        seen.append(list(argv))
        return outputs.get(tuple(argv[1:]) if len(argv) > 1 else (), outputs.get(os.path.basename(argv[0]), ""))
    monkeypatch.setattr(MP, "sys", types.SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(MP, "_run_text", fake_run)
    return seen


def test_memprobe_runs_system_tools_by_absolute_path_and_unreadable_is_none(monkeypatch):
    """Name the Break: bare `sysctl` / `vm_stat` (not found on a non-interactive PATH) -> red; 0 instead of None when unreadable -> red;
    not using the memory-pressure figure when it is readable -> red (64GB x 40% = 26214MB)."""
    seen = _darwin(monkeypatch, {("-n", "hw.memsize"): "68719476736\n", ("-n", "kern.memorystatus_level"): "40\n"})
    assert MP.mem_total_mb() == 65536 and MP.mem_free_mb() == 26214
    assert seen and all(os.path.isabs(a[0]) for a in seen), seen

    seen = _darwin(monkeypatch, {("-n", "hw.memsize"): "68719476736\n"})          # neither memory pressure nor vm_stat readable
    assert MP.mem_free_mb() is None and MP.mem_uncommitted_mb() is None and MP.available_mb() is None
    assert all(os.path.isabs(a[0]) for a in seen), seen

    _darwin(monkeypatch, {("-n", "hw.memsize"): "68719476736\n", "vm_stat": _VM_16K})  # memory pressure unreadable -> vm_stat fallback
    assert MP.mem_free_mb() == 5000                       # (64000 + 64000 + 128000 + 64000) × 16384 B = 5000MB


def test_unreadable_pieces_stay_none_not_zero():
    """Pure-function "undecidable": Name the Break: any place folding unreadable into 0 -> red."""
    assert MP.parse_int("") is None and MP.parse_int("n/a") is None and MP.parse_int("0") == 0
    assert MP.free_mb_from_level(None, 65536) is None and MP.free_mb_from_level(40, None) is None
    assert MP.free_mb_from_level(101, 65536) is None and MP.free_mb_from_level(0, 65536) == 0
    assert MP.vm_stat_available_mb("") is None and MP.vm_stat_available_mb("garbage") is None
    only_free = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 64000.\n"
    assert MP.vm_stat_available_mb(only_free) == 1000     # 64000 × 16384 B
    assert MP.vm_stat_available_mb(_VM_16K) == 5000       # inactive counts too (counting only the first two under-reports)
