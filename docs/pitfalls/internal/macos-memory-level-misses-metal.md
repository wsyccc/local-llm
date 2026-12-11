# macOS "memory available": the memory-pressure measure ignores Metal memory, so a resident model looks like free memory

Also in: embedding

## Symptom
- On friday the Qwen engine's `footprint` was 32 GB (31 GB of it `IOAccelerator (graphics)` dirty pages), while at the same moment `kern.memorystatus_level` reported 93% free (≈59 GB).
  Using it to decide "will loading an embedding model squeeze the resident model" = overestimating by about 30 GB.
- Conversely, on an **ordinary machine**, summing `vm_stat` free + speculative + inactive + purgeable **misses reclaimable file cache** and under-reports by about half.
- In non-interactive environments (pm2 / launchd / `ssh host '<command>'`) PATH often lacks `/usr/sbin`, so a bare `sysctl` isn't found → unreadable.
- Returning 0 when unreadable: downstream reads 0 as the hardware fact "not enough memory" (the dev harness once recorded rusty as unable to launch a browser because of this).

## Root cause
`kern.memorystatus_level` (= the free percentage printed by `memory_pressure`) counts file cache as available (correct) but **doesn't count Metal dirty pages as used** (wrong).
`vm_stat`'s "not held by processes" measure (total − (anonymous − purgeable) − wired − compressor) does see the GPU-resident model.

## Rule
- "How much is really usable right now" = `src/local_llm/_internal/memprobe.py::available_mb`: the smaller of two measures (`mem_free_mb` / `mem_uncommitted_mb`).
- System commands always by absolute path (`memprobe.SYSCTL_BIN` / `VM_STAT_BIN`); total memory additionally has a zero-subprocess fallback via `os.sysconf`.
- Unreadable is always `None` (undecidable), propagated all the way (`serve/embedgate.py::usable_mb` returns None when it receives None). ⛔ Never coerce to 0.
- To measure what a resident model occupies, use `footprint`, not RSS (pitfall `macos-mps-memory-not-in-rss.md`).

## Locks
- Lock: tests/test_embedgate.py::test_available_mb_takes_the_smaller_of_the_two_measures
- Lock: tests/test_embedgate.py::test_vm_stat_uncommitted_by_hand
- Lock: tests/test_pitfalls_memory.py::test_memprobe_runs_system_tools_by_absolute_path_and_unreadable_is_none
- Lock: tests/test_pitfalls_memory.py::test_unreadable_pieces_stay_none_not_zero
- Mutation: `memprobe-bare-sysctl`, `memprobe-trusts-the-pressure-level` (`devtools/mutation-specs/pitfalls.json`)

## Source
- agent-dev-harness knowledge card `macos-available-memory-use-memorystatus-level` (verified 2026-10-21, with friday measurements added the same day)
- agent-dev-harness `docs/design/qwen-serve.md` §6 (measured memory with Qwen resident + 2 agent pods)
