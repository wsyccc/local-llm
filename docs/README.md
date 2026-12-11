# local_llm knowledge base -- top index (read me before changing code)

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> **Read gate**: before writing code files such as `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` or `pyproject.toml`,
> the session must fully read: this page + the index of the area being changed + that area's design docs (table below). Not read -> `devtools/hooks/read_gate.py` exits 2.
> Which area a path belongs to and what to read: `devtools/kb which <path>`. Checks in `devtools/lib/kb.py` (area table, path rules, limits).
> "Read" = the Read tool on the whole file (no offset / limit, or a range covering it all), or Bash `cat` / `bat` / `nl` / `less` / `more` on it;
> `grep` / `head` / `sed -n` only read part of it and do not count (checks in `devtools/lib/readgate.py`).
> How to write cards and how to split areas when they grow: `docs/pitfalls/README.md`. What each doc layer holds and how long: `docs/design/doc-layers.md`.

## Areas

| Area | Covers | Area index | Area design docs (read fully) | Cards |
|---|---|---|---|---|
| serve | Server: authenticating forwarding proxy, fair scheduling, usage, health checks, pf allowlist, key hashing, probes | [docs/pitfalls/serve/README.md](pitfalls/serve/README.md) | `docs/design/serve.md` | 15 |
| deploy | Deploy config (one serve.json + pm2 declaration per host) | [docs/pitfalls/deploy/README.md](pitfalls/deploy/README.md) | `docs/design/deploy-config.md` | 1 |
| embedding | Embedding: gateway, worker, client, embedding model profiles | [docs/pitfalls/embedding/README.md](pitfalls/embedding/README.md) | `docs/design/embedding.md` · `docs/models/qwen3-embedding-0.6b.md` | 2 |
| client | Stdlib client: failure classes, retries, context budget, reachability, key sources, capability table (and caller contract) | [docs/pitfalls/client/README.md](pitfalls/client/README.md) | `docs/design/client.md` · `docs/integration/gideon.md` | 15 |
| agent | Letting models use tools: tool loop, code sandbox, Pi (config, install, relay, sessions, device-profile tool-loop guard) | [docs/pitfalls/agent/README.md](pitfalls/agent/README.md) | `docs/design/agent.md` · `docs/design/pi-loop.md` | 14 |
| websearch | Web search: the proxy's search gate (NAS SearXNG backend), client, the web_search tool for models | [docs/pitfalls/websearch/README.md](pitfalls/websearch/README.md) | `docs/design/websearch.md` | 3 |
| models | Generation model profiles (single source of model facts) and engine adapters | [docs/pitfalls/models/README.md](pitfalls/models/README.md) | `docs/models/qwen4-35b-a3b-oq8e.md` · `docs/models/inkling-2-mini-sq20.md` · `docs/models/qwen3.8-27b-8bit.md` | 8 |
| ops | CLI entry points and operations (serve subcommands, code swaps, switches, health checks) | [docs/pitfalls/ops/README.md](pitfalls/ops/README.md) | `docs/design/operations.md` | 1 |
| internal | Shared small parts: atomic writes, process tree, memory probing, SSE end detection, node lookup, row format | [docs/pitfalls/internal/README.md](pitfalls/internal/README.md) | — | 2 |
| devtools | Machine gates for coding discipline, test infrastructure, doc layering, the knowledge base itself, releases | [docs/pitfalls/devtools/README.md](pitfalls/devtools/README.md) | `docs/design/dev-gates.md` · `docs/design/doc-layers.md` | 2 |

## Other entry points

- `AGENTS.md` -- repo navigation and hard gates; `REVIEW_GUIDE.md` -- iron rules and DoD for code changes (also required by the read gate).
- `CHANGELOG.md` -- what each release changed and what callers must do.
- `docs/models/qwen3.8-flash-next-trial.md` -- Qwen3.8-Flash-Next (Strata IQ3_S) trial, 2026-11-01 on friday: measurements and switch checklist for replacing the 27B (not in production, no model profile)
- `docs/models/qwen3.8-flash-next-q4-trial.md` -- Qwen3.8-Flash-Next 4-bit (UD-Q4_K_XL) evaluation, 2026-11-01 on friday: speed, load and 108 paired quality questions vs 27B / IQ3_S, MTP / DFlash 2 (not in production)
