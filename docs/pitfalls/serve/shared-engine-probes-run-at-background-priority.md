# Experiments and long jobs on the shared engine run at background priority - interactive requests never preempt each other

Also in: client

## Symptom (2026-10-22 on friday)
An experimental probe impersonating Gideon used interactive priority: while one 13K-token probe (32 s cold) was running, real Gideon
interactive requests could only fill the queue limit and get 503 (hit once at 16:15Z).
Likewise, while a long work-side request tagged `interactive` runs, Gideon can only wait.

## Root cause
The scheduler lets interactive requests preempt only **background streams**; interactive requests never preempt each other
(`serve/sched.py::pick_victims`). A long job at interactive priority cannot be made to yield by anyone.

## Rule
- Interactive priority is only for work that someone is waiting on and that is short: when the CLI is not given a priority it is chosen
  from the estimated engine time (`src/local_llm/client/core.py::ask_priority`, interactive only if <= the interactive queue limit);
  callers in code pass the priority explicitly (pitfall `every-call-must-carry-a-priority.md`).
- Experiments / load tests use dedicated temporary probe callers - one interactive probe in front plus one background probe
  (`serve/fairprobe.py::probe_pair`) - never borrowing a real caller's identity; when measuring cache behavior unrelated to priority,
  always use background priority (a real interactive caller will preempt it).
- When judging "a real interactive caller was slowed down", subtract the prefill of its own long input (looking only at the first token
  would count its own long input as being slowed down).

## Locks
- Lock: tests/test_client.py::test_ask_priority_follows_the_size_of_the_request
- Lock: tests/test_live_probes.py::test_probe_pair_picks_one_interactive_and_one_background_probe_caller
- Lock: tests/test_live_probes.py::test_fairprobe_presses_with_temporary_probe_callers_not_a_real_identity
- Lock: tests/test_sched.py::test_pick_victims_only_background_streams_latest_started_first

## Source
- agent-dev-harness knowledge card `shared-engine-experiments-probe-at-background-priority` (verified 2026-10-22, E3), items 1 and 2
- agent-dev-harness `docs/design/qwen-serve.md` §2.4 warning "interactive requests never preempt each other"
