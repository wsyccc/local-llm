# A top-level `reasoning_effort` alone turns thinking on: with thinking off, ⛔ never send a level field

Also in: client

## Symptom (measured 2026-10-25 against `10.0.0.9:18080`)
- A request with only top-level `reasoning_effort: "medium"` (no `enable_thinking`) → the response contains reasoning output = thinking is on.
- Neither field → no thinking (the server default is off, **not** Qwen3.8's official xhigh default).
- `enable_thinking: false` → no thinking.
⇒ Writing "thinking off but keep a level around" actually leaves thinking **on** — 5–10× slower while you believe it's off.

## Root cause
mlx-vlm 0.7.9's `server/request_normalization._build_gen_args` also reads the top-level level field as the switch.

## Rule
- The model profile records this fact: `src/local_llm/models/__init__.py::Thinking.effort_implies_on` (Qwen3.8 = True), passed to callers via `/v1/capabilities`.
- Client `src/local_llm/client/core.py::thinking_fields`: `thinking=None` → write only switch False, **without** a level field; on → switch True + level.
  `reserved_fields` in `build_body` stops `extra` from smuggling in level / switch fields.
- Pi relay `src/local_llm/agent/pi/relay.py::rewrite_body`: when this run has thinking off, it removes the level field Pi sent and writes switch False.

## Locks
- Lock: tests/test_client.py::test_thinking_fields_follow_the_server_capabilities
- Lock: tests/test_client.py::test_extra_cannot_smuggle_the_effort_field_or_a_seed
- Lock: tests/test_relay.py::test_thinking_fields_written_top_level_and_max_tokens_capped
- Lock: tests/test_models.py::test_qwen27b_facts_by_hand
- Mutation: `client-thinking-off-carries-effort`

## Source
- Measured 2026-10-25 (recorded in `models/qwen3_8_27b_8bit.py::THINKING` and `docs/models/qwen3.8-27b-8bit.md` §3.2)
- agent-dev-harness knowledge card `mlx-vlm-thinking-switch-is-a-top-level-field` (verified 2026-10-22 E0)
