# AGENTS.md -- local_llm navigation for AI agents

> **You are an agent about to change something in this repo / use one of its features.** This file is **navigation only**:
> which design doc to read for each feature and which hard gates apply.
> Details live in the design docs; this file keeps one line per item. Rules live in code; docs only point to them (see `REVIEW_GUIDE.md`).
> **No use before read**: before using a feature or changing a piece of code, read its design doc below **in full**. Acting without reading = editing from stale memory.
> **Read gate**: writing any file in this repo before this session has `Read` this file -> blocked by a hook (`Must read AGENTS.md before write`);
> writing `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` additionally requires reading `REVIEW_GUIDE.md` + the **knowledge base** in full
> (top index `docs/README.md` + the index of the area being changed + that area's design docs; `devtools/kb which <path>` lists them).
> This file has byte / line-count / line-length limits (lint `tests/test_doc_layers.py`, numbers in `devtools/lib/doclayers.py`);
> read `docs/design/doc-layers.md` before adding anything here.

---

## 0. What this repo is

A local LLM service on the LAN: the host keeps one generation model resident and loads embedding on demand; in front of it an
authenticating proxy issues per-caller keys, queues fairly and accounts usage separately. It also ships a stdlib-only client and two ways
to let the model use tools (tool loop / Pi). **The runtime uses the standard library only.**
Callers (a work-side dev harness, the Gideon home assistant) depend on this package pinned to a git tag. Human entry point: `README.md`.

| Directory | What it is | Design doc |
|---|---|---|
| `src/local_llm/serve/` | Server: engine launch, authenticating proxy, scheduling, usage, health checks, pf, probes | `docs/design/serve.md` · `docs/design/operations.md` |
| `src/local_llm/serve/deploycfg.py` + `deploy/<host>/` | Deploy config (one serve.json + pm2 file per host) | `docs/design/deploy-config.md` |
| `src/local_llm/client/` | Stdlib client (failure classes, retries, context budget, embedding) | `docs/design/client.md` · `docs/design/embedding.md` |
| `src/local_llm/agent/` | Tool loop / code sandbox (model writes Python to compute) / Pi agent integration / device-profile Pi tool loop | `docs/design/agent.md` · `docs/design/pi-loop.md` |
| `*/websearch.py` (serve · client · agent) | Web search: search gate in the proxy (NAS SearXNG), client, `web_search` tool for the model | `docs/design/websearch.md` |
| `src/local_llm/models/` · `engines/` | Model profiles (the **only** home of model facts) / engine adapters | `docs/models/<model>.md` |
| `src/local_llm/cli.py` + `bin/local-llm` | The single CLI entry point (`bin/local-llm --help`) | `docs/design/operations.md` |
| `devtools/` · `githooks/` · `.claude/settings.json` | Machine gates for coding discipline (not shipped with the package) | `docs/design/dev-gates.md` |
| `tests/` | Full test suite (network seal: loopback only) | `REVIEW_GUIDE.md` "Test hygiene" |
| Caller integration | Contract for external callers such as Gideon | `docs/integration/gideon.md` |

## 1. Hard gates (blocked with exit 2: follow the fix in the deny message, never work around it)

| Gate | When it blocks / the fix | Rule |
|---|---|---|
| Read gate `read_gate` | Writing to the repo without reading AGENTS.md in full; writing code without reading REVIEW_GUIDE.md + knowledge base (top index + area index + area docs) -> read first (`grep` / `head` / Read with a limit is not a full read) | `devtools/lib/readgate.py` · `kb.py` |
| Skipping / disabling checks `bash_gate` (1) | `--no-verify` / `commit -n` / `SKIP_*=1` / `HUSKY=0` / `-c core.hooksPath=` / changing hooksPath -> run the gate to completion; if red, fix it | `devtools/lib/gatebypass.py` |
| Pipe swallows exit code `bash_gate` (2) | Piping `git push` / `git commit` / `pytest` / `pre-push` output into `tail` etc. -> write to a file and check `$?` / `set -o pipefail` | `devtools/lib/pipeverdict.py` |
| Kill by process name `bash_gate` (3) | `pkill -f` / `killall` / `pgrep` in a loop condition -> use pid / process group / pm2 | `devtools/lib/procident.py` |
| Quoting long prose `bash_gate` (4) | Prose with backticks inside double quotes -> single quotes / `-F file` / `@file` | `devtools/lib/shellprose.py` |
| docs-sync `bash_gate` (5) + `githooks/commit-msg` | Behavior change without touching `docs/**.md` in the same commit -> update the design doc, or trailer `Docs-Sync: n/a — <real reason>` | `devtools/lib/docssync.py` |
| `githooks/pre-commit` | Committing on a detached HEAD -> `git switch -c <branch>` first | `devtools/lib/githookcli.py` |
| `githooks/pre-push` | Full test run on the pushed tree is red / pushing `vX.Y.Z` with a mismatched version or CHANGELOG, or the commit is not on remote main -> fix to green, then push | `devtools/lib/prepush.py` · `release.py` |
| In-repo lints (run in the pre-push full suite) | Doc flag / default parity, test hygiene, atomic writes, doc size, table column counts, knowledge-base structure (areas / routes / generated indexes), releases | `tests/test_doc_*.py` `test_kb.py` etc., see `docs/design/dev-gates.md` |

Wiring, per-rule criteria, legitimate ways through and known blind spots of every gate: `docs/design/dev-gates.md`. **On a new machine run `devtools/setup-dev` first** (creates .venv, installs test deps, sets `core.hooksPath=githooks`).

## 2. I want to change X -- what to read, what to run

**Read the knowledge-base top index `docs/README.md` first** (generated by `devtools/kb render`): per area it lists the design docs, pitfall cards and the minimum tests to run.
"Which area does this path belong to, what does the read gate want me to read" = `devtools/kb which <path>`; the area table and path rules live only in `devtools/lib/kb.py` (never copy them elsewhere).

- New pitfall -> `docs/pitfalls/<area>/<topic>.md` (format and area rules in `docs/pitfalls/README.md`), then `devtools/kb render`.
- Release: add `## X.Y.Z` to `CHANGELOG.md` (say whether callers must bump their pin), bump `src/local_llm/__init__.py::__version__` -> push main first, then the `vX.Y.Z` tag (pre-push checks all three).

## 3. Common commands

```bash
devtools/setup-dev                         # dev environment ready (idempotent); --check only self-checks
devtools/kb which src/local_llm/serve/proxy.py   # what the read gate requires before editing this file
devtools/kb render                         # regenerate knowledge-base indexes after changing cards / area table
.venv/bin/python -m pytest -q -n 4         # full suite (= what pre-push runs)
devtools/mutate run --spec devtools/mutation-specs/locks.json   # mutation probe: do the locks have teeth
bin/local-llm --help                       # this repo's CLI
```

## 4. Hard rules (full text of each in `REVIEW_GUIDE.md`)

1. Never `--no-verify` or any targeted gate disabling; a red gate gets fixed to green.
2. Changed behavior / flags / env / subcommands -> update the design doc (`docs/`) **in the same commit**; a new entry point gets **one line** here.
3. Runtime uses the stdlib only; model facts live only in model profiles; deploy config has no fallback defaults (missing = error).
4. Never print, log or snapshot into tests any key / plaintext secret (store sha256 only).
5. Tests never touch real services (network seal allows loopback only), use `tmp_path` for temp dirs, assert behavior not comments.
6. Reusable pitfalls go in `docs/pitfalls/<area>/` (not private memory; each card has a test lock, lint `tests/test_pitfalls_index.py` + `tests/test_kb.py`); releases update `CHANGELOG.md`.
7. Read the required knowledge-base docs in full before changing code (the read gate enforces it); the rules for LLM service / client code are in `REVIEW_GUIDE.md` "Writing LLM service / client code".
