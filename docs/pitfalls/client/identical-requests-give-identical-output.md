# Identical requests without a seed produce identical output word for word: retries must change the seed

Also in: agent

## Symptom
- Sending the same request repeatedly gives a word-for-word identical answer (re-verified 2026-10-25; measured in E0). => "send it again after a failure" returns the
  same result, so a retry is wasted; an agent stuck in a degenerate loop of "send the same command dozens of times" cannot break out by itself (hit in E1).

## Root cause
Sampling in the speculative-decoding profile uses position-determined random numbers; without a `seed` in the request it always uses the engine's default seed =>
same input, same output (even with temperature > 0).

## Rule
- Client `src/local_llm/client/core.py::Client._attempts`: if the caller did not pin `seed` -> draw a fresh random seed for **every attempt** (`Result.seed` records the
  last one sent); `run`'s correction round changes it too; if the caller pinned a seed (for reproducibility) -> use it every time. `build_body`'s `reserved_fields`
  forbid sneaking a seed in via `extra`.
- Pi relay `relay.rewrite_body`: requests from Pi without a seed get a random seed; a seed Pi pinned itself is not overridden.
- This is listed in the model profile caveats and exposed to callers via `/v1/capabilities`.

## Locks
- Lock: tests/test_gideon_contract.py::test_req5_retries_reseed_unless_pinned_and_thinking_is_sent_the_way_the_engine_reads_it
- Lock: tests/test_relay.py::test_every_pi_request_gets_its_own_seed_unless_pi_pinned_one
- Lock: tests/test_client.py::test_extra_cannot_smuggle_the_effort_field_or_a_seed
- Mutation: `client-reuses-the-first-seed`

## Source
- Measured 2026-10-25; agent-dev-harness knowledge card `mlx-vlm-thinking-switch-is-a-top-level-field` (verified 2026-10-22, "output is deterministic without a seed")
- agent-dev-harness `docs/design/qwen-agent-eval.md` §3 / §8 ("add a random seed to requests without one")
