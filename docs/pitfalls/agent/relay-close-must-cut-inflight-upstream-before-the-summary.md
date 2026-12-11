# When the local relay shuts down, cut the requests still waiting upstream and let them book before taking the summary — otherwise the engine works for nothing, the last request goes unbooked, and a deadline is reported as "model unavailable"

Also in: serve

## Symptom
- local_llm v0.5.0 device profile: Pi's previous request got a 503 from the proxy, and the wall clock ran out while the automatic retry was queued in the proxy. The watchdog reaped Pi, but `Relay.close()` only shut down
  the local server — the handler thread was still blocked waiting for response headers, so the request stayed queued and, when its turn came, still made the engine start generating; `session.run_once` also took `summary()` before `close()`,
  so `last` was the earlier 503 ⇒ `loop.classify` reported `model_unavailable` instead of `deadline` (found in dev review).

## Root cause
- `ThreadingHTTPServer.shutdown()` only stops the accept loop and doesn't touch in-flight handler threads; `http.client` blocked reading response headers / a stream wakes up only when its own socket
  is closed.
- The proxy dequeues a waiting request, or cancels a running engine request, only when it sees the connection drop (`client_gone` in `src/local_llm/serve/sched.py::Scheduler.acquire`,
  write-failure handling in `src/local_llm/serve/proxy.py`) — if the relay doesn't close, upstream assumes it still wants the answer.

## Rule
- The relay registers the upstream socket of every in-flight request (`src/local_llm/agent/pi/relay.py::Relay._arm`); `close()` first marks them "cut" and
  calls `shutdown(SHUT_RDWR)`, every request checks "cut" before sending (⛔ never push one more request into the proxy after shutdown), then the local server is closed and it waits at most `relay.CLOSE_DRAIN_S` for the cut requests
  to book — recorded as `relay.CLIENT_CLOSED` (Pi was already reaped; ⛔ not as upstream unreachable / broken stream).
- The summary is taken after `close()` (`src/local_llm/agent/pi/session.py::run_once`).

## Locks
- Lock: tests/test_relay.py::test_close_cuts_the_request_still_waiting_upstream_and_books_it
- Lock: tests/test_relay.py::test_request_caught_before_it_is_sent_is_not_sent_after_close
- Lock: tests/test_pi_loop.py::test_deadline_with_the_retry_still_in_flight_is_a_deadline_not_model_unavailable
- Mutation: `relay-close-leaves-inflight-upstream` / `relay-sends-after-close` /
  `relay-books-abort-as-upstream-failure` / `session-summary-before-close` in `devtools/mutation-specs/pitfalls.json`

## Source
- local_llm v0.5.0 device-profile dev review, round 2; fixed 2026-11-02 (v0.5.1).
