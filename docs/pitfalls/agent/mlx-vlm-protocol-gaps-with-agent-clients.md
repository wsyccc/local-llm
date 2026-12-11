# Engine protocol gaps with agent clients: union-typed tool parameters crash streaming parsing mid-call; `/v1/responses` drops custom tools

Also in: models

## Symptom (mlx-vlm 0.7.9; 0.7.10 the same)
1. With `"type": ["integer", "null"]` in a tool parameter schema, a **streaming** request breaks in the middle of the tool-call arguments: a single `data: {"error": "unhashable type: 'list'"}`,
   no `[DONE]`. Non-streaming, or a single type, works. Hit by: Qwen Code's built-in `read_file` offset / limit; the client reports API Error and stops.
2. `/v1/responses` silently drops `type: "custom"` tools (Codex 0.163's apply_patch is freeform only) ⇒ the model never sees apply_patch and has to edit files via shell.
3. When a dead stream left by a killed client is still hanging in the engine, the next request may be cancelled as "normal finish, 0 tokens, [DONE]" (seen once; 16–24 attempts each on 0.7.9 / 0.7.10 did not reproduce it — inconclusive).

## Root cause
1. `tools/streaming.py::_xml_call` uses the value of `type` in a set lookup; lists are unhashable.
2. `server/responses_state.py::_response_tool_to_chat_tool` only recognizes function / shell / apply_patch.

## Rule
- This library's tool loop refuses union types before the loop starts (a programming error naming the tool and parameter): `src/local_llm/agent/toolloop.py::union_type_paths` / `run`
  (since 2026-10-25; background-priority requests are always streamed, so without the refusal they would always hit it). Optional parameters use a single type and stay out of `required`.
- Pi extension tools likewise use only string / integer / boolean.
- Clients that need the Responses protocol go through LiteLLM bridged to `/v1/chat/completions` (`docs/design/agent.md` §6).

## Locks
- Lock: tests/test_toolloop.py::test_union_typed_tool_parameters_are_refused_before_any_request
- Mutation: `toolloop-accepts-union-types`
- (Items 2 and 3 are engine behavior with no code surface here to lock; worked around via client configuration, see `docs/design/agent.md` §6)

## Source
- agent-dev-harness knowledge card `mlx-vlm-protocol-gaps-with-agent-clients` (verified 2026-10-22 E1)
- agent-dev-harness knowledge card `pi-extension-custom-tools-facts` (verified 2026-10-24), final section
- agent-dev-harness `docs/design/qwen-agent-eval.md` §4 / §8
