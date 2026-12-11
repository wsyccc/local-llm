# -*- coding: utf-8 -*-
"""lint: docs restating numeric defaults that live in code (CLI defaults / `src/local_llm` module numeric constants) must match the code, or point at it.

Why (ported from the dev harness): the default is in code and correct, but the md files explaining it each say something different -- prose can say four things at once without failing,
a parity lock cannot. The registry is always read from code (`build_parser()` + an ast scan of constants), so changing a constant moves the expectation with it.
Criteria in `devtools/lib/docdefaults.py`; the escape hatch is the same marker as docflags, `docflags: ok(<real reason>)`.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import docdefaults as DD  # noqa: E402
import doclayers as DL  # noqa: E402
from local_llm.cli import build_parser  # noqa: E402


def _registry():
    return DD.build_registry(build_parser(), DD.repo_sources(REPO))


def test_real_repo_docs_restate_defaults_correctly():
    """★ Load-bearing: every default claim with an extractable value in the repo's md equals the code; flag-default claims without a value carry a pointer."""
    reg = _registry()
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            bad += DD.scan_text(rel, fh.read(), reg)
    assert not bad, "defaults restated in docs disagree with the code:\n" + "\n".join(DD.format_violation(v) for v in bad)


def test_registry_is_read_from_code():
    """The test above is vacuously green if the scope collapses -- expectations come from keys listed independently here, not from the registry under test."""
    reg = _registry()
    for key in ("local-llm --days", "local-llm --seconds", "ENGINE_SLOTS", "USAGE_KEEP_DAYS"):
        assert key in reg, key
    assert reg["local-llm --days"].value == str(build_parser().parse_args(["serve", "usage"]).days)
    amb = [k for k in reg if k.endswith("::CONNECT_TIMEOUT_S")]
    assert len(amb) >= 2 and "CONNECT_TIMEOUT_S" not in reg, "constants with the same name and different values are only judged in qualified form"


def _spec(**kw):
    base = dict(name="K", source="src/x.py:1", tokens=("K_VALUE",), value="7", pointers=("x.py",), kind="const")
    base.update(kw)
    return DD.Spec(**base)


def test_lint_has_teeth_on_planted_violations():
    """Name the Break: any claim shape (`=` / `(n)` / default n / n (default)) not extracted, or comparison not numeric -> red."""
    reg = {"K": _spec(), "local-llm --days": _spec(name="local-llm --days", tokens=("--days",), value="7",
                                                     pointers=DD.CLI_POINTERS, kind="flag")}
    text = ("- `K_VALUE = 8`\n"
            "- `K_VALUE`(9)\n"
            "- `--days` (default 30)\n"
            "- `--days 14` (default)\n"
            "- `--days` defaults to a week\n")
    got = [(v.lineno, v.kind) for v in DD.scan_text("x.md", text, reg)]
    assert got == [(1, "stale-default"), (2, "stale-default"), (3, "stale-default"), (4, "stale-default"),
                   (5, "restated-default-without-pointer")], got


def test_matching_values_anchors_and_non_claims_pass():
    reg = {"K": _spec(value="900.0"),
           "local-llm --days": _spec(name="local-llm --days", tokens=("--days",), value="7",
                                     pointers=DD.CLI_POINTERS, kind="flag")}
    text = ("- `K_VALUE = 900` (seconds)\n"                     # 900 == 900.0
            "- `K_VALUE` = 900 s (= 15 minutes)\n"
            "- `--days` (default 7)\n"
            "- `--days 30` for a month\n"                      # not a default claim
            "- `--max-tokens N` (required, no default)\n"
            "- `--days` defaults to a week (exact value: `bin/local-llm serve usage --help`)\n"
            "- `K_VALUE = 1` <!-- docflags: ok(deliberately wrong counterexample, for demonstration) -->\n")
    assert DD.scan_text("x.md", text, reg) == []
    assert DD.scan_text("x.md", "- `K_VALUE` = 15 minutes\n", reg)[0].kind == "stale-default", "units are stripped, not converted"
    # "no default" is not a claim (otherwise it would be forced to carry a pointer) -- on its own, so no pointer on another line can mask it
    assert DD.scan_text("x.md", "- `--days`: this subcommand has no default, it must be given explicitly\n", reg) == []
