# The engine ignores `chat_template_kwargs: {"enable_thinking": …}`: writing it does nothing

Also in: models

## Symptom
- Requests with `chat_template_kwargs: {"enable_thinking": true}` still did not think, and their prompt tokens were **identical** to thinking-off (E0 three-layer
  check: request body verbatim -> proxy only pins model -> engine prompt tokens match an offline render). Re-verified on 2026-10-25 with the same result.
- Before 2026-10-22 the service docs taught exactly this form, and the work-side client only wrote it => "explicitly disable thinking" had always been a no-op, unnoticed.

## Root cause
mlx-vlm 0.7.9 only reads the **top-level** `enable_thinking` / `reasoning_effort` / `reasoning.effort`; `chat_template_kwargs` never reaches template rendering.
(mlx-dspark reads both - do not generalize this to another engine when switching engine profiles. Strata reads it too: since 2026-11-29 the proxy, per the model
profile's `wire.drop_template_kwargs`, strips the thinking keys from it and rewrites them in the engine's own form => for callers it is still "writing it does
nothing", and the capability table still lists it under `ignored_fields`.)

## Rule
- The model profile's `Thinking.ignored_fields` records fields the engine ignores and exposes them to callers via `/v1/capabilities`.
- Client `src/local_llm/client/core.py::build_body`: any `forbidden_fields` (= capability `ignored_fields`) present in the request body -> ValueError;
  thinking is controlled only via the `thinking=` parameter (which writes the top-level field). Do not add it back "to be safe on both sides" - readers will think it works.
- The Pi relay `relay.rewrite_body` strips any `chat_template_kwargs` Pi sends.

## Locks
- Lock: tests/test_gideon_contract.py::test_req5_retries_reseed_unless_pinned_and_thinking_is_sent_the_way_the_engine_reads_it
- Lock: tests/test_client.py::test_request_body_is_explicit_and_passes_tools_through
- Lock: tests/test_relay.py::test_thinking_fields_written_top_level_and_max_tokens_capped
- Lock: tests/test_relay.py::test_rewrite_body_pure
- Lock: tests/test_models.py::test_engine_body_translates_the_callers_thinking_fields
- Mutation: `relay-keeps-ignored-fields`

## Source
- Measured 2026-10-25; agent-dev-harness knowledge card `mlx-vlm-thinking-switch-is-a-top-level-field` (verified 2026-10-22)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §3 (E0 three-layer check)
