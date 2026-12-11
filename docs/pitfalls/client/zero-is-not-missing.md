# Zero is a value, not "missing"; "unreadable" is None, not 0

Also in: serve, internal

## Symptom
- A caller's card summarization: `int(row.get("turn") or -1)` => turn 0 -> -1 -> filtered out as "missing"; the first and most important turn of every fragment never
  reached the summary, and the output gave no hint (the unit-test fixtures all happened to start at 1, so they stayed green).
- The opposite direction: memory unreadable returned 0 => downstream read it as the hardware fact "not enough memory"; usage unreadable recorded 0 => the rollup read it as "no tokens used".

## Root cause
`x or default` lumps 0 / "" together with None; "cannot tell" gets folded into a normal-looking number.

## Rule
- Values that start at 0 (seed, `Retry-After`, turn / index / offset) always fall back via `is None`: client `seed if seed is not None else random`
  (`src/local_llm/client/core.py::Client._attempts`), `backoff_s` honors `Retry-After: 0`, `error_fields` accepts `retry_after: 0`;
  the relay `relay.rewrite_body` respects a seed 0 that Pi pinned itself.
- Unreadable -> pass None all the way through (`_internal/memprobe.py`, `serve/usage.py::extract`).
- Fixtures include at least one value **starting at 0**.

## Locks
- Lock: tests/test_pitfalls_client.py::test_pinned_seed_zero_and_retry_after_zero_are_values_not_missing
- Lock: tests/test_usage.py::test_extract_missing_usage_is_none_not_zero
- Lock: tests/test_pitfalls_memory.py::test_unreadable_pieces_stay_none_not_zero
- Mutation: `client-seed-zero-swallowed`

## Source
- agent-dev-harness knowledge card `turn-zero-swallowed-by-or-default` (verified 2026-10-21)
- agent-dev-harness knowledge card `macos-available-memory-use-memorystatus-level` ("unreadable returns None, not 0")
