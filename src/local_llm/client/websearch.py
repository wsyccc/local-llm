# -*- coding: utf-8 -*-
"""local_llm.client.websearch -- web search calls (via the same proxy's `POST /v1/web_search`; `Client.web_search` calls into this).
Design doc `docs/design/websearch.md` §5; the server side is `local_llm.serve.websearch`.

    r = client.web_search("Contoso card issuing API", purpose="me.lookup", budget_s=45)
    if r.ok: r.results            # [{title, url, content, engines}];r.unresponsive_engines / r.answers / r.urls
    else:    r.failure / r.advice / r.retry_after_s / r.detail

- Same proxy, same key, same failure classes and "degrade immediately" contract (`core.FAILURES` / `core.advice_for`): **never raises** (only `ValueError` for bad arguments).
- Route first (`Client.route` -> `reach`) -> ask server capabilities (no `web_search` -> `incompatible_server`) -> fetch the key -> send within budget.
- 401 refetches the key once; `busy` (429: quota / rate limit) / `unavailable` (503: queue timeout / proxy restarting) / `unreachable` / `server_error` (500) back off per `Retry-After` /
  `core.BACKOFF_S`; when the server says the backend is broken (`search_failed`) / inconclusive (`search_inconclusive`) -> **no retry**, returned immediately
  (calls into the NAS container should be restrained; searching again would most likely give the same result; retrying is the caller's call).
- Does not call `on_record` (the proxy records every search per caller; ⛔ query text never enters any ledger).
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import socket
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from local_llm.client import capabilities as CAPS
from local_llm.client import core as CL
from local_llm.client import reach as R

#: Server machine reason -> local failure class (⛔ neither is retried).
_REASON_FAILURE = {"search_failed": CL.FAIL_SEARCH, "search_inconclusive": CL.FAIL_SEARCH_INCONCLUSIVE}
#: Extra margin on the header wait beyond "queue cap + search timeout" (both from server capabilities) (seconds; LAN round trip + proxy write-back).
HEADER_MARGIN_S = 5.0
#: Below this remaining budget no further attempt is started (seconds; one search takes 1-2s, shorter than generation's `core.MIN_ATTEMPT_S`).
MIN_ATTEMPT_S = 2.0


@dataclasses.dataclass
class WebSearchResult:
    ok: bool = False
    query: str = ""
    results: list = dataclasses.field(default_factory=list)
    unresponsive_engines: list = dataclasses.field(default_factory=list)
    answers: list = dataclasses.field(default_factory=list)
    failure: str = ""
    detail: str = ""
    #: Machine-readable reason the server put in the error body (`serve.config.REASONS`; none given = "").
    reason: str = ""
    retry_after_s: Optional[float] = None
    status: Optional[int] = None
    duration_s: float = 0.0
    attempts: list = dataclasses.field(default_factory=list)

    @property
    def advice(self) -> str:
        return "" if self.ok else CL.advice_for(self.failure)

    @property
    def urls(self) -> List[str]:
        return [str(x.get("url") or "") for x in self.results]


def parse_response(obj: Any) -> Tuple[list, list, list]:
    """A 200 answer -> `(results, unresponsive_engines, answers)`; wrong shape -> ValueError (pure)."""
    if not isinstance(obj, Mapping) or not isinstance(obj.get("results"), list):
        raise ValueError("no results list in the answer")
    out = []
    for r in obj["results"]:
        if not isinstance(r, Mapping) or not all(isinstance(r.get(k), str) for k in ("url", "title", "content")):
            raise ValueError("unrecognized item in results")
        if not str(r["url"]).startswith(("http://", "https://")):
            raise ValueError("non-http(s) URL in results")
        eng = r.get("engines", [])
        if not isinstance(eng, list) or not all(isinstance(x, str) for x in eng):
            raise ValueError("results.engines has the wrong type")
        out.append({"title": r["title"], "url": r["url"], "content": r["content"], "engines": list(eng)})
    ue, ans = obj.get("unresponsive_engines", []), obj.get("answers", [])
    if not isinstance(ue, list) or not all(isinstance(x, str) for x in ue):
        raise ValueError("unresponsive_engines has the wrong type")
    if not isinstance(ans, list) or not all(isinstance(x, str) for x in ans):
        raise ValueError("answers has the wrong type")
    return out, list(ue), list(ans)


def _post(base_url: str, path: str, body: bytes, key: str, *, timeout: float, budget_header: str,
          queue_budget: int) -> Tuple[Optional[int], bytes, Optional[float], str]:
    """Send once -> `(status code, body, Retry-After seconds or None, failure class or "")`."""
    u = urlsplit(base_url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=max(0.1, min(CL.CONNECT_TIMEOUT_S, timeout)))
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as e:
            return None, ("%s: %s" % (type(e).__name__, e)).encode(), None, CL.FAIL_UNREACHABLE
        conn.sock.settimeout(max(0.1, timeout))
        try:
            conn.request("POST", path, body=body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer %s" % key, "Connection": "close",
                budget_header: str(max(0, int(queue_budget)))})
            r = conn.getresponse()
            raw = r.read(1 << 22)
        except socket.timeout:
            return None, b"timeout", None, CL.FAIL_TIMEOUT
        except (OSError, http.client.HTTPException) as e:
            return None, ("%s: %s" % (type(e).__name__, e)).encode(), None, CL.FAIL_UNREACHABLE
        return r.status, raw, CL.parse_retry_after(r.getheader("Retry-After")), ""
    finally:
        conn.close()


def _error_of(raw: bytes) -> Tuple[str, str]:
    """Error body -> `(machine reason, message)` (unrecognized -> the raw text, clipped)."""
    try:
        err = (json.loads(raw.decode("utf-8", "replace")) or {}).get("error")
    except (ValueError, AttributeError):
        err = None
    if isinstance(err, Mapping):
        return str(err.get("reason") or ""), str(err.get("message") or "")
    return "", raw.decode("utf-8", "replace")[:200]


def web_search(client, query: str, *, purpose: str, budget_s: float) -> WebSearchResult:
    """One web search (see module docstring). `purpose` is a short machine-readable name (as for `chat`; goes into the proxy usage log), `budget_s` = the most this call may wait (⛔ no default)."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    if not isinstance(purpose, str) or not CL._PURPOSE_RE.fullmatch(purpose):
        raise ValueError("purpose must be a short machine-readable name (%s), got %r" % (CL._PURPOSE_RE.pattern, purpose))
    if not isinstance(budget_s, (int, float)) or isinstance(budget_s, bool) or budget_s <= 0:
        raise ValueError("budget_s must be > 0 (how long this call may wait is the caller's decision, ⛔ no default)")
    clock, sleep = client.clock, client.sleep
    t0 = clock()
    deadline = t0 + float(budget_s)
    r = WebSearchResult(query=query.strip())

    def done(failure: str, detail: str, ra: Optional[float] = None, reason: str = "") -> WebSearchResult:
        r.ok, r.failure, r.detail, r.retry_after_s, r.reason = False, failure, CL._clip(detail), ra, reason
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
        caps, e = client._caps_within(ep.base_url, deadline)
        if caps is None:
            return done({"unreachable": CL.FAIL_UNREACHABLE, "forbidden": CL.FAIL_FORBIDDEN,
                         "incompatible": CL.FAIL_INCOMPATIBLE}.get(e.kind, CL.FAIL_BAD_RESPONSE), "failed to fetch server capabilities: %s" % e)
        ws = caps.web_search
        if not ws:
            return done(CL.FAIL_INCOMPATIBLE, "the server has no web search (capability web_search is empty: no backend configured, or older than 0.4.0)")
        if len(r.query) > int(ws.get("max_query_chars") or 0):
            return done(CL.FAIL_BAD_REQUEST, "query exceeds the server limit of %s chars (got %d): shorten it and search again"
                        % (ws.get("max_query_chars"), len(r.query)))
        try:
            key = client.key_fn()
        except Exception as ex:  # noqa: BLE001 -- callback / file yielded nothing: hand back as is (reason contains no key)
            return done(CL.FAIL_NO_KEY, "%s: %s" % (type(ex).__name__, ex))
        return _attempts(client, ep.base_url, r, done, ws=ws, caps=caps, key=key, purpose=purpose, sleep=sleep,
                         clock=clock, t0=t0, deadline=deadline)


def _attempts(client, base_url: str, r: WebSearchResult, done, *, ws: Mapping, caps: CAPS.Caps, key: str, purpose: str,
              sleep, clock, t0: float, deadline: float) -> WebSearchResult:
    """The attempts within budget (one key refetch on 401; backoff on retryable failures; broken backend / inconclusive returned immediately)."""
    path = str(ws["path"])                       # the server gives an absolute path under the proxy root (same as `/v1/capabilities`)
    body = json.dumps({"query": r.query, "purpose": purpose}, ensure_ascii=False).encode("utf-8")
    search_s = float(ws.get("timeout_s") or 0.0)
    head_cap = float(ws.get("queue_wait_max_s") or 0.0) + search_s + HEADER_MARGIN_S
    rekeyed, retries = False, 0
    last: Tuple[str, str, Optional[float], str] = (CL.FAIL_TIMEOUT, "not enough budget to start the first request", None, "")
    for n in range(CL.MAX_ATTEMPTS):
        left = deadline - clock()
        if left < MIN_ATTEMPT_S:
            break
        a0 = clock()
        status, raw, ra, fail = _post(base_url, path, body, key, timeout=min(head_cap, left),
                                      budget_header=caps.queue_budget_header, queue_budget=int(left - search_s))
        r.status = status
        row: Dict[str, Any] = {"status": status, "seconds": round(clock() - a0, 3)}
        r.attempts.append(row)
        if not fail and status == 200:
            try:
                r.results, r.unresponsive_engines, r.answers = parse_response(json.loads(raw.decode("utf-8", "replace")))
            except ValueError as ex:
                row["failure"] = CL.FAIL_BAD_RESPONSE
                return done(CL.FAIL_BAD_RESPONSE, "unrecognizable answer: %s" % ex)
            row["failure"] = "ok"
            r.ok, r.failure, r.detail, r.reason, r.retry_after_s = True, "", "", "", None
            r.duration_s = round(clock() - t0, 3)
            return r
        reason = ""
        if not fail:
            reason, msg = _error_of(raw)
            fail = _REASON_FAILURE.get(reason) or CL.classify_status(status)
            detail = "HTTP %s:%s" % (status, CL._scrub(msg, key))
        else:
            detail = raw.decode("utf-8", "replace")
        row["failure"] = fail
        if reason:
            row["reason"] = reason
        last = (fail, detail, ra, reason)
        if fail == CL.FAIL_AUTH and not rekeyed:
            rekeyed = True
            try:
                key = client.key_fn(force=True)
            except Exception as ex:  # noqa: BLE001
                last = (CL.FAIL_NO_KEY, "refetching the key after 401 failed: %s: %s" % (type(ex).__name__, ex), None, "")
                break
            continue
        if fail not in CL.RETRYABLE or n == CL.MAX_ATTEMPTS - 1:
            break                                    # broken backend / inconclusive / caller error: return now; no pointless wait after the last failure
        wait = CL.backoff_s(retries, ra)
        if clock() + wait + MIN_ATTEMPT_S > deadline:
            last = (fail, detail + " (would need to wait %.0fs, not enough budget)" % wait, ra if ra is not None else wait, reason)
            break
        row["waited_s"] = round(wait, 3)
        sleep(wait)
        retries += 1
    return done(last[0], last[1], last[2], last[3])
