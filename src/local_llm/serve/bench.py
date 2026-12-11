# -*- coding: utf-8 -*-
"""local_llm.serve.bench -- start one engine profile -> wait until ready -> measure it on real work (session summary / log compression) -> vision probe -> stop.

The A/B in design-doc §9.3 step 5 ("base vs DFlash 2: speed / acceptance length / peak memory / any swap") and the trade-off
"mlx-dspark is fast but blind vs mlx-vlm can see images" are both measured with this one function; ⛔ no ad-hoc scripts (the numbers would not be comparable).

⛔ Runs only on the host, and **the resident engine must be stopped first** (only one generation model at a time; the port would clash too) --
`run()` probes the port before starting and refuses if it is taken (rc 3); it never kills someone else's process.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import http.client
from typing import Dict, List, Optional, Sequence, Tuple


from local_llm import engines as EN
from local_llm._internal.atomicio import write_text_atomic
from local_llm.serve import config as C
from local_llm.serve import probe as P

#: The two kinds of real work (design doc §9.3 step 5: "summarize a real session transcript, compress a stretch of pm2 logs").
#: Prompts stay in Chinese on purpose: they are eval prompts run against real Chinese-language transcripts and logs.
CASE_PROMPTS: Dict[str, str] = {
    "summary": ("你是工作会话摘要器。下面是一段 Claude Code 工作会话记录(用户与助手的对话)。"
                "用中文写一份要点摘要:目标是什么、做了哪些事、得出了什么结论、还有什么没做完、涉及的关键文件 / 命令。"
                "只写记录里真有的内容,不超过 400 字。"),
    "compress": ("你是日志压缩器。下面是一段 pm2 守护进程日志。把它压缩成要点:合并重复行、按时间顺序列出发生了什么,"
                 "保留关键数字、时间戳、错误原文和出处(哪个进程)。不超过 300 字。"),
}
#: Max tokens for one A/B generation (summary / compression never need more; larger only lengthens the run).
DEFAULT_MAX_TOKENS = 800
#: Ready timeout (cold-loading 28GB of weights + warm-up; mlx-dspark measured at about 1 minute).
READY_TIMEOUT_S = 900


def case_body(kind: str, text: str, *, model: str, max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    if kind not in CASE_PROMPTS:
        raise ValueError(f"unknown case kind {kind!r} (only {', '.join(CASE_PROMPTS)})")
    return {"model": model, "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": CASE_PROMPTS[kind]},
                         {"role": "user", "content": text}]}


def port_busy(host: str, port: int) -> bool:
    s = socket.socket()
    s.settimeout(1.0)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def _get_json(port: int, path: str, key: str, timeout: float = 5.0) -> Tuple[int, dict]:
    conn = http.client.HTTPConnection(C.ENGINE_HOST, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {key}"})
        r = conn.getresponse()
        raw = r.read(1 << 20)
        try:
            return r.status, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return r.status, {}
    finally:
        conn.close()


def ready(engine: str, port: int, key: str) -> bool:
    """Engine ready? The criterion is each engine adapter's `is_ready` (the answer of `GET /health`)."""
    try:
        st, j = _get_json(port, "/health", key)
    except (OSError, http.client.HTTPException):
        return False
    return st == 200 and EN.adapter(engine).is_ready(j)


def redact_argv(argv: Sequence[str]) -> List[str]:
    out, hide = [], False
    for a in argv:
        out.append("<redacted>" if hide else a)
        hide = a == "--api-key"
    return out


def run(deploy, profile_name: str, cases: Sequence[Tuple[str, str, str]], *, vision_trials: int = 1,
        vision_digits: Sequence[str] = (),
        max_tokens: int = DEFAULT_MAX_TOKENS, log_dir: str = "",
        sample_every_s: float = 2.0) -> dict:
    """`cases` = `[(name, kind, input text)]`. Starts one engine for the deployment's model and the named engine profile (on the deployment's engine port).
    Returns the whole result (JSON-serializable)."""
    prof = deploy.model.profile(profile_name)
    port = deploy.engine_port
    if port_busy(C.ENGINE_HOST, port):
        return {"profile": profile_name, "error": f"{C.ENGINE_HOST}:{port} is already in use (resident engine not stopped?)", "rc": 3}
    key = secrets.token_urlsafe(24)
    dirs = EN.pin_dirs(prof, deploy.engine_dirs())     # this engine start pins one Strata Control version (argv / files / workdir consistent, same as `serve engine`)
    argv, extra_env = EN.argv(deploy.model, prof, home=deploy.home, venv_bin=deploy.venv_bin, host=C.ENGINE_HOST,
                              port=port, engine_key=key, slots=C.ENGINE_SLOTS, dirs=dirs)
    missing = [p for p in EN.required_paths(deploy.model, prof, dirs) if not os.path.exists(p)]
    if missing:
        return {"profile": profile_name, "error": "files the engine needs are missing: %s" % ", ".join(missing), "rc": 3}
    for path, text in EN.files(deploy.model, prof, host=C.ENGINE_HOST, port=port, slots=C.ENGINE_SLOTS, dirs=dirs).items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text_atomic(path, text)
    workdir = EN.cwd(deploy.model, prof, dirs) or None
    engine_url = "http://%s:%d" % (C.ENGINE_HOST, port)
    env = dict(os.environ)
    env.update(extra_env)
    log_dir = log_dir or tempfile.mkdtemp(prefix="local-llm-bench-")
    log_path = os.path.join(log_dir, f"engine-{profile_name}.log")
    result: dict = {"profile": profile_name, "argv": redact_argv(argv), "engine_log": log_path,
                    "mem_before": P.mem_snapshot(), "cases": [], "vision": []}
    t0 = time.monotonic()
    with open(log_path, "ab") as logf:
        proc = subprocess.Popen(argv, env=env, stdout=logf, stderr=subprocess.STDOUT, cwd=workdir,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    result["pid"] = proc.pid
    samples: List[int] = []
    try:
        while time.monotonic() - t0 < READY_TIMEOUT_S:
            if proc.poll() is not None:
                result["error"] = f"engine failed to start (rc {proc.returncode}), see {log_path}"
                return result
            if ready(prof.engine, port, key):
                break
            time.sleep(2)
        else:
            result["error"] = f"not ready within {READY_TIMEOUT_S}s, see {log_path}"
            return result
        result["load_s"] = round(time.monotonic() - t0, 1)
        result["footprint_after_load"] = P.tree_footprint_bytes(proc.pid)
        # one warm-up request (same for both profiles) so the first real case does not pay the cold start
        model = deploy.served_model()
        P.measure(engine_url, key, {"model": model, "temperature": 0, "max_tokens": 8,
                                        "messages": [{"role": "user", "content": "hello"}]})
        for name, kind, text in cases:
            sw0 = P.swap_snapshot()
            m = P.measure(engine_url, key, case_body(kind, text, model=model, max_tokens=max_tokens))
            sw1 = P.swap_snapshot()
            fp = P.tree_footprint_bytes(proc.pid)
            samples.append(fp.get("phys_footprint") or 0)
            x = m.get("x") or {}
            result["cases"].append({
                "name": name, "kind": kind, "input_chars": len(text), "status": m["status"], "error": m["error"],
                "prompt_tokens": m["prompt_tokens"], "completion_tokens": m["completion_tokens"],
                "ttft_s": m["ttft_s"], "wall_s": m["wall_s"], "decode_tps": m["decode_tps"],
                "engine_decode_tps": x.get("decode_tokens_per_sec"), "accept_len": x.get("accept_len"),
                "prefill_tps": x.get("prefill_tokens_per_sec"),
                "swapouts_delta": (None if None in (sw0["swapouts"], sw1["swapouts"])
                                   else sw1["swapouts"] - sw0["swapouts"]),
                "footprint_now": fp.get("phys_footprint"), "text": m["text"]})
        # use the given digit strings if any (both profiles need the same images to compare vision accuracy), otherwise random each time
        for digits in (list(vision_digits) or [P.random_digits(6) for _ in range(max(0, vision_trials))]):
            m = P.measure(engine_url, key, P.vision_body(digits, model=model))
            result["vision"].append({"digits": digits, "answer": m["text"].strip()[:200],
                                     "verdict": P.vision_verdict(digits, m["text"]) if m["status"] == 200 else "error",
                                     "status": m["status"], "error": m["error"][:300],
                                     "prompt_tokens": m["prompt_tokens"]})
        result["footprint_end"] = P.tree_footprint_bytes(proc.pid)
        result["mem_after"] = P.mem_snapshot()
        return result
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=30)
