# Knowledge area embedding -- Embedding: gateway, worker, client, embedding model profiles

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/embedding.md`
- `docs/models/qwen3-embedding-0.6b.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/serve/embedgate.py`
- `src/local_llm/serve/embedworker.py`
- `src/local_llm/client/embed.py`
- `src/local_llm/models/qwen3_embedding_0_6b.py`
- `src/local_llm/models/bge_m3.py`

## Run at least these after a change

- `tests/test_embedgate.py`
- `tests/test_client_embed.py`

## Pitfalls in this area (2 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [batch-yield-retry-after-is-not-the-next-cycle.md](batch-yield-retry-after-is-not-the-next-cycle.md) | When batch embedding is told to yield (429 + Retry-After), `Retry-After` means "retry after this long", not "next cycle"; and check who you are yielding to before yielding |
| [macos-mps-memory-not-in-rss.md](macos-mps-memory-not-in-rss.md) | On Apple Silicon, MPS / Metal memory is not fully counted in RSS: measure peaks with `footprint`, not `ru_maxrss` / `ps` |

## Pitfalls from other areas that also apply here (cards that say `Also in: embedding`)

| Card | One line |
|---|---|
| [devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md](../devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md) | Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times |
| [internal/macos-memory-level-misses-metal.md](../internal/macos-memory-level-misses-metal.md) | macOS "memory available": the memory-pressure measure ignores Metal memory, so a resident model looks like free memory |
| [serve/health-probe-timeout-must-outlast-the-upstream-check.md](../serve/health-probe-timeout-must-outlast-the-upstream-check.md) | When probing a health endpoint that asks its upstream before answering, the probe timeout must clearly outlast that upstream timeout |
