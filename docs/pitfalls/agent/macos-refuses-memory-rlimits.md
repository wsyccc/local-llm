# macOS refuses to lower RLIMIT_AS / RLIMIT_DATA: the sandbox's memory cap must be enforced by the parent watching phys_footprint, with spikes missed by polling judged afterwards from the wait4 peak

## Symptom (measured 2026-11-01 on friday, macOS 27.0.1, Python 3.13.14)

- In the child, `resource.setrlimit(RLIMIT_AS | RLIMIT_DATA | RLIMIT_RSS, (256MB, 256MB))`, or lowering only the soft limit `(256MB, RLIM_INFINITY)`,
  all three raise `ValueError: current limit exceeds maximum limit` (the kernel returns EINVAL); the child can still allocate and fill 1 GB.
  ⛔ Swallowing that exception = silently having no memory cap.
- The parent reads the child's `phys_footprint` via libproc `proc_pid_rusage` every 20 ms, but actually gets a sample only every 50–100 ms (short sleeps get coalesced by the timer;
  sibling pitfall `docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md`). Code that allocates 512 MB in 90 ms and exits
  was never caught over the limit and was returned as ok.
- A 512 MB `bytearray` with only 1 byte written per page measured footprint 517 MB, resident 524 MB: pages that are almost all zeros still count (no discount for being compressible).

## Root cause

XNU's `setrlimit` does not support lowering these memory limits; macOS has no unprivileged per-process kernel memory cap. Parent polling only sees sampling instants.

## Rule

- The sandbox's memory cap = parent watchdog (`src/local_llm/agent/sandbox.py::_spawn`: read `footprint_bytes` every `POLL_S`, KILL the whole group when over)
  **plus** an after-the-fact check (`classify`: `ru_maxrss` from `wait4`, in bytes on macOS; over the cap is also `memory_limit` and the result is discarded). Both legs are required.
- The child's bootstrap only lowers CPU / file size / core (`src/local_llm/agent/sandbox_child.py::main`); ⛔ don't attempt the memory limits.
- Footprint unreadable (libproc missing) = memory can't be watched ⇒ `available()` reports unavailable; ⛔ never run without a memory cap.

## Locks

- Lock: tests/test_sandbox.py::test_memory_limit_kills_a_running_hog
- Lock: tests/test_sandbox.py::test_a_spike_that_finishes_between_two_samples_is_still_over_the_limit
- Mutation: `sandbox-memory-watchdog-never-kills`, `sandbox-memory-peak-ignored`

## Source

- Measured on friday 2026-11-01 (code sandbox; the `memory-held` / `memory-spike` probes of `local-llm sandbox check`)
- This repo: `docs/design/agent.md` §7
