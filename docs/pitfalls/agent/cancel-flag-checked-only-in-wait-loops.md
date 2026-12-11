# A cancel flag checked only inside wait loops lets new work start after the stop signal

## Symptom (reproduced during acceptance, 2026-10-24)
The signal handler only calls `cancel.set()`; the actual stop is checked in various polling loops. The gap is **the moment before starting new work**: once the first command finishes (or is reaped), the next one still starts and still returns ok.
Blocking points missed the same way: blocking `subprocess.run(timeout=<long>)`, blocking `flock(LOCK_EX)` (waiting on the install lock while someone else installs), third-party blocking functions, and the moment before a side-effecting stage.

## Root cause
Cancellation is only seen where code is already waiting; every "spawn a child / send a request / enter the next stage" is a window.

## Rule
- Running Pi once: check `cancel` **before** starting Pi and don't start if set (`src/local_llm/agent/pi/runner.py::run`); while running, poll cancel / wall clock / the caller's stop, and reap the whole process group.
- Installing Pi: the install lock uses `LOCK_NB` polling + a cancellable wait (`agent/pi/install.py::_lock_with_cancel`); npm runs via `_internal/proctree.run` (cancel set before start → never starts; on timeout the whole tree is reaped).
- How to test: set cancel while step 1 is executing and assert that step 2 **never started** (record spawn calls); ⛔ asserting only that the final result is not ok is not enough.

## Locks
- Lock: tests/test_pi.py::test_pi_not_started_after_cancel
- Lock: tests/test_pi.py::test_pi_install_lock_wait_is_cancellable
- Lock: tests/test_pi.py::test_proctree_run_does_not_start_after_cancel_and_reaps_the_group_on_timeout
- Lock: tests/test_pi.py::test_run_honours_cancel_and_the_callers_stop
- Mutation: `pi-started-after-cancel`

## Source
- agent-dev-harness knowledge card `cancel-flag-checked-only-in-wait-loops` (verified 2026-10-24)
