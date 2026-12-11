# -*- coding: utf-8 -*-
"""local_llm.serve.websearch -- web search: the **search gate** in the proxy + a backend that reaches a private SearXNG
on the NAS over ssh (design doc `docs/design/websearch.md`).

Design decision (2026-11-01): the capability lives in this library and is served centrally by the host's service; the
backend stays on the NAS (a SearXNG instance bound to that machine's loopback only). Result normalization follows the rules
Gideon already used (`gateway/websearch.py`): this is the **only** copy, and every caller calls into it.

## How one search flows (the proxy's `proxy._web_search` calls `Gate.handle`)
1. Request body `{"query", "purpose"}` -> `parse_request`; query check `query_problem` (empty / too long / control
   characters / looks like a secret -> 400, ⛔ never leaves the host).
2. Search gate: reuses `sched.Scheduler` (one priority `config.WEB_SEARCH_SCHED_PRIORITY`, ⛔ no preemption; `slots`
   concurrent, callers take turns, each caller has <= `max_pending` in flight; cannot get a slot -> 503 `queue_timeout`).
3. With the slot held, check the rate limits under the lock (`rate_wait_s`: whole service + this caller, one bucket per
   window in `config.WEB_SEARCH_WINDOWS_S`) -> over the limit: 429 `rate_limited` + Retry-After; otherwise record a stamp and
   search (checked inside the slot => concurrent requests cannot slip past the limit together).
4. Backend `search`: `ssh <alias> python3 -c <fixed script>` (`remote_argv` / `remote_script`); the query only travels as one
   JSON line on stdin (⛔ never in argv); the remote side POSTs the form `q=&format=json`, does not follow redirects,
   `read(MAX+1)`; locally `run_remote` likewise caps stdout, has an overall timeout and is cancellable (reaps the whole
   process group).
5. Normalize in `parse_output`: <= `WEB_SEARCH_MAX_RESULTS` results, bad / overlong URLs dropped entirely (filter, then
   truncate), failed engines passed through; non-2xx / not JSON / bad shape / too large / everything dropped ->
   `search_failed`; no results and some engines failed -> `search_inconclusive` (⛔ neither is ever treated as "no results").
- ⛔ The query never enters any log / exception message / snapshot (`Gate.status` only has counts and failure reasons).
"""
from __future__ import annotations

import dataclasses
import json
import math
import re
import shlex
import subprocess
import sys
import threading
import time
import unicodedata
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from local_llm._internal import proctree as PT
from local_llm.serve import config as C
from local_llm.serve import sched as S

# ── failure kinds (`SearchError.kind`; goes into the error body's `error.kind` for troubleshooting; machine-readable reason via `reason_of`) ──
KIND_UNREACHABLE = "ssh_unreachable"       # cannot start ssh / ssh cannot reach the host (rc != 0 and no status line)
KIND_UPSTREAM_DOWN = "upstream_down"       # ssh worked, but SearXNG is unreachable on that host
KIND_TIMEOUT = "timeout"                   # overall timeout
KIND_TOO_LARGE = "too_large"               # answer exceeds `WEB_SEARCH_MAX_BYTES`
KIND_HTTP_STATUS = "http_status"           # SearXNG returned non-2xx (including 3xx: redirects are not followed)
KIND_NOT_JSON = "not_json"                 # not JSON (most likely the json format is disabled and HTML came back)
KIND_BAD_SHAPE = "bad_shape"               # wrong JSON shape (error object / missing results / wrong field types / no status line)
KIND_ALL_DROPPED = "all_dropped"           # raw results existed but all were dropped (no valid URL) != no results
KIND_INCONCLUSIVE = "inconclusive"         # no results and some engines failed = no verdict
KIND_CANCELLED = "cancelled"               # the proxy is shutting down and reaped it
KINDS = (KIND_UNREACHABLE, KIND_UPSTREAM_DOWN, KIND_TIMEOUT, KIND_TOO_LARGE, KIND_HTTP_STATUS, KIND_NOT_JSON,
         KIND_BAD_SHAPE, KIND_ALL_DROPPED, KIND_INCONCLUSIVE, KIND_CANCELLED)
#: The usage log's `queue` field: got a slot but was turned away by the rate limit (scheduler outcomes: see `sched.OUTCOMES`).
QUEUE_RATE_LIMITED = "rate_limited"


class SearchError(Exception):
    """This backend search failed. `kind` in `KINDS`; the message is for humans (⛔ never contains the query)."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def reason_of(kind: str) -> Tuple[int, str]:
    """Failure kind -> `(HTTP status, machine-readable reason)` (pure function). "No verdict" has its own reason (callers must
    tell "broken" from "cannot tell"); shutdown answers 503 like a restart."""
    if kind == KIND_INCONCLUSIVE:
        return 502, C.REASON_SEARCH_INCONCLUSIVE
    if kind == KIND_CANCELLED:
        return 503, C.REASON_RESTARTING
    return 502, C.REASON_SEARCH_FAILED


# ── request and query checks (pure functions) ──────────────────────────────────
#: `purpose` in the usage log keeps only these characters, at most this long (the client already validates it with
#: `client.core._PURPOSE_RE`; this only keeps the log clean).
_PURPOSE_KEEP = re.compile(r"[^a-z0-9_.:-]")
PURPOSE_MAX = 48
#: Shapes of common keys / tokens (prefix + a long run), JWTs, PEM private-key headers, `Bearer <token>` (the query leaves the
#: house for upstream engines: ⛔ no secrets allowed).
_SECRET_MARKS = re.compile(
    r"(?:\b(?:sk|rk|pk)_(?:live|test)_|\bsk-|\bgh[pousr]_|\bgithub_pat_|\bxox[abprs]-|\bglpat-)[A-Za-z0-9_-]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|(?i:\bbearer\s+[A-Za-z0-9._+/=-]{16,})")
#: Characters not allowed in a query: controls (C0 / C1 / DEL) and line / paragraph separators (Unicode categories), and
#: bidi controls (embedding / override / isolate: they can make what is displayed differ from what is sent).
#: Other format characters (zero-width joiners ZWNJ / ZWJ -- needed for Persian and emoji sequences; soft hyphen) are
#: allowed, but stripped before the secret check (zero-width characters can split an `sk-` prefix).
_BAD_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
_BIDI_CONTROLS = frozenset(chr(c) for c in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)))
#: Runs of 32+ mixed letters and digits with no separators: most likely a key / private key / token (also blocks hex hashes;
#: better safe).
_LONG_RUN = re.compile(r"[A-Za-z0-9+=]{32,}")


def parse_request(body: bytes) -> Tuple[str, str, str]:
    """Request body -> `(query, purpose, error)` (pure function). Only accepts a JSON object
    `{"query": string, "purpose": string (optional)}`."""
    try:
        obj = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", "", "request body must be a JSON object {\"query\": \"...\", \"purpose\": \"...\"}"
    if not isinstance(obj, dict) or not isinstance(obj.get("query"), str):
        return "", "", "request body must be a JSON object with query as a string"
    extra = sorted(k for k in obj if k not in ("query", "purpose"))
    if extra:
        return "", "", "request body has unknown keys %s (only query / purpose)" % ", ".join(extra)
    purpose = _PURPOSE_KEEP.sub("", str(obj.get("purpose") or "").lower())[:PURPOSE_MAX]
    return obj["query"].strip(), purpose, ""


def query_problem(q: str) -> str:
    """Can this query be sent ("" = yes; otherwise a reason for the caller, ⛔ never echoing the query). Pure function."""
    if not q:
        return "query is empty"
    if len(q) > C.WEB_SEARCH_MAX_QUERY_CHARS:
        return "query exceeds %d characters (got %d): shorten it" % (C.WEB_SEARCH_MAX_QUERY_CHARS, len(q))
    try:
        q.encode("utf-8")
    except UnicodeEncodeError:
        return "query is not valid UTF-8 text (lone surrogates)"
    if any(unicodedata.category(ch) in _BAD_CATEGORIES or ch in _BIDI_CONTROLS for ch in q):
        return "query contains control characters (newline, tab, bidi control, line separator ...): use one line of visible keywords"
    q = "".join(ch for ch in q if unicodedata.category(ch) != "Cf")         # strip zero-width / format characters before the secret check
    if _SECRET_MARKS.search(q):
        return "query appears to contain a key / token (queries go to external search engines): ⛔ never put secrets / private data in a query"
    for m in _LONG_RUN.finditer(q):
        tok = m.group(0)
        if any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok):
            return ("query contains a 32+ character run of mixed letters and digits (looks like a key / private key / token; "
                    "queries go to external search engines): ⛔ never put secrets / private data in a query")
    return ""


# ── backend: ssh + fixed script ───────────────────────────────────────────────
def remote_script(url: str) -> str:
    """Fixed script run remotely (that host's system Python; 3.8 on the NAS): the query is read from one JSON line on
    stdin (⛔ never in argv); POSTs the form `q=&format=json&safesearch=` (`config.WEB_SEARCH_SAFESEARCH`), does not follow
    redirects, `read(MAX+1)` is truly bounded; first line `STATUS <code>`, then the body. SearXNG unreachable ->
    `STATUS 0 upstream:<class>`, too large -> `STATUS 0 too_large` (both rc 0, distinguishable from "ssh unreachable").
    `url` comes from the deploy config (`deploycfg` only accepts loopback http URLs)."""
    return (
        "import sys,json,urllib.request as U,urllib.parse as P,urllib.error as E\n"
        "M=%d\n"
        "q=json.loads(sys.stdin.readline())['q']\n"
        "class N(U.HTTPRedirectHandler):\n"
        " def redirect_request(self,*a,**k): return None\n"
        "o=U.build_opener(N)\n"
        "d=P.urlencode({'q':q,'format':'json','safesearch':'%d'}).encode()\n"
        "r=U.Request(%r,data=d,headers={'Accept':'application/json'})\n"
        "try:\n"
        " x=o.open(r,timeout=%d);c=x.status\n"
        "except E.HTTPError as e:\n"
        " x=e;c=e.code\n"
        "except Exception as e:\n"
        " print('STATUS 0 upstream:'+type(e).__name__);sys.exit(0)\n"
        "try:\n"
        " b=x.read(M+1)\n"
        "except Exception as e:\n"
        " print('STATUS 0 upstream:'+type(e).__name__);sys.exit(0)\n"
        "if len(b)>M:\n"
        " print('STATUS 0 too_large');sys.exit(0)\n"
        "sys.stdout.write('STATUS %%d\\n'%%c);sys.stdout.flush();sys.stdout.buffer.write(b)\n"
    ) % (C.WEB_SEARCH_MAX_BYTES, C.WEB_SEARCH_SAFESEARCH, url, C.WEB_SEARCH_UPSTREAM_TIMEOUT_S)


def remote_argv(ssh: str, url: str) -> List[str]:
    """ssh argv (pure function). `BatchMode` (key auth, no passwords, ⛔ never hangs on a prompt), connect timeout, ⛔ no
    connection reuse (no lingering master process / no influence from someone else's ControlPath), `-T` no tty. The remote
    command is only the fixed script (the remote shell parses it again => the whole thing is `shlex.quote`d)."""
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % C.WEB_SEARCH_SSH_CONNECT_TIMEOUT_S,
            "-o", "LogLevel=ERROR", "-o", "ControlMaster=no", "-o", "ControlPath=none", ssh,
            "python3", "-c", shlex.quote(remote_script(url))]


def stdin_line(query: str) -> bytes:
    return (json.dumps({"q": query}, ensure_ascii=False) + "\n").encode("utf-8")


#: Exit code when ssh itself fails (unreachable / auth failure / host name unresolvable) (`man ssh`: "exits with 255 if an
#: error occurred").
SSH_FAILED_RC = 255
#: When reaping the process group, how long to wait after TERM before KILL (seconds; ssh exits on TERM immediately).
KILL_GRACE_S = 1.0
#: How many bytes of stderr tail to keep / max characters of the line in the message (only when ssh itself fails, rc = 255).
STDERR_KEEP = 2048
STDERR_WHY_CHARS = 200
#: After ssh exits, how long to wait for the two reader threads to finish (seconds); still running = some descendant holds
#: the pipe -> reap the whole process group.
STREAM_DRAIN_S = 0.5
#: Max wait for ssh to exit after stdout is fully read (seconds).
EXIT_WAIT_S = 5.0


def run_remote(argv: Sequence[str], data: bytes, *, timeout_s: float, cap_bytes: int,
               cancel: Optional[threading.Event] = None, clock: Callable[[], float] = time.monotonic) -> Tuple[int, bytes]:
    """Start ssh (new session, reaped as a whole process group), write `data` to stdin, read stdout to EOF -> `(rc, stdout)`.
    stdout over `cap_bytes` / timeout / `cancel` set -> reap the process group and raise `SearchError` (`too_large` /
    `timeout` / `cancelled`); `cancel` already set before start -> do not start. stderr keeps only a bounded tail, used only
    when ssh itself fails (rc = 255, empty stdout): the classification goes into the message, the raw line only into the
    proxy's own stderr (`ssh_why`; ⛔ the raw line often contains host / address / user name, so it never enters the 502
    body / usage log / healthz)."""
    if cancel is not None and cancel.is_set():
        raise SearchError(KIND_CANCELLED, "the proxy is shutting down; this search was not sent")
    try:
        p = subprocess.Popen(list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
    except OSError as e:
        raise SearchError(KIND_UNREACHABLE, "cannot start ssh (%s)" % type(e).__name__) from None
    chunks: List[bytes] = []
    over = threading.Event()

    def pump() -> None:
        n = 0
        try:
            while True:
                chunk = p.stdout.read1(65536)
                if not chunk:
                    return
                n += len(chunk)
                if n > cap_bytes:
                    over.set()
                    return
                chunks.append(chunk)
        except (OSError, ValueError):
            return
    err_tail: List[bytes] = [b""]

    def pump_err() -> None:                            # keep only the tail (bounded): the last line is what matters when ssh itself fails
        try:
            for chunk in iter(lambda: p.stderr.read1(4096), b""):
                err_tail[0] = (err_tail[0] + chunk)[-STDERR_KEEP:]
        except (OSError, ValueError):
            return
    th = threading.Thread(target=pump, name="web-search-read", daemon=True)
    th.start()
    th_err = threading.Thread(target=pump_err, name="web-search-stderr", daemon=True)
    th_err.start()
    try:
        p.stdin.write(data)
        p.stdin.close()
    except OSError:
        pass                                           # the other side exited early: rc / output will tell
    t_end = clock() + float(timeout_s)
    why = ""
    while th.is_alive():
        if cancel is not None and cancel.is_set():
            why = KIND_CANCELLED
            break
        if clock() >= t_end:
            why = KIND_TIMEOUT
            break
        th.join(0.05)
    if not why and over.is_set():
        why = KIND_TOO_LARGE
    if why:
        PT.killtree(p.pid, grace_s=KILL_GRACE_S)
    try:
        rc = p.wait(timeout=EXIT_WAIT_S)
    except subprocess.TimeoutExpired:
        PT.killtree(p.pid, grace_s=0)
        rc = p.wait(timeout=EXIT_WAIT_S)
    # ssh exited, but its descendants (ProxyCommand and the like) may still hold the write end of stdout / stderr => the
    # reader thread blocks in read1. Do not wait idly: wait briefly, and if reading is not done, reap the whole process
    # group (descendants are in the same group) and wait again; ⛔ never close a stream that is still open (close would wait
    # on that reader thread, unbounded)
    th.join(timeout=STREAM_DRAIN_S)
    th_err.join(timeout=STREAM_DRAIN_S)
    if th.is_alive() or th_err.is_alive():
        PT.killtree(p.pid, grace_s=0)
        th.join(timeout=STREAM_DRAIN_S)
        th_err.join(timeout=STREAM_DRAIN_S)
    for t, f in ((th, p.stdout), (th_err, p.stderr)):
        if t.is_alive():
            continue
        try:
            f.close()
        except OSError:
            pass
    if why == KIND_CANCELLED:
        raise SearchError(KIND_CANCELLED, "the proxy is shutting down; this search was reaped")
    if why == KIND_TIMEOUT:
        raise SearchError(KIND_TIMEOUT, "search timed out (>%gs)" % float(timeout_s))
    if why == KIND_TOO_LARGE:
        raise SearchError(KIND_TOO_LARGE, "search answer exceeds %d bytes" % cap_bytes)
    if int(rc) == SSH_FAILED_RC and not chunks:
        cat, line = ssh_why(err_tail[0])
        # The raw line only goes to the proxy's own stderr (pm2 log, visible only on the host): it often carries host name /
        # address / remote user name, ⛔ so it never enters the 502 body, the usage log, or the key-less /healthz -- those
        # only get the classification
        print("[local-llm-proxy] web search: ssh itself failed (rc=%d, %s): %s" % (rc, cat, line), file=sys.stderr, flush=True)
        raise SearchError(KIND_UNREACHABLE, "ssh cannot reach the search backend host (rc=%d, reason: %s; raw line in the proxy log)" % (rc, cat))
    return int(rc), b"".join(chunks)


#: Last stderr line when ssh itself fails -> classification (by substring, lowercased; first match wins).
SSH_ERROR_CLASSES = (
    ("host_key", ("host key verification failed", "remote host identification has changed")),
    ("auth", ("permission denied", "too many authentication failures")),
    ("resolve", ("could not resolve hostname", "name or service not known", "nodename nor servname")),
    ("refused", ("connection refused",)),
    ("timeout", ("timed out",)),
    ("no_route", ("no route to host", "network is unreachable", "host is down")),
)


def ssh_why(stderr: bytes) -> Tuple[str, str]:
    """stderr when ssh itself fails -> `(class, last raw line)` (pure function). class is a name from `SSH_ERROR_CLASSES` /
    `other` / `silent` (no reason given); the raw line is truncated and only used for the proxy's own stderr. The remote
    script's stderr never comes through here (with rc != 255, stderr enters no message)."""
    lines = [ln.strip() for ln in stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    if not lines:
        return "silent", ""
    last = lines[-1][:STDERR_WHY_CHARS]
    low = last.lower()
    for name, needles in SSH_ERROR_CLASSES:
        if any(n in low for n in needles):
            return name, last
    return "other", last


def parse_output(rc: int, out: bytes, query: str) -> Dict[str, Any]:
    """Backend `(rc, stdout)` -> normalized result (pure function); failure -> `SearchError`. Rules: item 5 of the module
    docstring and §3 of the design doc."""
    head, _, payload = out.partition(b"\n")
    parts = head.decode("utf-8", "replace").split()
    if not parts or parts[0] != "STATUS":
        if rc == SSH_FAILED_RC:
            raise SearchError(KIND_UNREACHABLE, "ssh cannot reach the search backend host (rc=%d)" % rc)
        raise SearchError(KIND_BAD_SHAPE, "search backend output has no status line (remote script did not finish? rc=%d)" % rc)
    if len(parts) < 2 or not (parts[1].isascii() and parts[1].isdigit()):
        raise SearchError(KIND_BAD_SHAPE, "malformed search backend status line")
    code = int(parts[1])
    tag = parts[2] if len(parts) > 2 else ""
    if tag == "too_large":
        raise SearchError(KIND_TOO_LARGE, "search answer exceeds %d bytes" % C.WEB_SEARCH_MAX_BYTES)
    if tag.startswith("upstream:"):
        raise SearchError(KIND_UPSTREAM_DOWN, "SearXNG unreachable on the backend host (%s)" % tag[len("upstream:"):][:60])
    if not 200 <= code < 300:
        raise SearchError(KIND_HTTP_STATUS, "SearXNG returned HTTP %d" % code)
    try:
        d = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SearchError(KIND_NOT_JSON, "SearXNG did not return JSON (json format disabled / blocked?)") from None
    if not isinstance(d, dict) or d.get("error"):
        raise SearchError(KIND_BAD_SHAPE, "SearXNG answer is not an object or carries an error")
    raw = d.get("results")
    if not isinstance(raw, list):
        raise SearchError(KIND_BAD_SHAPE, "SearXNG answer lacks a results list")
    ue = d.get("unresponsive_engines", [])
    if not isinstance(ue, list):
        raise SearchError(KIND_BAD_SHAPE, "SearXNG unresponsive_engines has the wrong type")
    failed: List[str] = []
    for e in ue:                                       # items must be all-string lists / tuples; otherwise = bad shape, not "engine failed"
        if not isinstance(e, (list, tuple)) or not e or not all(isinstance(x, str) for x in e):
            raise SearchError(KIND_BAD_SHAPE, "SearXNG unresponsive_engines item has the wrong shape")
        failed.append("%s:%s" % (e[0], e[1]) if len(e) > 1 else e[0])
    answers, answers_dropped = _answers(d.get("answers", []))
    for r in raw:                                      # validate everything (not just the first few): one bad item = the whole answer is untrustworthy
        if not isinstance(r, dict):
            raise SearchError(KIND_BAD_SHAPE, "SearXNG results item is not an object")
        for k in ("url", "title", "content"):
            if k in r and not isinstance(r[k], str):
                raise SearchError(KIND_BAD_SHAPE, "SearXNG results.%s has the wrong type" % k)
        eng = r.get("engines", [])
        if not isinstance(eng, list) or not all(isinstance(x, str) for x in eng):
            raise SearchError(KIND_BAD_SHAPE, "SearXNG results.engines has the wrong type")
    results: List[Dict[str, Any]] = []
    dropped = 0
    for r in raw:                                      # filter, then truncate: bad URLs take no slot
        url = r.get("url", "")
        if not url.startswith(("http://", "https://")) or len(url) > C.WEB_SEARCH_MAX_URL_CHARS:
            dropped += 1                               # overlong URLs are dropped entirely (⛔ never truncated: it would point elsewhere and still be treated as a must-cite source)
            continue
        if len(results) < C.WEB_SEARCH_MAX_RESULTS:
            results.append({"title": r.get("title", "")[:C.WEB_SEARCH_MAX_TITLE_CHARS], "url": url,
                             "content": r.get("content", "")[:C.WEB_SEARCH_MAX_SNIPPET_CHARS],
                             "engines": list(r.get("engines", []))[:C.WEB_SEARCH_MAX_ENGINES]})
    if raw and not results:
        raise SearchError(KIND_ALL_DROPPED, "none of SearXNG's %d results has a valid URL; unusable" % len(raw))
    if not raw and failed:
        raise SearchError(KIND_INCONCLUSIVE, "no results and some engines failed; cannot tell whether there really are none: "
                          + ", ".join(failed)[:C.WEB_SEARCH_MAX_FAILED_CHARS])
    return {"query": query, "results": results, "unresponsive_engines": failed[:C.WEB_SEARCH_MAX_FAILED_ENGINES],
            "answers": [a[:C.WEB_SEARCH_MAX_ANSWER_CHARS] for a in answers[:C.WEB_SEARCH_MAX_ANSWERS]],
            "x_web_search": {"raw_results": len(raw), "dropped": dropped, "answers_dropped": answers_dropped}}


def _answers(raw: Any) -> Tuple[List[str], int]:
    """SearXNG's `answers` -> `(answer texts, number dropped)` (pure function). Measured (2026-11-01, the NAS instance) as
    a list of **objects** `[{"answer": "...", "url": null, "engine": "answerer: avg", ...}]`; older versions return a list of
    strings -- both are accepted. Other answer types (translation / weather ... may lack an `answer` field; not enabled on
    this instance, not measured) are **dropped and counted**: answers is an auxiliary field, ⛔ it must never sink the whole
    search. Missing = []; explicit null / not a list = bad shape (pitfall
    docs/pitfalls/websearch/searxng-answers-are-objects-not-strings.md)."""
    if not isinstance(raw, list):
        raise SearchError(KIND_BAD_SHAPE, "SearXNG answers has the wrong type")
    out: List[str] = []
    dropped = 0
    for a in raw:
        if isinstance(a, dict) and isinstance(a.get("answer"), str):
            out.append(a["answer"])
        elif isinstance(a, str):
            out.append(a)
        else:
            dropped += 1
    return out, dropped


Runner = Callable[..., Tuple[int, bytes]]


def search(query: str, *, ssh: str, url: str, run: Runner = run_remote, cancel: Optional[threading.Event] = None,
           timeout_s: float = C.WEB_SEARCH_TIMEOUT_S, clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """One backend search -> normalized result; failure -> `SearchError`. `run(argv, data, timeout_s=, cap_bytes=, cancel=)`
    is injectable (tests). The query check happens before this (`query_problem`); empty / overlong queries are blocked again
    here (⛔ a programming error must never send a bad query out)."""
    prob = query_problem(query)
    if prob:
        raise ValueError(prob)
    t0 = clock()
    rc, out = run(remote_argv(ssh, url), stdin_line(query), timeout_s=timeout_s,
                  cap_bytes=C.WEB_SEARCH_MAX_BYTES + C.WEB_SEARCH_STATUS_SLACK_BYTES, cancel=cancel)
    res = parse_output(rc, out, query)
    res["x_web_search"]["seconds"] = round(clock() - t0, 3)
    return res


# ── rate limits (pure functions) ──────────────────────────────────────────────
def rate_wait_s(stamps: Sequence[float], now: float, limits: Sequence[Tuple[float, int]]) -> float:
    """By "window x count", may we search once more now -> seconds still to wait (0 = yes). `stamps` = times of previous
    searches (same clock); `limits` = `((window seconds, max count), ...)`. A window already holding >= the cap -> wait until
    the stamp that is early enough slides out of that window."""
    wait = 0.0
    for window, cap in limits:
        inwin = sorted(s for s in stamps if s > now - float(window))
        if len(inwin) >= int(cap):
            wait = max(wait, inwin[len(inwin) - int(cap)] + float(window) - now)
    return max(0.0, wait)


def limits_of(per_min: int, per_hour: int) -> Tuple[Tuple[float, int], ...]:
    return ((C.WEB_SEARCH_WINDOWS_S["per_min"], int(per_min)), (C.WEB_SEARCH_WINDOWS_S["per_hour"], int(per_hour)))


# ── search gate ──────────────────────────────────────────────────────────────
@dataclasses.dataclass
class Outcome:
    """The verdict of `Gate.handle` (the proxy answers and accounts from it). `payload` only on 200; a `retry_after_s`
    value adds a `Retry-After` header."""
    status: int
    payload: Optional[dict] = None
    why: str = ""
    reason: str = ""
    kind: str = ""
    retry_after_s: Optional[int] = None
    queue: Optional[str] = None
    queue_wait_ms: Optional[int] = None
    purpose: str = ""


SearchFn = Callable[[str, Optional[threading.Event]], Dict[str, Any]]


class Gate:
    """Search gate (one per proxy). `search_fn(query, cancel)` defaults to `search` against the deploy config's backend;
    tests inject `run` (replacing the ssh call) or the whole `search_fn`. `clock` is shared by the scheduler and the rate
    limits (monotonic)."""

    def __init__(self, backend, rules: Mapping[str, Any], *, run: Optional[Runner] = None,
                 search_fn: Optional[SearchFn] = None, clock: Callable[[], float] = time.monotonic):
        self.backend = backend
        self.rules = dict(rules)
        self.clock = clock
        p = C.WEB_SEARCH_SCHED_PRIORITY
        self.sched = S.Scheduler(slots=int(backend.slots), caps={n: r.max_pending for n, r in self.rules.items()},
                                 max_wait_s={p: C.WEB_SEARCH_QUEUE_WAIT_MAX_S}, retry_after_s={p: C.WEB_SEARCH_RETRY_AFTER_S},
                                 retry_after_max_s={p: C.WEB_SEARCH_RETRY_AFTER_MAX_S},
                                 est_hold_s={p: C.WEB_SEARCH_EST_HOLD_S}, priorities=(p,), clock=clock)
        if search_fn is None:
            runner = run or run_remote

            def search_fn(q: str, cancel: Optional[threading.Event]) -> Dict[str, Any]:
                return search(q, ssh=backend.ssh, url=backend.url, run=runner, cancel=cancel, clock=clock)
        self.search_fn = search_fn
        self._lock = threading.Lock()
        self._stamps: Dict[str, List[float]] = {}          # "" = whole service; others = callers
        self._last_ok: Optional[float] = None
        self._last_err: Optional[Tuple[float, str, str]] = None

    @classmethod
    def for_deploy(cls, deploy) -> "Gate":
        return cls(deploy.web_search, deploy.web_search_rules())

    # called with the lock held
    def _rate_check(self, caller: str, now: float) -> Tuple[float, str]:
        horizon = now - max(C.WEB_SEARCH_WINDOWS_S.values())
        for k in list(self._stamps):
            self._stamps[k] = [s for s in self._stamps[k] if s > horizon]
        b, r = self.backend, self.rules[caller]
        checks = (("", limits_of(b.per_min, b.per_hour), "the whole service", "web_search"),
                  (caller, limits_of(r.per_min, r.per_hour), "caller %s" % caller, "callers.%s.web_search" % caller))
        worst = (0.0, "")                                   # check every bucket and take the longest wait (⛔ reporting only the first = Retry-After too short, a wasted trip)
        for key, limits, who, where in checks:
            wait = rate_wait_s(self._stamps.get(key, ()), now, limits)
            if wait > worst[0]:
                caps = "%d per minute / %d per hour" % (limits[0][1], limits[1][1])
                worst = (wait, "web search: rate limit reached for %s (%s, deploy config %s; go easy on the NAS container)" % (who, caps, where))
        if worst[0] > 0:
            return worst
        self._stamps.setdefault("", []).append(now)
        self._stamps.setdefault(caller, []).append(now)
        return 0.0, ""

    def handle(self, caller: str, body: bytes, *, client_gone: Optional[Callable[[], bool]] = None,
               wait_cap_s: Optional[float] = None, cancel: Optional[threading.Event] = None,
               closing: Callable[[], bool] = lambda: False) -> Outcome:
        """One search request (the proxy has already checked the key and that this caller has a rule) -> `Outcome`. See
        "How one search flows" in the module docstring."""
        query, purpose, err = parse_request(body)
        if err:
            return Outcome(400, why=err, kind="bad_request", purpose=purpose)
        prob = query_problem(query)
        if prob:
            return Outcome(400, why=prob, kind="query_refused", purpose=purpose)
        t = self.sched.acquire(caller, C.WEB_SEARCH_SCHED_PRIORITY, preemptible=False, client_gone=client_gone,
                               wait_cap_s=wait_cap_s)
        if t.outcome != S.ADMITTED:
            return Outcome(t.status or 499, why=t.why, reason=S.REASON_OF.get(t.outcome, ""),
                           retry_after_s=t.retry_after_s if t.outcome != S.GONE else None, queue=t.outcome,
                           queue_wait_ms=t.queue_wait_ms, purpose=purpose)
        done = False
        try:
            if closing() or (cancel is not None and cancel.is_set()):      # check shutdown first (⛔ a shutdown answer must not consume quota)
                return Outcome(503, why="the proxy is restarting (code deploy); retry shortly", reason=C.REASON_RESTARTING,
                               retry_after_s=C.RESTART_RETRY_AFTER_S, kind=KIND_CANCELLED, queue=S.ADMITTED,
                               queue_wait_ms=t.queue_wait_ms, purpose=purpose)
            with self._lock:
                wait, why = self._rate_check(caller, self.clock())
            if wait > 0:
                return Outcome(429, why=why, reason=C.REASON_RATE_LIMITED, retry_after_s=max(1, int(math.ceil(wait))),
                               queue=QUEUE_RATE_LIMITED, queue_wait_ms=t.queue_wait_ms, purpose=purpose)
            done = True
            try:
                res = self.search_fn(query, cancel)
            except SearchError as e:
                status, reason = reason_of(e.kind)
                with self._lock:
                    self._last_err = (self.clock(), e.kind, str(e))
                ra = C.RESTART_RETRY_AFTER_S if e.kind == KIND_CANCELLED else None
                return Outcome(status, why=str(e), reason=reason, kind=e.kind, retry_after_s=ra, queue=S.ADMITTED,
                               queue_wait_ms=t.queue_wait_ms, purpose=purpose)
            with self._lock:
                self._last_ok = self.clock()
            return Outcome(200, payload=res, queue=S.ADMITTED, queue_wait_ms=t.queue_wait_ms, purpose=purpose)
        finally:
            self.sched.release(t, done=done)

    def close(self, *, why: str, retry_after_s: int) -> int:
        """Proxy shutdown: queued requests get 503 right away (`sched.Scheduler.close`). In-flight ones are cut by the proxy
        (cancel event -> `run_remote` reaps the process group)."""
        return self.sched.close(why=why, retry_after_s=retry_after_s)

    def status(self) -> dict:
        """For `/healthz` (visible without a key): concurrency, queue snapshot, searches in the last hour, how long ago the
        last success / failure was, kind and reason of the last failure. ⛔ No queries; and nothing about where the backend
        is (ssh alias, address) either (same as `/v1/capabilities`: that is a deployment detail)."""
        now = self.clock()
        with self._lock:
            hour = [s for s in self._stamps.get("", ()) if s > now - C.WEB_SEARCH_WINDOWS_S["per_hour"]]
            last_ok = None if self._last_ok is None else round(now - self._last_ok, 1)
            err = self._last_err
        return {"slots": int(self.backend.slots), "queue": self.sched.snapshot(), "searches_last_hour": len(hour), "last_ok_age_s": last_ok,
                "last_error": None if err is None else {"age_s": round(now - err[0], 1), "kind": err[1], "why": err[2][:200]}}
