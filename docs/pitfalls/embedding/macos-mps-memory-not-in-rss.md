# On Apple Silicon, MPS / Metal memory is not fully counted in RSS: measure peaks with `footprint`, not `ru_maxrss` / `ps`

Also in: serve

## Symptom (2026-10-21 on friday, embedding worker, torch MPS)
Same process (after loading + encoding at full capacity): `ru_maxrss` 2,675 MB, `ps -o rss` 1,129 MB, `torch.mps.driver_allocated_memory()` 3,216 MB,
`phys_footprint_peak` from `/usr/bin/footprint <pid>` **4,215 MB**. The generation engine likewise: `ps` RSS 14 GB, `footprint` 32 GB.
Recording the peak from RSS = under-counting by half, so the memory admission gate can't do its job.

## Root cause
Metal (IOAccelerator) allocations are not in RSS; `driver_allocated_memory` covers only the Metal part, not the process total either.

## Rule
- Peaks in model profiles (`EngineProfile.peak_gb` / `EmbedModel.peak_gb`) are always `phys_footprint_peak` from `footprint`, measured after a **full-capacity request**;
  ⛔ there is no fallback value (constructing an unmeasured profile raises).
- How to measure: `serve bench` (`src/local_llm/serve/probe.py::footprint_bytes` / `parse_footprint`, absolute path `FOOTPRINT_BIN`).
- The worker's self-reported `rss_mb` is for humans only; memory decisions use the profile peak × margin (`serve/config.py::embed_need_mb`).

## Locks
- Lock: tests/test_probe.py::test_parse_footprint_and_swapouts
- Lock: tests/test_embedgate.py::test_embed_need_mb_by_hand
- Lock: tests/test_models.py::test_every_profile_has_a_measured_peak_and_a_known_engine

## Source
- agent-dev-harness knowledge card `macos-mps-memory-not-in-ru-maxrss` (verified 2026-10-21)
- agent-dev-harness `docs/design/session-vectors.md` §3.1
