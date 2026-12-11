# A non-streaming request's response headers arrive only after the whole generation: a header timeout sized for prefill alone falsely times out any slightly long answer

## Symptom
- 2026-10-21 server -> friday: a context estimated at 11.8K tokens with a ~200-token decision JSON as the answer, `stream=False`, gave `failure=timeout` after 79 s
  ("first-byte timeout"); the same input with `stream=True`: first byte at 29 s, done at 46 s, valid.
- The same day a dependency audit of 37 items (non-streaming) judged only 15; the rest were "first-byte timeout" and proxy 503s - the engine was busy with another
  caller, and queueing + prefill + full decode all landed in the header wait.
- The other half: when the caller's header wait <= the proxy's queue limit, the client times out first and never receives the proxy's 503 with `Retry-After`, so it can only record `timeout`.

## Root cause
OpenAI-compatible engines send response headers for non-streaming requests **only after generation finishes**; the old client gave the header wait only the
"first byte" part (prefill estimated from the input), ignoring queueing and decoding.

## Rule
- Header wait limit `src/local_llm/client/core.py::header_timeout` = the server capability's queue limit for that priority + `after_admit_s` (streaming = first byte;
  non-streaming adds the full generation `max_tokens / DECODE_TPS_FLOOR`), all clamped to the caller's `budget_s`.
- Every request carries a queue budget header (`queue_budget_s` = remaining budget - `after_admit_s`): if the proxy has not admitted it by then it returns 503
  (TRANSIENT) right away, instead of burning the budget while queued.
- Calls whose output may run to several hundred tokens or more should use `stream=True` (background priority always streams anyway; pitfall `background-must-stream-to-be-preemptible.md`).

## Locks
- Lock: tests/test_client.py::test_non_stream_waits_for_the_whole_generation_not_just_the_first_byte
- Lock: tests/test_client.py::test_admitted_at_the_end_of_the_queue_still_gets_a_full_prefill_window
- Lock: tests/test_client.py::test_header_timeout_is_queue_wait_plus_the_engine_part
- Lock: tests/test_client.py::test_queue_budget_header_is_what_is_left_after_the_engine_part
- Mutation: `client-nonstream-header-wait-is-first-byte-only`

## Source
- agent-dev-harness knowledge cards `localllm-nonstream-first-byte-includes-generation` (verified 2026-10-21) and `qwen-shared-engine-batch-callers-stream-and-defer` (verified 2026-10-21)
- agent-dev-harness `docs/design/qwen-serve.md` §2.1, the warning in the "429 / 503" cell
