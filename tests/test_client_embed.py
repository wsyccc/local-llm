# -*- coding: utf-8 -*-
"""`local_llm.client.embed` (`Client.embed`) -- ported from the dev harness's `tests/test_localllm_embed.py`, run against a fake proxy on loopback
(it answers `/healthz`, `/v1/capabilities`, and scripted `POST /v1/embeddings`; `FakeEngine(caps=…)` in `tests/llmstack.py`).

Covers: outside the allowlist (403 healthz) -> immediately forbidden, **no key fetched**; unreachable host -> not_allowlisted, not a single packet sent; batch gated (429)
-> no wait, retry_after handed back; query hits 503 -> backs off per Retry-After within budget; 401 -> one key refetch; wrong count / index -> bad_response;
kill switch -> no request; server without embedding -> incompatible_server. The last one goes through the **real proxy** (with a stand-in supervisor, no worker started).
"""
from __future__ import annotations

import contextlib
import json
import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402
from local_llm.client import embed as E  # noqa: E402
from local_llm.client import reach as R  # noqa: E402

NOBODY = "http://127.0.0.1:%d/v1" % LS.closed_port()


def _ok(n, dim=3):
    return ("json", 200, {"model": "qwen3-embedding-0.6b",
                          "data": [{"index": i, "embedding": [0.1 * (i + 1)] * dim} for i in reversed(range(n))],
                          "usage": {"prompt_tokens": 9}, "x_embed": {"truncated": 0}}, {})


@pytest.fixture
def fake(tmp_path):
    made = []

    def make(*script, healthz=200, healthz_delay=0.0, embed="keep"):
        caps = LS.caps_dict(tmp_path)
        if embed is None:
            caps["embed"] = None
        e = LS.FakeEngine(script or [("json", 500, {}, {})], caps=caps, healthz=healthz, healthz_delay=healthz_delay)
        made.append(e)
        return e
    yield make
    for e in made:
        e.close()


def _run(base_url, kit=None, **kw):
    kit = kit or LS.Kit(keys=("K1", "K2"))
    over = {k: kw.pop(k) for k in ("route", "opener", "off_env", "env") if k in kw}
    c = kit.client(base_url, **over)
    kw.setdefault("budget_s", 20)
    r = c.embed(kw.pop("texts", ["a", "b"]), input_type=kw.pop("input_type", "query"),
                priority=kw.pop("priority", "query"), **kw)
    return r, kit


def test_ok_reorders_by_index_and_sends_priority_and_input_type(fake):
    """Goes red if: results not reordered by index / tier header name not read from server capabilities / input_type not in the body / key not sent."""
    p = fake(_ok(2))
    r, kit = _run(p.base_url, priority="batch", input_type="document")
    assert r.ok and r.dim == 3 and r.tokens == 9 and r.truncated == 0 and r.model == "qwen3-embedding-0.6b"
    assert r.vectors[0][0] == pytest.approx(0.1) and r.vectors[1][0] == pytest.approx(0.2)   # reordered by index
    post = p.seen[0]
    assert post["path"] == "/v1/embeddings" and post["headers"]["x-embed-priority"] == "batch"
    assert post["headers"]["authorization"] == "Bearer K1" and kit.key_calls == [False]
    assert post["body"] == {"model": "local_llm/embed", "input": ["a", "b"], "input_type": "document",
                            "encoding_format": "float"}


def test_dimensions_are_passed_through_when_given(fake):
    p = fake(_ok(1, dim=2))
    r, _ = _run(p.base_url, texts=["a"], dimensions=256)
    assert r.ok and p.seen[0]["body"]["dimensions"] == 256


def test_not_whitelisted_is_forbidden_without_fetching_a_key(fake):
    p = fake(_ok(2), healthz=403)
    r, kit = _run(p.base_url)
    assert not r.ok and r.failure == CL.FAIL_FORBIDDEN and kit.key_calls == [] and p.seen == []
    assert r.advice == CL.ADVICE_FALLBACK


def test_blocked_machine_is_not_allowlisted_before_any_probe_or_key(fake):
    """Goes red if: the route check in `embed` is removed -> probes healthz as usual (fake proxy answers 200), fetches the key, POSTs -> gets vectors."""
    p = fake(_ok(2))
    r, kit = _run(p.base_url, route=lambda: R.plan("nas", {}, direct=("server",), forward={}))
    assert not r.ok and r.failure == "not_allowlisted" and kit.key_calls == [] and p.seen == [] and p.gets == []
    assert r.advice == CL.ADVICE_FALLBACK and "nas" in r.detail


def test_forward_route_embeds_through_the_forward_and_closes_it(fake):
    """Forwarded port = the fake proxy's port (fake forward); the caller's configured address has no listener -- connecting to it goes red. Goes red if: the forward path still connects to the original address / is not closed after use."""
    p = fake(_ok(2))
    events = []

    @contextlib.contextmanager
    def op(alias, *, target):
        events.append("open " + alias)
        try:
            yield p.port
        finally:
            events.append("close " + alias)
    r, _ = _run(NOBODY, opener=op,
                route=lambda: R.Route(R.KIND_FORWARD, machine="mac", via="server", ssh_alias="server-remote"))
    assert r.ok and r.dim == 3 and len(p.seen) == 1
    assert events == ["open server-remote", "close server-remote"]


def test_batch_deferred_is_handed_back_immediately_with_retry_after(fake):
    p = fake(("json", 429, {"error": {"message": "27B is generating"}}, {"Retry-After": "60"}), _ok(2))
    r, kit = _run(p.base_url, priority="batch", budget_s=120)    # budget allows waiting 60s: not waiting is because it is batch, not for lack of budget
    assert not r.ok and r.failure == CL.FAIL_BUSY and r.retry_after_s == 60 and kit.slept == [] and len(p.seen) == 1
    assert "27B" in r.detail and r.advice == CL.ADVICE_DEFER


def test_query_retries_503_within_budget_then_succeeds(fake):
    p = fake(("json", 503, {"error": {"message": "loading"}}, {"Retry-After": "2"}), _ok(2))
    r, kit = _run(p.base_url, priority="query")
    assert r.ok and kit.slept == [2.0] and len(p.seen) == 2
    assert [a["failure"] for a in r.attempts] == ["unavailable", "ok"]


def test_401_refetches_the_key_once(fake):
    p = fake(("json", 401, {"error": {"message": "bad key"}}, {}), _ok(2))
    r, kit = _run(p.base_url)
    assert r.ok and kit.key_calls == [False, True] and p.seen[1]["headers"]["authorization"] == "Bearer K2"


def test_401_twice_is_auth_and_the_key_is_not_echoed(fake):
    """The server echoes the received key into the error message (each echo is the key sent that time) -> the returned detail ⛔ must not contain the key."""
    p = fake(("json", 401, {"error": {"message": "bad key K1"}}, {}), ("json", 401, {"error": {"message": "bad key K2"}}, {}))
    r, kit = _run(p.base_url)
    assert not r.ok and r.failure == CL.FAIL_AUTH and kit.key_calls == [False, True] and len(p.seen) == 2
    assert "K1" not in r.detail and "K2" not in r.detail


def test_wrong_count_is_bad_response(fake):
    p = fake(_ok(1))
    r, _ = _run(p.base_url, texts=["a", "b"])
    assert not r.ok and r.failure == CL.FAIL_BAD_RESPONSE


def test_parse_response_rejects_holes_and_ragged_vectors():
    with pytest.raises(ValueError):
        E.parse_response({"data": [{"index": 0, "embedding": [1.0]}, {"index": 0, "embedding": [1.0]}]}, 2)
    with pytest.raises(ValueError):
        E.parse_response({"data": [{"index": 0, "embedding": [1.0]}, {"index": 1, "embedding": [1.0, 2.0]}]}, 2)
    assert E.parse_response({"data": [{"index": 0, "embedding": [1.0]}], "model": "m"}, 1) == ([[1.0]], "m", 1, None, None)


def test_off_switch_sends_nothing(fake):
    p = fake(_ok(2))
    r, kit = _run(p.base_url, texts=["a"], off_env="LOCAL_LLM_OFF", env={"LOCAL_LLM_OFF": "1"}, budget_s=5)
    assert not r.ok and r.failure == CL.FAIL_DISABLED and p.seen == [] and p.gets == [] and kit.key_calls == []


def test_slow_healthz_is_a_live_proxy_not_unreachable(fake, monkeypatch):
    """Before answering /healthz the proxy asks the generation engine; when the engine is busy it answers slowly, but embedding does not use that engine.
    Goes red if: connected but slow is judged unreachable -> semantic search falls back to keywords entirely."""
    monkeypatch.setattr(E, "HEALTH_TIMEOUT_S", 0.3)
    p = fake(_ok(1), healthz=503, healthz_delay=2.0)
    r, _ = _run(p.base_url, texts=["a"])
    assert r.ok and len(p.seen) == 1, (r.failure, r.detail)


def test_unreachable_proxy_is_unreachable_not_an_exception():
    r, kit = _run(NOBODY, texts=["a"], budget_s=5)
    assert not r.ok and r.failure == CL.FAIL_UNREACHABLE and kit.key_calls == [] and r.advice == CL.ADVICE_DEFER


def test_server_without_embedding_is_incompatible_and_takes_no_key(fake):
    p = fake(_ok(1), embed=None)
    r, kit = _run(p.base_url, texts=["a"])
    assert not r.ok and r.failure == CL.FAIL_INCOMPATIBLE and kit.key_calls == [] and p.seen == []


def test_bad_arguments_are_programming_errors():
    c = LS.Kit().client(NOBODY)
    for kw in (dict(texts=[]), dict(texts=["a"], priority="urgent"), dict(texts=["a"], priority=""),
               dict(texts=[1]), dict(texts=["a"], budget_s=0)):
        args = dict(input_type="query", priority="query", budget_s=1)
        args.update(kw)
        texts = args.pop("texts")
        with pytest.raises(ValueError):
            c.embed(texts, **args)
    with pytest.raises(ValueError):
        E.build_body(["a"], input_type="", dimensions=None)


class _FakeSupervisor:
    """Stand-in embedding supervisor for the real proxy (no worker started): returns one vector per input and records the tier the proxy passed it."""

    class model:  # noqa: N801
        name = "qwen3-embedding-0.6b"

    def __init__(self):
        self.priorities = []

    def status(self):
        return {"model": self.model.name, "running": True}

    def handle(self, body, *, priority, engine_inflight):
        self.priorities.append(priority)
        n = len(json.loads(body)["input"])
        raw = json.dumps({"data": [{"index": i, "embedding": [0.6, 0.8]} for i in range(n)], "model": self.model.name,
                          "usage": {"prompt_tokens": 2 * n}}).encode()
        return 200, {"Content-Type": "application/json"}, raw, {}


def test_embed_end_to_end_through_the_real_proxy(tmp_path):
    """Real proxy (allowlist / key / embedding scheduling / OpenAI-shaped I/O) -> stand-in supervisor. Goes red if: the client's tier header name, path, or body shape
    does not match what the real proxy accepts. (During the port this caught a server-side defect: the proxy passed the caller name as an EmbedRule to `embedgate.openai_request`,
    the proxy dropped the connection and the client got unreachable -- since fixed on the serve side.)"""
    e = LS.FakeEngine([LS.ok_json()])
    s = LS.Stack(tmp_path, e)
    sup = _FakeSupervisor()
    s.settings.embed = sup
    try:
        r, _kit = _run(s.base_url, kit=LS.Kit(), texts=["a", "b"], budget_s=5)
        assert r.ok, (r.failure, r.detail)
        assert r.vectors == [[0.6, 0.8], [0.6, 0.8]] and r.dim == 2 and sup.priorities == ["query"]
    finally:
        s.close()
        e.close()
