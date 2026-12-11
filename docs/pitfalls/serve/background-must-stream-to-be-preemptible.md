# Background requests must be sent streaming: a non-streaming one cannot be preempted and the engine generates it to the end

Also in: client

## Symptom
- When an interactive request arrives and preempts background work, the proxy drops the connection of the background **streaming**
  request to the engine, and the engine logs `Generation cancelled` right away (1.1 s when cut mid-decode, at most one prefill chunk when cut mid-prefill).
  A **non-streaming** request whose connection is dropped is still generated to the end - the interactive request just waits.
- A request queued inside the engine's **own** queue is also generated in full even after the client is gone.

## Root cause
mlx-vlm runs non-streaming requests via `asyncio.to_thread(_blocking_generate)` in `openai.py` and never checks whether the connection
is still open; only the streaming path notices the client is gone (when writing back) and cancels.

## Rule
- Client: `priority="background"` is always sent as a stream, regardless of the caller's `stream` (`wire` in `src/local_llm/client/core.py::Client.chat` / `run`).
- The scheduler only preempts **background streams** (`src/local_llm/serve/sched.py::pick_victims`; the proxy gives non-streaming background tickets `preemptible=False`).
- Requests queue only in the proxy; the engine receives at most `config.ENGINE_SLOTS` at a time (pitfall `speculative-engine-is-serial-queue-in-the-proxy.md`).

## Locks
- Lock: tests/test_client.py::test_background_always_streams_and_the_proxy_sees_the_declared_priority
- Lock: tests/test_sched.py::test_pick_victims_only_background_streams_latest_started_first
- Lock: tests/test_sched.py::test_a_non_stream_background_request_is_not_cut_by_the_proxy
- Mutation: `client-background-sent-non-stream`

## Source
- agent-dev-harness knowledge card `speculative-engine-is-serial-and-preempt-handoff-batches` (verified 2026-10-21), items 2 and 4
- agent-dev-harness knowledge card `qwen-shared-engine-batch-callers-stream-and-defer` (verified 2026-10-21)
