# A timeout message must name the limit that actually fired: when the remaining total budget is smaller than the per-phase limit, it is "budget spent", not "no new data for N seconds"

## Symptom
- 2026-11-01 on server, a caller's chat-drafting tick (`Client.run(..., stream=True, budget_s=600, thinking="medium")`): one batch took two rounds; the first round
  finished after 329 s and failed validation, and the correction round was cut at t=600 s. The client reported `timeout` with `detail` = "streaming: no new data for 60s".
- Reproduced on server with the same material, wrapping `_read_stream` with a probe that logged the arrival time of every `resp.read1`: about 5800 reads per round,
  the largest gap between chunks was 0.73 s, and the thinking section (`reasoning_content`) kept streaming normally - there was never "60 s without data";
  the total budget had run out. The caller followed the message and spent a long time investigating the proxy / thinking buffering.

## Root cause
Each wait is capped at `min(this phase's own limit, remaining total budget)` (`sock.settimeout(max(0.1, min(wait, left)))`), but the message after a timeout was
written only from the phase's own limit (`IDLE_TIMEOUT_S` / first byte / headers), without checking whether the remaining budget was what actually cut it.
The wait for response headers had the same shape.

## Rule
- Timeout messages come only from `src/local_llm/client/core.py::timeout_detail`; "was it the total budget" = `core.capped_by_budget` (the remaining budget when
  this wait's cap was set < this phase's own limit). If it was the budget -> the message starts with `core.BUDGET_SPENT` and says what it was still waiting
  for and how long ago the last stream chunk arrived; otherwise use the phase's own message.
- Only the message changes: the failure class stays `timeout` and is not retried (callers route on failure class - do not change the class just to make it "distinguishable").
- Callers that need to know "was it cut by the total budget" must not parse the message: compare `Result.duration_s` with the `budget_s` they passed.

## Locks
- Lock: tests/test_client.py::test_budget_cut_of_a_flowing_stream_says_budget_not_idle
- Lock: tests/test_client.py::test_timeout_detail_names_the_cap_that_actually_fired
- Lock: tests/test_client.py::test_first_byte_timeout_is_bounded_by_the_budget
- Lock: tests/test_client.py::test_a_real_stall_still_reads_as_no_new_data
- Mutation: `client-timeout-cap-ignores-the-budget` · `client-timeout-always-blames-the-budget`

## Source
- 2026-11-01: a backlog of chat-drafting jobs on server, plus a read-timing probe on server.
