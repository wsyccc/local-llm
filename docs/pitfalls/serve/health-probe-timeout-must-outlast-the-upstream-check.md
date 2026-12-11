# When probing a health endpoint that asks its upstream before answering, the probe timeout must clearly outlast that upstream timeout

Also in: embedding

## Symptom (2026-10-21 on friday, first pf version incident)
The proxy asks the engine before answering `/healthz` (and returns 503 only after its own engine timeout). The first pf version
blocked the engine on loopback (drop), so the proxy answered only after the full timeout. Probing with `curl -m 5`, curl timed out
first and printed `000` - identical to "the proxy port is unreachable" - so the incident was recorded as "the allow rule did not take
effect", when most likely only the loopback rule was wrong.

## Root cause
Probe timeout <= the probed service's internal upstream timeout => "something behind it is down" looks like "the front door is unreachable".
Chaining one more upstream call into `/healthz` (e.g. also asking the embedding worker) would likewise make the probe time out first.

## Rule
- Every code path that probes `/healthz` derives its timeout from the proxy's engine timeout: `src/local_llm/serve/health.py::probe_timeout_s`
  (a multiple of it - never an independent number); the pf self-check `serve/pf.py::PROBE_TIMEOUT_S` uses the same derivation.
- Record "connect" and "wait for answer" separately: connect timeout = packets dropped (firewall); connected but no answer = waiting on
  something behind it (`pf.parse_curl`, local probe `_probe_local_http`).
- `/healthz` only reports the embedding worker's **last known** status and never asks the worker live (`embedgate.Supervisor.status`).
- The embedding client only requires the **connection** to succeed: a slow proxy answer means it is waiting on the 27B engine; send embeddings as usual.
- Probe commands meant to be pasted by a human use a timeout of 15 s or more (`docs/design/operations.md`).

## Locks
- Lock: tests/test_health.py::test_probe_timeout_outlasts_the_proxys_own_engine_timeout
- Lock: tests/test_pf.py::test_probe_timeout_outlasts_the_proxys_own_engine_timeout
- Lock: tests/test_proxy.py::test_hung_engine_reads_as_engine_trouble_not_as_proxy_unreachable
- Lock: tests/test_pf.py::test_parse_curl_tells_dropped_from_refused_from_hung
- Lock: tests/test_embedgate.py::test_status_for_healthz_never_calls_the_worker
- Lock: tests/test_client_embed.py::test_slow_healthz_is_a_live_proxy_not_unreachable
- Mutation: `health-probe-as-short-as-the-upstream-check`

## Source
- agent-dev-harness knowledge card `health-probe-timeout-must-outlast-the-upstream-check` (verified 2026-10-21)
- agent-dev-harness `docs/design/qwen-serve.md` §4 warning, `docs/design/session-vectors.md` §3 (`/healthz` does not ask the worker live)
