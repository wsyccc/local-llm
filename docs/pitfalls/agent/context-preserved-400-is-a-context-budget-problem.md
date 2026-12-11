# An engine 400 "… context preserved." means one round of tool results blew the context; retrying will 400 again

Also in: client

## Symptom (2026-10-22, OpenCode spot check)
Mid-session, one request was answered by the **engine** (response header `server: mlx_vlm/0.7.9`, not the proxy) with
`400 {"detail":"Protected conversation leaves no room for a summary; original context preserved."}`; the client treated it as non-retryable, the session ended, and the final answer was empty.
Actual trigger: one round read a 20 KB and a 51 KB file **in parallel**, and the next request jumped from 9K tokens to 120 KB — all of the growth was "the latest batch of tool results", none of which may be compacted.

## Root cause
When a request exceeds the context limit, mlx-vlm compacts automatically: it keeps the system prompt + the latest user message + the last tool round-trip and summarizes only older history;
when the protected part **by itself** is over the limit ⇒ nothing to compact ⇒ this 400 (a family of 400 / 502 messages all contain `context preserved.`).
"The client compacts on its own" is no safety net: it decides from the previous turn's usage and can't react to a 20K+ jump in one round.

## Rule
- `context preserved.` = a context-budget problem, **not** a proxy / scheduling problem; the client does not retry 400-class errors (`client/core.py::classify_status` → `bad_request`).
- This library's client refuses over-long input against the server's window before sending (`context_overflow`, the pre-check in `Client._call`) instead of letting the engine compact.
- Real fix: a larger context (the cost of 64K is in `docs/models/qwen3.8-27b-8bit.md`) or reading files in chunks on the client side; Pi's compaction threshold = window − output cap − margin
  (`compaction.reserveTokens` in `agent/pi/config.py::config_files`).

## Locks
- Lock: tests/test_client.py::test_bad_request_is_not_retried
- Lock: tests/test_client.py::test_client_refuses_only_what_the_server_window_cannot_hold
- Lock: tests/test_pi.py::test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server

## Source
- agent-dev-harness knowledge card `mlx-vlm-auto-compaction-400-when-one-round-overflows` (verified 2026-10-22 E4)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §11.1
