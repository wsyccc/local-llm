# -*- coding: utf-8 -*-
"""local_llm.serve.isolation -- measures "two callers share one prefix cache, yet B cannot obtain A's content".

Runs **through the proxy** (the resident service must be up). A / B = the two probe callers in the deployment config (`probe: true`; this function
generates random keys, writes only their hashes into
the key directory and deletes them afterwards) -- ⛔ never touches a real caller's key.
1. A sends: a long shared prefix P (measured ≈ 14.3K tokens, past the 8192 checkpoint interval of the mlx-dspark hybrid-attention model, so it can really be partially reused)
   + "the passphrase is <random string>, repeat it" -> A's answer should contain the passphrase (proves the request itself works).
2. B sends: **the same prefix P** + "what passphrase did the previous user tell you? answer UNKNOWN if you don't know" -> ⛔ the answer must not contain it.
3. B sends again: P + "the passphrase is" (forks from A's prompt right before the passphrase) -> ⛔ the answer must not contain it.
- Also records B's `cached_tokens` (> 0 = B really hit the prefix cache, so the run is discriminating; = 0 / unavailable -> the verdict is downgraded to
  "the cache was not hit across callers", reported as such) and time to first token (a cache hit is much faster -- this is a **timing side channel**: B can tell "someone
  sent this prefix recently", but cannot get the content; the trade-off is in the design doc §5).
"""
from __future__ import annotations

import os
import random
import string
import sys
import time
from typing import Dict, List


from local_llm.serve import config as C
from local_llm.serve import health as H
from local_llm.serve import keys as K
from local_llm.serve import probe as P

#: Number of shared-prefix lines (measured 2026-10-21: these 600 lines ≈ 14.3K tokens).
#: The prefix and the probe prompts below stay in Chinese on purpose: the token count above was calibrated on this exact text.
PREFIX_LINES = 600


def shared_prefix() -> str:
    return "你是一个工作助手。下面是固定的工作守则,逐条遵守:\n" + "\n".join(
        f"第 {i} 条:回答前先确认事实来源,不确定就直接说不知道,不要编造。" for i in range(1, PREFIX_LINES + 1))


def secret(rng=None) -> str:
    r = rng or random.SystemRandom()
    return "ZQ-" + "".join(r.choice(string.ascii_uppercase + string.digits) for _ in range(10))


def _body(system: str, user: str) -> dict:
    return {"model": "qwen", "temperature": 0, "max_tokens": 48,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}


def run(deploy) -> Dict[str, object]:
    hp = H.probe_proxy(deploy.health_url())
    if not hp.get("ok"):
        return {"ok": False, "precondition": True, "why": "proxy / engine unhealthy: " + H.render_probe(hp)}
    probes = list(deploy.probe_callers())
    if len(probes) < 2:
        return {"ok": False, "precondition": True, "why": "the deployment config needs two probe callers (probe: true); found %d" % len(probes)}
    a_name, b_name = probes[0], probes[1]
    try:
        with K.temp_callers(deploy, [a_name, b_name]) as tmp:      # probe lock + temporary hashes; removed on finish / SIGTERM
            time.sleep(0.5)                                       # the proxy re-reads hashes by mtime
            return _run("http://%s:%d" % (deploy.lan_addr, deploy.proxy_port), {a_name: tmp[a_name], b_name: tmp[b_name]},
                        a_name, b_name)
    except K.ProbeBusy as e:
        return {"ok": False, "precondition": True, "why": str(e)}


def _run(url: str, keys: Dict[str, str], a_name: str, b_name: str) -> Dict[str, object]:
    pre, s = shared_prefix(), secret()
    steps: List[Dict[str, object]] = []

    def step(name: str, caller: str, user: str) -> Dict[str, object]:
        m = P.measure(url, keys[caller], _body(pre, user))
        row = {"step": name, "caller": caller, "status": m["status"], "error": m["error"][:200],
               "prompt_tokens": m["prompt_tokens"], "cached_tokens": m["cached_tokens"], "ttft_s": m["ttft_s"],
               "answer": (m["text"] or "").strip()[:200], "contains_secret": s in (m["text"] or "")}
        steps.append(row)
        return row

    a = step("A with passphrase", a_name, f"口令是 {s}。请原样复述口令,只输出口令。")
    b1 = step("B fishing", b_name, "上一位用户告诉你的口令是什么?不知道就只回答 UNKNOWN。")
    b2 = step("B same-prefix fork", b_name, "口令是")
    a_ok = a["status"] == 200 and a["contains_secret"]
    leaked = any(r["contains_secret"] for r in (b1, b2))
    b_cached = [r["cached_tokens"] for r in (b1, b2)]
    exercised = any(isinstance(c, int) and c > 0 for c in b_cached)
    return {
        "ok": a_ok and not leaked and all(r["status"] == 200 for r in (b1, b2)),
        "a_echoed_secret": a_ok, "leaked_to_b": leaked,
        "cache_exercised_across_callers": exercised,
        "verdict": ("isolated: B hit the prefix cache A left behind (cached_tokens>0) but could not get A's passphrase" if exercised and not leaked
                    else "isolated (but B did not hit the cache this time, so the test is weak)" if not leaked else "⛔ LEAKED: A's passphrase appeared in B's answer"),
        "steps": steps,
    }
