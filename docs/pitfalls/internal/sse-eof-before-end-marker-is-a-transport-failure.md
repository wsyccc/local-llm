# A stream that ends before its end marker is a transport failure; end markers must be matched as **whole lines**

Also in: serve, client, agent

## Symptom
- A batch run of 30 batches on friday hit it 3 times: the streamed answer was closed by the other side before `[DONE]`, the client classified it `bad_response` (advice=fallback) → immediately fell back to Claude.
  All three matched **restarts** (twice a code-deploy restart mistakenly reloaded the engine too, once a proxy code-deploy restart).
- The end check used substring matching: if the answer text said "[DONE]" / "message_stop" / the bare word "error", a stream cut mid-way was treated as "finished"
  and no retryable error event was added — the session of a client that judges retries by message text (Pi) just died. (This repo's Pi relay used substring matching before 2026-10-25; fixed then.)

## Root cause
A bare EOF can't distinguish "the answer is broken" from "the connection dropped"; when the end marker appears inside a JSON string of `data: {...}`, substring matching can't distinguish "the text mentions it" from "the stream really ended".

## Rule
- Client: EOF before the end marker = `unreachable` (TRANSIENT, retried within budget; not retried once text was already handed to `on_delta`) — `client/core.py::_read_stream`.
- Middle layer (proxy): stream cut before its end while the client is still connected → append a 503 error event with `retry_after` (`serve/proxy.py::cut_notice` / `stream_error_event`);
  shutdown goes through `drain`, with a closing window shorter than pm2's `kill_timeout`. A bare EOF is left only for cases that can't be patched, such as SIGKILL.
- "Did it finish / is the last event an error" has exactly one criterion: `src/local_llm/_internal/sse.py::stream_finished` / `stream_errored` (compares end markers by **whole line**),
  shared by the proxy and the Pi relay (`agent/pi/relay.py::stream_finished`).
- When troubleshooting, align the client ledger, proxy usage log, engine log and pm2 log by time before concluding ("each side thinks the other dropped first" usually means mismatched lines).

## Locks
- Lock: tests/test_client.py::test_bare_eof_before_done_is_a_transport_failure_and_is_retried
- Lock: tests/test_sched.py::test_engine_that_drops_the_stream_gets_the_client_a_retryable_error_event
- Lock: tests/test_sched.py::test_stream_finished_matches_whole_end_lines_not_text_inside_the_answer
- Lock: tests/test_relay.py::test_answer_text_mentioning_the_end_marker_is_not_a_finished_stream
- Lock: tests/test_relay.py::test_midstream_upstream_break_emits_retryable_error_event
- Lock: tests/test_sched.py::test_drain_cuts_in_flight_streams_with_a_restart_notice_and_closes_the_queue
- Lock: tests/test_deploy_files.py::test_drain_window_fits_inside_pm2s_kill_timeout_for_the_proxy
- Mutation: `client-eof-is-bad-response`, `shared-end-marker-substring`, `relay-end-marker-substring`

## Source
- agent-dev-harness knowledge card `sse-eof-before-end-marker-is-a-transport-failure` (verified 2026-10-22)
- This repo, 2026-10-25: substring matching in the Pi relay's end check (fixed; criterion moved down into `_internal/sse.py`)
