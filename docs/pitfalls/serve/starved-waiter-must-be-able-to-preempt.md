# A starved request that only waits for a free slot (and never preempts) never catches up when others hold the slot longer than its queue limit

## Symptom (2026-12-02 on friday: the caller's health alert "background is starving: work/batch (starvation guard did not make it up)" for 11 minutes straight)
- Reconstructed from the usage log: Gideon's background streams (`agent.gmail-watch`) held the slot for 598 s / 464 s each; work/batch (`qwen-misc.core_prescreen`)
  arrived every 1-2 minutes from 15:48, each time waiting out the 30 s batch queue limit and getting 503. At 15:53:16 it had already hit the starvation
  threshold (queued ahead of interactive), but the slot was held by a long stream admitted at 15:53:01 -> 503 again.
  When the slot freed at 15:52:45, work/batch was not in the queue (it was outside waiting out Retry-After) and the next Gideon background request went straight in.
- Impossible to investigate afterwards: the proxy log had no scheduling / starvation / preemption records, and `starved` in the snapshot had already expired.
- Second layer: the long stream's own (gideon/background) pair also hit the threshold and was judged "starved" - so it became the "catching up, non-preemptible" pair, and the truly starved one could not preempt it.

## Root cause
- `src/local_llm/serve/sched.py::pick_victims` used to `continue` past starved waiters ("it waits for a free slot and goes first, it does not preempt"): this only holds when "others hold a slot for less than its queue limit".
- `src/local_llm/serve/sched.py::starved` only checked "nothing in this demand episode has finished since arrival", which also counted the pair that was **currently running**.
- Starvation was only evaluated at acquire / release: a queued request that became starved while waiting was never re-ranked.

## Rule
- A starved pair may preempt **across priorities** any running non-interactive streaming request (`src/local_llm/serve/sched.py::preemptions` / `can_preempt_hungry`; one cross-priority preemption per pair at a time);
  interactive, non-streaming and protected requests are still never preempted.
- The freed slot goes **first to the request it was freed for** (`src/local_llm/serve/sched.py::Scheduler._dispatch`): do not recompute starvation and re-pick after preempting -
  the preempted pair's queued siblings would "turn starved" and jump ahead, killing a stream for nothing.
- "One request currently running" = being served, not starved (`serving` in `src/local_llm/serve/sched.py::starved`); at the moment of preemption the pair's demand clock is
  **not reset** (its last arrival is set to the preemption time).
- A pair preempted for starvation is recorded as owed (`Scheduler._owed`): while owed, its admitted requests are `shielded` until they finish; the debt is cleared only when
  "a shielded request runs to completion and lasted at least max(wasted time, starvation threshold)" / the pair is quiet for `config.BG_DEMAND_GAP_S` / it hits `config.SLOT_HELD_HARD_S`.
  Do not clear on "the next request" (the pair's short requests use it up first), do not use "a time window since preemption" (the redo queues behind the preempter and siblings,
  so the window expires first), and do not compare only against wasted time (a long job preempted seconds in would be repaid by any short request) - all three were live-locks
  found in dev-review: the long job is preempted once per starvation window and never finishes.
  Cost: while shielded, other starved pairs only get in when the slot changes hands and they happen to be queued; worst case they wait for the whole repaid long job.
- A queued request that crosses the threshold (before its queue limit) is re-ranked on the spot (`src/local_llm/serve/sched.py::Scheduler.acquire`); on rejection, Retry-After is no later
  than the moment it would hit the threshold (`src/local_llm/serve/sched.py::come_back_by`; not capped while the pair has a request running).
- Scheduling events (admit / release / preempt / timeout / starvation start and end) are persisted (`src/local_llm/serve/usage.py::SchedLog`) and read back with `local-llm serve sched-log` - alerts can be reconstructed afterwards.
- Starvation is tracked per "caller x priority", not per request: if another request of the same pair finishes, the pair counts as served (the proxy cannot tell "this is a retry of the one just preempted" - the client changes seed on every retry).
- Questions to ask when reviewing a starvation guard: is the starved request **in the queue right now**? How long can another single request hold the slot, and is that longer than its queue limit? Does a pair currently holding a slot count as starved? Who gets the freed slot? Can the "debt" be cleared by some other request?

## Locks
- Lock: tests/test_sched.py::test_starved_batch_gets_the_slot_while_a_long_background_stream_never_lets_go
- Lock: tests/test_sched.py::test_a_starved_waiter_preempts_a_running_lower_or_higher_non_interactive_stream_by_hand
- Lock: tests/test_sched.py::test_a_queued_request_that_turns_starved_while_waiting_takes_the_slot_at_once
- Lock: tests/test_sched.py::test_rejected_batch_is_told_to_come_back_when_it_turns_starved
- Lock: tests/test_sched.py::test_starved_batch_cuts_a_long_background_stream_through_the_proxy_and_the_log_tells_the_story
- Lock: tests/test_sched.py::test_the_slot_freed_by_a_preemption_goes_to_the_one_it_was_freed_for
- Lock: tests/test_sched.py::test_a_long_request_redone_after_a_hunger_preemption_is_not_preempted_again
- Lock: tests/test_sched.py::test_a_waiter_past_its_deadline_does_not_preempt_on_the_way_out
- Lock: tests/test_sched.py::test_the_debt_outlives_a_late_redo_and_short_siblings_until_a_protected_run_pays_it_back
- Lock: tests/test_sched.py::test_a_long_request_preempted_seconds_in_is_not_paid_back_by_short_siblings
- Lock: tests/test_sched.py::test_preempting_a_long_runner_keeps_its_pairs_clock

## Source
- 2026-12-02 alert on friday; reconstructed from the usage logs `~/.local/state/qwen-serve/usage/{work,gideon}/2026-12-02.jsonl`, 15:30-15:56 UTC;
  design doc `docs/design/serve.md` §4.1. Earlier card on the same topic: `starvation-guard-must-count-from-waiting.md` (where the clock starts).
