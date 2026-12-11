# -*- coding: utf-8 -*-
"""local_llm.serve.usage -- per-caller usage logs ("one key per side, separate logs (who called, how many tokens, how long)").

## Location (on the host itself, metadata only)
`<deployment usage_dir>/usage/<caller>/<YYYY-MM-DD>.jsonl` (one line per request) + `denied/<YYYY-MM-DD>.jsonl` (rejections: source IP / path / reason,
⛔ no keys). Kept for `config.USAGE_KEEP_DAYS` days.
- ⛔ No content (prompts / answers / images): the log only answers "who, when, how many tokens, how long, success or not".
- Why local and not in any caller's database: callers (work / home) never write into each other's stores; each caller writes its own authoritative receipt
  (the `on_record` callback of `local_llm.client`).

## Where usage comes from (`extract`, pure function)
- OpenAI non-streaming: `usage.{prompt_tokens, completion_tokens, prompt_tokens_details.cached_tokens}`;
- OpenAI streaming: the last chunk with `usage` (mlx-dspark's final chunk always carries `x_mlx_dspark`, which also has these three numbers + acceptance length);
- Anthropic(`/v1/messages`):`usage.{input_tokens, output_tokens, cache_read_input_tokens}`。
Unavailable cells are always None (⛔ never 0: a 0 would read as "used no tokens" in summaries).

## Scheduler events (`SchedLog`; design doc docs/design/serve.md §6)
`<deployment usage_dir>/sched/<YYYY-MM-DD>.jsonl`: one line per scheduler event (`sched.EVENTS`: admitted / released / preempted / queue timeout / left while queued /
starvation started / starvation ended; only caller / priority / ticket / seconds, ⛔ no content). Starvation start / end and starvation-driven preemptions also print a line to the proxy's stderr (pm2 log).
Read back: `read_sched` / `render_sched` (CLI `local-llm serve sched-log`). Retention same as usage logs (`prune` scans the whole usage_dir).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import queue
import re
import sys
import threading
from typing import Dict, Iterable, List, Optional


from local_llm.serve import config as C
from local_llm.serve import sched as S
from local_llm.serve import websearch as WS

_FIELDS = ("prompt_tokens", "completion_tokens", "cached_tokens", "accept_len", "engine_decode_tps")
_DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")


def day_path(root: str, caller: str, day: str) -> str:
    return os.path.join(root, "usage", caller, f"{day}.jsonl")


def denied_path(root: str, day: str) -> str:
    return os.path.join(root, "denied", f"{day}.jsonl")


def sched_path(root: str, day: str) -> str:
    return os.path.join(root, "sched", f"{day}.jsonl")


def _label(ev: dict, prefix: str = "") -> str:
    return "%s/%s" % (ev.get(prefix + "caller"), ev.get(prefix + "priority"))


def loud(ev: dict) -> bool:
    """Should this scheduler event also go to the proxy's stderr (pure function): starvation start / end, starvation-driven preemption -- rare, and the first thing to look at when debugging."""
    return ev.get("event") in (S.EV_STARVE_START, S.EV_STARVE_END) or bool(
        ev.get("event") == S.EV_PREEMPT and ev.get("by_hunger"))


def render_event(ev: dict) -> str:
    """One scheduler event -> one human-readable line (pure function). Times are UTC (same as `ts` in the log)."""
    ts, kind, who = str(ev.get("ts", "")), ev.get("event"), _label(ev)
    seq = "#%s" % ev.get("seq") if ev.get("seq") is not None else ""
    if kind == S.EV_ADMIT:
        tags = "".join(t for t, on in ((" starvation-protected", ev.get("protected")), (" shielded by debt", ev.get("shielded"))) if on)
        body = "admitted  %s%s  queued %ss%s" % (who, seq, ev.get("queue_wait_s"), tags)
    elif kind == S.EV_RELEASE:
        body = "released  %s%s  held %ss  %s" % (who, seq, ev.get("held_s"), "ran to completion" if ev.get("done") else "did not complete")
    elif kind == S.EV_PREEMPT:
        body = "preempted  %s%s (held %ss) <- %s#%s%s" % (who, seq, ev.get("held_s"), _label(ev, "by_"), ev.get("by_seq"),
                                              "  because it was starving" if ev.get("by_hunger") else "")
    elif kind == S.EV_TIMEOUT:
        body = "timeout  %s%s  queued %ss, told to retry after %ss" % (who, seq, ev.get("waited_s"), ev.get("retry_after_s"))
    elif kind == S.EV_GONE:
        body = "left  %s%s  queued %ss, client disconnected" % (who, seq, ev.get("waited_s"))
    elif kind == S.EV_STARVE_START:
        body = "starving  %s  this demand period has waited %ss" % (who, ev.get("waited_s"))
    elif kind == S.EV_STARVE_END:
        why = {"admitted": "got a slot", "served": "finished one request", "quiet": "stopped arriving for a while"}.get(str(ev.get("why")),
                                                                                       str(ev.get("why")))
        body = "starvation over  %s  %s, waited %ss in total" % (who, why, ev.get("waited_s"))
    else:
        body = json.dumps(ev, ensure_ascii=False)
    return "%s %s" % (ts, body)


class SchedLog:
    """Scheduler events -> `sched_path(root, day)`, one event per line. `emit` is the callback for `sched.Scheduler(on_event=…)` and is called under the scheduler's lock =>
    it only stamps a timestamp and enqueues; a daemon thread writes to disk (⛔ never write files under the scheduler's lock: one slow disk stalls the whole queue). Write failures -> `append` logs a warning, never raises;
    if the writer thread dies anyway, the next `emit` restarts it (⛔ events must never pile up silently in memory)."""

    def __init__(self, root: str, *, stderr=None):
        self.root = root
        self._stderr = stderr
        self._q: "queue.SimpleQueue[dict]" = queue.SimpleQueue()
        self._cv = threading.Condition()
        self._pending = 0
        self._thread: Optional[threading.Thread] = None

    def emit(self, ev: dict) -> None:
        now = _dt.datetime.now(_dt.timezone.utc)
        rec = {"ts": now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)}
        rec.update(ev)
        with self._cv:
            self._pending += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="sched-log", daemon=True)
                self._thread.start()
        self._q.put(rec)

    def _run(self) -> None:
        while True:
            rec = self._q.get()
            try:
                append(sched_path(self.root, rec["ts"][:10]), rec)
                if loud(rec):
                    print("[local-llm-proxy] sched: %s" % render_event(rec), file=self._stderr or sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001 -- the writer thread must never die
                try:
                    print(f"[local-llm-proxy] cannot write scheduler event: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                except Exception:  # noqa: BLE001 -- stderr itself is broken (broken pipe): can't even warn, but must not take the thread down
                    pass
            finally:
                with self._cv:
                    self._pending -= 1
                    self._cv.notify_all()

    def flush(self, timeout_s: float) -> bool:
        """Wait until everything queued is written (at most `timeout_s` seconds) -> whether it finished."""
        with self._cv:
            return self._cv.wait_for(lambda: self._pending == 0, timeout=max(0.0, float(timeout_s)))


def read_sched(root: str, *, since: _dt.datetime, until: Optional[_dt.datetime] = None) -> List[dict]:
    """Read back scheduler events within `[since, until]` (UTC, inclusive), in time order. Bad lines are skipped; no file for a day = no events that day;
    a file that exists but cannot be read -> `OSError` propagates (⛔ never treat it as "no events in this window")."""
    until = until or _dt.datetime.now(_dt.timezone.utc)
    lo, hi = _iso_ms(since), _iso_ms(until)
    out: List[dict] = []
    day = since.astimezone(_dt.timezone.utc).date()
    while day <= until.astimezone(_dt.timezone.utc).date():
        try:
            fh = open(sched_path(root, day.isoformat()), encoding="utf-8", errors="replace")
        except FileNotFoundError:
            fh = None
        if fh is not None:
            with fh:
                for line in fh:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and lo <= str(ev.get("ts", "")) <= hi:
                        out.append(ev)
        day += _dt.timedelta(days=1)
    return sorted(out, key=lambda e: str(e.get("ts", "")))


def _iso_ms(t: _dt.datetime) -> str:
    t = t.astimezone(_dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def render_sched(events: List[dict]) -> List[str]:
    return [render_event(e) for e in events] or ["(no scheduler events in this window)"]


def _merge_usage(out: Dict[str, Optional[float]], obj: dict) -> None:
    us = obj.get("usage")
    if isinstance(us, dict):
        pt = us.get("prompt_tokens", us.get("input_tokens"))
        ct = us.get("completion_tokens", us.get("output_tokens"))
        det = us.get("prompt_tokens_details") if isinstance(us.get("prompt_tokens_details"), dict) else {}
        cached = det.get("cached_tokens", us.get("cache_read_input_tokens"))
        if isinstance(pt, int):
            out["prompt_tokens"] = pt
        if isinstance(ct, int):
            out["completion_tokens"] = ct
        if isinstance(cached, int):
            out["cached_tokens"] = cached
    msg = obj.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):   # Anthropic message_start
        _merge_usage(out, {"usage": msg["usage"]})
    x = obj.get("x_mlx_dspark")
    if isinstance(x, dict):
        for src, dst in (("prompt_tokens", "prompt_tokens"), ("completion_tokens", "completion_tokens"),
                         ("cached_tokens", "cached_tokens"), ("accept_len", "accept_len"),
                         ("decode_tokens_per_sec", "engine_decode_tps")):
            v = x.get(src)
            if isinstance(v, (int, float)) and out.get(dst) is None:
                out[dst] = v


def _objects_after(blob: bytes, key: bytes) -> List[dict]:
    """Find each `"<key>": {…}` in (possibly head-truncated) JSON text and parse that object (skip unparsable ones)."""
    out: List[dict] = []
    text = (blob or b"").decode("utf-8", "replace")
    dec = json.JSONDecoder()
    needle = '"' + key.decode() + '"'
    i = text.find(needle)
    while i != -1:
        j = text.find("{", i + len(needle))
        if j != -1 and text[i + len(needle):j].strip() == ":":
            try:
                obj, _end = dec.raw_decode(text, j)
                if isinstance(obj, dict):
                    out.append({key.decode(): obj})
            except ValueError:
                pass
        i = text.find(needle, i + 1)
    return out


def extract(content_type: str, head: bytes, tail: bytes, *, complete: bool = True) -> Dict[str, Optional[float]]:
    """Response -> usage (pure function). `head` / `tail` = the start and end of the response kept by the proxy; `complete` = `tail` is the full body
    (small non-streaming response). Incomplete non-streaming JSON -> only look for the last `usage` / `x_mlx_dspark` object in `tail`."""
    out: Dict[str, Optional[float]] = {k: None for k in _FIELDS}
    ct = (content_type or "").lower()
    if "text/event-stream" in ct:
        for blob in (head, tail):
            for line in (blob or b"").split(b"\n"):
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                d = line[5:].strip()
                if not d or d == b"[DONE]":
                    continue
                try:
                    obj = json.loads(d.decode("utf-8", "replace"))
                except ValueError:
                    continue      # the first line of tail may be truncated -- skip it
                if isinstance(obj, dict):
                    _merge_usage(out, obj)
        return out
    if complete:
        try:
            obj = json.loads((tail or b"").decode("utf-8", "replace"))
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            _merge_usage(out, obj)
            return out
    for frag in _objects_after(tail, b"usage") + _objects_after(tail, b"x_mlx_dspark"):
        _merge_usage(out, frag)
    return out


def record(*, caller: str, method: str, path: str, status: int, duration_ms: int, ttfb_ms: Optional[int],
           stream: Optional[bool], model: str, req_bytes: int, resp_bytes: int, usage: Dict,
           priority: Optional[str], queue: Optional[str], queue_wait_ms: Optional[int],
           disconnected: bool = False, error: str = "", now: Optional[_dt.datetime] = None) -> dict:
    """One usage record. `priority` / `queue` / `queue_wait_ms`: for generation requests that go through the scheduler (`sched`), the priority, outcome
    (`sched.OUTCOMES`) and time queued in the proxy; paths that take no slot (`/v1/models` …) have all three as None.
    `ttfb_ms` / `duration_ms` are measured from the request reaching the proxy and **include** queueing."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    rec = {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "caller": caller, "method": method, "path": path,
           "status": status, "duration_ms": duration_ms, "ttfb_ms": ttfb_ms, "stream": stream,
           "model": model, "req_bytes": req_bytes, "resp_bytes": resp_bytes,
           "client_disconnected": disconnected, "priority": priority, "queue": queue,
           "queue_wait_ms": queue_wait_ms}
    for k in _FIELDS:
        rec[k] = usage.get(k)
    if error:
        rec["error"] = error[:300]
    return rec


def append(path: str, rec: dict) -> None:
    """One `O_APPEND` write per line (lines are smaller than the pipe buffer, so concurrent writes don't interleave). Failures log a warning, ⛔ never raise (accounting must not take forwarding down)."""
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"[local-llm-proxy] cannot write usage log {path}: {e}", file=sys.stderr, flush=True)


def stale_files(names: Iterable[str], today: _dt.date, keep_days: int) -> List[str]:
    """Pure function: file names in a directory -> those to delete (by the date in the name, older than today − keep_days). Names without a recognizable date are left alone."""
    cut = today - _dt.timedelta(days=keep_days)
    out = []
    for n in names:
        m = _DAY_FILE_RE.match(n)
        if not m:
            continue
        try:
            d = _dt.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if d < cut:
            out.append(n)
    return sorted(out)


def prune(root: str, today: _dt.date, keep_days: int = C.USAGE_KEEP_DAYS) -> int:
    n = 0
    for sub, _dirs, files in os.walk(root):
        for name in stale_files(files, today, keep_days):
            try:
                os.unlink(os.path.join(sub, name))
                n += 1
            except OSError:
                pass
    return n


def percentile(values: List[float], q: int):
    """Nearest-rank percentile (pure function; empty -> None): sort and take the ceil(q/100·n)-th item (1-based)."""
    if not values:
        return None
    xs = sorted(values)
    k = -(-int(q) * len(xs) // 100)
    return xs[max(1, k) - 1]


def p95(values: List[int]) -> Optional[int]:
    return percentile(values, 95)


def summarize(root: str, *, days: int = 7, today: Optional[_dt.date] = None) -> Dict[str, dict]:
    """-> `{caller: {requests, errors, prompt_tokens, completion_tokens, cached_tokens, duration_s, usage_unknown,
    queue_wait_p95_ms, rejected, preempted}}`. `rejected` = refused on the spot (`queue` ∈ full / timeout / closed: 429 / 503;
    web-search call cap rate_limited: 429),
    `preempted` = background requests that were preempted; `queue_wait_p95_ms` counts only those admitted to the engine (admitted / preempted), none -> None."""
    today = today or _dt.datetime.now(_dt.timezone.utc).date()
    base = os.path.join(root, "usage")
    out: Dict[str, dict] = {}
    try:
        callers = sorted(os.listdir(base))
    except OSError:
        return out
    for caller in callers:
        waits: List[int] = []
        agg = {"requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0,
               "duration_s": 0.0, "usage_unknown": 0, "queue_wait_p95_ms": None, "rejected": 0, "preempted": 0}
        for i in range(days):
            p = day_path(root, caller, (today - _dt.timedelta(days=i)).isoformat())
            try:
                fh = open(p, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    agg["requests"] += 1
                    if not (200 <= int(r.get("status") or 0) < 300):
                        agg["errors"] += 1
                    agg["duration_s"] += (r.get("duration_ms") or 0) / 1000.0
                    if r.get("completion_tokens") is None:
                        agg["usage_unknown"] += 1
                    for k in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                        if isinstance(r.get(k), int):
                            agg[k] += r[k]
                    q = r.get("queue")
                    if q in (S.FULL, S.TIMEOUT, S.CLOSED, WS.QUEUE_RATE_LIMITED):
                        agg["rejected"] += 1
                    if q == S.PREEMPTED:
                        agg["preempted"] += 1
                    if q in (S.ADMITTED, S.PREEMPTED) and isinstance(r.get("queue_wait_ms"), int):
                        waits.append(r["queue_wait_ms"])
        agg["duration_s"] = round(agg["duration_s"], 1)
        agg["queue_wait_p95_ms"] = p95(waits)
        out[caller] = agg
    return out


def render_summary(summ: Dict[str, dict]) -> List[str]:
    if not summ:
        return ["(no usage records yet)"]
    return [f"{c}: requests {a['requests']} (failed {a['errors']}) · input {a['prompt_tokens']} tok (cache hit {a['cached_tokens']})"
            f" · output {a['completion_tokens']} tok · time {a['duration_s']}s · usage unknown {a['usage_unknown']}x"
            f" · queue p95 {'—' if a.get('queue_wait_p95_ms') is None else str(a['queue_wait_p95_ms']) + 'ms'}"
            f" · rejected {a.get('rejected', 0)} · preempted {a.get('preempted', 0)}"
            for c, a in summ.items()]
