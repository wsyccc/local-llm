# -*- coding: utf-8 -*-
"""lint: **column-count reconciliation** for tables in every md in the repo (criteria in `devtools/lib/mdtables.py`, ported from the dev harness).

An extra bare pipe / a literal pipe in the text / an unclosed code span swallowing a separator -> that cell is **silently dropped** by every parser,
and the source looks fine. The knowledge-base indexes are generated (`devtools/kb render`) and pipes in cells are escaped by `kb._cell` -- this lint guards that too.
Each case's docstring says "what production change would make it go red"; all expectations hand-written, ⛔ not computed from the code under test.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import doclayers as DL  # noqa: E402
import mdtables as MT  # noqa: E402

SEP3 = "|---|---|---|"


def test_real_repo_tables_have_consistent_columns():
    """★ Load-bearing. Name the Break: add a table row with one bare pipe too many / too few to any md -> red."""
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            for ln, want, got, pre in MT.column_mismatches(fh.read()):
                bad.append("  %s:%d table columns=%d this row=%d  %s" % (rel, ln, want, got, pre))
    assert not bad, ("these table rows disagree with the header's cell count => the extra cells get dropped by parsers:\n" + "\n".join(bad)
                     + "\n  · write literal pipes in text as `\\|`; for code spans containing backticks use double backticks ``...``.")


def test_scan_reaches_the_generated_indexes():
    """The test above is vacuously green if directory enumeration collapses: the generated knowledge-base indexes (with tables) must be in scope."""
    mds = DL.markdown_files(REPO)
    for must in ("docs/README.md", "docs/pitfalls/serve/README.md", "AGENTS.md"):
        assert must in mds, must


def test_pipe_inside_code_span_or_escaped_is_not_a_separator():
    """Break: code spans no longer masked / `\\|` escapes not recognized -> more cells."""
    assert MT.split_cells("| a | b | c |") == [" a ", " b ", " c "]
    assert len(MT.split_cells("| values `mock|local|gamma` | command | doc |")) == 3
    assert len(MT.split_cells("| a \\| b | c | d |")) == 3


def test_double_backtick_span_does_not_swallow_the_next_separator():
    """Break: `mask_code_spans` reverts to "shortest pair of single backticks" pairing -> 2 cells (naive answers 2, correct answers 3)."""
    row = "| form ``a ` b`` text | command `x` | doc |"
    assert len(MT.split_cells(row)) == 3, MT.split_cells(row)


def test_unclosed_code_span_does_not_eat_the_rest_of_the_line():
    """Break: "treat it as a code span even without a closer of equal length" -> 1 cell."""
    assert len(MT.split_cells("| this opens a `never closed | command | doc |")) == 3


def test_mismatch_reported_both_ways_with_line_numbers():
    """Break: ignore the column count declared by the separator row / report only too many, not too few -> red."""
    doc = "\n".join(["| A | B | C |", SEP3, "| 1 | 2 | 3 |", "| 1 | 2 | 3 | 4 |", "| 1 | 2 |"])
    assert [(b[0], b[1], b[2]) for b in MT.column_mismatches(doc)] == [(4, 3, 4), (5, 3, 2)]
