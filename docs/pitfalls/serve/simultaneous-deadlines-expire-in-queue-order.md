# Queued requests whose deadlines hit at the same moment must expire together, in queue order, under the lock - not in whatever order their threads wake

## Symptom
Retry-After for queue timeouts must be staggered by queue position (earlier in the queue comes back sooner). Four requests expiring at the
same moment got `[120, 80, 120, 120]` instead of `[40, 80, 120, 120]` - the one at the head of the queue was sent to the back.
It stayed hidden because the test used `time.sleep(0.02)` between requests as a barrier, spreading the deadlines 20 ms apart and hiding the race window.

## Root cause
Each waiter did its own `cv.wait(timeout)`; on waking past its deadline it ended **itself** and computed its own Retry-After. Which thread wakes first is up to the OS.

## Rule
- When any deadline hits -> under the lock, `serve/sched.py::Scheduler._expire(now)` sorts **all** tickets with `now >= deadline` by seq and ends them
  in that order, computing each Retry-After in that order (`retry_after_estimate` / `stagger_eta`), then `notify_all`; other waiters see their
  outcome is already decided and return immediately. The ticket stores `deadline`.
- Ordering barriers in tests always wait on **state** (proceed only once the scheduler snapshot shows the request queued); never a fixed sleep - it hides real races.

## Locks
- Lock: tests/test_sched.py::test_simultaneous_rejections_are_told_to_come_back_staggered
- Mutation: `sched-expire-in-wake-order`

## Source
- agent-dev-harness knowledge card `simultaneous-deadlines-must-expire-in-queue-order` (verified 2026-10-22)
