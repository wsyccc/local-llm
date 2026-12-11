# -*- coding: utf-8 -*-
"""local_llm.serve.config -- the server's **protocol constants** (pure data + pure functions): paths, headers, priorities, queue / preemption / shutdown timings.

Three single sources of truth, don't mix them:
- **model facts** (window, thinking field, valid levels, vision, draft model, APC) -> `local_llm.models.<model>`;
- **how this machine runs it** (address, ports, allowlist, callers, where keys / logs live) -> deployment config `deploy/<machine>/serve.json` (`deploycfg`);
- **conventions the service applies to every deployment** (below) -> this module.
⛔ Docs / callers may only **point** here, never restate the numbers; the few cells callers need come from `GET /v1/capabilities` (`capabilities.build`).

## Topology
    caller ── http://<lan_addr>:<proxy_port>/v1/…  with `Authorization: Bearer <its own key>`
             └─ proxy (`proxy`): source IP ∉ allowlist -> 403; unknown key -> 401; per-caller queueing / accounting
                  └─ http://127.0.0.1:<engine_port>/v1/…  with the engine key (only the proxy knows it) ── engine (one resident instance)
                  └─ http://127.0.0.1:<embed_port>  on-demand embedding worker (`embedgate`)
                  └─ ssh <alias> fixed script -> SearXNG local to that machine (web search, `websearch`)
"""
from __future__ import annotations

from typing import Dict, Mapping, Optional, Sequence, Tuple

#: The engine / embedding worker listen only on loopback: the proxy is the only thing reachable on the LAN.
ENGINE_HOST = "127.0.0.1"

# ── paths ────────────────────────────────────────────────────────────────────
#: Paths the proxy lets callers reach (query string and trailing `/` stripped). ⛔ `/admin/*` (swap / unload model) and `/metrics` (cross-caller aggregate stats)
#: are never exposed: callers may only generate, not change the service.
FORWARD_PATHS: Tuple[str, ...] = (
    "/v1/chat/completions", "/chat/completions",
    "/v1/completions", "/completions",
    "/v1/messages", "/messages", "/v1/messages/count_tokens", "/messages/count_tokens",
    "/v1/responses", "/responses",
    "/v1/models", "/models",
)
#: Service capabilities (model facts + protocol constants, `capabilities.build`): no key needed (public facts only), still behind the source allowlist.
CAPABILITIES_PATH = "/v1/capabilities"
#: Paths answered without a key (status probes + capabilities).
OPEN_PATHS: Tuple[str, ...] = ("/healthz", "/health", CAPABILITIES_PATH)
#: Paths that take an engine generation slot (queued via `sched`); `/v1/models` and `count_tokens` take no slot and are forwarded directly.
GENERATION_PATHS: Tuple[str, ...] = (
    "/v1/chat/completions", "/chat/completions",
    "/v1/completions", "/completions",
    "/v1/messages", "/messages",
    "/v1/responses", "/responses",
)
#: Embedding request paths: **not** forwarded to the generation engine; handled by the on-demand embedding worker.
EMBED_PATHS: Tuple[str, ...] = ("/v1/embeddings", "/embeddings")
#: Web search path (`websearch.Gate`; only for callers with a `web_search` rule in the deployment config): **not** sent to the generation engine; goes over ssh to SearXNG on the NAS.
WEB_SEARCH_PATH = "/v1/web_search"
WEB_SEARCH_PATHS: Tuple[str, ...] = (WEB_SEARCH_PATH,)
#: Paths where the proxy translates the thinking field per the model profile's `wire` (OpenAI shape, thinking level at the request top level; `models.engine_body`).
#: Other generation paths (Anthropic-shape `thinking` block, Responses `reasoning`) are not translated: with no level set, the engine uses its default level (Strata's run config says `none`).
THINKING_WIRE_PATHS: Tuple[str, ...] = ("/v1/chat/completions", "/chat/completions", "/v1/completions", "/completions")
#: Paths using the Anthropic-shape SSE / error envelope (`event: error`); other generation paths use the OpenAI shape.
ANTHROPIC_PATHS: Tuple[str, ...] = ("/v1/messages", "/messages")

# ── priorities and queueing (logic in `sched`) ───────────────────────────────
#: How many generation requests the proxy lets into the engine at once. = 1: with speculative decoding on the resident profile the engine runs **batch by batch, serially** (mlx-vlm 0.7.9
#: `generate/ar.py::BatchGenerator._next` takes no new prefill while a speculative batch still has sequences; observed: a 17-token Gideon request waited for a previous 8.9K-token
#: request to finish completely before emitting anything, 55s). Extra requests only queue inside **the engine's own** queue -- the proxy can neither order nor preempt them => the queue lives in the proxy.
#: The engine is started with the same number (mlx-vlm `--max-num-seqs`).
ENGINE_SLOTS = 1
#: Request header: which priority this request has (only `PRIORITIES`; unknown -> 400, ⛔ never silently defaulted).
PRIORITY_HEADER = "X-Qwen-Priority"
#: Interactive: a person / a flow is waiting on it.
PRIORITY_INTERACTIVE = "interactive"
#: Background: nobody watching, but a flow waits on **every round** (agent sessions: each Pi step waits for the previous answer). Queued behind interactive; a **streaming**
#: one in flight is **preempted** when an interactive request arrives (the proxy drops its engine connection -> the engine cancels on the spot, measured ≤ one prefill chunk). Non-streaming ones cannot be preempted
#: (the engine ignores disconnects for non-streaming requests and generates the whole thing).
PRIORITY_BACKGROUND = "background"
#: Batch: throughput work -- bulk summaries, shadow replays, one after another, lateness is fine. Queued behind background; a **streaming** one in flight
#: is preempted by an arriving interactive **or background** request. Why this level exists: one cold batch prefill holds the only slot for 40–60s, while background only queues in the proxy for
#: `QUEUE_WAIT_MAX_S[background]` seconds -- with both at the same level, agent sessions mostly hit queue timeouts / preemption each round and end when retries run out (cross-load test on friday 2026-10-22,
#: `docs/design/agent.md` §5.3). Starvation protection still covers it (`sched.starved`, counted per "caller × priority").
#: Same word and meaning as the embedding batch level (`EMBED_PRIORITIES`, a different header): throughput work that yields.
PRIORITY_BATCH = "batch"
#: Priority order (earlier ones enter the engine first; an earlier priority can preempt a running streaming request of a later one, `sched.pick_victims`).
PRIORITIES: Tuple[str, ...] = (PRIORITY_INTERACTIVE, PRIORITY_BACKGROUND, PRIORITY_BATCH)
#: Max time queued in the proxy (seconds); not served by then -> immediate 503 + Retry-After ("full means immediate 429 / 503, no long queueing").
#: Interactive 10s: preemption frees the proxy slot immediately, so interactive only queues behind other interactive / non-preemptible requests; 10s lets a short interactive request
#: (0.6–3s when idle) finish queueing. The client's response-header wait = this cell + time needed after admission (`local_llm.client.header_timeout`).
#: Batch 30s: not urgent; queueing a bit longer saves a "rejected -> come back after Retry-After" round trip; usually just one agent round is ahead of it.
QUEUE_WAIT_MAX_S: Dict[str, float] = {PRIORITY_INTERACTIVE: 10.0, PRIORITY_BACKGROUND: 15.0, PRIORITY_BATCH: 30.0}
#: Request header: the longest the caller is willing to queue in the proxy (seconds, non-negative; can only shorten `QUEUE_WAIT_MAX_S`, never extend it). Unrecognized -> 400.
QUEUE_BUDGET_HEADER = "X-Qwen-Max-Queue-S"
#: The **floor** of `Retry-After` (seconds) when full (429) / queue timeout (503). The actual value estimates "how long until everything ahead is done" (`sched.eta_s` +
#: `sched.retry_after_estimate`), clamped to [this cell, `RETRY_AFTER_MAX_S`], then jittered by ±`RETRY_AFTER_JITTER` -- so requests rejected at the same moment
#: come back staggered (with a fixed value, 5 concurrent background requests: 4 got 503 + the same 20s, came back together and collided again).
RETRY_AFTER_S: Dict[str, int] = {PRIORITY_INTERACTIVE: 5, PRIORITY_BACKGROUND: 20, PRIORITY_BATCH: 20}
RETRY_AFTER_MAX_S: Dict[str, int] = {PRIORITY_INTERACTIVE: 30, PRIORITY_BACKGROUND: 120, PRIORITY_BATCH: 120}
RETRY_AFTER_JITTER = 0.25
#: Initial estimate of "how long a request holds the slot" (seconds; afterwards a moving average over finished requests, `HOLD_EWMA_ALPHA`). Background: real 18K-token input prefill ≈ 40s +
#: decode ≈ 35s -> 40; interactive: short requests 0.6–3s when idle -> 3; batch: one cold bulk-summary prefill of 12–15K tokens holds the slot 40–60s -> 50.
EST_HOLD_S: Dict[str, float] = {PRIORITY_INTERACTIVE: 3.0, PRIORITY_BACKGROUND: 40.0, PRIORITY_BATCH: 50.0}
HOLD_EWMA_ALPHA = 0.3
#: `Retry-After` (seconds) returned when a background / batch request is preempted by a higher priority.
PREEMPTED_RETRY_AFTER_S = 10
#: After getting the slot, background / batch requests pause this long (seconds) before connecting to the engine; if a priority that can preempt it (`sched.can_preempt`) arrives meanwhile -> it yields at once (503),
#: **never entering the engine**.
#: Why: a request just admitted and then preempted gets pulled into the same prefill batch as its preemptor (measured twice: the short request sat through a 13K prefill, 57s);
#: the engine takes ~60ms from receiving a request to batching it; pausing 0.2s keeps interactive arrivals in that window out of the engine.
BACKGROUND_SETTLE_S = 0.2
#: Max time (seconds) one write to the client may block; beyond that it's treated as a client disconnect (engine connection dropped, slot released) -- otherwise a connected but non-reading client would hold the only slot forever.
CLIENT_STALL_S = 30.0
#: Timeout (seconds) for the proxy's `/health` call to the engine before answering `/healthz`. ⛔ Whoever probes the proxy's `/healthz` must use a clearly longer timeout (`health.probe_timeout_s`
#: derives from it): with equal timeouts, engine unreachable -> the proxy hangs this long before answering 503, the prober times out first and reports "proxy answered, engine down" as "proxy unreachable".
ENGINE_HEALTH_TIMEOUT_S = 5.0
#: `retry_after` given to clients when the engine is unreachable / disconnects before a stream finishes (restart / crash) (cold load ~40–50s).
ENGINE_DOWN_RETRY_AFTER_S = 30
#: How the proxy winds down after a stop signal (SIGINT / SIGTERM) (`proxy.drain`): close the listener -> queued requests get 503 immediately -> in-flight ones get up to `PROXY_DRAIN_S`
#: -> anything unfinished is cut and gets a 503 (an error event in the stream / a 503 response if no headers were sent yet), all with `RESTART_RETRY_AFTER_S` -> then up to
#: `PROXY_CUT_GRACE_S` for the notices to be written. ⛔ `PROXY_DRAIN_S + PROXY_CUT_GRACE_S` must be < pm2's `kill_timeout` for the proxy (otherwise pm2 SIGKILLs first
#: and no notice gets out; locked by tests/test_deploy_files.py).
PROXY_DRAIN_S = 3.0
PROXY_CUT_GRACE_S = 2.0
RESTART_RETRY_AFTER_S = 3
#: How "stuck" is judged (`health.sched_problems`, feeds the persistent-failure gate; ⛔ alert only, never auto-cut):
#: · **streaming** requests: the proxy sees the stream => judged by "how long no byte has come from the engine"; the limit = time to first token for a full-window input (the same
#:   floor speed the client uses to estimate its first-byte timeout, `client.core.first_byte_timeout(window)`) + `SLOT_STALL_MARGIN_S` -- follows the window (`health.stall_alert_s`).
#:   Judging only by hold time would flag a legitimate long agent request (input near 64K + 8192 output ≈ 870s) as stuck.
#: · streaming requests also have a hard cap `SLOT_HELD_HARD_S`: still emitting but holding the slot for an hour = runaway (degenerate loop / absurd output cap).
#: · **non-streaming** requests: the proxy can't see progress, so only hold time `SLOT_HELD_ALERT_S` (sized for the longest non-streaming request on the work side; agent clients always stream).
SLOT_HELD_ALERT_S = 900.0
SLOT_STALL_MARGIN_S = 60.0
SLOT_HELD_HARD_S = 3600.0
#: Starvation protection (logic `sched.starved`): if a caller's background demand has had nothing finished since the **arrival** of its first unserved background request for longer than this (seconds) ->
#: one of its background requests jumps ahead of interactive (preempting a non-interactive stream holding the slot, `sched.can_preempt_hungry`), and once admitted it is **non-preemptible**.
#: Measured: with interactive arriving every 8s on average, only 1 of 35 long background requests finished.
BG_STARVATION_S = 300.0
#: No background request for this long (seconds) = the demand period is over and the starvation timer resets. ⛔ Must exceed the longest gap at which a rejected / preempted client comes back per Retry-After
#: (queue limit + `RETRY_AFTER_MAX_S` × (1 + jitter) / `PREEMPTED_RETRY_AFTER_S`, locked by tests/test_sched.py).
BG_DEMAND_GAP_S = 180.0

# ── machine-readable reasons for rejection / cut (the `reason` field of the error body; clients map it to `stop_reason`) ──
REASON_QUEUE_FULL = "queue_full"          # 429: this caller's pending requests hit its quota
REASON_QUEUE_TIMEOUT = "queue_timeout"    # 503: queued up to the limit without being served
REASON_PREEMPTED = "preempted"            # 503 / error in stream: preempted by interactive
REASON_RESTARTING = "restarting"          # 503 / error in stream: the proxy is shutting down (code swap restart)
REASON_ENGINE_DOWN = "engine_down"        # 503: engine unreachable (restarting / loading)
REASON_ENGINE_CUT = "engine_cut"          # error in stream: the engine disconnected before the stream finished
REASON_RATE_LIMITED = "rate_limited"      # 429: call cap within the time window reached (web search: per caller / whole service)
REASON_SEARCH_FAILED = "search_failed"    # 502: search backend broken (unreachable / timeout / non-2xx / not JSON / bad structure / too large)
REASON_SEARCH_INCONCLUSIVE = "search_inconclusive"  # 502: no results and some engine failed = can't tell whether there really are none (⛔ not "no results")
REASONS: Tuple[str, ...] = (REASON_QUEUE_FULL, REASON_QUEUE_TIMEOUT, REASON_PREEMPTED, REASON_RESTARTING,
                            REASON_ENGINE_DOWN, REASON_ENGINE_CUT, REASON_RATE_LIMITED, REASON_SEARCH_FAILED,
                            REASON_SEARCH_INCONCLUSIVE)

# ── usage log ────────────────────────────────────────────────────────────────
#: Usage log retention in days (one file per day; older ones are deleted at proxy start + on the first write of each day).
USAGE_KEEP_DAYS = 90

# ── on-demand embedding (dedicated small model, not the generation model; loaded on demand, not resident) ──
#: Request header: is this an "interactive query" or a "bulk indexing" request (bulk is gated and yields, see `embedgate.admission`).
EMBED_PRIORITY_HEADER = "X-Embed-Priority"
PRIORITY_QUERY = "query"
EMBED_PRIORITIES: Tuple[str, ...] = (PRIORITY_QUERY, PRIORITY_BATCH)
#: Accepted values of the `input_type` extension field (which ones each caller may use and its default -> deployment config `callers.<name>.embed`).
EMBED_INPUT_TYPE_NAMES: Tuple[str, ...] = ("query", "document")
#: Max tokens encoded per input (the tail is truncated beyond that).
EMBED_MAX_TOKENS = 1024
#: Items per encoding batch inside the worker (fp16 on MPS; peak memory measured at this size).
EMBED_BATCH = 16
#: Max inputs per request (bulk indexing chunks by it; a request is one serial unit in the worker, so too large makes interactive queries wait too long).
EMBED_MAX_INPUTS = 32
#: Max characters per input (guards against misuse).
EMBED_MAX_CHARS = 16000
#: Worker idle time before it exits on its own (seconds) = the model is not resident; the next request cold-starts it.
EMBED_IDLE_S = 600
#: Max time (seconds) the proxy waits for the worker to be ready (import torch + load weights).
EMBED_START_TIMEOUT_S = 120
#: Proxy-to-worker read timeout (seconds; one request is at most EMBED_MAX_INPUTS items × EMBED_MAX_TOKENS).
EMBED_TIMEOUT_S = 300
#: Available memory (MB) to keep free on the machine when loading / running bulk: if live available memory minus the worker itself is below this -> no load / bulk yields.
#: Basis: review after the 2026-12-06 rollout with oMLX resident Qwen4-35B-A3B-oQ8e (~39–43GB wired on a 64GB Mac):
#: the old 6144MB + 1.25×(5376MB) stacked into an 11.5GB cold-start threshold and falsely refused 12 times at 8.4–10.9GB available (real pressure only needs blocking at 5.3–6.4GB).
#: Recalibrated to 3584MB (3.5GB margin) + 1.05×(4516MB) = 8100MB (~7.9GB) cold-start threshold: still OOM-safe (blocks tight memory below 8.1GB) without hurting normal load.
EMBED_FLOOR_MB = 3584
#: Memory margin factor: `EmbedModel.peak_gb` is already the measured `phys_footprint_peak` of a full 32×1024 batch (4.2GB, not RSS),
#: so only a 5% (~300MB) buffer is added (4516MB), no longer a double-counted 25% (+1.1GB).
EMBED_MEM_HEADROOM = 1.05
#: How long to tell callers to wait when bulk is gated (seconds; `Retry-After`).
EMBED_BATCH_RETRY_S = 60
#: After a failed worker launch, no relaunch within this window (seconds): requests meanwhile get 503 + the last reason (⛔ don't make every query wait out another failed load).
EMBED_RESPAWN_BACKOFF_S = 60
#: Embedding reuses the generation scheduler (one slot = the worker is serial): queries use interactive, bulk uses background => queries go ahead of bulk; ⛔ no preemption.
EMBED_SCHED_PRIORITY: Dict[str, str] = {PRIORITY_QUERY: PRIORITY_INTERACTIVE, PRIORITY_BATCH: PRIORITY_BACKGROUND}
#: Priorities accepted by the embedding scheduler (`sched.Scheduler(priorities=…)`; the timing tables below are keyed by them).
EMBED_SCHED_PRIORITIES: Tuple[str, ...] = tuple(dict.fromkeys(EMBED_SCHED_PRIORITY.values()))
#: Max embedding queueing in the proxy (seconds): worker cold start measured 3.9s, one batch of 32 × 1024 tokens 6.3s => 30s covers one cold start + a few batches.
EMBED_QUEUE_WAIT_MAX_S: Dict[str, float] = {PRIORITY_INTERACTIVE: 30.0, PRIORITY_BACKGROUND: 30.0}
EMBED_RETRY_AFTER_S: Dict[str, int] = {PRIORITY_INTERACTIVE: 2, PRIORITY_BACKGROUND: EMBED_BATCH_RETRY_S}
EMBED_RETRY_AFTER_MAX_S: Dict[str, int] = {PRIORITY_INTERACTIVE: 30, PRIORITY_BACKGROUND: 120}
EMBED_EST_HOLD_S: Dict[str, float] = {PRIORITY_INTERACTIVE: 0.2, PRIORITY_BACKGROUND: 6.0}
#: The worker reads its key from this env (set by the proxy when launching it; value = the engine key, known only to the proxy and the local engine).
EMBED_WORKER_KEY_ENV = "LOCAL_LLM_EMBED_WORKER_KEY"


# ── web search (capability lives in this library, backend stays on the NAS's private SearXNG; design doc docs/design/websearch.md) ──
# Result-normalization cells mirror Gideon's existing behavior (`gateway/websearch.py`); backend location, concurrency and call caps live in the deployment config.
#: Max query length in characters (beyond that 400, ⛔ no truncation: a truncated query is not what the caller asked for).
WEB_SEARCH_MAX_QUERY_CHARS = 300
#: Max results per call.
WEB_SEARCH_MAX_RESULTS = 8
#: Max characters of each result's snippet / title (truncated).
WEB_SEARCH_MAX_SNIPPET_CHARS = 300
WEB_SEARCH_MAX_TITLE_CHARS = 150
#: Results whose URL exceeds this many characters are **dropped entirely** (⛔ no truncation: a truncated URL points elsewhere and would still be treated as a citable source).
WEB_SEARCH_MAX_URL_CHARS = 500
#: Max engines listed per result; max answers and characters per answer; max failed engines listed and total characters.
WEB_SEARCH_MAX_ENGINES = 4
WEB_SEARCH_MAX_ANSWERS = 3
WEB_SEARCH_MAX_ANSWER_CHARS = 200
WEB_SEARCH_MAX_FAILED_ENGINES = 10
WEB_SEARCH_MAX_FAILED_CHARS = 300
#: `safesearch` in the remote POST form (SearXNG: 0 off / 1 moderate / 2 strict). Measured on friday 2026-11-01: without it, 4 of 8 results for "Contoso card issuing API"
#: came from the bing engine and were adult sites; with 2 they were gone (bing still mixes in off-topic results, pitfall card
#: docs/pitfalls/websearch/searxng-bing-returns-off-topic-junk.md)。
WEB_SEARCH_SAFESEARCH = 2
#: Max bytes of backend answer body read: remote `read(MAX+1)` rejects beyond it; local stdout has the same cap (+ status-line margin), beyond which the whole process group is killed.
WEB_SEARCH_MAX_BYTES = 2_000_000
WEB_SEARCH_STATUS_SLACK_BYTES = 4096
#: Total limit for one search (ssh connect + remote SearXNG query + read back) (seconds) / ssh connect limit / remote SearXNG query limit.
#: Measured friday -> NAS at 0.9–1.2s per search (docs/design/websearch.md §9); the total limit mirrors Gideon's existing setting.
WEB_SEARCH_TIMEOUT_S = 30.0
WEB_SEARCH_SSH_CONNECT_TIMEOUT_S = 8
WEB_SEARCH_UPSTREAM_TIMEOUT_S = 20
#: The search gate reuses the generation scheduler (`sched.Scheduler`): a single priority (callers take turns, ⛔ no preemption); concurrency = deployment config `web_search.slots`.
WEB_SEARCH_SCHED_PRIORITY = PRIORITY_INTERACTIVE
#: Max queueing in the proxy (seconds; a search takes 1–2s, enough to clear a few ahead; not served -> 503 + Retry-After).
WEB_SEARCH_QUEUE_WAIT_MAX_S = 20.0
#: `Retry-After` floor / cap when rejected (seconds) and the initial "how long one holds the slot" estimate (seconds).
WEB_SEARCH_RETRY_AFTER_S = 2
WEB_SEARCH_RETRY_AFTER_MAX_S = 60
WEB_SEARCH_EST_HOLD_S = 2.0
#: Time windows for call caps (seconds): the deployment config's `per_min` / `per_hour` cells each map to one window (`websearch.rate_wait_s`).
WEB_SEARCH_WINDOWS_S: Dict[str, float] = {"per_min": 60.0, "per_hour": 3600.0}


def embed_need_mb(model) -> int:
    """How much available memory (MB) loading this embedding model needs (pure function)."""
    return int(round(model.peak_gb * 1024 * EMBED_MEM_HEADROOM))


# ── pure predicates ──────────────────────────────────────────────────────────
def priority_of(caller: str, header_value: Optional[str], defaults: Mapping[str, str]) -> Tuple[str, str]:
    """-> `(priority, error)`. Header absent -> the caller's declared priority (`defaults` = the deployment config's `caller_default_priority()`); present but unrecognized -> error
    (proxy answers 400). Caller declared no default -> error (⛔ never paper over "not declared" with a fallback level)."""
    v = str(header_value or "").strip().lower()
    if v:
        if v not in PRIORITIES:
            return "", f"{PRIORITY_HEADER} accepts only {' / '.join(PRIORITIES)}, got {header_value!r}"
        return v, ""
    if caller not in defaults:
        return "", f"caller {caller!r} declares no default priority (deployment config callers.{caller}.default_priority)"
    return defaults[caller], ""


def queue_budget_of(header_value: Optional[str]) -> Tuple[Optional[float], str]:
    """Header `QUEUE_BUDGET_HEADER` -> `(seconds or None = absent, error)`. Only finite non-negative numbers."""
    v = str(header_value or "").strip()
    if not v:
        return None, ""
    try:
        f = float(v)
    except ValueError:
        f = float("nan")
    if not (f >= 0.0 and f != float("inf")):
        return None, f"{QUEUE_BUDGET_HEADER} must be a non-negative number of seconds, got {header_value!r}"
    return f, ""


def route_of(raw_path: str) -> str:
    from urllib.parse import urlsplit  # noqa: PLC0415
    return urlsplit(raw_path or "/").path.rstrip("/") or "/"


def classify_path(raw_path: str) -> str:
    """→ "open" / "forward" / "embed" / "web_search" / "deny"。"""
    r = route_of(raw_path)
    if r in OPEN_PATHS:
        return "open"
    if r in FORWARD_PATHS:
        return "forward"
    if r in EMBED_PATHS:
        return "embed"
    if r in WEB_SEARCH_PATHS:
        return "web_search"
    return "deny"


def caller_for_hash(presented: str, hashes: Mapping[str, str]) -> str:
    """Key from the request -> caller name; unknown / empty -> "". The forwarding layer **stores hashes only**: compares sha256(key) against each caller's hash, constant-time each."""
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    if not presented:
        return ""
    got = ""
    h = hashlib.sha256(presented.encode("utf-8")).hexdigest()
    for caller, want in sorted(hashes.items()):
        if want and hmac.compare_digest(h, str(want).lower()) and not got:
            got = caller
    return got


def presented_key(headers: Mapping[str, str]) -> str:
    """Key from request headers: `Authorization: Bearer <k>` (OpenAI shape) or `x-api-key: <k>` (Anthropic shape)."""
    auth = str(headers.get("Authorization") or headers.get("authorization") or "").strip()
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return str(headers.get("x-api-key") or headers.get("X-Api-Key") or "").strip()


def peer_allowed(addr: str, allowed: Sequence[str]) -> bool:
    a = (addr or "").strip()
    if a.startswith("::ffff:"):
        a = a[len("::ffff:"):]
    return a in allowed
