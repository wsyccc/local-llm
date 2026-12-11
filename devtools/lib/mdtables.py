# -*- coding: utf-8 -*-
"""mdtables -- **column-count reconciliation** for markdown tables (pure functions, stdlib only; iron rule 1).

Ported from the dev harness's `lib/mdtables.py` (verbatim, with only this paragraph added; lint `tests/test_md_tables.py` scans **every md in the repo** here).

**Why it exists**: in a 3-column table in `AGENTS.md`, a few rows had an extra **bare pipe** --
the extra cell is **dropped** by every table parser / renderer, and the source shows nothing wrong.
Both origins really happen:
  · a **literal** pipe in the text like `a|b` (enumerated values `mock|local|gamma`) -- should be written `\\|`;
  · one extra separator pipe typed in a row, splitting long text that belonged to the previous cell into a new cell.

★ **The hard part is "which pipes are not separators", and it has exactly one right answer: those inside code spans.**
  ⛔ Do not dig code spans out with ``re.sub(r"`[^`]*`", ...)`` -- `AGENTS.md` really contains ```` ``...`` ````
  double-backtick spans (3 of them); pairing "the shortest pair of single backticks" **misaligns** and swallows a following **real** separator
  too => a 3-cell row counted as 2 = **false report** (hit for real: the `require-safe-prose-quoting`
  row was flagged as missing a column although it was fine). This follows CommonMark: **a span opened by N consecutive backticks
  must be closed by exactly N**.
"""
from __future__ import annotations

import re
from typing import List, Tuple

_TICKS = re.compile(r"`+")
#: Table separator row: `|---|:--:|---|` (leading / trailing pipes optional)
_SEP = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|[\s:|-]*$")


def mask_code_spans(line: str) -> str:
    """Replace characters inside code spans (**including the fence backticks themselves**) with `\\x00`, byte length unchanged.

    CommonMark pairing: an opening run of N backticks -> the next run of **exactly N** is the closer;
    no closer -> not a code span, left as is (pipes inside still count as separators).
    """
    runs = [(m.start(), len(m.group(0))) for m in _TICKS.finditer(line)]
    out = list(line)
    i = 0
    while i < len(runs):
        start, n = runs[i]
        j = i + 1
        while j < len(runs) and runs[j][1] != n:
            j += 1
        if j >= len(runs):                      # no closer of equal length -> not a code span
            i += 1
            continue
        end = runs[j][0] + n
        for k in range(start, end):
            out[k] = "\x00"
        i = j + 1
    return "".join(out)


def split_cells(line: str) -> List[str]:
    """One table row -> cells. Leading / trailing pipes optional; pipes inside code spans and `\\|` escapes are not separators."""
    masked = mask_code_spans(line).replace("\\|", "\x01\x01")
    s = masked.strip()
    raw = line.strip()
    # strip leading / trailing pipes, aligned with masked
    lead = 1 if s.startswith("|") else 0
    trail = 1 if len(s) > lead and s.endswith("|") else 0
    body_mask = s[lead:len(s) - trail if trail else len(s)]
    body_raw = raw[lead:len(raw) - trail if trail else len(raw)]
    cells, prev = [], 0
    for idx, ch in enumerate(body_mask):
        if ch == "|":
            cells.append(body_raw[prev:idx])
            prev = idx + 1
    cells.append(body_raw[prev:])
    return cells


def column_mismatches(text: str) -> List[Tuple[int, int, int, str]]:
    """Whole-text scan -> `[(1-based line no, table columns, cells in this row, first 90 chars of the row), ...]`.

    The column count comes from the **separator row** (the table's own declaration). The separator row itself is not reconciled.
    """
    lines = text.splitlines()
    bad: List[Tuple[int, int, int, str]] = []
    i = 0
    while i < len(lines):
        cur = lines[i].lstrip()
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if cur.startswith("|") and _SEP.match(nxt):
            want = len(split_cells(nxt))
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                if j != i + 1:
                    got = len(split_cells(lines[j]))
                    if got != want:
                        bad.append((j + 1, want, got, lines[j][:90]))
                j += 1
            i = j
        else:
            i += 1
    return bad
