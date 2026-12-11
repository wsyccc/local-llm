# -*- coding: utf-8 -*-
"""local_llm.serve.fairprobe -- measures "while one caller keeps hammering long background requests, are another caller's short requests still fast".

Runs **through the proxy** (`local-llm serve fairness-probe`; the resident service must be up). ⚠ The engine is saturated while it runs (on purpose):
- background load = the probe caller whose default priority is background in the deployment config (fresh key, only the hash is written, deleted afterwards; ⛔ never a real caller's identity --
  that would eat its quota and mix with real traffic), priority `background`, `bg_workers` concurrent **streaming** long requests (each ≈ 12K tokens of material with a random opening,
  so the prefix cache cannot hit, same order as real A/B inputs of 13–64KB); when one finishes / is preempted / is rejected (waits per Retry-After) the next is sent, until time is up;
- foreground probe = the probe caller whose default priority is interactive (fresh random key, only the hash is written, deleted afterwards), priority
  `interactive`, **non-streaming** (Gideon's calls are non-streaming), short 17-token requests, on average one every `fg_interval_s` seconds (interval randomized
  in 0.5–1.5×: a fixed interval phase-locks with the engine's prefill chunk duration (measured ~8s) and measures only the worst case); full latency is measured;
- verdict: all foreground 200 and p95 ≤ `FG_P95_TARGET_S` -> ok. Also reports background completed / preempted / rejected counts (all rejected = no load was applied, verdict void).
Read-only on the engine, changes no configuration; the usage log records both probe callers as usual.
"""
from __future__ import annotations

import http.client
import json
import os
import random
import string
import sys
import threading
import time
from typing import Dict, List, Optional
from urllib.parse import urlsplit


from local_llm.serve import config as C
from local_llm.serve import usage as U

#: Pass mark for the foreground short-request p95 (seconds). Requirement: "while the work side runs long requests, Gideon's short requests have p95 ≤ a few seconds".
#: 8s = the longest measured prefill chunk under speculative decoding (a preempted background request finishes its current chunk before interactive starts; first chunk ~8s on friday, 2026-10-21)
#: -- slower than that is no longer "waiting for one chunk" but the scheduler not working. ⛔ Do not tie it to `config.QUEUE_WAIT_MAX_S`: that is another tunable,
#: and tuning it would silently relax this acceptance check (review finding).
FG_P95_TARGET_S = 8.0
#: Line count of the long background material (≈30 tokens per line => ≈12K tokens) and the output cap.
#: The filler text below stays in Chinese on purpose: the per-line token count was calibrated on it.
BG_LINES = 400
BG_MAX_TOKENS = 400
#: Foreground short request (same shape as Gideon's 17-token liveness check that gets a 2-token reply).
FG_PROMPT = "Reply with exactly one word: OK"
FG_MAX_TOKENS = 5
#: Max wait per request (seconds; real long background requests take ~60–80s).
REQ_TIMEOUT_S = 300.0


def bg_prompt(rng: random.Random) -> str:
    nonce = "".join(rng.choice(string.ascii_letters) for _ in range(12))
    return (nonce + "\n" + "\n".join(f"第 {i} 行:{nonce} 这是一段压测排队用的填充材料,请在最后用三句话总结。"
                                     for i in range(BG_LINES)) + "\n请总结以上材料。")


def _post(url: str, key: str, body: dict, priority: str) -> Dict[str, object]:
    """Sends once -> `{status, seconds, retry_after, preempted, error}` (streams are read to the end; `preempted` = an error event appeared in the stream)."""
    u = urlsplit(url)
    t0 = time.monotonic()
    out: Dict[str, object] = {"status": None, "seconds": None, "retry_after": None, "preempted": False, "error": ""}
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=REQ_TIMEOUT_S)
    try:
        conn.request("POST", (u.path.rstrip("/") or "") + "/v1/chat/completions", body=json.dumps(body).encode(),
                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                              C.PRIORITY_HEADER: priority})
        r = conn.getresponse()
        out["status"] = r.status
        ra = r.getheader("Retry-After")
        out["retry_after"] = float(ra) if ra and ra.replace(".", "", 1).isdigit() else None
        raw = r.read()
        if r.status == 200 and body.get("stream"):
            out["preempted"] = b'"error"' in raw[-2048:] and b"[DONE]" not in raw[-64:]
    except (OSError, http.client.HTTPException) as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        conn.close()
        out["seconds"] = round(time.monotonic() - t0, 3)
    return out


def run_load(url: str, *, bg_key: str, fg_key: str, seconds: float, bg_workers: int = 2,
             fg_interval_s: float = 8.0, seed: Optional[int] = None) -> Dict[str, object]:
    rng = random.Random(seed)
    stop_at = time.monotonic() + float(seconds)
    bg: List[Dict[str, object]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        r = random.Random(rng.random())
        while time.monotonic() < stop_at:
            res = _post(url, bg_key, {"model": "qwen", "stream": True, "temperature": 0, "max_tokens": BG_MAX_TOKENS,
                                      "messages": [{"role": "user", "content": bg_prompt(r)}]}, C.PRIORITY_BACKGROUND)
            with lock:
                bg.append(res)
            if res["status"] != 200:
                time.sleep(min(float(res["retry_after"] or 5.0), max(0.0, stop_at - time.monotonic())))

    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(int(bg_workers))]
    for th in ths:
        th.start()
    time.sleep(min(fg_interval_s, 5.0))                     # let the background load build up first
    fg: List[Dict[str, object]] = []
    while time.monotonic() < stop_at:
        t_next = time.monotonic() + fg_interval_s * rng.uniform(0.5, 1.5)
        fg.append(_post(url, fg_key, {"model": "qwen", "temperature": 0, "max_tokens": FG_MAX_TOKENS,
                                      "messages": [{"role": "user", "content": FG_PROMPT}]}, C.PRIORITY_INTERACTIVE))
        time.sleep(max(0.0, t_next - time.monotonic()))
    join_by = time.monotonic() + REQ_TIMEOUT_S                  # one shared deadline: worst case seconds + REQ_TIMEOUT_S (
    for th in ths:                                              # waiting REQ_TIMEOUT_S per thread used to be seconds + bg_workers × 300s)
        th.join(max(0.0, join_by - time.monotonic()))
    return summarize(fg, bg)


def summarize(fg: List[Dict[str, object]], bg: List[Dict[str, object]]) -> Dict[str, object]:
    """Pure function: per-request results of both sides -> verdict."""
    secs = [float(x["seconds"]) for x in fg if x["status"] == 200 and not x["error"]]   # broken while reading the answer ≠ success
    p95 = U.percentile(secs, 95)
    bg_done = sum(1 for x in bg if x["status"] == 200 and not x["preempted"] and not x["error"])
    bg_pre = sum(1 for x in bg if x["status"] == 200 and x["preempted"])
    bg_rej = sum(1 for x in bg if x["status"] in (429, 503))
    loaded = bg_done + bg_pre > 0
    ok = bool(fg) and len(secs) == len(fg) and p95 is not None and p95 <= FG_P95_TARGET_S and loaded
    return {"ok": ok, "fg_target_p95_s": FG_P95_TARGET_S,
            "fg": {"n": len(fg), "ok_200": len(secs), "p50_s": U.percentile(secs, 50), "p95_s": p95,
                   "max_s": max(secs) if secs else None,
                   "statuses": sorted({str(x["status"]) for x in fg}), "seconds": [x["seconds"] for x in fg]},
            "bg": {"n": len(bg), "completed": bg_done, "preempted": bg_pre, "rejected": bg_rej,
                   "other": len(bg) - bg_done - bg_pre - bg_rej},
            "verdict": ("background load never applied (no background request reached the engine); verdict void" if not loaded else
                        f"foreground short-request p95 {p95}s ≤ {FG_P95_TARGET_S:g}s (all 200)" if ok else
                        f"⛔ foreground short-request p95 {p95}s / 200 {len(secs)}/{len(fg)}, below target")}


def probe_pair(deploy):
    """-> `(foreground probe name, background probe name)`: first probe caller whose default priority is interactive / background; one missing -> ("", "")."""
    fg = next((n for n in deploy.probe_callers() if deploy.callers[n].default_priority == C.PRIORITY_INTERACTIVE), "")
    bg = next((n for n in deploy.probe_callers() if deploy.callers[n].default_priority == C.PRIORITY_BACKGROUND), "")
    return (fg, bg) if fg and bg else ("", "")


def run(deploy, *, seconds: float, bg_workers: int, fg_interval_s: float,
        load=None, probe=None) -> Dict[str, object]:
    """Runs through the resident proxy: foreground / background = the two probe callers in the deployment config (`probe_pair`; both keys freshly generated, only hashes written, deleted afterwards;
    only one probe at a time -- `keys.temp_callers`). `load` / `probe` are injection points for tests only."""
    from local_llm.serve import health as H  # noqa: PLC0415
    from local_llm.serve import keys as K  # noqa: PLC0415
    hp = (probe or (lambda: H.probe_proxy(deploy.health_url())))()
    if not hp.get("ok"):
        return {"ok": False, "precondition": True, "why": "proxy / engine unhealthy: " + H.render_probe(hp)}
    fg_name, bg_name = probe_pair(deploy)
    if not fg_name:
        return {"ok": False, "precondition": True,
                "why": "the deployment config needs one probe caller with default priority interactive and one with background (probe: true)"}
    cap = deploy.callers[bg_name].max_pending
    if int(bg_workers) > int(cap):
        return {"ok": False, "precondition": True,
                "why": "--bg-workers %d exceeds the quota %d of background probe caller %s (deployment config max_pending)" % (bg_workers, cap, bg_name)}
    try:
        with K.temp_callers(deploy, [fg_name, bg_name]) as tmp:
            time.sleep(0.5)                                   # the proxy re-reads hashes by mtime
            res = (load or run_load)("http://%s:%d" % (deploy.lan_addr, deploy.proxy_port), bg_key=tmp[bg_name],
                                     fg_key=tmp[fg_name], seconds=seconds, bg_workers=bg_workers,
                                     fg_interval_s=fg_interval_s)
    except K.ProbeBusy as e:
        return {"ok": False, "precondition": True, "why": str(e)}
    res["usage_now"] = U.summarize(deploy.usage_dir, days=1)
    return res
