# A speculative-decoding local engine is serial: keep the queue in the proxy, and never preempt the request that was just handed to the engine

Also in: models

## Symptom (2026-10-21 on friday, mlx-vlm 0.7.9 + DFlash 2)
1. **Serial**: after a 17-token Gideon request logged "Prefill started", it produced no output until the previous 8.9K-token request had finished prefill + decode (55 s).
2. **Batched together**: a background request preempted a few milliseconds after connecting had not yet been admitted into its own batch -> it landed in the
   same prefill batch as the request that preempted it, and the short request was **left-padded** to 13K and sat through the whole prefill
   (`Prefill completed … elapsed=56.9s rate=0.3 tok/s`).
3. A preemption that lands mid-prefill waits for the current prefill chunk to finish; the longer the chunk, the longer the interactive request waits.
4. When measuring fairness, a fixed foreground interval (one request every 8 s) phase-locks with a prefill chunk (~8 s), so every measurement is the worst case.

## Root cause
`generate/ar.py::BatchGenerator._next` does not admit new prefills while the speculative batch still has sequences => "continuous batching" in name only;
a request already in the engine's own queue can neither be reordered nor recalled by the proxy.

## Rule
- The proxy lets at most `serve/config.py::ENGINE_SLOTS` requests into the engine at a time; the rest queue in the proxy by priority, round-robin across callers (`serve/sched.py`).
- The engine's `--max-num-seqs` follows the slot count (`engines/mlx_vlm.py::argv`): even with two requests in the engine during a preemption handoff, they are not batched together.
- A background request that gets a slot waits `config.BACKGROUND_SETTLE_S` before connecting to the engine; if an interactive request arrives meanwhile it yields without ever reaching the engine.
- The prefill chunk size is the model profile's `PREFILL_STEP_SIZE` (`--prefill-step-size`).
- A client that stays connected but stops reading, blocking writes for `config.CLIENT_STALL_S` -> treated as disconnected and its slot is released (it must not hold the only slot forever).
- Measure fairness with `serve/fairprobe.py` (random jitter on the foreground interval).

## Locks
- Lock: tests/test_engines.py::test_vlm_engine_takes_as_many_sequences_as_the_proxy_has_slots
- Lock: tests/test_sched.py::test_background_that_is_preempted_before_connecting_never_reaches_the_engine
- Lock: tests/test_engines.py::test_vlm_engine_prefills_in_chunks_shorter_than_the_engine_default
- Lock: tests/test_sched.py::test_gideon_short_request_cuts_in_front_of_a_long_work_stream
- Lock: tests/test_sched.py::test_a_client_that_stops_reading_does_not_hold_the_only_slot

## Source
- agent-dev-harness knowledge card `speculative-engine-is-serial-and-preempt-handoff-batches` (verified 2026-10-21)
- agent-dev-harness `docs/design/qwen-serve.md` §2.4 / §9 (fair scheduling measurements)
