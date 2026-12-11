# When batch embedding is told to yield (429 + Retry-After), `Retry-After` means "retry after this long", not "next cycle"; and check who you are yielding to before yielding

## Symptom (2026-10-22 on friday, the indexing cron job)
A cron job with a 15-minute budget per tick: over 23 consecutive ticks, 21 said "27B is generating, batch yields" and 2 said "heavy lock held", and **not a single text was encoded**; each tick took under 1 s.
The heavy lock was almost always held by the host's own full test run, while that lock was meant to protect the test runs inside agent pods.

## Root cause
- The caller gave up the whole tick on the first 429 ⇒ each cycle only looked at "is it idle right now" at the instant the tick started; periodic work can also phase-lock with periodic busy periods.
  `Retry-After` said 60 s, but the caller treated it as "come back next tick" (20 minutes).
- The yield criterion only looked at "the lock is held", not at who held it.

## Rule
- Server: a batch request that must yield gets 429 + `Retry-After` (`src/local_llm/serve/embedgate.py::admission`); the heavy lock yields only to pods' heavy work — read the holder card;
  holders whose `why` starts with a prefix in the deploy config's `heavy_lock_no_yield_why_prefixes` (the host's own full run) are not yielded to; card unreadable / another machine / that pid gone → undecidable = treated as busy
  (`embedgate.holder_yields` / `heavy_busy`). Generation in flight (`Settings.inflight`) still causes a yield.
- Client: a deferred batch is ⛔ not waited out inside the library; `retry_after_s` is handed back immediately (`client/embed.py::embed`) — the caller waits for it **within this tick's budget** and resends the same batch,
  with a bounded wait window (this tick's budget or the start of the next job it would crowd out, whichever is earlier); ⛔ don't promote it to "next cycle".

## Locks
- Lock: tests/test_client_embed.py::test_batch_deferred_is_handed_back_immediately_with_retry_after
- Lock: tests/test_embedgate.py::test_holder_yields_cases
- Lock: tests/test_embedgate.py::test_heavy_busy_reads_the_holder_card_from_the_deploy_config
- Lock: tests/test_embedgate.py::test_supervisor_sees_generation_in_flight
- Lock: tests/test_embedgate.py::test_admission_table

## Source
- agent-dev-harness knowledge card `yield-and-quit-cron-only-samples-the-start-instant` (verified 2026-10-25)
- agent-dev-harness `docs/design/session-vectors.md` §5.2
