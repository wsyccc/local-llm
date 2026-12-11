# "A counts only if it happens before B": checking the flag once more is not enough, the **setter** must take the same lock

## Symptom (agent-dev-harness code-review QA, 2026-10-24/25)
Cancellation was set by a signal handler; the verdict was written by another thread. Version 1 did not check for cancellation before
writing the verdict, so a verdict arriving after cancellation was accepted. Version 2 added "check once before writing", but the other
thread could still set the flag between the check and the write (reproduced by injecting the set right before the write line with
`sys.settrace`, scanning line by line).

## The same shape in this repo
The scheduler thread **preempts** a background ticket (flips "preempted", takes the "cut the engine connection" callback) while the
forwarding thread has just connected to the engine and is **registering** that callback.
If the two are not under one lock: the registrar reads "not preempted" -> the preempter flips the flag and sees no callback yet ->
the registrar registers. Nobody cuts the connection, the preempted background request keeps running on the engine, and the interactive request waits.

## Rule
- Preemption and registration share one lock on the ticket: `src/local_llm/serve/sched.py::Ticket._preempt` / `Ticket.set_cancel` both
  do "read -> write" inside `Ticket._lock` and call the callback outside the lock; registering on an already-preempted ticket cuts
  immediately. Result: under any interleaving the connection is cut **exactly once**.
- General rule: A's commit, B's flag set and the snapshot used to read the verdict must all be under the same lock; inside the lock only
  read/write fields - no I/O.
- How to test: use `sys.settrace` to inject the other side's action just **before** a given line of the target function, scanning every
  line; if the other side cannot get the lock, let it block and collect it at the end.

## Locks
- Lock: tests/test_pitfalls_serve.py::test_preempt_racing_the_cutter_registration_cuts_exactly_once
- Lock: tests/test_sched.py::test_preempted_before_connecting_cuts_as_soon_as_the_cancel_is_registered
- Mutation: `sched-cutter-registered-outside-the-lock`

## Source
- agent-dev-harness knowledge card `cancel-vs-result-needs-the-setter-in-the-same-lock` (verified 2026-10-25)
