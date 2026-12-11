# Machine gates for coding discipline: what each one blocks, where its rule lives, how to pass legitimately

> Everything in this repo's coding discipline (`REVIEW_GUIDE.md`) **that a machine can judge has been turned into code**: rules live in `devtools/lib/` (pure functions with unit tests),
> wiring lives in `.claude/settings.json` (Claude Code PreToolUse hooks), `githooks/` (git hooks) and `tests/` (lints, run in the pre-push full suite).
> This doc only says "what it blocks / the right way / blind spots"; for rule details read the module header comments -- never restate rules here.
> Ported from a sibling dev-harness repo (`lib/` + `claude/hooks/` + `githooks/pre-push`); each module header says what was ported and what was simplified.

## 0. Get the environment ready first

```bash
devtools/setup-dev            # create .venv (python >= 3.12), install requirements-dev.txt, git config core.hooksPath githooks, self-check
devtools/setup-dev --check    # self-check only (rc 1 = gaps, listed one per line)
```

A clone that never ran setup-dev: git hooks don't fire (hooksPath not set), and pre-push refuses to push when it can't find `.venv`.

## 1. Wiring overview

| Gate | Hooked where | Rule | Tests |
|---|---|---|---|
| Read gate | `.claude/settings.json` PreToolUse (Write / Edit / MultiEdit / NotebookEdit) -> `devtools/hooks/read_gate.py` | `devtools/lib/readgate.py` | `tests/test_devtools_read_gate.py` |
| Combined Bash gate (five checks) | `.claude/settings.json` PreToolUse `Bash` -> `devtools/hooks/bash_gate.py` | see §3 | `tests/test_devtools_bash_gate.py` etc. |
| pre-commit | `githooks/pre-commit` -> `devtools/lib/githookcli.py pre-commit` | same | `tests/test_devtools_githooks.py` |
| commit-msg (authoritative docs-sync) | `githooks/commit-msg` -> `devtools/lib/githookcli.py commit-msg` | `devtools/lib/docssync.py` + `commitview.py` | `tests/test_devtools_githooks.py` |
| pre-push | `githooks/pre-push` -> `devtools/lib/prepush.py` | same + `release.py` | `tests/test_devtools_githooks.py` |
| In-repo lints | `tests/test_*.py` (run in the pre-push full suite) | see §5 | their own files |

Unit tests for each rule module: `tests/test_devtools_{shelllex,gatebypass,pipeverdict,procident,shellprose,docssync,gitscan_childproc,mutate,wiring}.py`
(hooks end to end: `test_devtools_read_gate.py` / `test_devtools_bash_gate.py` / `test_devtools_githooks.py`, with real payloads / real git).

Hooks all start via `devtools/hooks/run` (uses the repo `.venv` if present, otherwise falls back to `python3`; hooks use the stdlib only).
**Uniform failure direction**: if the gate itself is broken (unreadable payload / rule module won't import / internal exception / no transcript) -> allow + one stderr line
`[read-gate]` / `[bash-gate]` as a trace (a gate bug must never lock the agent out); **if it reaches a verdict, it blocks** (the right way is always executable and written in the deny message).
Git hooks are the opposite: **if they can't judge, they block** (pre-push with no .venv / test timeout / no `N passed` found all refuse the push) -- that's the last line of defense.

## 2. Read gate

- **Blocks**: writing any file in this repo when this session (the agent's own transcript) has not read the repo's `AGENTS.md` in full; writing code (`src/` `bin/` `devtools/`
  `tests/` `deploy/` `githooks/` `.claude/` or `pyproject.toml` `pytest.ini` `requirements-dev.txt`, excluding `.md`; rule `kb.is_code`)
  additionally requires `REVIEW_GUIDE.md` + **the required knowledge-base docs** (design decision: the LLM-development knowledge base must be a hard gate, not a suggestion):
  the top index `docs/README.md` + the index of the area being changed `docs/pitfalls/<area>/README.md` + that area's design docs (`kb.required_docs`).
  Which area a file belongs to = the first matching rule in `devtools/lib/kb.py::ROUTES`; a new file that falls in no area only needs the top index (lint `unrouted` forces a rule to be added at pre-push).
  Writes outside the repo and non-write tools are not checked. "What must I read for this path": `devtools/kb which <path>` (§7).
- **Read = read in full** (`readgate.read_covers_file` / `bash_full_reads`): the Read tool on that file without offset / limit (or offset <= 1 and limit >= the file's line count);
  or a Bash whole-file reader (`readgate.FULL_READERS`: cat / bat / nl / less / more / view) on it (absolute path / relative path resolved against cwd / the same file via a symlink).
  "Mentioning the path" in a command does not count: `grep x <file>`, `sed -i … <file>`, `head -5 <file>`, Read with a limit are not full reads
  (lesson from the sibling harness: a session that writes is naturally full of "changed but never read" commands).
  Only tool_use counts, never tool_result -- the deny message prints the path, so scanning text would make the gate block only once.
- **Size**: every doc the read gate requires is under `doclayers` size control (`doclayers.size_governed`) and fits in one Read; if too big, split it down as in `docs/design/doc-layers.md`.
- **Subagents**: scans `<session>/subagents/agent-<agent_id>.jsonl` (its own transcript), so it neither wrongly blocks subagents nor lets them borrow the main session's reads.
- **Nested worktrees** (`.claude/worktrees/<name>`): reading that worktree's own AGENTS.md / REVIEW_GUIDE.md also counts.
- **The right way**: Read first, then write. There is no other exit.

## 3. Combined Bash gate (one command goes through all five checks; any hit exits 2 and the message lists them all)

| # | Blocks | The right way | Rule |
|---|---|---|---|
| (1) | `--no-verify` (any git subcommand) / `git commit -n` / push·commit segments carrying env such as `SKIP*` `*_SKIP` `*_WARN_ONLY` `NO_VERIFY` `HUSKY=0` `PYTEST_ADDOPTS` (at segment start or exported in the same string, blocked even when the value is a variable) / `git -c core.hooksPath=` / `git config core.hooksPath <not githooks>` or `--unset` | Run the gate to completion; if red, fix it | `gatebypass.py` |
| (2) | `git push` `git commit` `pre-push` `setup-dev` not as the last pipeline segment; `pytest` / `python -m pytest` / `mutate` piped straight into `head`; a pipeline of `git rebase/merge/pull/…` followed by `&&` / an OR operator, or used as an `if` condition | Write to a file and check `$?`; or `set -o pipefail` in the same string; or plain `if cmd; then` | `pipeverdict.py` |
| (3) | `pkill` (by name / `-f` substring), `killall`, `pgrep` inside an `until`/`while` condition | Start children in their own process group and reap by pgid; long-running services go through pm2; a human picks the pid then `kill <pid>` | `procident.py` |
| (4) | Paired backticks in an expanding position (inside double quotes / an unquoted `<<EOF` body) whose content is not a command; always blocked when calling `local-llm` | Single quotes, `git commit -F <file>`, `--instruction @<file>`, `<<'EOF'` | `shellprose.py` |
| (5) | docs-sync: a `git commit` to this repo with behavior signals (added / removed code files under `src/` `bin/` `devtools/` `githooks/`, new `add_argument` flag, new `add_parser` subcommand / `choices`, new env key) but no `docs/**.md` (`docs/pitfalls/` doesn't count) | Add the design-doc change to the same commit; or a full message line `Docs-Sync: n/a — <real reason>` (via `-m '…'` or `-F <existing file>` so the gate can read it) | `docssync.py` + `commitview.py` |

Blind spots (stated honestly, not sealed): (1) doesn't see git launched inside `python -c` or non-Bash channels; (2) only looks at the Bash command string, not pipelines inside script files;
(3) the command position in `kill $(pgrep -f X)` / `pgrep -f X | xargs kill` / `bash -c "pkill …"` / `ssh h 'pkill …'` is not in this string, so it can't be seen
(**out of reach != allowed**); (4) `$(...)` is out of reach, and a first token of `$X` is allowed; (5) when the file set can't be computed (`cd $X`, variable paths,
a failed `git rm`) it doesn't judge -- `githooks/commit-msg` is the backstop.

## 4. Git hooks

- **pre-commit**: HEAD is detached -> refuse (the commit is on no branch and is lost at the next checkout); allowed while a rebase / merge / cherry-pick / revert /
  bisect is in progress. The right way: `git switch -c <branch>`.
- **commit-msg**: the **authoritative** docs-sync verdict -- at this point the index is exactly what is being committed (with `git commit <path>` git's temporary index
  is passed via `GIT_INDEX_FILE` and the rule uses it), and the message is that file (minus `#` comment lines). It can't be judged in pre-commit: the message
  doesn't exist yet there, so the trailer is invisible.
- **pre-push**:
  1. Empty stdin (already up to date / non-fast-forward rejected by git up front) or ref deletions only -> no tests (nothing will be pushed).
  2. Pushing `refs/tags/v*`: must be `vX.Y.Z`, must equal `src/local_llm/__init__.py::__version__` in that commit, and that commit's
     `CHANGELOG.md` must have `## X.Y.Z` (rule `release.py`); **and the commit must be on the remote `main` after this push** (`prepush.tag_on_main_problems`:
     uses main from the same push if present, otherwise asks `git ls-remote`; no remote main / tag pointing at a commit not merged to main / can't judge -> refuse.
     Pitfall card `docs/pitfalls/devtools/release-tag-must-be-on-remote-main.md`). The right way: push the tag after `git push origin <branch>:main`, or both at once:
     `git push origin <branch>:main vX.Y.Z`.
  3. Each pushed commit is `git archive`d into a temp dir (with `.venv` symlinked in) and `.venv/bin/python -m pytest -q -n 4` runs there;
     rc != 0 / timeout / no `N passed` in the output -> refuse. Uncommitted changes and untracked files in the working tree can't affect the verdict --
     so **tests must not depend on `.git` or untracked files**.
  4. **No switches at all**: reads no env; the child env strips `PYTEST_*` `PYTHON*` `GIT_*` (`childproc.clean_env`); the interpreter is pinned to `.venv`.
  When it's red there is exactly one way: reproduce locally with `.venv/bin/python -m pytest -q -n 4`, fix to green, then push.

## 5. In-repo lints (all in the full suite, always run at pre-push)

| Lint | What it checks | Rule | Escape hatch |
|---|---|---|---|
| `tests/test_doc_flag_parity.py` | `local-llm …--x` in `.md` must be accepted by the real parser at that subcommand level (full name); `devtools/mutate` and other CLIs use the union of their add_argument flags | `docflags.py` | In a code block `# docflags: ok(<real reason>)` / at line end `<!-- docflags: ok(<real reason>) -->` |
| `tests/test_doc_default_parity.py` | CLI defaults / numeric constants of `src/local_llm` modules restated in docs must match the code; claiming a flag default without a number needs an anchor | `docdefaults.py` | same as above |
| `tests/test_test_hygiene.py` | C1 bookkeeping false green / C2 self-contained / C3 module-level exit / C4 `dir=REPO` / C5 self-referential asserts / C6 asserting on raw source | `testhygiene.py` · `srccode.py` | `# testhygiene: ok(<real reason>)` at the top of the file; C5 line-level `selfref-ok` |
| `tests/test_atomic_write.py` | Files read by another process must not be written directly (named list + vocabulary discovery) | `atomicwritelint.py` | `# atomicio: ok(<real reason>)` on that line |
| `tests/test_doc_layers.py` | Bytes, lines and line length of AGENTS.md / REVIEW_GUIDE.md / doc-layers.md and the knowledge-base docs the read gate requires (`doclayers.size_governed`); line length of every md | `doclayers.py` | None (move content down, see `docs/design/doc-layers.md`) |
| `tests/test_release.py` | `CHANGELOG.md` has a section for the current `__version__` | `release.py` | None |
| `tests/test_pitfalls_index.py` | Every card in `docs/pitfalls/` has at least one `Lock: tests/<file>.py::<test function>` line and that `def` really exists (AST); every `docs/pitfalls/<area>/<x>.md` named in `src/` `docs/` exists | `pitfalls.py` | None (add a real lock; format in `docs/pitfalls/README.md`) |
| `tests/test_kb.py` | Knowledge-base structure: cards live in an area directory, `Also in:` names real areas, areas stay under their limits (card count / total bytes to read), every design doc belongs to an area, every code file hits a route, no dead routes, generated indexes are current | `kb.py` | None (split an area / add a route / `devtools/kb render`, §7) |
| `tests/test_md_tables.py` | Column counts of every md table in the repo (one extra bare pipe = that cell is silently dropped by the parser; ported from the sibling harness) | `mdtables.py` | None (write a literal pipe as `\|`) |

Every lint has a teeth test that "plants a bad example and must catch it". **False positive** -> use the escape hatch with a real reason; never delete / weaken a lint.

## 6. Mutation probe `devtools/mutate`

Answers exactly one question: **does this lock have teeth?** (put the bug back; the named tests must go red). Always mutates a copy of the repo (never the working tree).

```bash
devtools/mutate check --spec devtools/mutation-specs/locks.json          # validate anchors only
devtools/mutate run --spec devtools/mutation-specs/locks.json            # run everything
devtools/mutate run --spec devtools/mutation-specs/locks.json --only deploycfg-accepts-unknown-keys --json
```

Spec shape, verdicts (`red` good / `no-teeth` bad / `expect-miss` bad / `error` did not run) and exit codes: see the header comment of `devtools/lib/mutate.py`.
An anchor (`old`) must occur **exactly once** in the file; each test command first runs a baseline, and a non-green baseline marks the whole group `error`.
When writing a new lock: first write a spec proving it goes red, then commit. Example spec: `devtools/mutation-specs/locks.json`; locks for pitfall cards (`docs/pitfalls/`):
`devtools/mutation-specs/pitfalls.json` (each `why` starts with the card name).

## 7. Knowledge base `devtools/kb` (structure rules in `devtools/lib/kb.py`; the header comment has the full table)

```bash
devtools/kb which src/local_llm/serve/proxy.py      # which area this path belongs to and what the read gate requires (--json for machines)
devtools/kb render                                  # regenerate docs/README.md and area indexes after changing cards / the area table (no write if unchanged)
devtools/kb check                                   # structure lint (= the load-bearing part of tests/test_kb.py; rc 1 lists each finding)
```

- **Areas** (`AREAS`): an area = its index `docs/pitfalls/<area>/README.md` (generated) + its design docs (`Area.docs`, read in full by the read gate) + its pitfall cards.
- **Path -> area** (`ROUTES`): the first matching rule wins, specific rules go first; a new code file not covered by any rule -> lint `unrouted`.
- **Indexes are generated**: the top index and area indexes are computed from the area table + card titles / `Also in:` lines (hand edits are flagged red by `stale-render`); running render alone doesn't count as changing a design doc
  (`docs/README.md` is in `doclayers.NOT_FEATURE_DOC`, so it doesn't satisfy docs-sync).
- **Too many entries forces a split**: when an area's card count or "total bytes the read gate requires" exceeds `kb.MAX_AREA_CARDS` / `kb.MAX_AREA_READ_BYTES` (rationale in the header comment) -> split the area
  (add a row to `AREAS`, split `ROUTES`, `git mv` the cards into the new directory, render). Never raise the limits.
