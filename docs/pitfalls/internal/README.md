# Knowledge area internal -- Shared small parts: atomic writes, process tree, memory probing, SSE end detection, node lookup, row format

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- (No separate design doc for this area: the rules live in the cards below.)

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/_internal/**`

## Run at least these after a change

- `tests/test_pitfalls_memory.py`

## Pitfalls in this area (2 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [macos-memory-level-misses-metal.md](macos-memory-level-misses-metal.md) | macOS "memory available": the memory-pressure measure ignores Metal memory, so a resident model looks like free memory |
| [sse-eof-before-end-marker-is-a-transport-failure.md](sse-eof-before-end-marker-is-a-transport-failure.md) | A stream that ends before its end marker is a transport failure; end markers must be matched as **whole lines** |

## Pitfalls from other areas that also apply here (cards that say `Also in: internal`)

| Card | One line |
|---|---|
| [client/zero-is-not-missing.md](../client/zero-is-not-missing.md) | Zero is a value, not "missing"; "unreadable" is None, not 0 |
| [deploy/pm2-freezes-the-callers-env-into-the-app.md](../deploy/pm2-freezes-the-callers-env-into-the-app.md) | pm2 freezes the env of the shell that ran the command into the app: start it once from a Claude session and the session variables stay on the service forever, surviving restarts |
