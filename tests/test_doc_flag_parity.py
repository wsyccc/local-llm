# -*- coding: utf-8 -*-
"""lint: `local-llm ...--flag` written in `.md` must be accepted by the real parser **at that subcommand level** (full name); devtools CLIs use the add_argument union.

Why (ported from the dev harness): a doc taught `safe-push.sh --repo` while the script wanted `--repo-dir` -- everyone copying from the doc
wasted a round. This repo's docs are the single source of truth for agents; a mismatch is drift. Criteria in `devtools/lib/docflags.py`.
False red -> `# docflags: ok(<real reason>)` inside the code block or `<!-- docflags: ok(<real reason>) -->` at line end; ⛔ do not delete the lint.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import docflags as DF  # noqa: E402
import doclayers as DL  # noqa: E402
from local_llm.cli import build_parser  # noqa: E402

DEVTOOLS_CLIS = ("devtools/mutate", "devtools/setup-dev")


def _registry():
    entries = []
    for rel in DEVTOOLS_CLIS:
        with open(os.path.join(REPO, rel), encoding="utf-8") as fh:
            entries.append((rel, fh.read()))
    return DF.build_registry(entries)


def _scan(md: str):
    return DF.violations(md, build_parser(), _registry())


def test_real_repo_docs_only_teach_flags_the_tools_accept():
    """★ Load-bearing: scan every md in the repo, zero violations."""
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            for v in _scan(fh.read()):
                bad.append("%s: `%s %s` -- %s\n      at: %s" % (rel, v["tool"], v["flag"], v["why"], v["segment"][:140]))
    assert not bad, "docs use flags / subcommands the tools do not accept:\n" + "\n".join(bad)


def test_the_lint_covers_something():
    """The test above is vacuously green if the scope collapses to nothing -- this one guards it: it must really find this repo's CLI usage."""
    seen = 0
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            seen += sum(1 for t, _r, _s in DF.doc_invocations(fh.read()) if t == "local-llm")
    assert seen >= 5, seen
    assert _registry()["mutate"]["checkable"] and "--spec" in _registry()["mutate"]["flags"]


def test_lint_has_teeth_on_planted_violations():
    """Name the Break: subcommand-level checks degrade to a union / prefix abbreviations allowed / `python -m local_llm` not recognized / blockquotes not stripped -> some case goes red."""
    md = ("```bash\n"
          "local-llm serve usage --config F --days 3\n"         # valid
          "local-llm serve usage --config F --dayz 3\n"         # misspelled
          "local-llm serve check --days 3\n"                    # another subcommand's flag
          "local-llm ask --max-tok 9\n"                         # prefix abbreviation
          "python3 -m local_llm serve frobnicate\n"             # nonexistent subcommand
          "devtools/mutate run --spec s.json --spek x\n"        # devtools CLI
          "```\n"
          "> ```bash\n> bin/local-llm health --base-url U --verbose\n> ```\n")
    got = {(v["tool"], v["flag"]) for v in _scan(md)}
    assert got == {("local-llm serve usage", "--dayz"), ("local-llm serve check", "--days"),
                   ("local-llm ask", "--max-tok"), ("local-llm serve", "frobnicate"),
                   ("mutate", "--spek"), ("local-llm health", "--verbose")}, got


def test_prose_counterexamples_placeholders_and_waivers_pass():
    md = ("Just mentioning --dayz in prose.\n"
          "⛔ don't `local-llm serve check --bogus`; the right way: `local-llm serve check --json`\n"
          "`local-llm serve <verb> --whatever`\n"
          "`local-llm serve keys status|init --config F`\n"
          "`local-llm serve bench --config F --profile P [--vision N | --vision-digits D] [--out F]`\n"
          "`local-llm serve check --old-flag` <!-- docflags: ok(historical proposal, kept verbatim) -->\n"
          "```bash\n# docflags: ok(this block is a different CLI version)\nlocal-llm serve check --legacy\n```\n")
    assert _scan(md) == []
    assert DF.line_exemption_reason("<!-- docflags: ok(x) -->") is None, "a placeholder reason is not an exemption"
