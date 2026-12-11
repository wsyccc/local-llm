# Thinking levels are only low / medium / xhigh: high and minimal make the engine return 500

Also in: client, agent

## Symptom
- `reasoning_effort: "high"` / `"minimal"` → engine HTTP 500 (`raise_exception` in the Qwen3.8 chat template). Re-verified 2026-10-25.
- Clients such as Codex / Pi default to high ⇒ without mapping, every request returns 500.
- "low thinks shorter" doesn't hold: on three small problems low generated more than xhigh on two of them; the main lever for saving time is on / off, not the level.

## Root cause
Valid levels are a fact of the **model template**, not of the OpenAI protocol; every client has its own set of level names.

## Rule
- Valid levels come only from the server capability `model.thinking.efforts` (profile `src/local_llm/models/qwen3_8_27b_8bit.py::THINKING`); ⛔ clients / callers don't hard-code them.
- Client `src/local_llm/client/core.py::thinking_fields`: unknown level → ValueError (before sending).
- The Pi relay checks this run's level at `relay.Relay.start`; the Pi config `src/local_llm/agent/pi/config.py::thinking_level_map` maps Pi levels the server doesn't know to None.
- How to pick a level per task (short Q&A off, code changes medium): see `docs/design/agent.md`.

## Locks
- Lock: tests/test_client.py::test_thinking_fields_follow_the_server_capabilities
- Lock: tests/test_gideon_contract.py::test_req4_priority_on_every_call_and_thinking_levels_from_the_server
- Lock: tests/test_relay.py::test_start_refuses_thinking_or_priority_the_server_does_not_offer
- Lock: tests/test_pi.py::test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server

## Source
- Measured 2026-10-25; agent-dev-harness knowledge card `mlx-vlm-thinking-switch-is-a-top-level-field` (verified 2026-10-22)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §3 (data showing levels are not a hard budget)
