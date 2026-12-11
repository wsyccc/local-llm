# A client that sends no output cap gets the engine's server default (2048): with thinking on, a turn is truncated and the client exits

Also in: client

## Symptom (2026-10-22, E2)
Codex sends no `max_tokens`, so the engine uses its server default of 2048; with thinking on, a turn exceeds it and is truncated → LiteLLM returns `incomplete: max_output_tokens` → Codex marks turn.failed and **exits**.
Also: when compaction threshold + output cap > context window, the turn just before compaction cannot fit at all.

## Root cause
The server's default output cap was sized for short, non-thinking answers; thinking tokens count as output too.

## Rule
- The Pi relay pins `max_tokens` on every request: adds it when missing, clamps it when above the cap (`src/local_llm/agent/pi/relay.py::rewrite_body`, cap `relay.MAX_TOKENS`);
  the Pi config also sets the output cap and `maxTokensField` (`agent/pi/config.py::config_files`).
- In this library's client `max_tokens` is required and has no fallback value (`client/core.py::check_args`).
- Compaction threshold = window − output cap − margin (`compaction.reserveTokens` in `config_files`).

## Locks
- Lock: tests/test_relay.py::test_rewrite_body_pure — adds max_tokens when missing
- Lock: tests/test_relay.py::test_thinking_fields_written_top_level_and_max_tokens_capped
- Lock: tests/test_pi.py::test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server
- Lock: tests/test_client.py::test_missing_decisions_are_programming_errors

## Source
- agent-dev-harness `docs/design/qwen-agent-eval.md` §5.2 / §8 (server-side `--max-tokens`)
- This repo: `docs/design/agent.md` §6, item 3
