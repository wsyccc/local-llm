# Agent clients decide retryability from the **message text**: every retryable error from the proxy / relay must carry an English marker

Also in: serve

## Symptom
- Pi 1.4.0 running at background priority, preempted by an interactive request, received the proxy's in-stream error event
  `{"message": "<Chinese-only text: preempted by an interactive request>", "type": "overloaded_error", "code": 503}`
  — `type` / `code` were correct, yet Pi set `willRetry: false` and the whole agent session ended in error after 4.3 s (measured on friday).
- After the fix Pi did retry, but under cross load "the same turn was preempted on all 6 retries" and it gave up after 287 s: the 6 backoffs summed to less than the scheduler's anti-starvation window.

## Root cause
Pi's `pi-ai/dist/utils/retry.js::isRetryableAssistantError` only runs a regex over `errorMessage` (overloaded / rate limit / 429 / 503 / timeout …)
and ignores `type` / `code` / `retry_after`. A message with no English keywords = not retryable. Conversely, a terminal refusal message that contains digits may match the 429 / 503 regex and be treated as retryable.

## Rule
- Every message the proxy refuses / cuts goes through `src/local_llm/serve/proxy.py::client_message`, which wraps it as "English marker + status code + retry-after + human reason"
  (`busy_error_body` / `stream_error_event` both use it). ⛔ Do not bypass it when adding a new kind of refusal.
- The Pi relay (`src/local_llm/agent/pi/relay.py`) passes upstream 429 / 503 through verbatim; if the upstream stream breaks mid-way it emits an in-stream error with the English marker (`_emit_retryable`);
  when a case's budget is exhausted it returns 400 with ⛔ no digits in the message (`budget_verdict`).
- Pi's retry count must outlast the anti-starvation window (`config.BG_STARVATION_S`): set in `settings.json` by `src/local_llm/agent/pi/config.py::config_files`.
- This repo's client `local_llm.client` reads only `code` / `reason` / `retry_after` and is unaffected; this rule is for other clients.

## Locks
- Lock: tests/test_sched.py::test_proxy_errors_are_retryable_for_clients_that_only_read_the_message_text — expected regex copied verbatim from Pi's source
- Lock: tests/test_proxy.py::test_client_message_carries_an_english_retryable_marker
- Lock: tests/test_relay.py::test_upstream_503_passed_through_verbatim
- Lock: tests/test_relay.py::test_midstream_upstream_break_emits_retryable_error_event
- Lock: tests/test_relay.py::test_request_budget_refuses_with_non_retryable_400 — no digits in the refusal message
- Lock: tests/test_pi.py::test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server — retry count
- Mutation: `proxy-message-without-english-tag` in `devtools/mutation-specs/pitfalls.json`

## Source
- agent-dev-harness knowledge card `agent-clients-judge-retry-by-error-message-text` (verified 2026-10-22 E1, friday)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §5.4 (preemption and retry count), `docs/design/qwen-serve.md` §2.1 "error events in the stream"
