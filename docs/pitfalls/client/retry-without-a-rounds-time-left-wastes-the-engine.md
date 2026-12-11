# Starting another attempt with only tens of seconds left after a preemption / queue timeout wastes the engine: a thinking round cannot finish and is cut by the budget - background batch callers pass `min_attempt_s`

## Symptom
- 2026-11-06 on server, a caller's chat drafting (`Client.run(..., priority="background", thinking="medium", budget_s≈599)`): in the `attempts` of the model-call
  ledger, one call was preempted by interactive work (after running up to 271 s), hit a 503 queue timeout, backed off, and then started another attempt even with
  only 6-250 s left; a thinking round needs 300 s or more => that attempt was always cut by the total budget (`timeout`, "total budget spent"), the whole output
  discarded and the engine's work wasted.
- "This request ran N s" in the caller's log was only the last attempt's duration; it did not show that earlier attempts had eaten the budget.

## Root cause
The only retry threshold was the library floor `src/local_llm/client/core.py::MIN_ATTEMPT_S` (sized for the shortest "won't finish anyway" case); the library does
not know how long one round takes for this caller. `Client.run` used the same threshold before starting a correction round.

## Rule
- Callers whose attempts take longer than the library floor (background / batch, thinking, long output) pass `min_attempt_s` to `chat` / `run` (≈ their slowest round);
  the threshold check `core.attempt_floor` (the larger of it and the library floor) is used in `Client._attempts` (before backoff and after waking from it) and in
  `Client.run` (before the correction round).
- If there is not enough time, do not start: the retry path returns **the previous failure** (preempted / queue timeout = TRANSIENT + `retry_after_s`, the caller comes
  back next tick); the correction path returns `invalid_output` with the text blanked (a caller that wants to keep the first round and only redo the correction next
  tick records the first-round text in `validate`).
- Guarded only by the library floor, ignoring `min_attempt_s`: the first attempt and the capabilities-backoff before it (whether there is enough for the first attempt is
  the caller's decision when choosing `budget_s`), and the attempt right after a 401 key swap (the engine has not computed anything yet; blocking it would report a
  new key that was never sent as "still rejected after swapping keys" `auth`, and `auth` is in `CONFIG_FAILURES`, so batch callers would stop that tick).
- Do not fix this by raising the library's `MIN_ATTEMPT_S`: interactive callers have rounds of a few seconds and would stop retrying when they should.
- Known gap: between `run` deciding "there is enough for a correction round" and actually sending it, it still goes through routing / starting a forward / querying
  capabilities / fetching the key - the correction is the first attempt of its own `_call`, and those steps only honor the library floor. Normally that takes
  milliseconds (capabilities cached for `CAPS_TTL_S`, already queried in round one); if the capabilities cache has expired and the proxy is unreachable (capabilities
  backoff by `BACKOFF_S`), or starting the forward is slow, the correction may be sent with noticeably less than `min_attempt_s` remaining.

## Locks
- Lock: tests/test_client.py::test_preempted_retry_is_not_started_without_min_attempt_s_left
- Lock: tests/test_client.py::test_preempted_retry_still_runs_when_min_attempt_s_fits
- Lock: tests/test_client.py::test_retry_after_plus_min_attempt_s_beyond_the_budget_hands_back
- Lock: tests/test_client.py::test_a_backoff_that_overslept_does_not_start_an_attempt_under_min_attempt_s
- Lock: tests/test_client.py::test_401_rekey_attempt_is_not_held_to_min_attempt_s
- Lock: tests/test_client.py::test_401_after_a_backoff_still_sends_the_new_key
- Lock: tests/test_client.py::test_run_retry_is_held_to_min_attempt_s_too
- Lock: tests/test_client.py::test_run_skips_the_correction_without_min_attempt_s_left
- Lock: tests/test_client.py::test_attempt_floor_keeps_the_library_floor
- Lock: tests/test_client.py::test_min_attempt_s_must_be_a_positive_finite_number
- Mutation: `client-retry-floor-ignores-min-attempt-s` · `client-retry-floor-ignores-min-attempt-s-on-503` · `client-correction-floor-ignores-min-attempt-s` · `client-retry-wakeup-ignores-min-attempt-s`
  · `client-rekey-held-to-min-attempt-s` · `client-rekey-after-backoff-held-to-min-attempt-s` · `client-run-retry-ignores-min-attempt-s`
  · `client-wakeup-gate-drops-retry-after` · `client-no-room-correction-keeps-the-text`
  · `client-min-attempt-s-under-the-library-floor` · `client-min-attempt-s-accepts-nan`

## Source
- 2026-11-06: chat drafting on server, investigated through the caller's model-call ledger.
- Live check (2026-11-07, Mac mini directly to the friday proxy, 0.6.0 client, background priority + thinking medium, `budget_s=180`, `min_attempt_s=120`): with the
  engine busy, attempt 1 was preempted after 3.4 s and waited 10 s, attempt 2 hit the 15 s queue timeout and waited 27 s, attempt 3 timed out in the queue again;
  110 s left < 120 s => no 4th attempt, returned `unavailable` + `retry_after_s=21`, with `detail` ending in a note that it would have to wait 21 s, an attempt needs
  at least 120 s and only 110 s were left, so no further attempt was started.
