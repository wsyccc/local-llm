# -*- coding: utf-8 -*-
"""local_llm.serve.embedgate -- the layer in the proxy that manages the embedding worker: **admission** (pure function) + on-demand launch / reuse / serial forwarding.

Why in the proxy: the source-IP allowlist, key-based caller identification and usage logs already exist there; the proxy is also **the only place that knows whether the generation engine is generating right now** (it forwards every
generation request) => no new port on the LAN; the embedding worker listens only on loopback.

## OpenAI-compatible (`openai_request` / `openai_response`)
Callers use the OpenAI embeddings spec; `input_type` is an extension field, with per-caller rules in the deployment config `callers.<name>.embed`.

## Admission (`admission`; all criteria live here)
| Situation | Interactive query (`X-Embed-Priority: query`, default) | Bulk indexing (`batch`) |
|---|---|---|
| Generation engine is generating (in-flight generation requests in the proxy) | admit (a query takes tens of ms) | **yield**: 429 + `Retry-After` |
| Host heavy-work lock held by work **that must be yielded to** (deployment config `heavy_lock_*`; logic `heavy_busy` -> `holder_yields`) | admit | **yield** |
| Host heavy-work lock held by work that "takes the lock only to queue among itself" (holder card why matches `heavy_lock_no_yield_why_prefixes`) | admit | **admit** |
| Worker not started, and the embedding model doesn't fit after the resident generation model | 503 (config problem: this machine can't fit it at all) | same |
| Worker not started, available memory now − model need < `EMBED_FLOOR_MB` | 503 + `Retry-After` | 429 yield |
| Worker running, available memory now < `EMBED_FLOOR_MB` | admit (model already in memory) | **yield** |
| Unknown (probe unreadable) | admit | **yield** (unknown counts as busy; bulk is not urgent) |
- All embedding requests go through one lock (only one batch on the GPU at a time). ⛔ No retries on the caller's behalf: yielding means 429 + `Retry-After`.
- "Available now" = `memprobe.available_mb` (the smaller of two measures: macOS memory pressure doesn't count Metal dirty memory, so the resident generation model would be missed).

## Heavy-work lock: yield only to heavy work **worth protecting**, not to holders that "only take it to queue among themselves"
On friday that lock protects test runs; the operator's (dev harness) own full pytest runs also take it, purely to queue **among themselves** -- most of the time it is held by one full run after another
(measured: session-vector bulk yielded six times out of eight), while bulk embedding runs on the GPU and barely competes with those CPU-bound tests; tight memory is covered separately by `EMBED_FLOOR_MB`.
=> `heavy_busy` reads the lock holder's card (deployment config `heavy_lock_holder_card`) and hands it to `holder_yields`; prefixes that don't get yielded to are in the deployment config
`heavy_lock_no_yield_why_prefixes` (⛔ this repo knows nothing about any caller's lock semantics; it only follows config).

## Worker lifecycle
- First admitted request arrives, nobody on the port -> launch `worker_argv` (own venv, loopback only, key = engine key via env); wait for `/health` to be ready
  (≤ `EMBED_START_TIMEOUT_S`); fails to start -> 503 + reason. A worker already on the port that accepts the engine key -> reused directly.
- The worker exits on its own after `EMBED_IDLE_S` idle, or when its parent (the proxy) is gone; the proxy never needs to kill it (⛔ never kill by process name).
"""
from __future__ import annotations

import base64
import dataclasses
import errno
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple


from local_llm import models as M
from local_llm._internal import memprobe
from local_llm.serve import config as C


@dataclasses.dataclass(frozen=True)
class Decision:
    admit: bool
    status: int = 200            # status code when not admitted (429 yield / 503 doesn't fit)
    why: str = ""
    retry_after_s: Optional[int] = None


def admission(priority: str, *, worker_up: bool, engine_inflight: int, heavy_busy: Optional[bool],
              avail_mb: Optional[int], usable_mb: Optional[int], need_mb: int,
              floor_mb: int = C.EMBED_FLOOR_MB) -> Decision:
    """Admission (pure function; table in the module docstring). `heavy_busy` / `avail_mb` / `usable_mb` of None = unknown."""
    batch = priority == C.PRIORITY_BATCH
    ra = C.EMBED_BATCH_RETRY_S
    if batch:
        if engine_inflight > 0:
            return Decision(False, 429, "generation engine is busy (%d in flight); bulk indexing yields" % engine_inflight, ra)
        if heavy_busy is None:
            return Decision(False, 429, "cannot tell whether the local heavy-work lock is held (counted as busy; bulk is not urgent)", ra)
        if heavy_busy:
            return Decision(False, 429, "host heavy-work lock is held (full test run / dependency install / push); bulk indexing yields", ra)
    if not worker_up:
        if usable_mb is not None and usable_mb < need_mb:
            return Decision(False, 503, "this machine has only %dMB left after the resident generation model; the embedding model does not fit (needs %dMB)"
                            % (usable_mb, need_mb), None)
        if avail_mb is None:
            if batch:
                return Decision(False, 429, "cannot tell available memory right now (counted as busy; bulk is not urgent)", ra)
        elif avail_mb - need_mb < floor_mb:
            return Decision(False, 429 if batch else 503,
                            "available memory %dMB; loading the embedding model (%dMB) would drop below the floor %dMB" % (avail_mb, need_mb, floor_mb),
                            ra)
    elif batch and (avail_mb is None or avail_mb < floor_mb):
        return Decision(False, 429, "available memory %s is below the floor %dMB; bulk indexing yields"
                        % ("unknown" if avail_mb is None else "%dMB" % avail_mb, floor_mb), ra)
    return Decision(True)


#: OpenAI `encoding_format`: float = float array (default); base64 = base64 of little-endian float32 (the official OpenAI SDK asks for it by default).
ENCODINGS = ("float", "base64")


def openai_request(body: bytes, rule) -> Tuple[bytes, str, str]:
    """Caller's `/v1/embeddings` body -> `(body for the worker, encoding_format, error)` (pure function; non-empty error = 400).
    Accepted per the OpenAI embeddings spec: `input` = string or array of strings (⛔ token arrays rejected: the service picks the model, the tokenizer is not the caller's);
    `model` / `user` ignored (the deployment config picks the model); `dimensions` passed to the worker as is (only MRL models may truncate, the worker decides);
    `encoding_format` ∈ `ENCODINGS`; `input_type` (extension field) per this caller's rule `rule` (`deploycfg.EmbedRule`)."""
    try:
        obj = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return b"", "", "request body is not valid JSON"
    if not isinstance(obj, dict):
        return b"", "", "request body must be a JSON object"
    inp = obj.get("input")
    texts = [inp] if isinstance(inp, str) else inp
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        return b"", "", "input must be a non-empty string or array of strings (token arrays not accepted)"
    allowed, default = rule.input_types, rule.default
    itype = obj.get("input_type")
    if itype is None or itype == "":
        if not default:
            return b"", "", "input_type must be given: %s (⛔ no default)" % " or ".join(allowed)
        itype = default
    if itype not in allowed:
        hint = "" if C.PRIORITY_QUERY in allowed else \
            " (the query instruction is written for engineering-session retrieval; for instruction-aware queries, put `Instruct: <task>\\nQuery:` into the text and use input_type document or omit it)"
        return b"", "", "input_type must be %s, got %r%s" % (" / ".join(allowed), itype, hint)
    enc = obj.get("encoding_format") or "float"
    if enc not in ENCODINGS:
        return b"", "", "encoding_format accepts only %s, got %r" % (" / ".join(ENCODINGS), enc)
    out = {"input": texts, "input_type": itype}
    if obj.get("dimensions") is not None:
        out["dimensions"] = obj["dimensions"]
    return json.dumps(out, ensure_ascii=False).encode("utf-8"), enc, ""


def openai_response(raw: bytes, encoding: str) -> bytes:
    """Worker answer -> returned in the `encoding_format` the caller asked for (pure function). base64 = each vector packed as little-endian float32, then base64
    (OpenAI's format); float as is. Unrecognized bodies are returned as is (status code unchanged)."""
    if encoding != "base64":
        return raw
    try:
        obj = json.loads(raw.decode("utf-8"))
        for d in obj.get("data") or ():
            v = d.get("embedding")
            if isinstance(v, list):
                d["embedding"] = base64.b64encode(struct.pack("<%df" % len(v), *v)).decode("ascii")
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except (ValueError, AttributeError, TypeError, struct.error):
        return raw


def priority_of(headers) -> str:
    """Header -> `query` / `batch` (absent / unrecognized -> query: interactive treatment is the **least harmful to others** of the generous options; bulk must be explicit)."""
    v = str(headers.get(C.EMBED_PRIORITY_HEADER) or "").strip().lower()
    return C.PRIORITY_BATCH if v == C.PRIORITY_BATCH else C.PRIORITY_QUERY


# ── probes (thin IO) ─────────────────────────────────────────────────────────
def flock_busy(path: str) -> Optional[bool]:
    """Is someone else's flock held right now (open read-only, try a non-blocking shared lock, release at once). No path / lock file missing = not busy; unknown -> None.
    ⛔ Never creates the lock file."""
    if not path:
        return False
    try:
        import fcntl  # noqa: PLC0415
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except (OSError, ImportError):
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return True
            return None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def holder_yields(holder, *, host: str, alive: Callable[[int], bool],
                  harness_prefixes: Tuple[str, ...]) -> Optional[bool]:
    """While the heavy-work lock **is held**, should bulk embedding yield to the holder (pure function; see "Heavy-work lock" in the module docstring).
      · True  = yield: unrecognized holder (⛔ unrecognized is treated as heavy work worth protecting);
      · False = don't yield: card why equals one of `harness_prefixes`, or is `<prefix>:<…>` (whole-prefix match, ⛔ no sloppy startswith);
      · None  = unknown (caller counts it as busy): card unreadable / not from this machine / that pid is gone (card left by a previous holder)."""
    if not isinstance(holder, dict):
        return None
    if str(holder.get("host") or "") != host:
        return None
    try:
        pid = int(holder.get("pid"))
    except (TypeError, ValueError):
        return None
    if pid <= 0 or not alive(pid):
        return None
    why = str(holder.get("why") or "")
    if any(why == p or why.startswith(p + ":") for p in harness_prefixes if p):
        return False
    return True


def read_holder(path: str):
    """Lock holder card -> dict; unreadable / bad JSON / not an object -> None (⛔ never invent one)."""
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:                    # exists, just not our process
        return True
    except OSError:
        return False
    return True


def heavy_busy(deploy) -> Optional[bool]:
    """Is the host heavy-work lock held right now by work **that must be yielded to**: no lock configured / nobody holds it -> False; held and no card configured -> True;
    card configured -> `holder_yields` (card why matches `heavy_lock_no_yield` -> False; unknown -> None, caller counts it as busy)."""
    held = flock_busy(deploy.heavy_lock_path)
    if not held:
        return held
    if not deploy.heavy_lock_holder_card:
        return True
    return holder_yields(read_holder(deploy.heavy_lock_holder_card), host=socket.gethostname(), alive=pid_alive,
                         harness_prefixes=deploy.heavy_lock_no_yield)


def usable_mb(total_mb: Optional[int], deploy) -> Optional[int]:
    """Total memory minus the resident generation model (that profile's measured peak) (pure function); unknown (total unreadable / peak not measured under the current window) -> None."""
    if total_mb is None or total_mb <= 0 or M.peak_problem(deploy.profile, deploy.model.context_window):
        return None
    return max(0, int(total_mb) - int(round(deploy.profile.peak_gb * 1024)))


def mem_probe(deploy) -> Tuple[Optional[int], Optional[int]]:
    """-> (available MB now, budget MB after the resident generation model); unreadable cells are None."""
    return memprobe.available_mb(), usable_mb(memprobe.mem_total_mb(), deploy)


def worker_argv(deploy, *, idle_s: int = C.EMBED_IDLE_S) -> List[str]:
    """Command that launches the worker (pure function). `-I`: ignores PYTHON* env and keeps cwd out of sys.path (the worker inserts its package dir itself).
    The worker's key goes via env `config.EMBED_WORKER_KEY_ENV` (never in ps)."""
    m = deploy.embed_model
    return [deploy.embed_python, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "embedworker.py"),
            "--model", m.name, "--model-dir", os.path.join(deploy.home, m.rel),
            "--host", C.ENGINE_HOST, "--port", str(deploy.embed_port), "--idle-s", str(int(idle_s)),
            "--max-tokens", str(C.EMBED_MAX_TOKENS), "--batch", str(C.EMBED_BATCH)]


# ── worker ───────────────────────────────────────────────────────────────────
class Supervisor:
    """One per proxy process. `handle(body, priority, inflight)` -> `(status, headers, body_bytes, meta)`."""

    def __init__(self, *, key: str, deploy, model: Optional[M.EmbedModel] = None,
                 host: str = C.ENGINE_HOST, port: Optional[int] = None, argv: Optional[list] = None,
                 probes: Optional[Dict[str, Callable]] = None, start_timeout_s: float = C.EMBED_START_TIMEOUT_S,
                 popen: Callable = subprocess.Popen, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.key = key
        self.model = model or deploy.embed_model
        if self.model is None:
            raise ValueError("the deployment config declares no embed_model (a proxy without embedding should not create a Supervisor)")
        self.host, self.port = host, int(port if port is not None else deploy.embed_port)
        self.argv = argv or worker_argv(deploy)
        self.probes = probes or {"heavy": lambda: heavy_busy(deploy), "mem": lambda: mem_probe(deploy)}
        self.start_timeout_s = float(start_timeout_s)
        self.popen = popen
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()
        self.proc = None
        self.spawns = 0
        self.last_error = ""
        self.failed_at: Optional[float] = None
        #: The worker `/health` seen while handling the latest request (+ when) -- `/healthz` reports only this, ⛔ never asks the worker live
        #: (`/healthz` already queries the 27B engine once; chaining the worker too would make deploy-check's probe time out first).
        self.last_health: Optional[dict] = None
        self.last_health_at: Optional[float] = None

    # —— is the worker up ——
    def _get(self, path: str, timeout: float = 3.0) -> Tuple[int, dict]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer " + self.key})
            r = conn.getresponse()
            raw = r.read(1 << 16)
            try:
                return r.status, json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                return r.status, {}
        finally:
            conn.close()

    def worker_health(self) -> Optional[dict]:
        """Is there a worker on the port that accepts our key -> its /health; none / rejects -> None."""
        try:
            st, j = self._get("/health")
        except (OSError, http.client.HTTPException):
            return None
        return j if st == 200 and j.get("ok") else None

    def _spawn(self) -> Tuple[bool, str]:
        if not os.access(self.argv[0], os.X_OK):
            return False, "embedding venv not found at %s (setup: docs/design/embedding.md)" % self.argv[0]
        env = dict(os.environ)
        env[C.EMBED_WORKER_KEY_ENV] = self.key
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        try:
            self.proc = self.popen(self.argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=None, close_fds=True)
        except OSError as e:
            return False, "cannot launch worker: %s: %s" % (type(e).__name__, e)
        self.spawns += 1
        t0 = self.clock()
        while self.clock() - t0 < self.start_timeout_s:
            if self.proc.poll() is not None:
                return False, "worker exited right after starting (rc %s; see the [local-llm-embed] lines in the proxy's pm2 log)" % self.proc.returncode
            if self.worker_health():
                return True, ""
            self.sleep(0.5)
        # a worker that never became ready is the child I just launched (handle in hand, reaped by pid, ⛔ never killed by name): left alone it would keep holding the port
        try:
            self.proc.kill()
            self.proc.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return False, "worker not ready within %ds (reaped)" % int(self.start_timeout_s)

    def status(self) -> dict:
        """For `/healthz` (⛔ sends no network request): whether the worker process this proxy launched is alive + the worker status seen while handling the latest request."""
        running = self.proc is not None and self.proc.poll() is None
        out = {"model": self.model.name, "running": running, "spawns": self.spawns, "last_error": self.last_error}
        if self.last_health is not None:
            h = self.last_health
            out["last_seen"] = {k: h.get(k) for k in ("pid", "up_s", "idle_s", "rss_mb", "mps_mb")}
            out["last_seen_s_ago"] = int(self.clock() - (self.last_health_at or self.clock()))
        return out

    # —— one request ——
    def handle(self, body: bytes, *, priority: str, engine_inflight: int) -> Tuple[int, Dict[str, str], bytes, dict]:
        meta = {"priority": priority, "spawned": False, "deferred": ""}
        with self.lock:                                   # serialized: only one batch on the GPU at a time
            if self.proc is not None and self.proc.poll() is not None:
                self.proc = None                          # the previous worker exited when idle: reap it (no zombies)
            h = self.worker_health()
            if h:
                self.last_health, self.last_health_at = h, self.clock()
            up = bool(h)
            # interactive query + worker up = memory is not checked (admission doesn't use that cell); saves a sysctl per query
            avail, usable = self.probes["mem"]() if (not up or priority == C.PRIORITY_BATCH) else (None, None)
            heavy = self.probes["heavy"]() if priority == C.PRIORITY_BATCH else False
            d = admission(priority, worker_up=up, engine_inflight=engine_inflight, heavy_busy=heavy,
                          avail_mb=avail, usable_mb=usable, need_mb=C.embed_need_mb(self.model))
            if not d.admit:
                meta["deferred"] = d.why
                return d.status, ({"Retry-After": str(d.retry_after_s)} if d.retry_after_s else {}), \
                    _err(d.status, d.why, "embed_deferred" if d.status == 429 else "embed_unavailable"), meta
            if not up:
                wait = None if self.failed_at is None else C.EMBED_RESPAWN_BACKOFF_S - (self.clock() - self.failed_at)
                if wait is not None and wait > 0:
                    why = "embedding worker failed to start %ds ago (%s); retry in %ds" % (
                        int(self.clock() - self.failed_at), self.last_error, int(wait) + 1)
                    return 503, {"Retry-After": str(int(wait) + 1)}, _err(503, why, "embed_unavailable"), meta
                ok, why = self._spawn()
                meta["spawned"] = True
                if not ok:
                    self.last_error = why
                    self.failed_at = self.clock()
                    print("[local-llm-proxy] embedding worker failed to start: %s" % why, file=sys.stderr, flush=True)
                    return 503, {"Retry-After": str(C.EMBED_RESPAWN_BACKOFF_S)}, _err(503, why, "embed_unavailable"), meta
                self.failed_at = None
            conn = http.client.HTTPConnection(self.host, self.port, timeout=C.EMBED_TIMEOUT_S)
            try:
                conn.request("POST", "/v1/embeddings", body=body, headers={
                    "Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                    "Content-Length": str(len(body))})
                r = conn.getresponse()
                raw = r.read()
                return r.status, {"Content-Type": r.getheader("Content-Type") or "application/json"}, raw, meta
            except (OSError, http.client.HTTPException) as e:
                why = "worker unreachable / disconnected midway: %s: %s" % (type(e).__name__, e)
                self.last_error = why
                return 503, {"Retry-After": "30"}, _err(503, why, "embed_unavailable"), meta
            finally:
                conn.close()


def _err(status: int, why: str, etype: str) -> bytes:
    return json.dumps({"error": {"message": why, "type": etype, "code": status}}, ensure_ascii=False).encode("utf-8")
