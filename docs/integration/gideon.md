# Gideon integration guide (since `local_llm` v0.1.0)

> **Audience**: developers / agents working on Gideon (the home-assistant caller). This page covers only how Gideon uses
> this library; how the server runs is in [../design/serve.md](../design/serve.md), the full client contract in
> [../design/client.md](../design/client.md). Code names are relative to `src/local_llm/`.
> **Already set up server-side for Gideon**: the deploy config of host friday (`deploy/friday/serve.json`) registers the
> caller `gideon` -- declared priority interactive, its own generation quota and embedding quota, embedding limited to
> `document`; the initial key handoff (`handoff`) is done and the key Gideon holds stays valid (the server stores only
> its hash).

## 1. Install: pin a git tag (requirement 1)

```bash
pip install "local-llm @ git+https://github.com/your-github/local-llm.git@v0.1.0"
```

- The runtime uses **the standard library only** (`dependencies` in `pyproject.toml` is empty); Python >= 3.12, tests
  cover 3.13-3.15.
- Pin tags only (never a branch, never track main). Every release updates `CHANGELOG.md` (requirement 7): read it
  before bumping the tag -- changes to the interface shape, the `gideon` entry in the deploy config, and the service
  capability `api_version` are all recorded there.
- Installing provides the `local-llm` CLI (liveness / capabilities / send one request by hand, §8).

## 2. Where to connect, how to supply the key (requirement 2)

- Address: `http://10.0.0.9:18080/v1` (OpenAI-compatible). Note: the proxy listens only on the LAN address: **use
  10.0.0.9 on friday itself too**; `127.0.0.1` does not connect.
  Only allowlisted machines can connect (friday / server / rusty); other machines are silently dropped (relay through
  an allowlisted machine, [../design/client.md](../design/client.md) §6).
- The key is **supplied by Gideon**; the library never fetches it from any secret store. Two ways:

```python
from local_llm.client import Client, KeyFile

# (1) a 0600 file (anything looser than 0600 is refused; the error says how to chmod)
c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/gideon/local_llm.key"), caller="gideon")

# (2) a callback: force=True means the server just returned 401 (the key may have been rotated); bypass your own cache
def gideon_key(force: bool = False) -> str:
    return my_secret_store.get("local_llm/gideon", refresh=force)      # your own store
c = Client(base_url="http://10.0.0.9:18080/v1", key=gideon_key, caller="gideon")
```

- Passing a string = a **file path** (must contain `/` or start with `~`; a string that does not look like a path is
  most likely a plaintext key passed by mistake -> `ValueError`, and the error does not echo it).
  No key available -> result `failure="no_key"`, no exception.
- **Rotation**: Gideon generates the new key itself and hands only its sha256 to the operator
  (`printf %s "$NEW_KEY" | shasum -a 256`); the operator runs, in the checkout on friday,
  `bin/local-llm serve keys set-hash --caller gideon --sha256 <hex> --config deploy/friday/serve.json`; the proxy
  rereads by file mtime, no restart needed. From then on the callback just returns the new key (the old key stops
  working immediately).
- `caller="gideon"` only goes into your own usage-callback row; the proxy identifies callers by key.

## 3. Every call: priority is mandatory, thinking levels come from the server (requirement 4)

```python
caps = c.capabilities()          # server capabilities (cached in-process); caps.priorities / caps.thinking_efforts / caps.context_window / caps.vision / caps.caveats

r = c.chat([{"role": "user", "content": "Remind me to take an umbrella tomorrow morning, and check the weather"}],
           purpose="gideon.reply", max_tokens=600, budget_s=60, priority="interactive")
r = c.chat(msgs, purpose="gideon.agent-step", max_tokens=1500, budget_s=600, priority="background")   # one agent turn / long input
r = c.chat(msgs, purpose="gideon.digest", max_tokens=1500, budget_s=900, priority="batch")         # one-after-another bulk work
r = c.chat(msgs, purpose="gideon.plan", max_tokens=4000, budget_s=300, priority="interactive", thinking="medium")
```

- `priority` is **mandatory on every call** and only `caps.priorities` are accepted (`interactive` / `background` /
  `batch`, as the server says); there is no default. Why: requests without a priority are handled with `gideon`'s
  declared priority (interactive) -- which is exactly how Gideon's bulk work once jumped the work side's background
  queue at interactive priority.
  - `interactive`: someone is waiting, and it is short. Interactive requests **do not preempt each other**: while one
    long interactive request runs, others (including your own second interactive request) can only queue up to the
    cap and then get 503.
  - `background`: nobody is watching, but a flow waits on each turn (agent sessions) / long inputs. The client streams
    automatically; interactive requests **preempt** it, and the client retries within the budget per `Retry-After`,
    returning `stop_reason="preempted"` only when the budget runs out (an attempt that already delivered content via
    `on_delta` is not retried; it is returned as is).
    Also (since 0.8.0): when someone else's background / batch work is **starving** (waited past the anti-starvation
    threshold without finishing anything), it can preempt your running background stream too (same
    `stop_reason="preempted"`, reason text says "yielding to the starving ..."); after such a preemption you are owed
    credit: until one of your protected background requests runs for max(time wasted, starvation threshold) and
    finishes (or you go quiet for a while), background requests you submit are no longer preempted by starving work and
    are protected to completion (interactive still preempts) => a long job preempted for starvation is protected when
    rerun per `Retry-After` ([../design/serve.md](../design/serve.md) §4.1). The cost lands on others: starving work
    waits for the whole repayment. Anti-starvation is counted per caller x priority, not per request (the proxy cannot
    recognize retries), and long jobs are protected only by that credit => **split work into small pieces; do not
    hold a slot for ten minutes with one request** (measured 2026-12-02: single `agent.gmail-watch` requests of 598s /
    464s starved the work side's batch for 11 minutes).
  - `batch`: one-after-another throughput work (bulk summaries, tidying, replays); being late is fine. Also streamed
    automatically; both interactive **and** background preempt it (anyone's agent session comes before batch), and
    anti-starvation guarantees it is not pushed out forever (someone else's starving batch can also preempt your
    running batch, as above). Give batch work a generous `budget_s` (after preemption it has to come back per
    `Retry-After`).
  - For background / batch with thinking on (a turn can take hundreds of seconds) also pass `min_attempt_s=`
    (~ your slowest turn; since 0.6.0): after a preemption, if the remaining budget cannot fit a turn the client does
    not start one (it would be cut by the budget and waste the engine) and returns `failure="unavailable"`
    (`stop_reason` is `preempted` or `unavailable`) + `retry_after_s`, so you come back on the next tick
    ([../design/client.md](../design/client.md) §2 / §5).
- `purpose` / `max_tokens` / `budget_s` are mandatory too (no defaults): `purpose` is a short machine-readable name
  (`[a-z0-9][a-z0-9_.:-]*`) that goes into the usage log; `budget_s` = the longest this step may wait, and all client
  retries happen within it.
- Thinking: `thinking=None` = off; to turn it on pass one of `caps.thinking_efforts` (since 2026-11-29 that is
  `minimal` / `low` / `medium` / `high` / `xhigh`, as the server says; the older `low` / `medium` / `xhigh` still work).
  With thinking off the library **does not send** the effort field (sending only the effort field turns thinking on).
  Choosing a level (measured, [../design/agent.md](../design/agent.md) §3.2): short Q&A / extraction = off; reasoning
  / making changes = `medium`; `low` was measured slower than `medium`, avoid it.
- Model facts (window, vision support, caveats) always come from `caps`; never hard-code them -- the model changes.

## 4. Results, stop reasons, retries (requirements 5, 6)

```python
if r.ok:
    print(r.text)                 # r.tool_calls / r.reasoning / r.usage / r.seed
    if r.stop_reason == "truncated":   # cut off at max_tokens
        ...
else:
    r.failure, r.stop_reason, r.advice, r.retry_after_s, r.detail
```

- `chat` / `run` / `embed` **never raise** (only bad arguments raise `ValueError`; Ctrl-C propagates as usual). They
  return a structured `Result` ([../design/client.md](../design/client.md) §2-§3).
- `stop_reason` is one of `complete` (finished normally, including tool calls) / `truncated` / `timeout` / `preempted`
  (background / batch preempted by a higher priority, or yielded to starving work) / `queue_full` (your pending
  requests hit the quota) / `unavailable` (queue timeout / engine or proxy restarting / unreachable) / `rejected` (not
  sent or refused: config, key, allowlist, arguments, vision unsupported, input over the window) / `error` (anything
  else).
- `advice`: `fallback` = cannot be done this time, switch to another path now; `defer_or_fallback` = the service is
  temporarily busy; non-urgent work should come back after `retry_after_s` seconds.
- **Retrying is the library's job**: 429 / 503 / unreachable / cut streams are retried within `budget_s` with
  `Retry-After` backoff; do not wrap another retry layer around it. Each attempt **uses a fresh random seed** (identical
  requests without a seed give identical output, so a plain retry is wasted); `r.seed` records the last one sent. For
  reproducibility pin `seed=...` and it is used every time.
  When you ask again because the answer was unsatisfactory, just call `chat` again (the seed changes automatically), or
  use `c.run(msgs, validate=...)` to let the library validate + correct at most once:

```python
def must_be_json(text: str) -> list:
    import json
    try:
        json.loads(text); return []
    except ValueError as e:
        return ["not valid JSON: %s" % e]

r = c.run(msgs, validate=must_be_json, purpose="gideon.extract", max_tokens=800, budget_s=120, priority="interactive")
# still invalid after correction -> r.failure == "invalid_output"; r.problems is the last round's problem list
```

- With thinking on, if the first round hits `max_tokens` without writing a single character of the answer (thinking
  used up the cap), the library **does not correct** and returns `invalid_output` directly (since 0.6.0; a correction
  round would be truncated again): raise `max_tokens` / lower the thinking level / split the input.

- Input too long -> not sent, `failure="context_overflow"`; trim / split first
  (`local_llm.client.context.fit_head_tail` / `chunk_lines`, budget from `context.input_budget`).
- Usage: `Client(on_record=fn)` calls back with one row per call (who, purpose, priority, outcome, tokens, duration --
  never the content), to be written into Gideon's own store; the proxy keeps a separate per-caller metadata log.

## 5. Tools: Python functions use the tool loop, multi-step read/write uses Pi (requirement 3)

```python
from local_llm.agent.toolloop import Tool, run

def get_weather(city: str) -> str:
    return weather_api(city)

out = run(c, [{"role": "user", "content": "Do I need an umbrella in Example City tomorrow?"}],
          [Tool("get_weather", "Get the weather forecast for a city",
                {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}, get_weather)],
          purpose="gideon.weather", max_tokens=600, budget_s=90, priority="interactive", max_steps=4)
out.result.text, out.stop_reason, out.calls          # stop_reason gains max_steps; not enough budget for the next step = timeout
```

- Tools run synchronously inside the Gideon process, without Pi and without node; a tool exception is fed back to the
  model as an error description and never escapes the loop.
- Tool parameter schemas use only string / integer / boolean (never union types like `["integer","null"]`: the
  engine's streaming parser crashes on them).
- For **exact** counts / sums / date differences / table statistics (model mental arithmetic is unreliable, see
  `caps.caveats`): add the built-in code-sandbox tool to this call's `tools`
  (`local_llm.agent.sandbox.python_tool(inputs={"bills.csv": text})`, since 0.3.0; macOS only, check
  `sandbox.available()` first). The model writes Python, it runs in the sandbox (no network, reads only this turn's
  inputs, cannot read `$HOME`, CPU / memory / output / wall-clock limits), and the result goes back to the model.
  Interface and limits in [../design/agent.md](../design/agent.md) §7; run `local-llm sandbox check` once on the
  machine to confirm every wall holds.
- For the model to read/write files / run commands / hold long sessions: use Pi (`local_llm.agent.pi`; pinned install,
  a local relay holds the real key, config rendered from server capabilities). The machine running Pi needs node;
  install once with `local-llm pi ensure`. How to assemble it: [../design/agent.md](../design/agent.md) §4.5; Pi
  sessions always use `priority="background"`.
- **Device profile (since v0.5.0, replaces Gideon's own `qwen_tools.run_loop`)**: `local_llm.agent.pi.loop.run` -- a
  tool allowlist per call (read / write / device from `loop.TIERS`), a cwd + add_dirs directory fence (reads in cwd +
  add_dirs, writes only in cwd), per-call / total output caps, `scrub=` redaction, distinct failure classes (`text` is
  always empty when `ok=False`). Usage, failure classes and an item-by-item mapping to `run_loop` (including: bash has
  no job_wait, commands still running at `deadline_s` are killed, `on_record` is never called) are in
  [../design/pi-loop.md](../design/pi-loop.md).
  The search tier uses `local_llm.agent.websearch.run` (since v0.4.0, see the web_search section below); the none tier
  calls `client.chat` directly.
  Since v0.5.1: `$TMPDIR` inside device-tier bash is private to the run and deleted afterwards (write anything to keep
  into cwd); a request still in flight at the wall-clock deadline is reported as `deadline` (previously it could be
  reported as `model_unavailable` because of an earlier 503); the ledger gains `error = guard_timeout` (the guard did
  not decide in time; the call was blocked / the result withheld).

```python
from local_llm.agent.pi import loop as PL
out = PL.run(c, prompt=task.prompt, tools=PL.TIERS[task.tools], cwd=str(cwd), add_dirs=task.add_dirs,
             limits=PL.Limits(tool_output_chars=8000, total_output_chars=48000), priority="background", thinking="medium",
             deadline_s=task.timeout_sec, max_requests=24, workdir=str(run_dir), scrub=scrub, require_tool_success=True)
text = out.text if out.ok else None          # on failure see out.failure / out.why (model_unavailable = service unusable this time; rejected = the request itself is wrong)
# put the capcatalog section into task.prompt first; never inject it via system_prompt_file (that replaces Pi's own system prompt entirely)
```

## 6. Embedding

```python
r = c.embed(["Talked with a friend at a cafe this afternoon about changing jobs"], input_type="document", priority="query", budget_s=15)
if r.ok:
    vec = r.vectors[0]            # 1024 dims (per r.dim / caps.embed["dim"]), L2-normalized: cosine = dot product
```

- Gideon **may only use `input_type="document"`** (the `gideon` embed rule in the deploy config; omitting it also means
  `document`). Never pass `query` (400): the built-in query instruction is written for engineering-session retrieval.
  For instruction-aware queries, put the instruction into the text and still use `input_type="document"`:

```python
q = "Instruct: Given a user's question, retrieve diary entries that answer it\nQuery: When did I last talk with my friend about changing jobs?"
r = c.embed([q], input_type="document", priority="query", budget_s=15)
```

- `priority`: `query` = interactive lookup (ahead of batch); `batch` = bulk indexing (gated when the generation engine
  is busy / the host has heavy work / memory is tight: the library **does not wait**, it returns `failure="busy"` +
  `retry_after_s` and you come back on the next tick). At most `caps.embed["max_inputs"]` inputs per call, at most
  `max_chars` characters each; the tail beyond `max_tokens` is truncated (`r.truncated`).
- `caps.embed["input_types"]` lists every name the service knows, not the ones Gideon may use.
- The model cold-starts on first use (a few seconds) and exits after an idle period. Model / dimension changes are
  announced in the CHANGELOG; stored vectors must then be recomputed.

## 7. What you do not need to handle / must not do

- Never connect to the engine port directly, never send `/admin/*`; the library writes the `model` field as
  `local_llm/<purpose>` and the proxy pins it to the served model (callers cannot pick the model).
- Never send `chat_template_kwargs` (the engine ignores it and the library rejects it); use only `thinking=` for
  thinking.
- Service down / restarting: the library returns `unavailable` / `unreachable` (`defer_or_fallback`); alerting is the
  host operator's job, Gideon does not need to notify anyone.

## 8. CLI self-check

```bash
local-llm health --base-url http://10.0.0.9:18080/v1                     # OK = proxy and engine are up
local-llm capabilities --base-url http://10.0.0.9:18080/v1 --json        # model / window / thinking levels / embedding
local-llm ask --base-url http://10.0.0.9:18080/v1 --key-file ~/.config/gideon/local_llm.key --caller gideon \
    --purpose gideon.smoke --max-tokens 50 --budget-s 30 --priority interactive --instruction "Reply with just: OK" --json
```

`ask` exit codes: 0 done, 3 could not be done this time (see `failure` / `stop_reason` in the JSON), 2 usage error.

## 9. Available now (friday switched to this repo's service on 2026-10-25)

- friday already runs this repo's `local-llm-engine` / `local-llm-proxy` (switched 2026-10-25 08:08 PDT;
  `GET /v1/capabilities` is available).
  If a capabilities request ever returns 404 -> `failure="incompatible_server"` (`stop_reason="rejected"`,
  `advice="fallback"`) = the host is not running this repo's service; contact the operator.
- The server still treats legacy calls without a priority header with `gideon`'s declared priority (interactive), so
  the switch itself does not break Gideon's existing integration; priorities become truly per call only after moving
  to this library.
- Self-check: `local-llm capabilities --base-url http://10.0.0.9:18080/v1` returning model info = service healthy;
  404 = the host is not running this repo's service.

## 10. Web search (since 0.4.0; Gideon moved to this and dropped its own implementation)

The server has web search enabled for `gideon` (deploy config `callers.gideon.web_search`; the backend is the NAS
SearXNG instance Gideon deployed, reached over ssh through the proxy on friday).
Interface, rules and measurements in full: [../design/websearch.md](../design/websearch.md). How Gideon's existing
code maps over:

| Gideon today | Replace with |
|---|---|
| `gateway/websearch.search(query)` -> dict / `SearchError` | `c.web_search(query, purpose="gideon.web-search", budget_s=45)` -> `WebSearchResult` (`r.ok` / `r.results` / `r.unresponsive_engines` / `r.answers`; on failure see `r.failure`: `search_failed` / `search_inconclusive` / `busy` ...; never raises) |
| `gateway/websearch.render(res)` | `local_llm.agent.websearch.render(r.results, r.unresponsive_engines)` (same untrusted-content disclaimer) |
| `qwen_tools.Toolbox.t_web_search` + `seen_urls` + "no cited URL -> invalid_output" | the whole thing: `local_llm.agent.websearch.run(c, msgs, purpose=..., max_tokens=..., budget_s=..., priority=..., max_steps=..., search_budget_s=45)` -> `ans.ok` / `ans.text` / `ans.cited`; tool only: `ws = WebSearch(c, purpose=..., budget_s=45)`, `ws.tool()`, after answering `judge(text, attempted=ws.attempted, succeeded=ws.succeeded, seen_urls=ws.seen_urls)` |

- The rules match Gideon's current ones (item by item, with code locations: [../design/websearch.md](../design/websearch.md)
  §3; result count / snippet length / URL length caps come from the `web_search` service capability, byte caps and
  title truncation are in the constants §3 points to).
  **Added**: the form sends `safesearch` (bing was measured mixing in adult sites); queries that look like secrets /
  contain invisible characters are rejected by the proxy with 400 (they never leave); rate limits (one for `gideon`,
  one for the whole service; over the limit -> 429 `rate_limited` + `retry_after_s`); when the answer cites nothing /
  steps run out while still searching, the library runs **one bounded correction round** (tools off, answer only) and
  judges again.
  **Fixed a hole in Gideon's current implementation**: the NAS SearXNG returns `answers` as a list of objects, while
  Gideon validated them as strings => any query with an instant answer failed entirely
  (pitfall card `docs/pitfalls/websearch/searxng-answers-are-objects-not-strings.md`).
- Reading the outcome: `ans.ok` -> use `ans.text` + `ans.cited`; otherwise check `ans.failure`: `invalid_output`
  (`ans.why` = `uncited`: tell the user "found no sourced information"; `no_search_succeeded` / `not_searched` = the
  search did not succeed), `timeout` (budget ran out before answering), anything else is a client failure class
  (temporary service trouble: see `advice`). Never hand an empty `ans.text` to the user as "nothing found".
- After the switch Gideon no longer needs `ssh nas`; to raise `gideon`'s search limits, change friday's deploy config
  (via the operator); NAS headroom is checked on the NAS side.
- The host must first run the 0.4.0 proxy (`pm2 restart local-llm-proxy`). Before that, `c.web_search` returns
  `incompatible_server` (no `web_search` in capabilities).
