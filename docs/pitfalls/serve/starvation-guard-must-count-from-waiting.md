# A starvation guard that only makes admitted work non-preemptible never fires while higher-priority requests keep the queue full

## Symptom (scheduler v1, found in review)
- Starvation guard v1: record `starved_since` when a background request is **preempted**; past the threshold, the next admitted background request is non-preemptible.
- As long as someone keeps interactive requests queued (two concurrent requests are enough), background work is **never admitted at all**, so it is never
  preempted => the clock never starts and the guard never fires. A one-off script: 179 interactive requests done, 0 background admitted,
  `starved_since` always empty. Unit tests were all green - they only built the happy path "admitted -> preempted -> past threshold -> admitted again".
- The flip side: the clock was cleared only when a background request finished -> after one preemption and half an hour of quiet, the next
  background request was judged "starved, non-preemptible" on arrival and blocked interactive traffic again.

## Root cause
The clock started from **our own action** (the preemption time), not from **the background request's own waiting**; "starved" only changed
treatment after admission, not admission order; and the state never expired.

## Rule
- The clock starts when the first unserved request of the current background demand episode **starts waiting** (`serve/sched.py::demand_update` / `starved`);
  if nothing has finished after `config.BG_STARVATION_S`, one of its background requests is **admitted ahead of the interactive queue**,
  is non-preemptible once admitted, and the clock resets when it finishes.
- No background request for `config.BG_DEMAND_GAP_S` = the demand episode ended (state expires); this gap must cover one "rejected -> come back after Retry-After" round trip.
- Releasing a preempted request does not count as "served".
- Three questions to ask when reviewing such a scheduler: does the clock have a value if it was never admitted? Can a starved request be **admitted first**? Does the starved state expire?

## Locks
- Lock: tests/test_sched.py::test_interactive_queue_never_empty_still_lets_background_through_after_the_window - built on the "never admitted" scenario
- Lock: tests/test_sched.py::test_starvation_expires_when_background_goes_quiet
- Lock: tests/test_sched.py::test_preempted_release_does_not_count_as_served_but_a_finished_one_does
- Lock: tests/test_sched.py::test_demand_gap_outlasts_the_retry_cycle_it_has_to_bridge

## Source
- agent-dev-harness review knowledge card `starvation-guard-that-only-protects-after-admit` (verified 2026-10-21, dev-review round 1)
- agent-dev-harness knowledge card `speculative-engine-is-serial-and-preempt-handoff-batches`, last item
