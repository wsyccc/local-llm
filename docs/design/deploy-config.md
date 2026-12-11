# Deploy config: `deploy/<host>/serve.json` (`local_llm.serve.deploycfg`)

> **Who reads this**: anyone deploying the service on a host, adding callers, or changing the allowlist / ports / resident profile.
> **Single source of truth for the rules: `src/local_llm/serve/deploycfg.py`** (`parse` / `_caller` / `problems`); the live one is `deploy/friday/serve.json`.
> This doc only explains what each key is, who reads it and where its validation lives -- ⛔ the deploy config **has no fallback values**: a missing required key makes `load` raise `ConfigError` and the service does not start.
> Related: server [serve.md](serve.md) · operations [operations.md](operations.md) · key file layout in the `src/local_llm/serve/keys.py` header.

## 1. Three single sources of truth -- don't mix them

| Question | Where |
|---|---|
| What the model is like (window, thinking fields, valid efforts, vision, draft model, APC, measured peaks per profile) | `src/local_llm/models/<model>.py` |
| How **this host** runs it (address, ports, allowlist, callers, which profile of which model is resident, where keys / logs / venvs live, pm2 app names) | the deploy config (this doc) |
| Protocol constants shared by every deployment (paths, headers, queue / preempt / drain durations) | `src/local_llm/serve/config.py` |

⛔ The deploy config **never contains a plaintext key** (only where hash files live / how to refresh them).

## 2. Where it is read from (`deploycfg.resolve_path`)

Command line `--config <path>` > env `LOCAL_LLM_DEPLOY` (`deploycfg.CONFIG_ENV`) > neither = usage error (rc 2). ⛔ Never guessed from the host name.
Both pm2-started processes carry `--config`, and `deploy/<host>/ecosystem.config.js` sets `LOCAL_LLM_DEPLOY` to the same file.
Readable but invalid → rc 3 (`invalid deploy config: …`).
Each app's `filter_env` in the ecosystem file = `LOCAL_LLM_` / `QWEN_SERVE_` (this repo's env only comes from what `env:` sets explicitly) + the Claude session family
(`_internal/nodebin.py::SESSION_ENV_TOKENS`, locked by `tests/test_deploy_files.py`; why and how to clean: [operations.md](operations.md) §1.1).

## 3. Top-level keys

| Key | Required | What it is / who reads it | Validation (`deploycfg.parse`) |
|---|---|---|---|
| `machine` | yes | host name; health check / alert / fix commands say "on which host" with it | string |
| `repo_dir` | yes | this repo's checkout on the host; pm2's cwd, location of `bin/local-llm`, fix commands `cd` here | `~` expanded |
| `lan_addr` | yes | LAN address the proxy listens on; `Deploy.base_url()` = `http://<lan_addr>:<proxy_port>/v1` | not in `allowed_peers` → health check DRIFT (`deploycfg.problems`: local callers coming in via the LAN address would get 403) |
| `proxy_port` / `engine_port` / `embed_port` | yes | ports of the proxy (LAN) / engine (loopback) / embedding worker (loopback) | JSON integers (⛔ no strings / floats); three **distinct** valid ports |
| `allowed_peers` | yes | `{name: address}` source allowlist; names are for humans, only addresses count (`Deploy.allowed()`); the pf rules are rendered from it too | non-empty, all values are **IP addresses** (IPv4 / IPv6; host names → `ConfigError`: the proxy compares source IPs literally, and pfctl fails to load the whole rule set if it cannot resolve a host name; pitfall card `docs/pitfalls/client/outside-the-allowlist-is-a-silent-drop.md`) |
| `model` | yes | generation model id, must be in the `models.CHAT_MODELS` registry | unrecognized → error (⛔ never silently switch models) |
| `engine_profile` | yes | which profile is resident; must be one of the model profile's `profiles` | same; this profile's `peak_ctx` ≠ the model's current window → health check DRIFT (the peak cannot be used for the memory budget) |
| `embed_model` | no | embedding model name (`models.EMBED_MODELS`); absent = this proxy offers no embedding (those paths 404) | unrecognized → error |
| `callers` | yes | caller table (§4) | non-empty object; at least one real caller (`probe` not true) |
| `key_dir` | yes | key directory (700): engine key, caller hashes, first-time handover files, probe lock (table in the `serve/keys.py` header) | `~` expanded |
| `usage_dir` | yes | usage log root (`usage/<caller>/…`, `denied/…`, scheduler events `sched/…`, [serve.md](serve.md) §6) | `~` expanded |
| `venv` | required when the resident profile is an mlx engine | engine venv; engine executables come from `<venv>/bin/` (`mlx_vlm.server` / `mlx-dspark`, see `src/local_llm/engines/`) | `~` expanded; executable missing → `serve engine` rc 3; may be omitted when the resident profile is Strata (`deploycfg._engine_home`) |
| `strata` | required when the resident profile is a Strata engine | `{"root", "data_dir", "update_cron"}`: Strata's per-user directory (`terminal/` and `components/control/` hold its Python server / Control, `components/shapes/` holds engines, `install/` holds the run config this repo writes; which Control version is effective: [operations.md](operations.md) §11), the data directory holding model files (friday = external volume `/Volumes/Models/strata`), and the pm2 cron expression for auto-updates (§3.1) | all three keys required (⛔ no fallbacks); `update_cron` is a five-field cron; present on an mlx profile → error (wrong resident profile); `engines.STRATA_ENGINES` decides which engines need it |
| `notify_cmd` | no | command that notifies the owner (argv; one element contains `{file}`, replaced with a temporary markdown file holding the message). Currently only used by the Strata auto-update (upgraded / rolled back / major version needs approval / model package changed). Absent = such events only go to stdout and the exit code | non-empty string array containing `{file}`; `~` expanded in the first element |
| `embed_venv` | yes | the embedding worker's separate venv (torch + sentence-transformers); the worker uses `<embed_venv>/bin/python` | `~` expanded |
| `pm2` | yes | `{"engine_app": …, "proxy_app": …}`: pm2 app names; used by the ecosystem file, health check and alert texts | both keys required |
| `python` | no | only for `ecosystem.config.js`: the interpreter pm2 uses to run `bin/local-llm` (`parse` does not read it) | — |
| `heavy_lock_path` | no | the host's "heavy-work lock" file; batch embedding yields to it (`embedgate.heavy_busy`). Absent = no heavy-work lock | `~` expanded |
| `heavy_lock_holder_card` | no | lock-holder card (JSON `{"pid", "host", "why", …}`); absent = yield no matter who holds the lock | requires `heavy_lock_path`; `~` expanded |
| `heavy_lock_no_yield_why_prefixes` | no | holders whose card `why` equals one of these prefixes or is `<prefix>:…` are **not** yielded to (jobs that take the lock only to queue among themselves; logic `embedgate.holder_yields`) | non-empty string array; requires the holder card |
| `pf_probes` | no | hosts the post-install pf self-check probes via ssh from the host: `[{"ssh": <ssh alias>, "addr": <its address>}]`; address in the allowlist → must connect, otherwise → must be blocked | every item needs `ssh` and `addr` |
| `web_search` | no | web search backend: `{"ssh", "url", "slots", "per_min", "per_hour"}` -- `ssh <ssh>` from the host and POST `url` (SearXNG) locally on that machine; at most `slots` concurrent for the whole service, and at most so many per minute / hour. Absent = this proxy offers no web search (that path 404s). Design doc [websearch.md](websearch.md) | all five keys required (⛔ no fallbacks); `ssh` must look like an alias (starts alphanumeric, only alphanumerics `.` `_` `-`: it goes into ssh's argv); `url` must be an http address with a port on that machine's **own loopback**; all three numbers are positive integers (`deploycfg._web_search_backend`). Configured but no caller has a rule → health check DRIFT |
| `_doc` | no | human-readable notes | — |

- **Unknown keys are always an error** (keys outside `deploycfg._REQUIRED` + `_OPTIONAL`): a misspelled key would otherwise silently run with fallbacks, which is exactly what this prevents.
- Derived values (`Deploy.base_url / health_url / capabilities_url / embed_url / engine_url / served_model`) are computed only in `deploycfg.Deploy`; ⛔ never assemble them elsewhere.
  `served_model()` = the absolute path of the model directory (the proxy pins every request body's `model` to it); Strata = the model id; oMLX = `omlx.model_id` (subdirectory name).
  `engine_dirs()` = directories and options for the resident engine adapter (Strata: `{root, data_dir}`; oMLX: `{model_dir, base_path, cache_dir, cache_max_size}`; other mlx: `{}`).

### 3.1 The `omlx` and `strata` blocks (`serve/deploycfg.py`, [operations.md](operations.md) §11)

- **`omlx` block** (required when the resident engine is `omlx`, and `venv` is still required): `{model_dir, base_path, cache_dir, cache_max_size}` (all directories on the external volume `/Volumes/Models/omlx/*`; `cache_max_size` is an explicit positive capacity such as `"512GB"`; ⛔ `"auto"` is rejected and there is no fallback).
  Before starting, `serve engine` atomically writes `<base_path>/model_settings.json` (`engines/omlx.py::files`); the `serve check` health check compares it via `<engine>[config]` to catch drift.
- **`strata` block** (required when the resident engine is Strata; **optionally kept** when it is not, purely so the Strata software keeps auto-updating in the background): `{root, data_dir, update_cron}`.
  When `deploy/<host>/ecosystem.config.js` sees a `strata` block it declares the pm2 cron app `<engine_app>-update` (runs `serve engine-update --apply --json` per `update_cron`).
  When the resident engine is not Strata, auto-update is in **standby mode**: it only checks and updates Strata Control and never touches the resident engine (no downtime, no engine contract check).

## 4. Callers: `callers.<name>`

Caller names may only contain alphanumerics and `-` `_` (the name is also the hash file name and the usage log directory name). Only the seven keys below are recognized (`deploycfg._CALLER_KEYS`).

| Key | Required | What it is | Validation / logic |
|---|---|---|---|
| `default_priority` | yes | used when the request header gives no priority (only a fallback for old clients: new clients always set it explicitly, [client.md](client.md)) | only values in `config.PRIORITIES` (⛔ no fallback) |
| `max_pending` | yes | quota for generation requests: running + queued at most this many; one more → 429 | positive integer (`sched.over_cap`) |
| `embed` | no | embedding rule; absent = all embedding requests from this caller get 403 | see §4.1 |
| `web_search` | no | web search quota; absent = all web search requests from this caller get 403 | see §4.4; requires a top-level `web_search` backend |
| `hash_refresh_cmd` | no | when the key hash's source of truth lives elsewhere, the command the proxy runs periodically (argv array) | non-empty string array; contract in §4.2 |
| `handoff` | no | first-time handover: `serve keys init` generates a key and writes the plaintext **once** to `<key_dir>/<name>.key` (600); the caller deletes it after collecting | boolean |
| `probe` | no | temporary caller for probes (hash written at run time, deleted afterwards, `keys.temp_callers`) | boolean; when true only `default_priority` and `max_pending` are allowed (no `embed` / `web_search`) |

### 4.1 `embed` rule (`deploycfg.EmbedRule`)

| Key | What it is | Validation |
|---|---|---|
| `input_types` | the `input_type`s this caller may use (`query` prepends the built-in retrieval instruction, `document` does not) | non-empty, only values in `config.EMBED_INPUT_TYPE_NAMES` |
| `default` | which one to use when the request carries no `input_type`; `""` = must be stated explicitly (⛔ no fallback) | when non-empty, must be in `input_types` |
| `max_pending` | embedding's own quota (counted separately from generation's `max_pending`) | positive integer |

The current built-in query instruction was written for "retrieving engineering sessions" (`models/qwen3_embedding_0_6b.py::QUERY_PROMPT`) ⇒ only callers that declare `query` get it;
other callers wanting instruction-aware queries put `Instruct: <task>\nQuery:` into the text themselves and use `input_type` `document` ([embedding.md](embedding.md) §3).

### 4.2 Contract of `hash_refresh_cmd` (`keys.cmd_fetcher` / `keys.parse_refresh_output` / `keys.refresh_hash`)

- Who runs it: the proxy runs it once at startup and then every `proxy.KeyRing.REFRESH_S` seconds; when a request presents an unrecognized key it runs again, rate-limited (`KeyRing.MISS_REFRESH_S`)
  -- so a key just rotated at the source is recognized quickly. `serve keys init` also runs it once.
- How: `subprocess.run(argv)`, stdin from `/dev/null`, timeout `keys.REFRESH_CMD_TIMEOUT_S`, no shell.
- stdout must be **exactly** one JSON object `{"sha256": "<64 hex chars>", "rev": <optional, any JSON value>}`. Any `secret` / `key` / `value` field → rejected
  (⛔ hashes only, this repo never sees plaintext); not JSON / malformed sha256 / rc ≠ 0 → this refresh failed (the last stderr line, truncated, goes to the proxy log; the reason never includes plaintext).
- Failure = keep serving from the local cache (`<key_dir>/<name>.sha256`); the service stays up; the cache is written only when the refreshed hash changed (JSON `{"rev", "fetched_at", "sha256"}`, 600).
- Callers with it set ⛔ do not accept `serve keys set-hash` (the source of truth is elsewhere; a hand-written hash would be overwritten by the next refresh).
- Current: the `work` caller's command is the dev harness's own `llm-work-key hash` (the harness reads the sha256 column of that row from its own secret store); this repo does not and should not know where the source of truth is.

### 4.3 Three key sources, pick one

| Source of truth for the caller's key | Deploy config | First time | Rotation |
|---|---|---|---|
| the caller's own store, and we generate the first key | `"handoff": true` | `serve keys init` → the caller collects it from `<key_dir>/<name>.key`, stores it, **deletes the file** (`serve check` reports PENDING until then) | the caller generates a new key and computes its sha256 (hands over only the hash) → the operator runs `serve keys set-hash` on the host (reread by file mtime, no proxy restart; commands in operations.md §2) |
| the caller's own store, generated by the caller | neither `handoff` nor `hash_refresh_cmd` | same as "rotation" above | same |
| a programmatically readable source of truth elsewhere | `"hash_refresh_cmd": [...]` | `serve keys init` refreshes once | rotate at the source; the proxy picks it up itself |

Full commands in [operations.md](operations.md) §2.

### 4.4 `web_search` quota (`deploycfg.WebSearchRule`)

| Key | What it is | Validation |
|---|---|---|
| `max_pending` | this caller's running + queued searches at most this many; one more → 429 `queue_full` | positive integer |
| `per_min` / `per_hour` | this caller's searches per minute / hour; over → 429 `rate_limited` + `Retry-After` (the service-wide pair lives in the top-level `web_search`; both apply) | positive integer |

All three keys required (⛔ no fallbacks, `deploycfg._web_search_rule`). The NAS container only has 512m of memory: **ask the Gideon side before raising limits** (its NAS agent checks headroom;
[websearch.md](websearch.md) §8).

## 5. Current callers on friday (`deploy/friday/serve.json`)

| Caller | Declared priority | Generation quota | Embedding | Key source | Notes |
|---|---|---|---|---|---|
| `work` | background | yes | `query` + `document`, must be stated | `hash_refresh_cmd` (dev harness `llm-work-key hash`) | the work-side dev harness |
| `gideon` | interactive | yes | `document` only (absent = `document`) | `handoff` (handed over) | home side; integration guide [../integration/gideon.md](../integration/gideon.md) |
| `isolation-probe` | interactive | yes | — | `probe` | used by `serve isolation-probe` |
| `probe-bg` | background | yes | — | `probe` | background load for `serve fairness-probe` / the other side of `isolation-probe` |

Exact quota numbers live only in that JSON. Web search (`web_search`) is granted to `work` and `gideon` (not to probe callers); the backend is the NAS (ssh alias `nas`). How probes pick callers: `isolation-probe` takes the **first two** probe callers in the deploy config (`isolation.run`);
`fairness-probe` takes one probe caller each with declared priority interactive / background (`fairprobe.probe_pair`), and `--bg-workers` cannot exceed the background one's `max_pending`.

## 6. Adding a caller (step by step)

1. Add an entry under `callers` in `deploy/<host>/serve.json`: `default_priority`, `max_pending`; add `embed` for embedding, add
   `web_search` for web search (§4.4; requires a top-level `web_search` backend); pick a key source per §4.3.
   If the new caller's host is not in `allowed_peers` → add it too, then re-render and reinstall pf ([operations.md](operations.md) §4; needs the owner's sudo).
2. Check locally that the config parses: `bin/local-llm serve keys status --config deploy/<host>/serve.json` (invalid config = rc 3 + reason).
3. On the host, after pulling the config: `bin/local-llm serve keys init --config deploy/<host>/serve.json` (the handoff / hash_refresh_cmd step),
   or run `serve keys set-hash` once the caller hands over its hash.
4. `pm2 restart local-llm-proxy` (the caller table is read **at proxy startup**; key files are reread by mtime afterwards, but new names need a restart).
5. Verify: `bin/local-llm serve check --config deploy/<host>/serve.json` (`serve[keys]` consistent; PENDING while the handoff file has not been collected);
   on the caller's host `local-llm health --base-url http://<lan_addr>:<proxy_port>/v1`, then send one request with `local-llm ask … --key-file <600 file> --caller <name>`.
6. Record it in `CHANGELOG.md` (the deploy config shape / callers changed, and consumers need to know).
