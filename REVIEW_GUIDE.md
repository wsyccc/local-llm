# REVIEW_GUIDE.md -- read me before changing local_llm code

> **Who should read this**: any agent about to **change code / add a feature / change flags / fix a bug / write tests** in this repo (read gate: before writing `src/` `bin/` `devtools/`
> `tests/` `deploy/` `githooks/` `.claude/`, the session must have read this file in full + the required knowledge-base docs -- top index `docs/README.md`
> + the index of the area being changed + that area's design docs; `devtools/kb which <path>` lists them).
> **This file is a summary**: one paragraph + pointer per rule. Rules live in code (`devtools/lib/`); the list of machine gates and legitimate ways through is in
> `docs/design/dev-gates.md`. It has a size limit (`tests/test_doc_layers.py`); read `docs/design/doc-layers.md` before adding anything here.

---

## Rule 1 -- a judgment that can be Python is never prose

Any judgment that "might come out differently with another agent / another run" (parsing, selection, validation, retries, state) becomes deterministic Python + tests;
docs only **point to** the rule (`rule: devtools/lib/x.py`) and never restate it -- a restatement is a second source of truth that will drift. Bash is thin orchestration only
(`githooks/*` are thin shells that just pick the interpreter; the logic is in `devtools/lib/`).

## Rule 2 -- change something, change the docs in the same commit

Added / removed code files, new CLI flags, new subcommands, new env keys -> update that feature's design doc in the same commit (`docs/design/<feature>.md`,
`docs/models/<model>.md`; create one if missing). A new entry point gets **one line** in the matching `AGENTS.md` table (touching only AGENTS.md /
REVIEW_GUIDE.md / CHANGELOG.md / README.md does not count). Machine gate docs-sync (`bash_gate` early warning + `githooks/commit-msg` authoritative);
if docs are genuinely not needed -> a full-line trailer `Docs-Sync: n/a — <real reason, at least 4 characters>`. **No doc update = the change is not done.**

## Rule 3 -- exact values, no silent fallbacks

Choices (which profile, which port, which caller, what timeout) go into explicit constants in code / deploy config; deploy config **errors on a missing key**,
never quietly filling in a value in code (`deploycfg`'s "no fallbacks"). Numbers mentioned in docs either match the code or point to it
(lint `tests/test_doc_default_parity.py`, rule `devtools/lib/docdefaults.py`). Never write "depends" / "somewhere" / "a reasonable value".

## Rule 4 -- model facts live only in model profiles

Context window, thinking levels, vision support, engine parameters, measured speed... are written only in `src/local_llm/models/<model>.py` (engine profiles in
`src/local_llm/engines/`); the design doc `docs/models/<model>.md` records how they were measured and the decision history, with numbers pointing to the profile. Server capabilities
(`/v1/capabilities`) are computed from the profile; the client fetches them from the server -- clients / callers must never copy model constants.

## Rule 5 -- reuse first

Before writing "new" logic, grep `src/local_llm/_internal/` (atomic write `atomicio`, process tree `proctree`, memory probe `memprobe`, SSE end-of-stream rule `sse`...) and
`devtools/lib/` (shell lexing `shelllex`, git command scanning `gitscan`, comment stripping `srccode`). One rule per problem.

## Rule 6 -- reusable knowledge goes into this repo, not private memory

The next agent to change this repo probably isn't you. Pitfalls -> `docs/pitfalls/<area>/<topic>.md` (format and areas in `docs/pitfalls/README.md`; each card has a test lock that goes red,
lint `tests/test_pitfalls_index.py`; then `devtools/kb render`, lint `tests/test_kb.py`); feature behavior -> design doc; why the code is written this way -> code comments.
The knowledge-base structure (areas, path -> area, what the read gate requires, limits) lives only in `devtools/lib/kb.py`.

## Rule 7 -- self-heal when possible, otherwise fail loudly, never silently

What the program can figure out / retry / refresh, it does itself (idempotent + bounded); every failure branch it cannot handle must reach an alert / non-zero exit code and say
"who is blocked / what was tried / what a human must do". Fix priority: remove the root cause > self-heal > alert. "Can't tell" must never look like "passed".

## Rule 8 -- the runtime uses the standard library only

`dependencies = []` in `pyproject.toml` is a contract: callers installing this package by tag must not be dragged into any third-party dependency. Dev / test dependencies
go only into `requirements-dev.txt`; the embedding worker's torch lives in the host's own venv, not as a package dependency.

## Rule 9 -- never leak keys

No key / plaintext secret may be printed, logged, put in exception messages, test snapshots or doc examples. The server stores sha256 only (`serve/keys.py`);
the CLI has no way to print a key and must never get one; tests use throwaway fake keys.

---

## Writing LLM service / client code (rules 10-14; the rules and locks for each live in the area's pitfall cards, this is just the direction)

The "area" after each rule = `docs/pitfalls/<area>/README.md` (the read gate makes you read it anyway); one line per card there, each card has the rule, locks and source.

**Rule 10 -- the engine is a shared, serial resource that is expensive to reload.** Every call carries an explicit priority; background / batch calls stream only (non-streaming ones can't be preempted);
starvation guards count from "started waiting"; queued requests whose deadlines hit at the same moment finish in queue order under the lock; whoever sets preempt / cancel does so under the same lock; check for cancel before "starting new work";
speculative-decoding engines are serial, so the queue lives in the proxy; the engine is not auto-restarted (health check reports PENDING); experiments / long jobs on the shared engine use the background priority. Areas `serve` · `agent`.

**Rule 11 -- classify failures correctly, or retries are meaningless.** Retryable errors carry an English marker (some agent clients judge by message text only); a stream cut before the end marker =
transport failure (end markers match whole lines); a "context preserved" 400 is a context-budget problem and retrying will 400 again; non-streaming header waits include the full generation.
Identical requests without a seed give identical output => change the seed on every retry; 0 is a value, unreadable is None. Areas `client` · `internal` · `agent`.

**Rule 12 -- budget by the caller's packing window, not the engine window.** Calls that may be corrected reserve budget for the correction round up front; corrections rarely shorten output => split the batch;
don't estimate tokens as bytes / 4; agent clients must send an output cap. Window, thinking levels, vision support come only from the model profile / `/v1/capabilities` (rule 4). Areas `client` · `models`.

**Rule 13 -- thinking switches and engine protocol: trust only what was measured.** The thinking switch is a top-level field, the engine ignores `chat_template_kwargs`; no effort field when thinking is off;
the only valid levels are the ones the server reports; switching level mid-session invalidates the whole prefix cache; the request's `model` swaps the resident model; union types in tool parameters break streaming parsing.
**New** assumptions about engine behavior are measured on the background priority first, results (dated) go into the model profile / design doc, then code. Areas `models` · `agent` · `serve`.

**Rule 14 -- decide network routes by host name, don't discover them by timeout.** The proxy listens on the LAN address only; outside the allowlist is a silent drop, not a 403 => route by host name before sending;
when probing an endpoint that "asks upstream before answering", the probe timeout must outlast its upstream timeout; pf self-checks after install and reverts automatically if broken. Areas `serve` · `client` · `deploy`.

---

## Test hygiene (lint `tests/test_test_hygiene.py`, rule `devtools/lib/testhygiene.py`)

1. **Bookkeeping `check()` must have teeth**: append-without-raise = pytest reports all green (C1). Use `assert` directly.
2. **Test files are self-contained**: each file inserts `src/` (and any `devtools/lib/` it needs) into `sys.path` at the top (C2).
3. **No module-level `sys.exit`**: it breaks collection (C3).
4. **Temp dirs use `tmp_path` / the system TMPDIR**, never `dir=REPO` (C4).
5. **Expected values never come from the asserted object itself** (`assert x == x`, building the expected string from the function's own inputs) (C5).
6. **Assert code, not comments**: textual assertions on this repo's source go through `srccode.code_of` (strips comments and docstrings) (C6).
   Assert behavior rather than source text where possible; count rather than just check existence.
7. **Tests never leave the machine**: the conftest network seal allows loopback / unix sockets only; never touch real services on the host or read real deploy config.
8. **Every lock first answers "what production change turns it red"**, and you have seen it both red and green: `devtools/mutate` (mutation probe, runs in a copy).
Flagged by the lint wrongly -> `# testhygiene: ok(<real reason>)` within the first 50 lines (C5 uses the line-level `# testhygiene: selfref-ok(<real reason>)`);
never delete / weaken the lint.

## Commands and numbers in docs must be real

A `local-llm …--flag` written in `.md` must be accepted by `local_llm.cli.build_parser()` at **that subcommand level** (full name, no prefix abbreviations;
lint `tests/test_doc_flag_parity.py`); restated numeric defaults must match the code or carry an anchor (`tests/test_doc_default_parity.py`).
False positive: `# docflags: ok(<real reason>)` in the code block or `<!-- docflags: ok(<real reason>) -->` at the end of the line.

## Long prose into the shell: single quotes or a file

Backticks inside double quotes are executed by the shell as command substitution and the text silently disappears (e.g. a double-quoted commit message containing <backtick>x<backtick>). Use single quotes, `git commit -F <file>`,
`--instruction @<file>`, or a heredoc with a quoted terminator (`<<'EOF'`). Hard gate `bash_gate` (4).

## Files read by another process are always written atomically

One process writes, another reads (key hash cache, pf render bundle...) -> `local_llm._internal.atomicio.write_text_atomic`;
never write directly with `open(p, "w")` (lint `tests/test_atomic_write.py`, list `devtools/lib/atomicwritelint.py::GUARDED`).

---

## Definition of Done for a change (self-check before committing)

- [ ] Read the required knowledge-base docs in full (top index + area index + area docs; the read gate enforces it) and checked each pitfall card in the area;
      reused what can be reused (rule 5); judgments are in Python, docs only point (rule 1).
- [ ] Touched queueing / preemption / cancel / streaming (rule 10): concurrency tests lock whichever of "in order under the lock", "setter holds the lock", "check cancel before new work" apply.
- [ ] Touched failure classes / retries / budgets (rules 11, 12): every failure class has a test, retries change the seed, budgets use the caller's window; new engine assumptions have a measured source (rule 13).
- [ ] Changed behavior / flags / env / subcommands / new files -> design doc updated in the same commit, and one line in AGENTS.md if there is a new entry point (rule 2).
- [ ] No silent fallbacks; flags and numbers in docs match the code (rule 3 + the two doc lints).
- [ ] Model facts changed only in model profiles (rule 4); no third-party runtime dependency (rule 8); no key exit path (rule 9).
- [ ] Every failure branch: self-heals where it can, fails loudly where it can't (rule 7).
- [ ] Wrote / changed tests -> they pass the eight test-hygiene rules; new locks proven to have teeth with `devtools/mutate`.
- [ ] Full `.venv/bin/python -m pytest -q -n 4` is green (pre-push runs it again on the pushed tree); no `--no-verify`, no gate disabled.
- [ ] Reusable pitfalls written to `docs/pitfalls/<area>/` and `devtools/kb render` run; for a release, CHANGELOG.md has `## X.Y.Z` matching `__version__`,
      says whether callers must bump their pin, and main is pushed before the tag (pre-push checks).
