# Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times

Also in: serve, client, agent, embedding

## Symptom
- 2026-10-25 on friday, full test run inside a dispatched agent session: `tests/test_sched.py::test_over_cap_is_429_with_retry_after_reason_and_logged`
  red 3/3 alone and 2/2 in the full run (equally red on a clean origin/main, so not introduced by a change), green in a normal terminal. It failed on the last line:
  `assert ['admitted', 'full', 'timeout'] == ['admitted', 'admitted', 'full']` — the second request timed out in the queue.
- Measured in the same session: `time.sleep(0.05)` → 0.11–0.19 s, `sleep(0.25)` → 0.29–0.40 s, `sleep(0.005)` → 0.045 s; a single long sleep (1–3 s)
  overshoots only 0.08–0.15 s. (2026-10-22) the same thing was measured: about 85 ms oversleep on average, up to about 150 ms; process `pri` 20 (interactive processes: 31).
- Pushes were blocked: this repo's pre-push runs the full suite inside the dispatched session ⇒ the final push to main was blocked by this test.

## Root cause
- macOS applies timer coalescing to non-interactive processes such as dispatched sessions (it comes from the launchd role; raising thread QoS / `taskpolicy` doesn't undo it):
  **every** sleep / timed wait may wake up late, and the error accumulates per call.
- In the old test, "how long the first request stays busy" = fake engine `max_tokens` blocks × one sleep per block, and it had to satisfy **both** sides: run longer than "the second queues + the third gets 429",
  yet finish within the second's queue limit. The queue limit is an absolute deadline (`t.deadline` in `src/local_llm/serve/sched.py::Scheduler.acquire`),
  whose error is only the last wake-up and doesn't accumulate ⇒ the accumulated error of N sleeps broke it.
- Same family: judging "immediate" by **wall clock** that includes the fake engine's per-block sleeps (`took < x`), or judging "idle < a small constant" after a fixed sleep.

## Rule
- "While it is still running I do X, then let it go": hold the fake engine request on an event gate and release it after the assertions — the `HOLD` tag + `release` of `tests/test_sched.py::SerialEngine`
  (same pattern: `hold` in `tests/llmstack.py`, `gate` in `tests/test_embedgate.py`). ⛔ Don't rely on the total of "N blocks × gap".
- Wait for ordering by **state** (`tests/test_sched.py::_until` watches the scheduler snapshot / fake engine events), ⛔ not fixed sleeps.
- Judge "immediate / fast" with the scheduler's own `queue_wait_ms` (that column of the usage log) or the time between two fake engine events, ⛔ not wall clock including per-block sleeps;
  to judge "idle much shorter than held", compare with `age_s`, not a small constant.
- Keep the discriminating power: for every rewritten test first answer "how would it go red if broken" — the broken path should hit the queue limit / get the wrong status / miss an engine event, not differ by a few hundred ms of wall clock.
- Every fake service that sleeps on a cadence gets a `slack` knob and fixtures are parametrized with `exact` / `coalesced` variants (the latter oversleeps each sleep by
  `tests/helpers.py::TIMER_SLACK_S`), reproducing dispatched-session timer coalescing on any machine; existing examples: `fair` / `fair3` in `tests/test_sched.py`
  (`_timed_engine`, `SerialEngine.nap`). ⛔ Don't lower that value below the measurement and don't remove the `coalesced` variant.

## Locks
- Lock: tests/test_sched.py::test_over_cap_is_429_with_retry_after_reason_and_logged
- Lock: tests/test_sched.py::test_coalesced_variant_oversleeps_every_fake_engine_block
- Mutation: `fake-engine-hold-by-block-count`, `fake-engine-slack-dropped`, `fake-engine-coalesced-variant-zeroed`
  (`devtools/mutation-specs/pitfalls.json`)

## Source
- 2026-10-25 flaky-test investigation; this test is a port of the dev harness's
  `tests/test_qwenserve_sched.py`.
- Measured after the fix (friday): in a dispatched session `tests/test_sched.py` green 3/3, full suite green 3/3; in a temporary launchd job with `ProcessType=Interactive`
  (no timer coalescing, `sleep(0.05)` → 0.052–0.060 s) `tests/test_sched.py` green 3/3, full suite green 2/2; switching HOLD back to block counting
  → `coalesced` variant red 3/3, `exact` green (= the variant catches this kind of race on an ordinary machine too).
