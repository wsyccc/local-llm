# Every call must pass an explicit priority: omitting it falls back to the caller's declared priority, and batch work jumps the queue

Also in: serve

## Symptom (measured 2026-10-25)
Gideon's batch / offline jobs did not send the `X-Qwen-Priority` header -> the proxy used Gideon's declared priority from the deploy config (interactive) -> these
long jobs went **ahead of** the work-side background jobs and even preempted running background streams; and since interactive requests never preempt each other,
short requests that someone was actually waiting on were blocked behind them.

## Root cause
For requests without a priority header the proxy falls back to `src/local_llm/serve/deploycfg.py::Caller.default_priority` to support old clients; that setting
means "what this caller usually is", not "what this request is". A caller with both interactive and batch work is necessarily wrong for half of them.

## Rule
- Client `src/local_llm/client/core.py::Client.chat` / `run`, `Client.embed`, the tool loop `agent/toolloop.run`, the Pi relay `relay.Relay`:
  `priority` is **required with no default**, accepting only the server capability `priorities`; every request carries the priority header (header name read from capabilities).
- Interactive priority is only for work someone is waiting on and that is short (size rule `client/core.py::ask_priority`; pitfall `shared-engine-probes-run-at-background-priority.md`).
- Never add a default for `priority` "for caller convenience" - that is exactly this pitfall.

## Locks
- Lock: tests/test_client.py::test_priority_has_no_default_and_unknown_priority_is_a_programming_error
- Lock: tests/test_gideon_contract.py::test_req4_priority_on_every_call_and_thinking_levels_from_the_server
- Lock: tests/test_client.py::test_request_headers_carry_key_priority_and_queue_budget
- Lock: tests/test_client_embed.py::test_bad_arguments_are_programming_errors
- Lock: tests/test_relay.py::test_start_refuses_thinking_or_priority_the_server_does_not_offer
- Mutation: `client-priority-gets-a-default`

## Source
- Measured 2026-10-25 (Gideon batch jobs jumping the queue); header comment of `src/local_llm/client/core.py` ("requirements from Gideon")
