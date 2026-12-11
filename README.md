# local-llm

A self-hosted LLM service for a home LAN. One Apple-silicon host keeps a single generation model resident,
and an **authenticating, fair-scheduling reverse proxy** in front of it lets several independent callers share
that one engine safely. The repo also includes a **stdlib-only Python client**, an on-demand **embedding worker**,
a **web-search gate**, and two ways to let the model use tools: a small **tool loop** and a pinned
**Pi agent** bridge with a Python-side guard. A built-in **sandboxed Python tool** lets the model compute exact
answers (counts, sums, date math) instead of guessing.

The current host is `friday` (M5 Pro, 64 GB) running Qwen4-35B-A3B on the oMLX engine; earlier generations ran
Inkling-2-Mini on Strata and Qwen3.8-27B on mlx-vlm. The model-evaluation records behind each switch are in
[docs/models/](docs/models/).

## Why it exists

Local inference engines (mlx-vlm, oMLX, Strata, ...) accept **one** API key and serve requests first come,
first served. In practice the host is shared by two very different callers:

- an **agent-dev-harness** (work-side automation: summaries, drafting, agent tool loops, embeddings), which sends
  mostly long background and batch jobs;
- **Gideon**, a personal assistant (life side), which sends mostly short interactive questions.

With both talking straight to the engine, a 40-60 s batch summary could block an interactive question, one
leaked key exposed everything, and nobody could tell who had used what. This repo adds the layer that fixes that.

## Architecture

```mermaid
flowchart LR
  subgraph Callers["Callers (allow-listed LAN hosts)"]
    H["agent-dev-harness<br/>(work side)"]
    G["Gideon<br/>(life side)"]
  end
  H -- "Bearer key A<br/>X-Qwen-Priority" --> PF
  G -- "Bearer key B<br/>X-Qwen-Priority" --> PF
  subgraph Host["Inference host (macOS, pm2)"]
    PF["pf anchor<br/>(kernel allow-list)"] --> P
    P["local-llm-proxy<br/>auth · scheduler · usage log"]
    P -- "N slots, loopback" --> E["local-llm-engine<br/>(mlx-vlm / oMLX / Strata)"]
    P -- "on demand" --> W["embedding worker<br/>(Qwen3-Embedding)"]
    P -- "ssh, fixed script" --> S["SearXNG<br/>(on the NAS)"]
  end
```

Every request goes through these steps in order. The rules live in `src/local_llm/serve/config.py` and the
deploy config; `proxy.py` only carries them out.

1. **Source IP** must be in `allowed_peers` (403 otherwise). A macOS `pf` anchor enforces the same allow-list
   in the kernel as a second layer.
2. **Path class**: open (`/healthz`, `/v1/capabilities`), forward, embed, web search, or deny (`/admin*`, `/metrics`).
3. **Caller key**: `sha256(key)` must match a caller's stored hash. The proxy never holds plaintext keys and has
   no code path that prints one.
4. **Priority tier** from a header (`interactive` > `background` > `batch`). An unknown value gets a 400, never a
   silent default, and every call must name its tier.
5. **Scheduler** (`serve/sched.py`): the engine gets a fixed number of slots and the rest wait in the proxy.
   A higher tier can **preempt** a lower one mid-stream. A starvation guard lets a lower tier take over once it
   has waited too long. Rejected callers get `503 + Retry-After` with a machine-readable `reason`, and the
   return times are jittered so retries don't all arrive at once.
6. The `model` field is pinned to the served model, because some engines would otherwise unload the resident
   model. The request is then forwarded and streamed back chunk by chunk, and one usage line per request is
   written to that caller's log.

### Package layout

```
src/local_llm/
  models/     model profiles: the single source of truth for each model's facts
              (context window, thinking-field dialect, vision, draft model, measured peaks)
  engines/    engine adapters (mlx_vlm, mlx_dspark, omlx, strata_inkling): argv, env, readiness checks
  serve/      proxy, scheduler, key store, embedding gate + worker, health checks, pf rules,
              usage log, probes, /v1/capabilities, deploy-config parser, engine auto-update
  client/     stdlib-only client: failure classes, retries/backoff inside a time budget,
              context budgeting, embeddings, web search, "how do I reach the proxy" (direct / ssh forward)
  agent/      tool loop, sandboxed Python tool, web-search agent, Pi agent bridge (pinned install,
              config rendering, local relay, guard extension, watchdog)
  _internal/  small shared helpers (atomic writes, SSE parsing, process-tree kill, memory probes)
deploy/friday/   per-host deploy config (serve.json) + the pm2 ecosystem file generated from it
devtools/        development gates: read gate, bash gate, git hooks, mutation testing, knowledge base
docs/            design docs, model evaluation records, "pitfalls" knowledge base
tests/           ~830 test functions (~1,160 cases); hermetic, with the network sealed to loopback
```

## Highlights

**Server side**

- **One engine, many callers.** Each caller gets its own key (only the hash is stored), usage log, queue limit and
  default tier. Callers are registered in `deploy/<host>/serve.json`.
- **Preemptive priority scheduling.** Interactive requests go ahead of agent sessions, and agent sessions go ahead
  of batch work. Only *streaming* requests can be preempted, since a non-streaming request can't be cut off
  cleanly. A request counts as "stuck" based on *time since the engine last sent a byte*, not on total runtime,
  so long but legitimate generations aren't flagged.
- **Capability negotiation instead of hard-coding.** Each model's facts are written exactly once, in its model
  profile. Callers read the window, valid thinking levels, vision support and so on from `GET /v1/capabilities`,
  and the proxy translates the caller's thinking flag into whatever form the current engine expects. Swapping
  models has never required a change on the caller side.
- **Defense in depth on the LAN.** The app-level IP allow-list and the kernel `pf` anchor are generated from the
  same config. The install/uninstall scripts capture evidence before reverting, and a health check verifies both
  layers.
- **The host looks after itself.** `serve check --tick` runs health checks and only alerts on faults that
  persist. pm2's environment is sanitized so a shell session's secrets never get frozen into long-running
  daemons. Minor engine updates install automatically, but only while the engine is idle; the result is
  health-checked and rolled back on failure. Major versions are only reported.

**Client and agents**

- **Stdlib-only client** (`pip install` with zero runtime dependencies). All retries and backoff happen inside a
  caller-supplied `budget_s`. Results carry a typed `stop_reason`, a failure class and an `advice` field, so
  callers can choose to retry, fall back or give up without parsing error text.
- **Context budgeting** with a real token estimate (not `bytes / 4`) and separate budgets for correction rounds.
  An empty answer cut off at the output cap is handled differently from a stall.
- **Sandboxed Python tool.** Model-written code runs under macOS `sandbox-exec` with a deny-by-default profile:
  no network, no subprocesses, read-only inputs. An in-process audit hook is a second layer, and each layer has
  its own tests proving it blocks on its own. Limits cover wall clock, CPU, memory and output size; memory is
  enforced by polling `phys_footprint`, because macOS refuses memory rlimits.
- **Pi agent bridge with a guard.** Pi is installed at a pinned version, and a local relay sits between Pi and the
  proxy. A TypeScript extension hands every tool call and result to a Python guard that enforces a tool
  allow-list, a directory fence, output caps and a side-effect budget. When a session is cancelled, the relay
  cuts its in-flight upstream requests.
- **Web search with citation checking.** Answers must cite URLs that the search actually returned. URLs are
  compared whole, because prefix matching once credited `example.com` for a citation of `example.com.cn`.

**Engineering process**

- **Hermetic tests.** `tests/conftest.py` seals the network to loopback, and engines, Pi, npm and ssh are
  replaced by deterministic fakes. The fake engine's "busy time" is modeled as events rather than sleeps, so
  scheduling tests are fast and not flaky.
- **Mutation testing as a habit.** `devtools/mutate` puts the original bug back into a copy of the repo and checks
  that the named test turns red ("does this lock have teeth?"). Specs are in `devtools/mutation-specs/`.
- **Pitfalls knowledge base.** `docs/pitfalls/<area>/*.md` records 60+ real incidents (symptom, root cause,
  fix), each tied to a regression test. A lint keeps the generated index consistent.
- **Guard rails for AI agents.** AI coding agents do much of the development here, so the gates are
  machine-enforced:
  - a read gate: the agent must read the relevant docs before editing;
  - a bash gate: no `--no-verify`, no exit codes swallowed by pipes, no `pkill -f` by name;
  - a docs-sync commit hook: a behavior change must update the docs in the same commit;
  - a pre-push hook that runs the full suite against the exact tree being pushed.
- **Docs as a checked contract.** Lints check documented CLI flags and defaults against the code, cap doc sizes,
  and check Markdown table column counts.

## Where to read next

| If you want to | Read |
|---|---|
| Change code / add a feature in this repo (navigation and coding rules first) | [AGENTS.md](AGENTS.md) |
| Call the service (Client, failure classes, stop reasons, retries, context budget, embedding client) | [docs/design/client.md](docs/design/client.md) |
| Let the model use tools (tool loop vs Pi; code sandbox) | [docs/design/agent.md](docs/design/agent.md) |
| Web search (the `web_search` tool for models, `Client.web_search`; private SearXNG backend on the NAS) | [docs/design/websearch.md](docs/design/websearch.md) |
| How the server works (topology, scheduling, `/v1/capabilities`, usage log, rollout / model switches) | [docs/design/serve.md](docs/design/serve.md) |
| Every deploy-config key / adding a caller | [docs/design/deploy-config.md](docs/design/deploy-config.md) |
| The embedding service | [docs/design/embedding.md](docs/design/embedding.md) |
| Host operations (pm2, health checks, keys, pf, benchmarks, probes, alerts) | [docs/design/operations.md](docs/design/operations.md) |
| Model measurements and decision history | [docs/models/](docs/models/) |
| Integrating Gideon as a caller | [docs/integration/gideon.md](docs/integration/gideon.md) |

Both callers are consumers only: ⛔ this library never imports caller code, and callers are registered in the
deploy config `deploy/<host>/serve.json`. Releases are pinned by git tag; every release's changes and the
actions callers need to take are in [CHANGELOG.md](CHANGELOG.md).

## Running it

Requirements: Python >= 3.12; the runtime uses only the standard library. The server side targets macOS on Apple
silicon (pf, sandbox-exec, Metal engines). The client runs anywhere.

```bash
# client / CLI from a checkout
bin/local-llm --help                     # same as: python -m local_llm

# use as a library
pip install "local-llm @ git+https://github.com/your-github/local-llm.git@v0.1.0"
```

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

Tests:

```bash
devtools/setup-dev                       # creates .venv, installs pytest/xdist/timeout, sets core.hooksPath
.venv/bin/python -m pytest -q -n 4
```

Server (on the inference host): `deploy/friday/serve.json` describes the host (addresses, ports, allowed peers,
callers, engine profile), and `pm2 start deploy/friday/ecosystem.config.js` starts the engine and the proxy.
Key rotation, pf install, health checks and model switches are covered in `docs/design/operations.md`.
Every address in this public copy is an example (`10.0.0.x`).

## About this public copy

This is a sanitized export of a private repository. Internal addresses, user names, paths and tracking IDs were
replaced or removed, and some evaluation details drawn from private work material were summarized.
Git history is not included.
