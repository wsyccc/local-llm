# -*- coding: utf-8 -*-
"""On-demand embedding -- `serve/embedgate.py`, `serve/embedworker.py`, the proxy's embed route.

Covers:
- admission (`admission`): bulk yields to generation / the heavy-work lock / tight memory, interactive queries don't; doesn't fit after the resident model = 503;
- proxy end to end (local loopback): `/v1/embeddings` only for callers with an `embed` rule in the deployment config, never forwarded to the generation engine, priority by header,
  the supervisor sees the in-flight count while generation runs, fair queueing per caller, rejections carry `reason`;
- the supervisor launches a real child-process worker (fake worker script) -> waits until ready -> forwards -> reuses; worker exits right away -> 503 with reason; never launched when yielding;
- worker request validation (⛔ no default input_type, non-MRL models may not truncate dims) and auth; memory measure (smaller of the two).
Expected values are hand-written.
"""
from __future__ import annotations

import base64
import fcntl
import http.client
import json
import os
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import free_port, make_deploy  # noqa: E402
from local_llm import models as M  # noqa: E402
from local_llm._internal import memprobe  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import deploycfg as D  # noqa: E402
from local_llm.serve import embedgate as EG  # noqa: E402
from local_llm.serve import embedworker as W  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402
from local_llm.serve import sched as S  # noqa: E402

KW = "work-key-" + "w" * 40
KG = "gideon-key-" + "g" * 40
KE = "engine-key-" + "e" * 40
KP = "probe-key-" + "p" * 40


# ═══════════ admission (pure function) ═══════════
@pytest.mark.parametrize("prio, kw, want_admit, want_status", [
    # bulk: generation in flight -> yield
    ("batch", dict(worker_up=True, engine_inflight=1, heavy_busy=False, avail_mb=30000, usable_mb=20000), False, 429),
    # bulk: heavy-work lock held / unknown -> yield
    ("batch", dict(worker_up=True, engine_inflight=0, heavy_busy=True, avail_mb=30000, usable_mb=20000), False, 429),
    ("batch", dict(worker_up=True, engine_inflight=0, heavy_busy=None, avail_mb=30000, usable_mb=20000), False, 429),
    # query: ignores generation in flight and the heavy-work lock (worker up, memory not checked)
    ("query", dict(worker_up=True, engine_inflight=3, heavy_busy=True, avail_mb=1000, usable_mb=20000), True, 200),
    # not started: doesn't fit after the resident model -> 503 (both kinds)
    ("query", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=60000, usable_mb=2000), False, 503),
    ("batch", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=60000, usable_mb=2000), False, 503),
    # not started: live available 9000 − need 4000 = 5000 < floor 6144 -> query 503 / bulk 429
    ("query", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=9000, usable_mb=20000), False, 503),
    ("batch", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=9000, usable_mb=20000), False, 429),
    # not started: enough memory -> admit
    ("batch", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=20000, usable_mb=20000), True, 200),
    # not started, available memory unknown: query still admitted (a failed load returns an honest 503) / bulk counted as busy
    ("query", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=None, usable_mb=None), True, 200),
    ("batch", dict(worker_up=False, engine_inflight=0, heavy_busy=False, avail_mb=None, usable_mb=None), False, 429),
    # running, available memory below the floor: bulk yields, query admitted
    ("batch", dict(worker_up=True, engine_inflight=0, heavy_busy=False, avail_mb=5000, usable_mb=20000), False, 429),
    ("query", dict(worker_up=True, engine_inflight=0, heavy_busy=False, avail_mb=5000, usable_mb=20000), True, 200),
])
def test_admission_table(prio, kw, want_admit, want_status):
    d = EG.admission(prio, need_mb=4000, floor_mb=6144, **kw)
    assert d.admit is want_admit, d
    assert d.status == want_status, d
    if d.status == 429:
        assert d.retry_after_s and d.retry_after_s > 0, "yielding must give Retry-After"


def test_priority_header_defaults_to_query_and_only_exact_batch_is_batch():
    assert EG.priority_of({}) == "query"
    assert EG.priority_of({C.EMBED_PRIORITY_HEADER: "BATCH"}) == "batch"
    assert EG.priority_of({C.EMBED_PRIORITY_HEADER: "bulk"}) == "query"


def test_embed_paths_are_their_own_kind_and_never_forward():
    assert C.classify_path("/v1/embeddings") == "embed"
    assert C.classify_path("/embeddings?x=1") == "embed"
    assert C.classify_path("/v1/embeddings/extra") == "deny"


def test_embed_need_mb_by_hand():
    """4.2GB (full 32×1024 phys_footprint_peak) × 1024 × 1.05 = 4516MB, plus a 3584MB margin = 8100MB cold-start threshold.
    Name the Break: margin factor reverted to 1.25 (false refusals at 8.4–10.9GB) / margin not applied / floor so low that real tight memory (6378MB) passes -> red."""
    need = C.embed_need_mb(M.embed_model("qwen3-embedding-0.6b"))
    assert need == 4516 and C.EMBED_FLOOR_MB == 3584
    # 2026-12-06 friday, normal trough under resident oMLX 8383MB -> admitted
    ok = EG.admission("query", worker_up=False, engine_inflight=0, heavy_busy=False,
                      avail_mb=8383, usable_mb=21504, need_mb=need)
    assert ok.admit is True
    # 2026-11-21 genuinely tight memory 6378MB -> still refused (OOM-safe)
    bad = EG.admission("query", worker_up=False, engine_inflight=0, heavy_busy=False,
                       avail_mb=6378, usable_mb=21504, need_mb=need)
    assert bad.admit is False and bad.status == 503


def test_flock_busy_sees_a_held_flock(tmp_path):
    lock = str(tmp_path / "heavy.lock")
    assert EG.flock_busy("") is False                    # no lock configured = not busy
    assert EG.flock_busy(lock) is False                  # lock file missing = never used
    assert not os.path.exists(lock), "the probe must not create the lock file"
    with open(lock, "w") as fh:
        assert EG.flock_busy(lock) is False              # file exists, nobody holds it
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            assert EG.flock_busy(lock) is True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert EG.flock_busy(lock) is False


def test_usable_mb_subtracts_the_resident_profiles_measured_peak(tmp_path):
    """vlm-dflash2 peak 49.5GB = 50688MB; total 65536 -> 14848. Peak not measured under the current window (vlm profile) -> unknown (None).
    Name the Break: not subtracting the resident model / subtracting an unmeasured peak anyway -> red."""
    assert EG.usable_mb(65536, make_deploy(tmp_path)) == 14848
    assert EG.usable_mb(40000, make_deploy(tmp_path)) == 0
    assert EG.usable_mb(None, make_deploy(tmp_path)) is None
    assert EG.usable_mb(65536, make_deploy(tmp_path, engine_profile="vlm")) is None


def test_available_mb_takes_the_smaller_of_the_two_measures(monkeypatch):
    """macOS memory pressure doesn't count Metal dirty memory (with a 32GB resident engine it reports 93% free) => take the smaller of the two measures.
    Name the Break: pressure measure only / taking the larger -> red."""
    monkeypatch.setattr(memprobe, "mem_free_mb", lambda: 59000)
    monkeypatch.setattr(memprobe, "mem_uncommitted_mb", lambda: 21000)
    assert memprobe.available_mb() == 21000
    monkeypatch.setattr(memprobe, "mem_uncommitted_mb", lambda: None)
    assert memprobe.available_mb() == 59000
    monkeypatch.setattr(memprobe, "mem_free_mb", lambda: None)
    assert memprobe.available_mb() is None


def test_vm_stat_uncommitted_by_hand():
    """Total 65536MB; anonymous 2,000,000 pages − purgeable 100,000 + wired 500,000 + compressor 50,000 = 2,450,000 pages × 16384B = 38281.25MB ->
    65536 − 38281 = 27255. Name the Break: wired pages not subtracted / page size not read -> red."""
    text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               100000.\n"
            "Pages purgeable:                          100000.\n"
            "Pages wired down:                         500000.\n"
            "Anonymous pages:                         2000000.\n"
            "Pages occupied by compressor:              50000.\n")
    assert memprobe.vm_stat_uncommitted_mb(text, 65536) == 27255
    assert memprobe.vm_stat_uncommitted_mb("garbage", 65536) is None


def test_worker_argv_is_loopback_isolated_and_keeps_the_key_out_of_argv(tmp_path):
    """Name the Break: worker listens on 0.0.0.0 / no `-I` (takes PYTHON* env) / key in argv (visible in ps) -> red."""
    dep = make_deploy(tmp_path)
    worker = os.path.join(REPO, "src", "local_llm", "serve", "embedworker.py")
    home = str(tmp_path)
    assert EG.worker_argv(dep) == [
        os.path.join(home, "venvs", "embed", "bin", "python"), "-I", worker,
        "--model", "qwen3-embedding-0.6b", "--model-dir", os.path.join(home, "models", "Qwen3-Embedding-0.6B"),
        "--host", "127.0.0.1", "--port", "18082", "--idle-s", "600", "--max-tokens", "1024", "--batch", "16"]


# ═══════════ proxy end to end ═══════════
class SlowEngine:
    """Fake engine: generation requests hang on `release` (to test "in flight"); records the paths it received."""

    def __init__(self):
        self.seen = []
        self.release = threading.Event()
        self.entered = threading.Event()
        outer = self

        class Hd(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                outer.seen.append(self.path)
                outer.entered.set()
                outer.release.wait(10)
                out = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                out = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.release.set()
        self.srv.shutdown()
        self.srv.server_close()


class FakeSupervisor:
    def __init__(self, gate=None):
        self.calls = []
        self.model = M.embed_model("qwen3-embedding-0.6b")
        self.gate = gate                      # if given, blocks on the first request until gate.set() (to test queue order)
        self.entered = threading.Event()

    def handle(self, body, *, priority, engine_inflight):
        self.calls.append({"body": json.loads(body), "priority": priority, "inflight": engine_inflight})
        self.entered.set()
        if self.gate is not None and len(self.calls) == 1:
            self.gate.wait(10)
        out = json.dumps({"object": "list", "data": [{"index": 0, "embedding": [1.0, 0.0]}],
                          "usage": {"prompt_tokens": 4, "total_tokens": 4}}).encode()
        return 200, {"Content-Type": "application/json"}, out, {"deferred": ""}

    def status(self):
        return {"model": self.model.name, "up": False}


def _serve(tmp_path, *, sup, keys=None, embed_sched=None):
    eng = SlowEngine()
    settings = PX.Settings(deploy=make_deploy(tmp_path), engine=eng.srv.server_address, engine_key=KE,
                           keyring=PX.KeyRing.static(keys or {"work": KW, "gideon": KG, "isolation-probe": KP}),
                           usage_root=str(tmp_path / "usage"), embed=sup, embed_sched=embed_sched)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return eng, settings, srv


@pytest.fixture
def stack(tmp_path):
    sup = FakeSupervisor()
    eng, settings, srv = _serve(tmp_path, sup=sup)
    yield {"proxy": srv.server_address, "engine": eng, "sup": sup, "settings": settings, "root": str(tmp_path / "usage")}
    srv.shutdown()
    srv.server_close()
    eng.close()


def _post(addr, path, body, key, headers=None):
    conn = http.client.HTTPConnection(*addr, timeout=15)
    data = json.dumps(body).encode()
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
    h.update(headers or {})
    conn.request("POST", path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, raw


def _usage_rows(root, caller, want, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while True:
        files = [os.path.join(d, f) for d, _s, fs in os.walk(os.path.join(root, "usage", caller)) for f in fs]
        rows = []
        for f in files:
            with open(f, encoding="utf-8") as fh:
                rows += [json.loads(x) for x in fh if x.strip()]
        if len(rows) >= want or time.monotonic() > deadline:
            return rows
        time.sleep(0.02)


def test_embed_goes_to_the_supervisor_not_the_engine_and_is_billed_to_work(stack):
    st, raw = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "query"}, KW)
    assert st == 200 and json.loads(raw)["data"][0]["embedding"] == [1.0, 0.0]
    assert stack["engine"].seen == [], "embedding must not be forwarded to the generation engine"
    assert [c["priority"] for c in stack["sup"].calls] == ["query"]
    st, _ = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "document"}, KW,
                  {C.EMBED_PRIORITY_HEADER: "batch"})
    assert st == 200 and stack["sup"].calls[-1]["priority"] == "batch"
    rows = _usage_rows(stack["root"], "work", 2)
    # the proxy records usage after responding => the order of the two lines on disk is not fixed: match by content, not line order
    assert {r["path"] for r in rows} == {"/v1/embeddings"}
    assert sorted(r["model"] for r in rows) == ["embed:qwen3-embedding-0.6b:batch", "embed:qwen3-embedding-0.6b:query"]
    assert {r["prompt_tokens"] for r in rows} == {4}


def test_undeclared_callers_cannot_embed_and_supervisor_is_not_touched(stack):
    """Only callers with an `embed` rule in the deployment config may call (work + gideon); probe callers have none."""
    st, raw = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "document"}, KP)
    assert st == 403 and stack["sup"].calls == []
    assert "isolation-probe" in json.loads(raw)["error"]["message"]


def test_embed_only_takes_post(stack):
    conn = http.client.HTTPConnection(*stack["proxy"], timeout=10)
    conn.request("GET", "/v1/embeddings", headers={"Authorization": "Bearer " + KW})
    r = conn.getresponse()
    r.read()
    conn.close()
    assert r.status == 405 and stack["sup"].calls == []


def test_gideon_embeds_with_a_plain_openai_request(stack):
    """Gideon sends per the OpenAI spec (no input_type, arbitrary model, input as a string) -> 200, the worker receives its default
    (document); usage is recorded in Gideon's own file, with the queue outcome. Name the Break: Gideon still 403 / 400 for missing input_type /
    billed to the work side -> red."""
    st, raw = _post(stack["proxy"], "/v1/embeddings",
                    {"model": "text-embedding-3-small", "input": "notes from today's meeting", "user": "u1"}, KG)
    assert st == 200, raw
    j = json.loads(raw)
    assert j["object"] == "list" and j["data"][0]["embedding"] == [1.0, 0.0] and j["usage"]["prompt_tokens"] == 4
    assert stack["sup"].calls[-1]["body"] == {"input": ["notes from today's meeting"], "input_type": "document"}
    row = _usage_rows(stack["root"], "gideon", 1)[0]
    assert (row["caller"], row["path"], row["queue"], row["priority"]) == ("gideon", "/v1/embeddings", "admitted", "query")


def test_input_type_rules_per_caller(stack):
    """Gideon gets no query (the query instruction is written for engineering sessions and is wrong for it); the work side must specify it (⛔ no default). Neither touches the worker."""
    st, raw = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "query"}, KG)
    assert st == 400 and "Instruct" in json.loads(raw)["error"]["message"]
    st, raw = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"]}, KW)
    assert st == 400 and "input_type" in json.loads(raw)["error"]["message"]
    st, _ = _post(stack["proxy"], "/v1/embeddings", {"input": [[1, 2, 3]]}, KG)               # token arrays rejected
    assert st == 400
    st, _ = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "encoding_format": "int8"}, KG)
    assert st == 400
    assert stack["sup"].calls == []


def test_base64_encoding_is_little_endian_float32(stack):
    """The official OpenAI SDK asks for base64 by default. Expected value hand-written: [1.0, 0.0] as little-endian float32 = 00 00 80 3f 00 00 00 00."""
    st, raw = _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "encoding_format": "base64"}, KG)
    assert st == 200
    b64 = json.loads(raw)["data"][0]["embedding"]
    assert base64.b64decode(b64) == bytes.fromhex("0000803f00000000")


def test_supervisor_sees_generation_in_flight(stack):
    """While a generation request hangs on the engine, the bulk embedding supervisor sees in-flight = 1; after it finishes = 0."""
    t = threading.Thread(target=_post, args=(stack["proxy"], "/v1/chat/completions",
                                             {"messages": [{"role": "user", "content": "hi"}]}, KW), daemon=True)
    t.start()
    assert stack["engine"].entered.wait(5)
    _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "document"}, KW,
          {C.EMBED_PRIORITY_HEADER: "batch"})
    assert stack["sup"].calls[-1]["inflight"] == 1
    stack["engine"].release.set()
    t.join(10)
    _post(stack["proxy"], "/v1/embeddings", {"input": ["x"], "input_type": "document"}, KW,
          {C.EMBED_PRIORITY_HEADER: "batch"})
    assert stack["sup"].calls[-1]["inflight"] == 0


def test_embed_queue_is_fair_across_callers(tmp_path):
    """Fair queueing per caller. The worker is busy with one work-side batch and two more work-side batches are queued; a Gideon batch arrives later -> Gideon goes first when the slot frees (callers take turns
    within a priority), then the two work-side batches in arrival order. Name the Break: a single lock only / plain FIFO ignoring callers -> red."""
    gate = threading.Event()
    sup = FakeSupervisor(gate=gate)
    eng, settings, srv = _serve(tmp_path, sup=sup, keys={"work": KW, "gideon": KG})
    batch = {C.EMBED_PRIORITY_HEADER: "batch"}
    ths = []

    def go(key, tag):
        _post(srv.server_address, "/v1/embeddings", {"input": [tag], "input_type": "document"}, key, batch)

    def waiting():
        return sum(sum(v.values()) for v in settings.embed_sched.snapshot()["waiting"].values())
    try:
        for key, tag, n in ((KW, "w1", None), (KW, "w2", 1), (KW, "w3", 2), (KG, "g1", 3)):
            th = threading.Thread(target=go, args=(key, tag), daemon=True)
            th.start()
            ths.append(th)
            deadline = time.monotonic() + 5
            while not (sup.entered.is_set() if n is None else waiting() == n):
                assert time.monotonic() < deadline, tag
                time.sleep(0.005)
        gate.set()
        for th in ths:
            th.join(10)
        assert [c["body"]["input"][0] for c in sup.calls] == ["w1", "g1", "w2", "w3"]
    finally:
        gate.set()
        srv.shutdown()
        srv.server_close()
        eng.close()


def test_embed_over_cap_is_429_with_reason_queue_full(tmp_path):
    """Rejections from the embedding scheduler also carry a machine-readable reason. Name the Break: the embed path's busy_error_body doesn't pass reason -> red."""
    gate = threading.Event()
    sup = FakeSupervisor(gate=gate)
    esched = S.Scheduler(slots=1, caps={"work": 1, "gideon": 1}, max_wait_s=C.EMBED_QUEUE_WAIT_MAX_S,
                         retry_after_s=C.EMBED_RETRY_AFTER_S, retry_after_max_s=C.EMBED_RETRY_AFTER_MAX_S,
                         est_hold_s=C.EMBED_EST_HOLD_S, jitter=0.0, priorities=C.EMBED_SCHED_PRIORITIES)
    eng, _settings, srv = _serve(tmp_path, sup=sup, keys={"work": KW, "gideon": KG}, embed_sched=esched)
    try:
        th = threading.Thread(target=_post, args=(srv.server_address, "/v1/embeddings",
                                                  {"input": ["w1"], "input_type": "document"}, KW), daemon=True)
        th.start()
        assert sup.entered.wait(5)
        st, raw = _post(srv.server_address, "/v1/embeddings", {"input": ["w2"], "input_type": "document"}, KW)
        err = json.loads(raw)["error"]
        assert st == 429 and err["reason"] == "queue_full" and err["retry_after"] >= 1
        gate.set()
        th.join(10)
        assert [c["body"]["input"][0] for c in sup.calls] == ["w1"]
    finally:
        gate.set()
        srv.shutdown()
        srv.server_close()
        eng.close()


def test_healthz_reports_the_embed_supervisor(stack):
    conn = http.client.HTTPConnection(*stack["proxy"], timeout=10)
    conn.request("GET", "/healthz")
    j = json.loads(conn.getresponse().read())
    conn.close()
    assert j["embed"]["model"] == "qwen3-embedding-0.6b" and j["embed"]["queue"]["slots"] == 1


def test_proxy_without_embed_says_404(tmp_path):
    eng = SlowEngine()
    settings = PX.Settings(deploy=make_deploy(tmp_path), engine=eng.srv.server_address, engine_key=KE,
                           keyring=PX.KeyRing.static({"work": KW}), usage_root=str(tmp_path / "u"))
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        st, _ = _post(srv.server_address, "/v1/embeddings", {"input": ["x"], "input_type": "query"}, KW)
        assert st == 404 and eng.seen == []
    finally:
        srv.shutdown()
        srv.server_close()
        eng.close()


def test_openai_shaping_by_hand():
    gideon = D.EmbedRule(("document",), "document", 4)
    work = D.EmbedRule(("query", "document"), "", 8)
    body, enc, err = EG.openai_request(json.dumps({"input": "a", "dimensions": 256, "model": "x"}).encode(), gideon)
    assert err == "" and enc == "float" and json.loads(body) == {"input": ["a"], "input_type": "document", "dimensions": 256}
    body, enc, err = EG.openai_request(json.dumps({"input": ["a", "b"], "input_type": "query"}).encode(), work)
    assert err == "" and json.loads(body) == {"input": ["a", "b"], "input_type": "query"}
    assert "input_type" in EG.openai_request(json.dumps({"input": ["a"]}).encode(), work)[2]   # no default -> must be given
    assert EG.openai_request(b"not json", work)[2] and EG.openai_request(b"[]", gideon)[2]
    raw = json.dumps({"data": [{"index": 0, "embedding": [0.5]}]}).encode()
    assert EG.openai_response(raw, "float") == raw
    assert json.loads(EG.openai_response(raw, "base64"))["data"][0]["embedding"] == "AAAAPw=="   # 0.5 = 00 00 00 3f
    assert EG.openai_response(b"not json", "base64") == b"not json"


# ═══════════ supervisor launches a real child process ═══════════
FAKE_WORKER = textwrap.dedent('''
    import json, os, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port = int(sys.argv[1]); mode = sys.argv[2]
    key = os.environ.get(sys.argv[3], "")
    if mode == "die":
        sys.exit(3)
    if mode == "hang":
        import time; time.sleep(60)
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _ok(self): return bool(key) and self.headers.get("Authorization") == "Bearer " + key
        def _send(self, st, obj):
            b = json.dumps(obj).encode(); self.send_response(st)
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if not self._ok(): return self._send(401, {})
            self._send(200, {"ok": True, "pid": os.getpid(), "up_s": 1, "idle_s": 0})
        def do_POST(self):
            if not self._ok(): return self._send(401, {})
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self._send(200, {"data": [{"index": i, "embedding": [float(len(t))]} for i, t in enumerate(body["input"])],
                             "pid": os.getpid()})
    HTTPServer(("127.0.0.1", port), H).serve_forever()
''')


def _sup(tmp_path, mode="serve", mem=(60000, 60000), heavy=False, start_timeout_s=20):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER, encoding="utf-8")
    port = free_port()
    return EG.Supervisor(key=KE, deploy=make_deploy(tmp_path), port=port,
                         argv=[sys.executable, "-I", str(script), str(port), mode, C.EMBED_WORKER_KEY_ENV],
                         probes={"mem": lambda: mem, "heavy": lambda: heavy}, start_timeout_s=start_timeout_s)


def _reap(sup):
    if sup.proc is not None and sup.proc.poll() is None:
        sup.proc.kill()
        sup.proc.wait(5)


def test_supervisor_without_an_embed_model_refuses(tmp_path):
    no_embed = make_deploy(tmp_path)
    no_embed = D.parse({**json.load(open(no_embed.path, encoding="utf-8")), "embed_model": ""}, home=str(tmp_path))
    with pytest.raises(ValueError):
        EG.Supervisor(key=KE, deploy=no_embed)


def test_supervisor_spawns_forwards_and_reuses_the_worker(tmp_path):
    """Name the Break: key not passed to the worker via env (worker answers 401, never becomes ready) / relaunched for every request -> red."""
    sup = _sup(tmp_path)
    try:
        st, _h, raw, meta = sup.handle(json.dumps({"input": ["ab", "abcd"]}).encode(), priority="query",
                                       engine_inflight=0)
        assert st == 200 and meta["spawned"] is True
        got = json.loads(raw)
        assert [d["embedding"] for d in got["data"]] == [[2.0], [4.0]]
        pid = got["pid"]
        st, _h, raw, meta = sup.handle(json.dumps({"input": ["x"]}).encode(), priority="batch", engine_inflight=0)
        assert st == 200 and meta["spawned"] is False and json.loads(raw)["pid"] == pid, "the second request must reuse the same worker"
        assert sup.spawns == 1
        status = sup.status()
        assert status["running"] is True and status["last_seen"]["pid"] == pid
    finally:
        _reap(sup)


def test_status_for_healthz_never_calls_the_worker(tmp_path):
    """`/healthz` already queries the generation engine (≤ 5s); chaining the worker too would make the health check's probe time out first."""
    sup = _sup(tmp_path)
    sup.worker_health = lambda: pytest.fail("status() must not query the worker live")
    st = sup.status()
    assert st["running"] is False and st["spawns"] == 0 and "last_seen" not in st


def test_worker_that_dies_on_start_is_503_with_the_reason_and_not_respawned_at_once(tmp_path):
    sup = _sup(tmp_path, mode="die")
    st, h, raw, meta = sup.handle(b'{"input": ["x"]}', priority="query", engine_inflight=0)
    assert st == 503 and "exited right after starting" in json.loads(raw)["error"]["message"] and h.get("Retry-After")
    assert "rc 3" in sup.last_error and sup.spawns == 1
    st, h, raw, meta = sup.handle(b'{"input": ["x"]}', priority="query", engine_inflight=0)
    assert st == 503 and sup.spawns == 1, "no relaunch during backoff (every query would wait out another failed load)"
    assert "failed to start" in json.loads(raw)["error"]["message"] and int(h["Retry-After"]) > 0
    sup.failed_at -= C.EMBED_RESPAWN_BACKOFF_S + 1          # backoff elapsed
    sup.handle(b'{"input": ["x"]}', priority="query", engine_inflight=0)
    assert sup.spawns == 2


def test_worker_that_never_gets_ready_is_killed_not_left_holding_the_port(tmp_path):
    sup = _sup(tmp_path, mode="hang", start_timeout_s=1.0)
    try:
        st, h, raw, meta = sup.handle(b'{"input": ["x"]}', priority="query", engine_inflight=0)
        assert st == 503 and "not ready within" in json.loads(raw)["error"]["message"] and "(reaped)" in json.loads(raw)["error"]["message"]
        assert sup.proc.poll() is not None, "a worker that never became ready must be reaped"
    finally:
        _reap(sup)


def test_missing_embed_venv_is_503_with_where_to_install(tmp_path):
    sup = EG.Supervisor(key=KE, deploy=make_deploy(tmp_path), port=free_port(),
                        probes={"mem": lambda: (60000, 60000), "heavy": lambda: False})
    st, _h, raw, _meta = sup.handle(b'{"input": ["x"]}', priority="query", engine_inflight=0)
    assert st == 503 and os.path.join(str(tmp_path), "venvs", "embed", "bin", "python") in json.loads(raw)["error"]["message"]


def test_deferred_batch_never_spawns(tmp_path):
    sup = _sup(tmp_path, heavy=True)
    st, h, raw, meta = sup.handle(b'{"input": ["x"]}', priority="batch", engine_inflight=0)
    assert st == 429 and h["Retry-After"] == "60" and sup.spawns == 0
    assert "heavy-work lock" in meta["deferred"]


# ═══════════ worker request validation / auth (no torch: a fake encoder) ═══════════
def test_check_request_requires_explicit_input_type_and_mrl_for_truncation():
    q = M.embed_model("qwen3-embedding-0.6b")
    b = M.embed_model("bge-m3")
    assert W.check_request({"input": ["a"]}, q)[3].startswith("input_type")
    texts, it, dim, err = W.check_request({"input": "a", "input_type": "query", "dimensions": 512}, q)
    assert (texts, it, dim, err) == (["a"], "query", 512, "")
    assert W.check_request({"input": ["a"], "input_type": "document"}, q)[2] == 1024     # not given = native dims
    assert "MRL" in W.check_request({"input": ["a"], "input_type": "query", "dimensions": 512}, b)[3]
    assert W.check_request({"input": ["a"] * 33, "input_type": "query"}, q)[3]           # cap 32 items
    assert W.check_request({"input": ["a" * 16001], "input_type": "query"}, q)[3]         # cap 16000 chars
    assert W.check_request({"input": [], "input_type": "query"}, q)[3]
    assert W.check_request({"input": ["a"], "input_type": "query", "dimensions": 2048}, q)[3]


class StubEncoder:
    def __init__(self):
        self.model = M.embed_model("qwen3-embedding-0.6b")
        self.load_s = 0.0
        self.calls = []

    def encode(self, texts, *, input_type, dim=0):
        self.calls.append((list(texts), input_type, dim))
        return [[1.0] + [0.0] * (dim - 1) for _ in texts], {"tokens": 3, "truncated": 1}

    def mps_mb(self):
        return None


def test_worker_handler_auth_and_shape():
    enc = StubEncoder()
    st = W._State(enc, "K", 600)
    srv = W._Server(("127.0.0.1", 0), W.make_handler(st))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        addr = srv.server_address
        assert _post(addr, "/v1/embeddings", {"input": ["x"], "input_type": "query"}, "wrong")[0] == 401
        code, raw = _post(addr, "/v1/embeddings", {"input": ["x", "y"], "input_type": "document", "dimensions": 8}, "K")
        got = json.loads(raw)
        assert code == 200 and [d["index"] for d in got["data"]] == [0, 1] and len(got["data"][0]["embedding"]) == 8
        assert got["x_embed"]["truncated"] == 1 and got["usage"]["prompt_tokens"] == 3
        assert enc.calls == [(["x", "y"], "document", 8)]
        assert _post(addr, "/v1/embeddings", {"input": ["x"]}, "K")[0] == 400        # input_type missing
    finally:
        srv.shutdown()
        srv.server_close()


# ═══════════ heavy-work lock: yield only to heavy work worth protecting ═══════════
@pytest.mark.parametrize("holder, want", [
    (None, None),                                                                     # card unreadable
    ({"pid": 41, "host": "other", "why": "harness-prepush:x"}, None),                 # card from another machine
    ({"pid": 42, "host": "me", "why": "harness-prepush:x"}, None),                    # pid gone (stale card)
    ({"pid": "x", "host": "me", "why": "harness-prepush:x"}, None),
    ({"pid": 41, "host": "me", "why": "harness-prepush:x"}, False),
    ({"pid": 41, "host": "me", "why": "harness-pytest"}, False),
    ({"pid": 41, "host": "me", "why": "harness-prepushX:foo"}, True),                 # the prefix must match as a whole
    ({"pid": 41, "host": "me", "why": "safe-push:example"}, True),
    ({"pid": 41, "host": "me", "why": ""}, True),                                     # unrecognized = protect it
])
def test_holder_yields_cases(holder, want):
    """Break: unknown (card unreadable / another machine / stale card) treated as "don't yield" and admitted -- the direction must be "counted as busy"; prefix matched sloppily with startswith."""
    assert EG.holder_yields(holder, host="me", alive=lambda p: p == 41,
                            harness_prefixes=("harness-prepush", "harness-pytest")) is want


@pytest.mark.parametrize("why, want", [("harness-prepush:agent-dev-harness", False), ("harness-pytest", False),
                                       ("pod-deps:p3", True)])
def test_heavy_busy_reads_the_holder_card_from_the_deploy_config(tmp_path, why, want):
    """Real flock + real card file, judged via the three deployment-config cells. Break: card not read (yield whenever locked) / config prefixes ignored / wrong card path."""
    import fcntl
    import json as _json
    import socket as _socket
    lock, card = tmp_path / "heavy.lock", tmp_path / "heavy.lock.holder.json"
    d = make_deploy(tmp_path, heavy_lock_path=str(lock), heavy_lock_holder_card=str(card),
                    heavy_lock_no_yield_why_prefixes=["harness-prepush", "harness-pytest"])
    with open(lock, "w") as fh:
        assert EG.heavy_busy(d) is False, "lock file exists, nobody holds it = not busy"
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            assert EG.heavy_busy(d) is None, "lock held but no card = unknown (counted as busy)"
            card.write_text(_json.dumps({"pid": os.getpid(), "host": _socket.gethostname(), "why": why}))
            assert EG.heavy_busy(d) is want
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert EG.heavy_busy(d) is False, "card still there, lock not held = not busy (stale card)"


def test_heavy_busy_without_a_holder_card_yields_to_any_holder(tmp_path):
    """No card configured = yield to whoever holds it. Break: treating no card as "unknown" or "don't yield"."""
    import fcntl
    lock = tmp_path / "heavy.lock"
    d = make_deploy(tmp_path, heavy_lock_path=str(lock))
    with open(lock, "w") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            assert EG.heavy_busy(d) is True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
