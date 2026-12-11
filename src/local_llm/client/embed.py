# -*- coding: utf-8 -*-
"""local_llm.client.embed -- embedding calls (via the same proxy's `/v1/embeddings`; `Client.embed` calls into this).

Same proxy, same key, same failure classes / backoff / "degrade immediately" contract (`core.FAILURES` / `core.advice_for`). The server picks the model
(`embed` in `/v1/capabilities`); the caller only states `input_type` (query / document) and `priority` (query / batch).

    r = client.embed(["how do I search sessions"], input_type="query", priority="query", budget_s=15)
    if r.ok: r.vectors[0]          # L2-normalized list of floats
    else:    r.failure / r.advice / r.retry_after_s

- `priority="batch"` (indexing) gated by the proxy -> 429 + `Retry-After`: **no waiting here**, returns `failure=busy` and `retry_after_s` directly
  -- whether and how long to wait is the caller's call (⛔ do not "give up the whole tick at the first yield": that tick only saw a single instant; pitfall
  `docs/pitfalls/embedding/batch-yield-retry-after-is-not-the-next-cycle.md`); only `query` backs off and retries within the budget.
- Reaching the proxy uses the same criteria as generation calls (`Client.route` -> `reach`): direct / on-demand SSH forward via another host / unreachable -> immediately
  `not_allowlisted`, no request sent, **no key fetched**. Forward fails to start -> `unreachable`.
- Then probe `/healthz` (no key, `HEALTH_TIMEOUT_S`, only requires the **connection** to succeed): proxy says source not allowlisted -> `forbidden`; cannot connect -> `unreachable`.
  Connected but slow to answer = the proxy is waiting on the generation engine; send anyway (embedding does not go through that engine).
- Never raises (only `ValueError` for bad arguments). Does not call `on_record` (that ledger is for generation calls; the proxy records every embedding per caller on its side).
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import os
import socket
import sys
import time
from typing import Any, Callable, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from local_llm.client import capabilities as CAPS
from local_llm.client import core as CL
from local_llm.client import reach as R

#: Failure class for "gated by the proxy, should yield" (it is `core.FAIL_BUSY`).
FAIL_BUSY = CL.FAIL_BUSY

#: Max wait to **connect** for the health probe (seconds; a LAN round trip is a few ms, if it cannot connect it cannot connect). Connected but slow != unreachable: before answering `/healthz`
#: the proxy asks the generation engine, and embedding never goes through that engine.
HEALTH_TIMEOUT_S = 2.0


@dataclasses.dataclass
class EmbedResult:
    ok: bool = False
    vectors: list = dataclasses.field(default_factory=list)
    model: str = ""
    dim: int = 0
    tokens: Optional[int] = None
    truncated: Optional[int] = None
    failure: str = ""
    detail: str = ""
    retry_after_s: Optional[float] = None
    status: Optional[int] = None
    duration_s: float = 0.0
    attempts: list = dataclasses.field(default_factory=list)

    @property
    def advice(self) -> str:
        return "" if self.ok else CL.advice_for(self.failure)


def build_body(texts: Sequence[str], *, input_type: str, dimensions: Optional[int]) -> dict:
    """Request body (pure). `model` is fixed as `local_llm/embed`: the server decides which model to use (callers cannot choose)."""
    if input_type not in ("query", "document"):
        raise ValueError("input_type must be query or document")
    body = {"model": "local_llm/embed", "input": list(texts), "input_type": input_type, "encoding_format": "float"}
    if dimensions is not None:
        body["dimensions"] = int(dimensions)
    return body


def parse_response(obj: Mapping, n: int) -> tuple:
    """Answer -> `(vectors, model, dim, tokens, truncated)`; wrong count / shape -> ValueError (pure)."""
    data = obj.get("data")
    if not isinstance(data, list) or len(data) != n:
        raise ValueError("wrong number of data items (expected %d)" % n)
    out: List[Optional[list]] = [None] * n
    for d in data:
        i = d.get("index") if isinstance(d, Mapping) else None
        v = d.get("embedding") if isinstance(d, Mapping) else None
        if not isinstance(i, int) or not 0 <= i < n or not isinstance(v, list) or not v:
            raise ValueError("unrecognized item in data")
        out[i] = v
    if any(v is None for v in out):
        raise ValueError("data indexes incomplete")
    dims = {len(v) for v in out}
    if len(dims) != 1:
        raise ValueError("vector lengths differ")
    us = obj.get("usage") if isinstance(obj.get("usage"), Mapping) else {}
    x = obj.get("x_embed") if isinstance(obj.get("x_embed"), Mapping) else {}
    return out, str(obj.get("model") or ""), dims.pop(), us.get("prompt_tokens"), x.get("truncated")


def _health(base_url: str, timeout: float) -> tuple:
    """-> (failure class or "", detail). 403 = source host not allowlisted; **connect** failure = unreachable; everything else counts as "the proxy is up" --
    including 503 (the 27B engine is not ready; embedding does not use it) and **connected but no answer within `timeout`**: the proxy checks the source address first and answers 403 at once if not allowlisted,
    so a slow answer can only mean it is waiting on the 27B engine's `/health` (this used to be judged unreachable, so whenever the engine was busy semantic search fell back to keywords entirely)."""
    u = urlsplit(base_url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as e:
            return CL.FAIL_UNREACHABLE, "%s: %s" % (type(e).__name__, e)
        try:
            conn.request("GET", "/healthz", headers={"Connection": "close"})
            r = conn.getresponse()
            r.read(1 << 16)
        except socket.timeout:
            return "", ""                              # connected but slow: the proxy is up, waiting on the 27B engine
        except (OSError, http.client.HTTPException) as e:
            return CL.FAIL_UNREACHABLE, "%s: %s" % (type(e).__name__, e)
        if r.status == 403:
            return CL.FAIL_FORBIDDEN, "the proxy says the source host is not allowlisted (deployment config allowed_peers)"
        return "", ""
    finally:
        conn.close()


def _post(base_url: str, body: bytes, key: str, *, priority: str, header: str, timeout: float) -> tuple:
    """Send once -> (status code, body bytes, Retry-After seconds or None, failure class or "")."""
    u = urlsplit(base_url)
    path = (u.path.rstrip("/") or "") + "/embeddings"
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=min(CL.CONNECT_TIMEOUT_S, timeout))
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as e:
            return None, ("%s: %s" % (type(e).__name__, e)).encode(), None, CL.FAIL_UNREACHABLE
        conn.sock.settimeout(max(0.1, timeout))
        try:
            conn.request("POST", path, body=body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer %s" % key, "Connection": "close",
                header: priority})
            r = conn.getresponse()
            raw = r.read()
        except socket.timeout:
            return None, b"timeout", None, CL.FAIL_TIMEOUT
        except (OSError, http.client.HTTPException) as e:
            return None, ("%s: %s" % (type(e).__name__, e)).encode(), None, CL.FAIL_UNREACHABLE
        return r.status, raw, CL.parse_retry_after(r.getheader("Retry-After")), ""
    finally:
        conn.close()


def embed(client, texts: Sequence[str], *, input_type: str, priority: str, budget_s: float,
          dimensions: Optional[int] = None, skip_health: bool = False) -> EmbedResult:
    """One embedding call (see module docstring). `texts` non-empty, count <= server capability `embed.max_inputs` (the server answers 400 beyond it)."""
    if not texts or not all(isinstance(t, str) for t in texts):
        raise ValueError("texts must be a non-empty list of strings")
    if priority not in ("query", "batch"):
        raise ValueError("priority must be query or batch")
    if not isinstance(budget_s, (int, float)) or budget_s <= 0:
        raise ValueError("budget_s must be > 0")
    clock, sleep = client.clock, client.sleep
    t0 = clock()
    deadline = t0 + float(budget_s)
    r = EmbedResult()

    def done(failure: str, detail: str, ra: Optional[float] = None) -> EmbedResult:
        r.ok, r.failure, r.detail, r.retry_after_s = False, failure, CL._clip(detail), ra
        r.duration_s = round(clock() - t0, 3)
        return r

    why = client._disabled()
    if why:
        return done(CL.FAIL_DISABLED, why)
    rt = client.route()
    if rt.kind == R.KIND_BLOCKED:
        return done(CL.FAIL_NOT_ALLOWLISTED, rt.why)
    with R.endpoint(rt, base_url=client.base_url, opener=client.opener) as ep:   # forward: the forward only stays open for this one call
        if ep.failure:
            return done(CL.FAIL_NOT_ALLOWLISTED if ep.failure == R.EP_BLOCKED else CL.FAIL_UNREACHABLE, ep.detail)
        if not skip_health:
            f, hwhy = _health(ep.base_url, min(HEALTH_TIMEOUT_S, max(0.1, deadline - clock())))
            if f:
                return done(f, hwhy)
        try:
            caps = client.capabilities(base_url=ep.base_url)
        except CAPS.CapsError as e:
            return done({"unreachable": CL.FAIL_UNREACHABLE, "forbidden": CL.FAIL_FORBIDDEN,
                         "incompatible": CL.FAIL_INCOMPATIBLE}.get(e.kind, CL.FAIL_BAD_RESPONSE), "failed to fetch server capabilities: %s" % e)
        if not caps.embed:
            return done(CL.FAIL_INCOMPATIBLE, "the server has no embedding (capability embed is empty)")
        return _embed_via(ep.base_url, texts, r, done, input_type=input_type, priority=priority, dimensions=dimensions,
                          key_fn=client.key_fn, sleep=sleep, clock=clock, t0=t0, deadline=deadline,
                          header=str(caps.embed.get("priority_header") or "X-Embed-Priority"))


def _embed_via(base_url: str, texts: Sequence[str], r: EmbedResult, done, *, input_type: str, priority: str,
               dimensions: Optional[int], key_fn, sleep, clock, t0: float, deadline: float, header: str) -> EmbedResult:
    """Fetch the key -> send within budget (`base_url` is already the address actually used this time)."""
    body = json.dumps(build_body(texts, input_type=input_type, dimensions=dimensions), ensure_ascii=False).encode()
    try:
        key = key_fn()
    except Exception as ex:  # noqa: BLE001 -- callback / file yielded nothing: hand back as is (reason contains no key)
        return done(CL.FAIL_NO_KEY, "%s: %s" % (type(ex).__name__, ex))
    rekeyed = False
    retries = 0
    last = (CL.FAIL_TIMEOUT, "not enough budget to start the first request", None)
    for n in range(CL.MAX_ATTEMPTS):
        left = deadline - clock()
        if left < 0.5:
            break
        a0 = clock()
        status, raw, ra, fail = _post(base_url, body, key, priority=priority, header=header, timeout=left)
        r.status = status
        row = {"status": status, "seconds": round(clock() - a0, 3)}
        r.attempts.append(row)
        if not fail and status == 200:
            try:
                r.vectors, r.model, r.dim, r.tokens, r.truncated = parse_response(
                    json.loads(raw.decode("utf-8", "replace")), len(texts))
            except ValueError as ex:
                return done(CL.FAIL_BAD_RESPONSE, "unrecognizable answer: %s" % ex)
            r.ok = True
            r.duration_s = round(clock() - t0, 3)
            row["failure"] = "ok"
            return r
        if not fail:
            fail = CL.classify_status(status)
            try:
                msg = str(((json.loads(raw.decode("utf-8", "replace")) or {}).get("error") or {}).get("message") or "")
            except (ValueError, AttributeError):
                msg = raw.decode("utf-8", "replace")[:200]
            detail = "HTTP %s:%s" % (status, CL._scrub(msg, key))
        else:
            detail = raw.decode("utf-8", "replace")
        row["failure"] = fail
        last = (fail, detail, ra)
        if fail == CL.FAIL_AUTH and not rekeyed:
            rekeyed = True
            try:
                key = key_fn(force=True)
            except Exception as ex:  # noqa: BLE001
                last = (CL.FAIL_NO_KEY, "refetching the key after 401 failed: %s: %s" % (type(ex).__name__, ex), None)
                break
            continue
        if priority == "batch" and fail == CL.FAIL_BUSY:
            break                                   # batch gated: no waiting here, hand back to the caller (whether / how long to wait is its call)
        if fail not in CL.RETRYABLE or n == CL.MAX_ATTEMPTS - 1:
            break
        wait = CL.backoff_s(retries, ra)
        if clock() + wait + 0.5 > deadline:
            last = (fail, detail + " (would need to wait %.0fs, not enough budget)" % wait, ra if ra is not None else wait)
            break
        row["waited_s"] = round(wait, 3)
        sleep(wait)
        retries += 1
    return done(last[0], last[1], last[2])
