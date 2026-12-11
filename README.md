# local-llm

A self-hosted LLM **platform** for a small fleet of machines: one Apple-silicon host keeps a single generation model
resident, and an authenticating, preemptively scheduled reverse proxy lets several independent consumers share that
one engine safely, with per-caller keys, quotas, priorities and usage receipts. Around it sit a **stdlib-only Python
client** (typed failure classes, retries inside a time budget, context budgeting), an on-demand **embedding worker**, a
**web-search gate** with citation checking, a **sandboxed Python tool**, and a guarded bridge to the **Pi** coding
agent. The whole thing is ~14.7K lines of runtime Python with zero runtime dependencies, backed by ~16K lines of
hermetic tests (828 test functions, 1,166 collected cases) and a set of machine-enforced development gates.

Two very different consumers use it today: an **agent-dev-harness** (work-side automation: summaries, drafting,
agent tool loops, embeddings: long background and batch jobs) and **Gideon**, a personal assistant (short interactive
questions). The current host is `friday` (Mac mini M5 Pro, 64 GB) running **Qwen4-35B-A3B** on the **oMLX** engine;
earlier generations ran Inkling-2-Mini on Strata and Qwen3.8-27B on mlx-vlm, and every switch is backed by a measured
evaluation record in [docs/models/](docs/models/).

## At a glance

| | |
|---|---|
| Languages | **Python** (146 `.py` files: 60 in `src/`, 61 in `tests/`, 25 in `devtools/`); one **TypeScript** Pi extension (`guard_ext.ts`, 113 lines); one **JavaScript** pm2 ecosystem file; POSIX **sh** git-hook shims |
| Runtime code | ~14,700 lines of Python in `src/local_llm/` (+113 lines TypeScript) |
| Tests | ~16,000 lines; **828** `def test_` functions, **1,166** collected cases (parametrized); full suite ≈ 27 s with `pytest -n 8` |
| Dev tooling | ~5,500 lines of Python in `devtools/` (gates, hook logic, mutation probe, knowledge-base and doc lints) |
| Runtime deps | **None** (`dependencies = []` in `pyproject.toml`); the embedding worker's torch / sentence-transformers live in a separate host venv |
| Dev deps | `pytest`, `pytest-xdist`, `pytest-timeout` |
| Python | `>= 3.12` |
| Platforms | Server: macOS on Apple silicon (pf, `sandbox-exec`, Metal engines, pm2). Client: anywhere Python runs |
| Docs | 10 design docs (~2,100 lines), 6 model-evaluation records, 63 pitfall cards, a 17-release CHANGELOG (current `0.9.2`) |

## Why it exists

Local inference engines (mlx-vlm, oMLX, Strata, ...) accept **one** API key and serve requests first come, first served.
With two consumers talking straight to the engine, a 40–60 s batch summary could block an interactive question, one
leaked key exposed everything, nobody could tell who had used what, and every model swap meant editing every caller.
This repo turns "a model running on a Mac" into a shared service with identity, fairness, accounting and a stable
contract, so consumers integrate once and the platform owner can swap engines and models underneath them.

## Architecture

```mermaid
flowchart LR
  subgraph Consumers["Consumers (allow-listed LAN hosts)"]
    H["agent-dev-harness<br/>(work side)"]
    G["Gideon<br/>(life side)"]
    X["off-list host<br/>(client.reach: one-shot ssh -L)"]
  end
  H -- "Bearer key A<br/>X-Qwen-Priority" --> PF
  G -- "Bearer key B<br/>X-Qwen-Priority" --> PF
  X -. "via an allow-listed host" .-> PF
  subgraph Host["Inference host (macOS, pm2)"]
    PF["pf anchor<br/>serve/pf.py (kernel allow-list)"] --> P
    P["serve/proxy.py<br/>auth · sched.py · usage.py"]
    P -- "ENGINE_SLOTS, loopback" --> E["engine (engines/*)<br/>oMLX / mlx-vlm / mlx-dspark / Strata"]
    P -- "on demand, loopback" --> W["serve/embedworker.py<br/>(Qwen3-Embedding-0.6B)"]
    P -- "ssh, fixed script" --> S["serve/websearch.py → SearXNG<br/>(on the NAS)"]
    M["models/* profiles"] -.-> P
    D["deploy/friday/serve.json"] -.-> P
  end
```

### Lifecycle of one request

Rules live in `src/local_llm/serve/config.py` (protocol constants), `src/local_llm/models/<model>.py` (model facts)
and `deploy/<host>/serve.json` (host facts); `src/local_llm/serve/proxy.py` only carries them out.

1. **Source IP** must be in `allowed_peers` (403 otherwise). A macOS `pf` anchor rendered from the same config enforces
   the allow-list again in the kernel (`serve/pf.py`).
2. **Path class** (`config.classify_path`): open (`/healthz`, `/v1/capabilities`), forward, embed, web search, or deny
   (`/admin*` model swap and `/metrics` cross-caller stats are never exposed).
3. **Caller key**: `sha256(key)` must match the caller's stored hash (`serve/keys.py`). The proxy never holds plaintext
   caller keys; on a 401 the client refetches its key once (`key_fn(force=True)`) to survive rotation.
4. **Priority tier** from `X-Qwen-Priority` (`interactive` > `background` > `batch`). An unknown or missing value is a
   400, never a silent default.
5. **Scheduler** (`serve/sched.py`): per-caller `max_pending` → 429; otherwise queue for one of `ENGINE_SLOTS`. Higher
   tiers preempt lower ones mid-stream; a starvation guard lets a long-waiting lower tier through. Rejections are
   `429/503 + Retry-After` (jittered) with a machine-readable `reason` (`queue_full`, `queue_timeout`, `preempted`,
   `restarting`, `engine_down`, `engine_cut`, ...).
6. **Translate and pin**: the `model` field is pinned to the resident model (some engines would otherwise unload it),
   and the caller's thinking flag is rewritten into whatever wire format the current engine expects (model profile `WIRE`).
7. **Stream back** chunk by chunk (`_internal/sse.py` is the single "did the stream really finish" criterion), then write
   one metadata-only usage line to `usage/<caller>/<day>.jsonl` and scheduler events to `sched/<day>.jsonl`.

### Package layout

```
src/local_llm/
  models/     model profiles: the single source of truth for each model's facts (window, thinking dialect,
              vision, draft model, measured peak memory per engine profile)
  engines/    engine adapters (omlx, mlx_vlm, mlx_dspark, strata_inkling): argv/env, readiness, settings drift
  serve/      proxy, scheduler, key store, capabilities, usage log, pf rules, health/self-heal, embedding gate
              + worker, web-search gate, bench / fairness / isolation probes, engine auto-update
  client/     stdlib-only client: failure classes + advice, retries in a budget, context budgeting, embeddings,
              web search, reachability (direct vs one-shot ssh forward), key sources
  agent/      tool loop, sandboxed Python tool, web-search agent with citation check, Pi bridge
              (pinned install, config rendering, local relay, guard + TS extension, watchdog)
  _internal/  shared helpers: atomic writes, SSE end detection, process-tree reaping, memory probes
```

## Tech stack

| Technology | How / why it is used here |
|---|---|
| **Python 3.12+, stdlib only** | Proxy (`http.server` + threads), client (`urllib`), scheduler, sandbox. A hard requirement from consumers: `pip install` from a git tag with zero transitive dependencies |
| **oMLX** (current), **mlx-vlm**, **mlx-dspark**, **Strata** | Apple-silicon inference engines, one adapter file each under `engines/`; switching is a deploy-config change, not a client change |
| **Qwen4-35B-A3B** (MoE, built-in MTP); earlier Qwen3.8-27B, Inkling-2-Mini | Generation models, each described by a profile in `models/` holding measured numbers only |
| **Qwen3-Embedding-0.6B** via torch + sentence-transformers | On-demand embedding worker in its own venv (`serve/embedworker.py`), launched by the proxy, exits when idle |
| **Speculative decoding** (DFlash 2 draft models, MTP) | Chosen per engine profile; A/B'd with `serve/bench.py` |
| **xgrammar** | Strict `response_format: json_schema` on oMLX (evaluated in `docs/models/qwen4-35b-a3b-oq8e.md`) |
| **OpenAI-compatible HTTP + SSE** | The public wire contract for chat and embeddings; `GET /v1/capabilities` adds the facts callers must not hard-code |
| **macOS pf** | Kernel source-IP allow-list in a `com.apple/` child anchor, so `/etc/pf.conf` is never edited (`serve/pf.py`) |
| **macOS Seatbelt (`sandbox-exec`)** + `sys.addaudithook` | Two independent layers around model-written Python (`agent/sandbox.py`, `agent/sandbox_child.py`) |
| **pm2** | Runs the resident engine and proxy; `deploy/friday/ecosystem.config.js` is derived from `serve.json` (never repeats addresses/ports) |
| **SearXNG over ssh** | Private metasearch on the NAS, reached through a fixed remote script; results normalized and size-capped in `serve/websearch.py` |
| **Pi** (Node/npm, pinned) + **TypeScript** extension | Multi-step agent for read/edit/bash tasks; installed per user at a pinned version, every tool call vetted by a Python guard via `guard_ext.ts` |
| **pytest + xdist + timeout** | Hermetic suite with a loopback-only network seal and deterministic fakes |
| **git hooks** (`githooks/`) + **Claude Code hooks** (`.claude/settings.json`) | Docs-sync, detached-HEAD refusal, full-suite pre-push on the pushed tree; read gate and bash gate for AI agents |

## Highlights

### 1. Shared AI platform: one engine, many governed consumers

- **Per-caller identity, quota and accounting.** Each caller in `deploy/friday/serve.json` has its own key (only
  `sha256` stored, `serve/keys.py`), `max_pending` quota, default tier, embedding rules and usage log. Hashes are either
  set by ops (`serve keys set-hash`) or pulled periodically from the consumer via `hash_refresh_cmd`, so the platform
  never sees a plaintext caller key.
- **Capability negotiation instead of hard-coding.** `serve/capabilities.py` answers `GET /v1/capabilities` with
  window, thinking levels, vision and embedding facts, versioned by `API_VERSION`; `client/capabilities.py` refuses
  unknown versions (`incompatible_server`). `tests/test_gideon_contract.py` proves it by pointing the client at a fake
  proxy with *renamed fields and effort names*. Three production engines (mlx-vlm → Strata → oMLX) and three model
  families have been swapped in underneath the consumers this way.
- **Preemptive, starvation-safe scheduling** (`serve/sched.py`, ~590 lines of pure criteria locked by
  `tests/test_sched.py`): priority first, round-robin across callers within a tier, FIFO within a caller. Only
  *streaming* requests are preemptible. A "caller × priority" pair that has waited `BG_STARVATION_S` jumps ahead and is
  protected until done; a pair preempted on someone else's behalf carries a "debt" that shields it, which fixed a
  livelock found in review. `Retry-After` for rejected background work points exactly at when it becomes eligible to
  preempt.
- **Embeddings as a polite tenant** (`serve/embedgate.py`): interactive queries are always admitted; bulk indexing
  yields (429 + `Retry-After`) while the generation engine is busy, while the host's heavy-work lock is held by work
  worth protecting, or when free memory is below `EMBED_FLOOR_MB`. Memory is judged with `_internal/memprobe.py`
  because macOS memory pressure does not count Metal memory (a resident 32 GB engine reported "93 % free").
- **Shared web search** (`serve/websearch.py`): one implementation for every consumer, with per-caller and service-wide
  rate limits and a distinct `search_inconclusive` outcome ("no results *and* an engine failed" is not "no results").
- **Reach from anywhere without widening the firewall** (`client/reach.py`): a host outside the allow-list opens a
  one-shot `ssh -L` through an allow-listed host for the duration of a single call.

### 2. Guardrails and governance, enforced in code

- **Defense in depth on the LAN.** App-level allow-list plus a pf anchor generated from the same config; a failed pf
  install self-check captures evidence (`pfctl -vv -s rules`, hit counters), rolls back and re-verifies, and
  `serve check` verifies both layers. The proxy has no code path that prints a key; usage logs hold metadata only (no
  prompts or answers) and are kept `USAGE_KEEP_DAYS` = 90 days.
- **Cross-tenant isolation is measured, not assumed.** `serve/isolation.py` has caller A plant a random passphrase
  behind a ~14.3K-token shared prefix, then has caller B hit the same prefix cache and try to extract it. The run only
  counts as discriminating if B's `cached_tokens > 0`; the residual timing side channel is documented as a trade-off.
- **Sandboxed code execution** (`agent/sandbox.py`): model-written Python runs under a deny-by-default Seatbelt profile
  (no network, no subprocesses, read-only inputs, writes only to `/dev/null`) and, independently, an in-process audit
  hook; tests prove each layer blocks on its own. CPU, wall clock, output size and memory are capped; memory is
  enforced by polling `phys_footprint` because macOS refuses memory rlimits.
- **Pi agent under a Python guard** (`agent/pi/guard.py`, `relay.py`, `runner.py`, `guard_ext.ts`): tool allow-list by
  tier (`read` / `write` / `device`), directory fence, per-call and per-round output budgets with reservations for
  parallel calls, an optional caller-supplied secret scrubber (a failed scrub withholds the result), and a verdict
  timeout that fails closed. Pi only ever gets a one-time loopback token; the relay swaps in the real key in memory.
  `ANTHROPIC_*` / `OPENAI_*` / `CLAUDE_CODE_*` env vars are stripped so nothing can leak to a cloud model, and
  auto-discovery of extensions, skills, prompts, context files and MCP is disabled.
- **Citation verification** (`agent/websearch.py::cited`): an answer must cite URLs the search actually returned,
  matched as whole URLs; prefix matching once credited `examplepay.com` for a citation of `examplepay.com.cn`.
- **Never silently degrade.** `deploycfg.load` raises on any undeclared required field; the Pi installer returns npm's
  error instead of switching clients; an unreadable memory reading is `None`, never `0`; health rows distinguish
  `UNKNOWN` from `OK`.
- **Self-maintaining host.** `serve check --tick` self-heals and alerts only on persistent faults; pm2's environment is
  stripped of agent-session variables (`_internal/nodebin.py`); `serve/strataupdate.py` auto-installs **minor** engine
  updates only while the engine is idle, smoke-tests and rolls back on failure, and only *reports* major versions.

### 3. LLMs in production: the practical realities

- **Typed failure contract** (`client/core.py`, `docs/design/client.md`): 18 failure classes, each mapped to an
  `advice` of `fallback` or `defer_or_fallback` (`core.TRANSIENT`) and a `stop_reason`. `CONFIG_FAILURES` (auth, not
  allow-listed, incompatible server, ...) tell a batch caller to stop the round instead of failing item by item. The
  client never raises on service errors and never alerts; urgency is the caller's call.
- **Budgets, not retry counts.** All retries and backoff happen inside a caller-supplied `budget_s`, honoring the
  proxy's `Retry-After`. A slot is judged stuck by *time since the engine last sent a byte*, not total runtime, so long
  legitimate generations aren't flagged. An SSE stream that ends without its end marker is a transport failure, not
  success (`_internal/sse.py`).
- **Context budgeting** (`client/context.py`): window from capabilities − output cap − safety margin, with a real token
  estimator (calibrated against the current model: ratios 1.105–1.588, never under-estimating) and an image-token
  formula, plus a separate budget for one correction round when structured output fails validation.
- **Local vs cloud is an explicit caller decision.** The platform never falls back to a cloud model on its own;
  `advice` tells the caller whether to wait (`defer_or_fallback`: "don't switch to an expensive cloud model just because
  of one engine reload") or fall back now. `docs/design/agent.md` describes callers keeping code edits on a cloud model
  while giving the local model read-only Pi tools.
- **Thinking-mode dialects.** Each engine spells "thinking on / effort" differently; the profile's `WIRE` block drives
  the proxy's translation (e.g. oMLX needs an explicit `enable_thinking` and maps `medium` → `high`), backed by a
  measured matrix in the model record and a pitfall card.

### 4. Data-informed: evaluation, benchmarks and receipts

- **Every model switch has a measured record** in `docs/models/`. The 2026-12-05 switch compared three candidates on
  the same 95-task script in an exclusive window: 42K-token prompt end-to-end **74.8 s → 24.8 s**, short-prompt decode
  **~37 → 59 tok/s**, full script **~15–20 min → 7m17s**, zero swap-outs at a 43.0 GB peak, while the rejected
  candidate scored best on vision (23/23) but caused 10–12 GiB of swap on cold load.
- **Quality scored per task group**: function writing, tool calls, tool judgment, vision (random-digit PNGs drawn in
  pure Python so the model can't guess, `serve/probe.py::digits_png`), Chinese-language tasks, JSON schema and
  consumer-typical calls. A regression found this way (a repetition loop at high thinking effort) was traced by
  controlled experiment to one engine flag (`a8_prefill`) and fixed at the root.
- **Fairness is a benchmark** (`serve/fairprobe.py`, `local-llm serve fairness-probe`): one caller hammers long
  streaming background requests while another sends short interactive ones. Tuning the prefill chunk 2048 → 512 cut
  interactive **p95 from 4.87 s to 1.71 s** with no measurable prefill slowdown.
- **One bench harness, no ad-hoc scripts** (`serve/bench.py`): engine-profile A/Bs (speed, speculative-decoding
  acceptance length, peak `phys_footprint`, swap) all run the same way so numbers stay comparable.
- **Receipts.** Per-caller usage JSONL (tokens, latency, outcome), a denied-request log, and scheduler events
  (admitted / preempted / starved / timed out) readable via `local-llm serve usage` and `serve sched-log`; the client's
  `on_record` callback lets each consumer write its own authoritative receipt.

### 5. Developer productivity: AI-agent guardrails for this repo

AI coding agents do much of the development here, so the rules are hooks, not prose:

- **Read gate** (`devtools/hooks/read_gate.py`, `devtools/lib/readgate.py`): before writing any file, the agent's own
  transcript must show it fully read `AGENTS.md`; for code, also `REVIEW_GUIDE.md` and the touched area's knowledge-base
  index and design docs.
- **Bash gate** (`devtools/hooks/bash_gate.py`): blocks `--no-verify` and env-var or `core.hooksPath` tricks that
  disable a hook (`devtools/lib/gatebypass.py`), pipes that swallow exit codes (`pipeverdict.py`), killing processes by
  name (`procident.py`), and unsafe backticks in prose (`shellprose.py`).
- **Docs-sync commit hook** (`githooks/commit-msg` → `devtools/lib/docssync.py`): a new code file, CLI flag, env key or
  subcommand must ship with a design-doc change in the same commit (or an explicit, reasoned `Docs-Sync: n/a`).
- **Pre-push tests the pushed tree** (`devtools/lib/prepush.py`): each pushed commit is `git archive`d and tested in
  isolation, the child env is stripped of `PYTEST_*` / `PYTHON*` / `GIT_*` so nothing can neuter it, undecidable means
  block, and release tags must match `__version__`, the CHANGELOG and remote `main`.
- **Mutation probe** (`devtools/mutate`, specs in `devtools/mutation-specs/`, **296** recorded mutations): puts the
  original bug back in a copy of the repo and requires the named test to turn red, answering "does this lock have teeth?".

### 6. Standards and practices others can build on

- **Three single sources of truth**: model facts (`models/`), host facts (`deploy/<host>/serve.json`), protocol
  constants (`serve/config.py`). Docs may point at them but never restate numbers; lints check documented CLI flags and
  defaults against the code (`devtools/lib/docflags.py`, `docdefaults.py`).
- **Pitfall knowledge base**: 63 cards in `docs/pitfalls/<area>/` (symptom, root cause, fix, regression test), with an
  index kept consistent by a lint (`devtools/lib/pitfalls.py`) and surfaced by the read gate.
- **Consumer-facing CHANGELOG** pinned by git tag, listing the action each consumer must take per release.
- **Review guide** (`REVIEW_GUIDE.md`) and agent entry point (`AGENTS.md`), with doc-layer size caps enforced by
  `devtools/lib/doclayers.py`.

## Engineering practices

- **Hermetic tests.** `tests/conftest.py` monkeypatches `socket.connect` so the suite can only reach loopback and unix
  sockets (locked by `tests/test_conftest_seal.py`) and removes `LOCAL_LLM_DEPLOY` so tests never read a real host
  config. Engines, Pi, npm and ssh are replaced by deterministic fakes (`tests/llmstack.py`); the fake engine's busy
  time is modeled with events, not sleeps, so scheduling tests are fast and not flaky.
- **Pure criteria + thin IO.** Schedulers, admission rules, guards, health verdicts and update plans are pure functions
  tested directly; IO is injected (e.g. `strataupdate.Env`).
- **Hygiene lints as tests**: atomic writes for any cross-process file (`tests/test_atomic_write.py`; direct writes
  measured 44 % bad JSON reads), Markdown table column counts, doc layers, test hygiene.
- **Gates**: read gate, bash gate, docs-sync, detached-HEAD refusal, full-suite pre-push. No `--no-verify`, ever.

## Repo map

| Path | What |
|---|---|
| `src/local_llm/` | The package: `serve/`, `client/`, `agent/`, `engines/`, `models/`, `_internal/`, `cli.py` |
| `tests/` | Hermetic pytest suite, fake engine stack, contract tests per consumer requirement |
| `deploy/friday/` | Host deploy config (`serve.json`) and the pm2 ecosystem derived from it |
| `devtools/` | Read/bash gates, git-hook logic, mutation probe and specs, knowledge-base and doc lints, `setup-dev` |
| `githooks/` | Thin `sh` shims (`pre-commit`, `commit-msg`, `pre-push`) calling `devtools/lib/` |
| `docs/design/` | Design docs: serve, client, agent, pi-loop, embedding, websearch, deploy-config, operations, dev-gates, doc-layers |
| `docs/models/` | Model-evaluation records and decision history |
| `docs/pitfalls/` | Incident knowledge base by area |
| `docs/integration/` | Consumer integration notes (Gideon) |
| `bin/local-llm` | Run the CLI from a checkout |
| `AGENTS.md`, `REVIEW_GUIDE.md`, `CHANGELOG.md` | Agent entry point, review rules, consumer-facing release notes |

## Getting started

Runs anywhere, fully offline:

```bash
devtools/setup-dev                        # creates .venv, installs pytest/xdist/timeout, sets core.hooksPath=githooks
.venv/bin/python -m pytest -q -n 4        # full hermetic suite (network sealed to loopback)
bin/local-llm --help                      # CLI from a checkout (same as: python -m local_llm)
```

Use the client as a library (needs a running proxy):

```bash
pip install "local-llm @ git+https://github.com/wsyccc/local-llm.git@v0.9.2"   # import local_llm
```

Installing by tag over https only works while the GitHub repo is public; if it is still private you need read access
to it (a GitHub account with access and a credential helper or token), otherwise pip fails at `git clone`.

```python
from local_llm.client import Client, KeyFile

c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/me/llm.key"), caller="me")
r = c.chat([{"role": "user", "content": "..."}], purpose="demo.ask", max_tokens=800, budget_s=120,
           priority="interactive")
if r.ok:
    print(r.text)
else:
    print(r.failure, r.advice, r.stop_reason, r.retry_after_s)
```

Needs real infrastructure: the server side (`local-llm serve engine | proxy | check | pf | bench | fairness-probe | ...`)
expects a macOS Apple-silicon host with an installed engine and model, described by `deploy/<host>/serve.json`;
`pm2 start deploy/friday/ecosystem.config.js` starts the engine and proxy. The sandbox tool needs macOS
(`local-llm sandbox check`), Pi needs Node/npm, web search needs a SearXNG backend. Key rotation, pf install, health
checks and model switches are in [docs/design/operations.md](docs/design/operations.md). Every address in this copy is
an example (`10.0.0.x`).

## Design decisions & trade-offs

- **Queue in the proxy, not the engine.** The engine processes batches serially; once a request is in its queue it can't
  be reordered or recalled. Holding all but `ENGINE_SLOTS` requests in the proxy buys preemption and fairness at the
  cost of engine-side batching throughput.
- **Preempt only streaming requests.** A non-streaming request can't be cut off cleanly, so it isn't. Preempted work is
  lost and retried, which is why starvation debt and shielding exist; the cost is a more complex scheduler, kept as
  pure, heavily tested functions.
- **Stdlib-only client.** Consumers install it from a tag with zero dependencies and no version conflicts; the price is
  hand-written HTTP/SSE handling, which is why its criteria live in one place (`_internal/sse.py`).
- **Capabilities endpoint over shared constants.** Consumers read facts at run time instead of importing a model table,
  so model swaps are server-only; the cost is a versioned API (`api_version`) the client must check.
- **Shared prefix cache across tenants.** Kept for speed (multi-turn cache hit ≈ 0.34 s on a 14.6K-token prefix), with
  content isolation proven by `serve/isolation.py`; the remaining timing side channel is accepted and documented.
- **Reuse Pi rather than build an agent, but wrap it.** A mature agent client is adopted at a pinned version, while all
  policy (tools, paths, budgets, keys) stays in Python where it is tested.

## Related repos

- [gideon-assistant](https://github.com/wsyccc/gideon-assistant): the personal assistant; consumes **local-llm** and
  **model-accounts**.
- [agent-dev-harness](https://github.com/wsyccc/agent-dev-harness): the generic extraction of the agent development
  pipeline (the "work side" consumer of this service); its ideas also run Gideon's own dispatch.
- [model-accounts](https://github.com/wsyccc/model-accounts): shared pool of model accounts, quotas and switching.
- [local-llm](https://github.com/wsyccc/local-llm): this repo.

## About this public copy

This is a sanitized export of a private repository. Internal addresses, user names, paths and tracking IDs were
replaced or removed, and some evaluation details drawn from private work material were summarized. Git history is not
included.
