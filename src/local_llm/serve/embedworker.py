# -*- coding: utf-8 -*-
"""local_llm.serve.embedworker -- an on-demand embedding worker (dedicated small model, loaded on demand, not resident).

Who starts it: the proxy (`embedgate.Supervisor`) launches it when the first `/v1/embeddings` request arrives and the machine has room; **it is not in pm2**.
Runs in its own venv (deployment config `embed_venv`: torch + sentence-transformers), listens only on the deployment's `embed_port` at `config.ENGINE_HOST`,
and accepts only the key given by the proxy (env `config.EMBED_WORKER_KEY_ENV`). Design doc `docs/design/embedding.md`.

## Lifecycle (⛔ not resident)
- loads the model on start (load failure -> exit code 3; the proxy hands the reason back to the caller);
- no request for `--idle-s` seconds -> exits on its own (memory goes back to the machine); parent (proxy) gone -> exits too (no orphan holding the port);
- encoding is **serial** (one lock): only one batch on the GPU at a time; the proxy also forwards serially.

## Interface (OpenAI-compatible + two extension fields)
    POST /v1/embeddings   {"input": [str…] | str, "input_type": "query" | "document", "dimensions": N?}
      → {"object": "list", "data": [{"object": "embedding", "index": i, "embedding": [float…]}…],
         "model": <name>, "usage": {"prompt_tokens": n, "total_tokens": n},
         "x_embed": {"dim": d, "truncated": k, "duration_ms": ms}}
    GET  /health          {"ok": true, "model", "dim", "load_s", "up_s", "idle_s", "rss_mb", "mps_mb", …}
- `input_type` decides whether an instruction is prepended (`models.EmbedModel.query_prompt` / `doc_prompt`; ⛔ callers must not prepend it themselves).
- `dimensions` < native dims: only for MRL models (`EmbedModel.mrl`), truncate to the first N dims then renormalize; other models -> 400.
- Vectors are always L2-normalized (cosine = dot product).

This file is also the encoding entry point for A/B runs: one shared `Encoder`, ⛔ never write a separate encoder for A/B (results would not be comparable).
⚠ Imports only the standard library + this package's `config` / `models` (pure data) + torch / sentence-transformers (imported at run time): it runs in the embed venv
(started with `-I`, it inserts this package's directory into sys.path itself); other modules of this package are not guaranteed to import there.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Sequence, Tuple

_PKG_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from local_llm import models as M  # noqa: E402
from local_llm.serve import config as C  # noqa: E402

RC_LOAD_FAILED = 3
#: Request body cap (32 items × 16000 chars ≈ 1.5MB; anything larger is misuse).
MAX_BODY = 4 * 1024 * 1024


def rss_mb() -> int:
    """Peak resident memory of this process (MB; macOS ru_maxrss is bytes, Linux is KB)."""
    v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(v / (1024 * 1024)) if sys.platform == "darwin" else int(v / 1024)


def normalize_rows(rows) -> list:
    """numpy 2D -> L2-normalized list of floats (pure function; all-zero rows stay 0)."""
    import numpy as np  # noqa: PLC0415
    a = np.asarray(rows, dtype=np.float32)
    n = np.linalg.norm(a, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return (a / n).tolist()


def check_request(obj, model: M.EmbedModel) -> Tuple[List[str], str, int, str]:
    """Request body -> `(texts, input_type, dim, error)` (pure function; non-empty error = 400)."""
    if not isinstance(obj, dict):
        return [], "", 0, "request body must be a JSON object"
    inp = obj.get("input")
    texts = [inp] if isinstance(inp, str) else inp
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        return [], "", 0, "input must be a non-empty string or list of strings"
    if len(texts) > C.EMBED_MAX_INPUTS:
        return [], "", 0, "at most %d items per request (got %d)" % (C.EMBED_MAX_INPUTS, len(texts))
    if any(len(t) > C.EMBED_MAX_CHARS for t in texts):
        return [], "", 0, "at most %d characters per item" % C.EMBED_MAX_CHARS
    itype = str(obj.get("input_type") or "")
    if itype not in ("query", "document"):
        return [], "", 0, "input_type must be query or document (decides whether the retrieval instruction is prepended; ⛔ no default)"
    dim = obj.get("dimensions")
    if dim is None:
        dim = model.dim
    if not isinstance(dim, int) or dim <= 0 or dim > model.dim:
        return [], "", 0, "dimensions must be an integer in 1..%d" % model.dim
    if dim < model.dim and not model.mrl:
        return [], "", 0, "%s is not an MRL model; truncating dimensions is not allowed (only %d)" % (model.name, model.dim)
    return texts, itype, dim, ""


class Encoder:
    """One model + encoding (shared by the worker and A/B). `device` defaults to mps (on friday; falls back to cpu without MPS, for tests / debugging only)."""

    def __init__(self, model: M.EmbedModel, model_dir: str, *, max_tokens: int = C.EMBED_MAX_TOKENS,
                 batch: int = C.EMBED_BATCH, device: str = ""):
        import torch  # noqa: PLC0415
        from sentence_transformers import SentenceTransformer  # noqa: PLC0415
        self.model = model
        self.batch = int(batch)
        self.device = device or ("mps" if torch.backends.mps.is_available() else "cpu")
        t0 = time.monotonic()
        self.st = SentenceTransformer(model_dir, device=self.device, local_files_only=True,
                                      model_kwargs={"torch_dtype": torch.float16 if self.device == "mps" else torch.float32})
        self.st.max_seq_length = int(max_tokens)
        self.max_tokens = int(max_tokens)
        self.load_s = round(time.monotonic() - t0, 3)

    def prompt(self, input_type: str) -> str:
        return self.model.query_prompt if input_type == "query" else self.model.doc_prompt

    def token_counts(self, texts: Sequence[str], input_type: str) -> List[int]:
        """Token count of each item (instruction included) without truncation -- used to report how many were truncated and for usage."""
        p = self.prompt(input_type)
        tok = self.st.tokenizer([p + t for t in texts], add_special_tokens=True, truncation=False)
        return [len(x) for x in tok["input_ids"]]

    def encode(self, texts: Sequence[str], *, input_type: str, dim: int = 0) -> Tuple[list, Dict[str, int]]:
        """-> `(vectors, {tokens, truncated})`. Vectors are L2-normalized; when `dim` < native dims, truncate to the first dim dims then renormalize (MRL only)."""
        import torch  # noqa: PLC0415
        counts = self.token_counts(texts, input_type)
        p = self.prompt(input_type)
        emb = self.st.encode(list(texts), prompt=p or None, batch_size=self.batch, normalize_embeddings=False,
                             convert_to_numpy=True, show_progress_bar=False)
        if self.device == "mps":
            torch.mps.synchronize()
        d = int(dim or self.model.dim)
        if d < self.model.dim:
            if not self.model.mrl:
                raise ValueError("%s does not allow truncating dimensions" % self.model.name)
            emb = emb[:, :d]
        return normalize_rows(emb), {"tokens": int(sum(min(c, self.max_tokens) for c in counts)),
                                     "truncated": int(sum(1 for c in counts if c > self.max_tokens))}

    def mps_mb(self) -> Optional[int]:
        try:
            import torch  # noqa: PLC0415
            return int(torch.mps.driver_allocated_memory() / (1024 * 1024)) if self.device == "mps" else None
        except Exception:  # noqa: BLE001
            return None


class _State:
    def __init__(self, enc: Encoder, key: str, idle_s: int):
        self.enc = enc
        self.key = key
        self.idle_s = int(idle_s)
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.last = time.monotonic()
        self.busy = False


def make_handler(st: _State):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "local-llm-embed"

        def log_message(self, fmt, *args):
            pass

        def _json(self, status: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _authed(self) -> bool:
            got = str(self.headers.get("Authorization") or "")
            import hmac  # noqa: PLC0415
            return bool(st.key) and hmac.compare_digest(got, "Bearer " + st.key)

        def do_GET(self):
            if not self._authed():
                return self._json(401, {"error": {"message": "wrong key", "code": 401}})
            if C.route_of(self.path) != "/health":
                return self._json(404, {"error": {"message": "only /health and /v1/embeddings", "code": 404}})
            now = time.monotonic()
            self._json(200, {"ok": True, "model": st.enc.model.name, "dim": st.enc.model.dim,
                             "load_s": st.enc.load_s, "up_s": int(now - st.started), "idle_s": int(now - st.last),
                             "busy": st.busy, "rss_mb": rss_mb(), "mps_mb": st.enc.mps_mb(), "pid": os.getpid()})

        def do_POST(self):
            if not self._authed():
                return self._json(401, {"error": {"message": "wrong key", "code": 401}})
            if C.route_of(self.path) not in C.EMBED_PATHS:
                return self._json(404, {"error": {"message": "only /health and /v1/embeddings", "code": 404}})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n <= 0 or n > MAX_BODY:
                return self._json(413, {"error": {"message": "invalid request body size (max %d)" % MAX_BODY, "code": 413}})
            try:
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._json(400, {"error": {"message": "invalid JSON", "code": 400}})
            texts, itype, dim, err = check_request(obj, st.enc.model)
            if err:
                return self._json(400, {"error": {"message": err, "code": 400}})
            t0 = time.monotonic()
            with st.lock:
                st.busy = True
                try:
                    vecs, us = st.enc.encode(texts, input_type=itype, dim=dim)
                except Exception as e:  # noqa: BLE001 -- encoding failures go back to the caller; the worker survives
                    return self._json(500, {"error": {"message": "encoding failed: %s: %s" % (type(e).__name__, e),
                                                      "code": 500}})
                finally:
                    st.busy = False
                    st.last = time.monotonic()
            self._json(200, {"object": "list", "model": st.enc.model.name,
                             "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
                             "usage": {"prompt_tokens": us["tokens"], "total_tokens": us["tokens"]},
                             "x_embed": {"dim": dim, "truncated": us["truncated"],
                                         "duration_ms": int((time.monotonic() - t0) * 1000)}})

    return H


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _watchdog(st: _State, srv: _Server, ppid: int) -> None:
    """Idle timeout / parent gone -> shut down the server and exit (model not resident; no orphan holding the port)."""
    while True:
        time.sleep(5)
        idle = time.monotonic() - st.last
        orphan = os.getppid() != ppid
        if (idle >= st.idle_s and not st.busy) or orphan:
            print("[local-llm-embed] %s -> exiting (pid %d)" % ("parent gone" if orphan else "idle %ds" % int(idle), os.getpid()),
                  file=sys.stderr, flush=True)
            srv.shutdown()
            return


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="embedworker")
    ap.add_argument("--model", required=True, help="a name in config.EMBED_MODELS")
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--host", default=C.ENGINE_HOST)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--idle-s", type=int, required=True)
    ap.add_argument("--max-tokens", type=int, required=True)
    ap.add_argument("--batch", type=int, required=True)
    a = ap.parse_args(argv)
    key = os.environ.get(C.EMBED_WORKER_KEY_ENV) or ""
    if not key:
        print("[local-llm-embed] %s is not set (only the proxy should launch this)" % C.EMBED_WORKER_KEY_ENV, file=sys.stderr, flush=True)
        return RC_LOAD_FAILED
    os.environ.pop(C.EMBED_WORKER_KEY_ENV, None)
    ppid = os.getppid()
    try:
        enc = Encoder(M.embed_model(a.model), a.model_dir, max_tokens=a.max_tokens, batch=a.batch)
        enc.encode(["warmup"], input_type="query")          # keep first-batch graph compilation out of the first real request
    except Exception as e:  # noqa: BLE001
        print("[local-llm-embed] load failed: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
        return RC_LOAD_FAILED
    st = _State(enc, key, a.idle_s)
    try:
        srv = _Server((a.host, a.port), make_handler(st))
    except OSError as e:
        print("[local-llm-embed] cannot bind %s:%d (%s)" % (a.host, a.port, e), file=sys.stderr, flush=True)
        return RC_LOAD_FAILED
    threading.Thread(target=_watchdog, args=(st, srv, ppid), name="idle-watchdog", daemon=True).start()
    print("[local-llm-embed] %s ready: listening on %s:%d (load %.1fs, rss %dMB, mps %sMB; exits after %ds idle)" % (
        a.model, a.host, a.port, enc.load_s, rss_mb(), enc.mps_mb(), a.idle_s), file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
