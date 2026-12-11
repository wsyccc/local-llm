# -*- coding: utf-8 -*-
"""The interface contract set by the second caller (Gideon) -- one test per requirement, named after it (requirement 7, "a changelog per release", is not a test concern).

Everything that can be end-to-end is end-to-end: a real proxy (`local_llm.serve.proxy`) in front of a fake engine on loopback (`tests/llmstack.py`); to prove "read from
server capabilities, never hard-coded", the client talks directly to a fake proxy with **renamed fields / effort names**. Expected values are always hand-written.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import threading
import tomllib

_T = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_T)
_SRC = os.path.join(_REPO, "src")
for _p in (_SRC, _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.agent import toolloop as TL  # noqa: E402
from local_llm.agent.pi import config as PC  # noqa: E402
from local_llm.agent.pi import runner as PR  # noqa: E402
from local_llm.client import Client, KeyFile  # noqa: E402
from local_llm.client import capabilities as CAPS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402

MSGS = LS.MSGS
BUSY = ("json", 503, {"error": {"message": "loading"}}, {"Retry-After": "1"})


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(*script, **kw):
        e = LS.FakeEngine(script)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e, **kw)
        made.append((s, e))
        return s, e
    yield make
    for s, e in made:
        s.close()
        e.close()


# ── Requirement 1 ──────────────────────────────────────────────────────────────────────
#: The modules Gideon imports (the server `serve/` runs in the host's own venv and is not part of this contract).
CLIENT_SIDE = ("client", "agent", "_internal")


def _imports(path):
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            yield n.module


def test_req1_runtime_is_stdlib_only_on_python_3_12_plus():
    """Changes that turn it red: importing a third-party package in the client / agent (including lazy imports inside functions) / a runtime dependency in pyproject / allowing Python below 3.12."""
    with open(os.path.join(_REPO, "pyproject.toml"), "rb") as fh:
        proj = tomllib.load(fh)["project"]
    assert proj["dependencies"] == [] and proj["requires-python"] == ">=3.12"
    assert sys.version_info >= (3, 12)
    bad = []
    files = [os.path.join(_SRC, "local_llm", "__init__.py")]
    for sub in CLIENT_SIDE:
        for dp, _dn, fn in os.walk(os.path.join(_SRC, "local_llm", sub)):
            files += [os.path.join(dp, f) for f in fn if f.endswith(".py")]
    assert len(files) > 10
    for f in files:
        for mod in _imports(f):
            top = mod.split(".")[0]
            if top not in sys.stdlib_module_names and top != "local_llm":
                bad.append((os.path.relpath(f, _SRC), mod))
    assert bad == []
    # importable without site-packages (-S) and in isolated mode (-I) = the runtime really needs only the standard library
    code = ("import sys; sys.path.insert(0, %r)\n"
            "import local_llm.client, local_llm.client.embed, local_llm.agent.toolloop\n"
            "import local_llm.agent.pi.relay, local_llm.agent.pi.runner, local_llm.agent.pi.install, local_llm.agent.pi.config\n"
            "import local_llm.agent.pi.loop, local_llm.agent.pi.guard\n"
            "print('ok')" % _SRC)
    p = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and p.stdout.strip() == "ok", p.stderr


# ── Requirement 2 ──────────────────────────────────────────────────────────────────────
def test_req2_keys_come_from_the_caller_and_a_401_refetches_exactly_once(stack, tmp_path, monkeypatch):
    """Only two ways to supply a key: a callback `fn(force)` / a 0600 file; the library never looks elsewhere (not even a correct key in env); 401 -> exactly one forced refetch.
    Changes that turn it red: no refetch on 401 / refetch without force / more than one refetch / using a file with loose permissions / falling back to env when the callback fails."""
    s, e = stack(LS.ok_json("ok"))
    rotated = LS.Kit(keys=("stale-key", LS.WORK_KEY, "never-asked"))
    assert rotated.client(s.base_url).chat(MSGS, purpose="g.key", max_tokens=10, budget_s=30, priority="interactive").ok
    assert rotated.key_calls == [False, True]
    dead = LS.Kit(keys=("stale-1", "stale-2", "stale-3", "stale-4"))
    r = dead.client(s.base_url).chat(MSGS, purpose="g.key", max_tokens=10, budget_s=60, priority="interactive")
    assert r.failure == "auth" and dead.key_calls == [False, True] and len(r.attempts) == 2
    good = tmp_path / "ok.key"
    good.write_text(LS.WORK_KEY + "\n", encoding="utf-8")
    good.chmod(0o600)
    assert Client(base_url=s.base_url, key=KeyFile(str(good)), caller="work").chat(
        MSGS, purpose="g.key", max_tokens=10, budget_s=30, priority="interactive").ok
    loose = tmp_path / "loose.key"
    loose.write_text(LS.WORK_KEY + "\n", encoding="utf-8")
    loose.chmod(0o644)
    n = len(e.seen)
    r = Client(base_url=s.base_url, key=KeyFile(str(loose)), caller="work").chat(
        MSGS, purpose="g.key", max_tokens=10, budget_s=30, priority="interactive")
    assert r.failure == "no_key" and len(e.seen) == n
    for k in ("OPENAI_API_KEY", "LOCAL_LLM_KEY", "LOCAL_LLM_API_KEY", "API_KEY"):
        monkeypatch.setenv(k, LS.WORK_KEY)

    def nothing(force=False):
        raise RuntimeError("no key on the caller side")
    r = Client(base_url=s.base_url, key=nothing, caller="work").chat(MSGS, purpose="g.key", max_tokens=10, budget_s=30,
                                                                     priority="interactive")
    assert r.failure == "no_key" and len(e.seen) == n


# ── Requirement 3 ──────────────────────────────────────────────────────────────────────
def test_req3_function_tools_run_in_process_without_pi_and_multistep_work_goes_through_pi(stack, monkeypatch):
    """Python function tools = the library's tool loop, running synchronously in the caller's process and thread, never spawning a subprocess (no Pi);
    multi-step read/write / running commands = Pi: `tools=None` means unrestricted tools (Pi's own read / bash / edit / write), the model via the local relay (config holds only the token's env name)."""
    tcs = [{"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a": 2, "b": 3}'}}]
    s, e = stack(LS.ok_json("", finish="tool_calls", tool_calls=tcs), LS.ok_json("2 + 3 = 5"))
    where = []

    def add(a: int, b: int) -> str:
        where.append(threading.get_ident())
        return str(a + b)

    def no_subprocess(*a, **k):
        raise AssertionError("the function tool loop spawned a subprocess")
    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    out = TL.run(LS.Kit().client(s.base_url), [{"role": "user", "content": "2+3"}],
                 [TL.Tool("add", "addition", {"type": "object", "properties": {"a": {"type": "integer"},
                                                                          "b": {"type": "integer"}}}, add)],
                 purpose="g.tools", max_tokens=50, budget_s=30, priority="interactive", max_steps=3)
    assert out.result.text == "2 + 3 = 5" and out.stop_reason == "complete"
    assert where == [threading.get_ident()]
    assert {"role": "tool", "tool_call_id": "c1", "content": "5"} in e.seen[1]["body"]["messages"]
    argv = PR.argv(node="/n", cli="/c.js", model_id="m", thinking="off", prompt="edit this file and run the tests")
    assert "--tools" not in argv
    caps = CAPS.parse(LS.caps_dict(s.tmp))
    prov = PC.config_files(relay_base_url="http://127.0.0.1:1/v1", token_env="PI_RELAY_TOKEN",
                           caps=caps)["models.json"]["providers"][PC.PROVIDER]
    assert prov["baseUrl"].startswith("http://127.0.0.1:") and prov["apiKey"] == "$PI_RELAY_TOKEN"


# ── Requirement 4 ──────────────────────────────────────────────────────────────────────
def test_req4_priority_on_every_call_and_thinking_levels_from_the_server(stack, tmp_path):
    """Priority has no default and only the server's `priorities` are accepted; thinking `None` = off, otherwise only the server's `thinking.efforts`; field / header names come from capabilities.
    Proof: a fake proxy with **renamed** everything (priorities now / later, header X-Test-Prio, switch think, effort field depth, efforts deep / deeper).
    Changes that turn it red: a default priority / hard-coded interactive/background / hard-coded enable_thinking, reasoning_effort, low/medium/xhigh."""
    caps = LS.caps_dict(tmp_path)
    caps.update(priorities=["now", "later"], priority_header="X-Test-Prio", queue_budget_header="X-Test-Queue",
                queue_wait_max_s={"now": 5.0, "later": 5.0})
    caps["model"]["thinking"].update(switch_field="think", effort_field="depth", efforts=["deep", "deeper"])
    odd = LS.FakeEngine([LS.ok_json()], caps=caps)
    try:
        c = LS.Kit().client(odd.base_url)
        assert c.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30, priority="now", thinking="deeper").ok
        assert c.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30, priority="later").ok
        on, off = odd.seen[0], odd.seen[1]
        assert on["headers"]["x-test-prio"] == "now" and "x-test-queue" in on["headers"]
        assert (on["body"]["think"], on["body"]["depth"]) == (True, "deeper")
        assert off["body"]["think"] is False and "depth" not in off["body"]
        assert not {"enable_thinking", "reasoning_effort"} & (set(on["body"]) | set(off["body"]))
        for bad in (dict(priority="interactive"), dict(priority="now", thinking="medium"), dict(priority=None),
                    dict(priority="")):
            with pytest.raises(ValueError):
                c.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30, **bad)
        with pytest.raises(TypeError):
            c.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30)       # noqa -- the signature has no default
        assert len(odd.seen) == 2
    finally:
        odd.close()
    s, e = stack(LS.ok_json())                                     # real proxy: the model profile offers low / medium / xhigh
    real = LS.Kit().client(s.base_url)
    assert real.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30, priority="background", thinking="xhigh").ok
    assert (e.seen[0]["body"]["enable_thinking"], e.seen[0]["body"]["reasoning_effort"]) == (True, "xhigh")
    with pytest.raises(ValueError):
        real.chat(MSGS, purpose="g.p", max_tokens=10, budget_s=30, priority="background", thinking="high")
    assert len(e.seen) == 1


# ── Requirement 5 ──────────────────────────────────────────────────────────────────────
def test_req5_retries_reseed_unless_pinned_and_thinking_is_sent_the_way_the_engine_reads_it(stack):
    """Identical requests without a seed give identical output => without a pinned seed every attempt draws a fresh one (`Result.seed` = the last one sent); a pinned seed is used every time;
    `run` correction rounds change it too. Thinking off: the request carries no effort field; on: top-level `enable_thinking: true` + `reasoning_effort`;
    never send `chat_template_kwargs` (the server says the engine ignores it).
    Changes that turn it red: seed drawn only once before the first attempt / changed despite pinning / reused in a correction round / effort sent when off / thinking put in chat_template_kwargs."""
    seeds = iter([11, 22, 33, 44, 55])
    s, e = stack(BUSY, BUSY, LS.ok_json("ok on the third try"))
    r = LS.Kit().client(s.base_url, rand_seed=lambda: next(seeds)).chat(MSGS, purpose="g.seed", max_tokens=10,
                                                                         budget_s=60, priority="interactive")
    assert r.ok and [x["seed"] for x in e.bodies()] == [11, 22, 33] and r.seed == 33
    s2, e2 = stack(BUSY, BUSY, LS.ok_json("ok on the third try"))
    r2 = LS.Kit().client(s2.base_url).chat(MSGS, purpose="g.seed", max_tokens=10, budget_s=60, priority="interactive",
                                           seed=7)
    assert r2.ok and [x["seed"] for x in e2.bodies()] == [7, 7, 7] and r2.seed == 7
    s3, e3 = stack(BUSY, LS.ok_json("ok"))
    r3 = LS.Kit().client(s3.base_url).chat(MSGS, purpose="g.seed", max_tokens=10, budget_s=60, priority="interactive")
    got = [x["seed"] for x in e3.bodies()]
    assert r3.ok and got[0] != got[1] and all(1 <= g <= 2 ** 31 - 1 for g in got) and r3.seed == got[1]
    seeds2 = iter([5, 6])
    s4, e4 = stack(LS.ok_json("draft 1"), LS.ok_json("draft 2"))
    r4 = LS.Kit().client(s4.base_url, rand_seed=lambda: next(seeds2)).run(
        MSGS, validate=lambda t: [] if t == "draft 2" else ["wrong"], purpose="g.seed", max_tokens=10, budget_s=60,
        priority="interactive")
    assert r4.ok and r4.corrected == 1 and [x["seed"] for x in e4.bodies()] == [5, 6] and r4.seed == 6
    s5, e5 = stack(LS.ok_json("draft 1"), LS.ok_json("draft 2"))
    LS.Kit().client(s5.base_url).run(MSGS, validate=lambda t: [] if t == "draft 2" else ["wrong"], purpose="g.seed",
                                     max_tokens=10, budget_s=60, priority="interactive", seed=9)
    assert [x["seed"] for x in e5.bodies()] == [9, 9]
    s6, e6 = stack(LS.ok_json())
    c = LS.Kit().client(s6.base_url)
    c.chat(MSGS, purpose="g.think", max_tokens=10, budget_s=30, priority="interactive")
    c.chat(MSGS, purpose="g.think", max_tokens=10, budget_s=30, priority="interactive", thinking="low")
    off, on = e6.bodies()
    assert off["enable_thinking"] is False and "reasoning_effort" not in off
    assert on["enable_thinking"] is True and on["reasoning_effort"] == "low"
    assert "chat_template_kwargs" not in off and "chat_template_kwargs" not in on
    with pytest.raises(ValueError):
        c.chat(MSGS, purpose="g.think", max_tokens=10, budget_s=30, priority="interactive",
               extra={"chat_template_kwargs": {"enable_thinking": True}})
    assert len(e6.seen) == 2


# ── Requirement 6 ──────────────────────────────────────────────────────────────────────
def _hold_then(stack, first, second, **stack_kw):
    """Hold the `first` stream on the engine, then send `second` -> `(first result, second result)`. `first` / `second` = `(Kit, caller, chat kwargs)`."""
    rel = threading.Event()
    s, e = stack(("hold", LS.sse({"choices": [{"delta": {"content": "held"}}]}, done=False), rel), LS.ok_json("late arrival"),
                 **stack_kw)
    out = {}
    (k1, c1, kw1), (k2, c2, kw2) = first, second
    th = threading.Thread(target=lambda: out.update(
        r=k1.client(s.base_url, caller=c1).chat(MSGS, purpose="g.hold", max_tokens=10, **kw1)))
    th.start()
    try:
        assert e.got(1)
        r2 = k2.client(s.base_url, caller=c2).chat(MSGS, purpose="g.second", max_tokens=10, **kw2)
        if "on_delta" in kw1:                                      # preemption: once the second is in, the first finishes on its own
            th.join(30)
    finally:
        rel.set()
        th.join(30)
    return out["r"], r2


def test_req6_every_call_returns_a_structured_result_with_a_stop_reason(stack):
    """Produce each of the eight stop reasons once (through the real proxy): complete / truncated / timeout / preempted / queue_full / unavailable / rejected / error.
    Changes that turn it red: any one misclassified (notably preempted and queue timeout are both 503, distinguishable only by the proxy's reason) / raising instead of returning the structure."""
    seen = {}
    s, _e = stack(LS.ok_json("done"))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="g.stop", max_tokens=10, budget_s=30, priority="interactive")
    assert (r.ok, r.text, r.failure, r.advice) == (True, "done", "", "") and isinstance(r.seed, int)
    assert (r.priority, r.thinking, r.usage["prompt_tokens"]) == ("interactive", "", 11)
    seen["complete"] = r
    s, _e = stack(LS.ok_json("half-written", finish="length"))
    seen["truncated"] = LS.Kit().client(s.base_url).chat(MSGS, purpose="g.stop", max_tokens=10, budget_s=30,
                                                         priority="interactive")
    assert seen["truncated"].ok and seen["truncated"].truncated
    s, _e = stack(("hang", 5))
    seen["timeout"] = LS.Kit().client(s.base_url).chat(MSGS, purpose="g.stop", max_tokens=10, budget_s=1.2,
                                                       priority="interactive")
    got = []
    bg, _fg = _hold_then(stack, (LS.Kit(), "work", dict(budget_s=60, priority="background", on_delta=got.append)),
                         (LS.Kit(keys=(LS.GIDEON_KEY,)), "gideon", dict(budget_s=30, priority="interactive")))
    seen["preempted"] = bg
    assert got == ["held"] and bg.retry_after_s == 10.0
    _first, full = _hold_then(stack, (LS.Kit(), "work", dict(budget_s=30, priority="interactive", stream=True)),
                              (LS.Kit(), "work", dict(budget_s=6, priority="interactive")),
                              callers={"work": {"default_priority": "background", "max_pending": 1}})
    seen["queue_full"] = full
    assert full.failure == "busy" and full.reason == "queue_full" and full.retry_after_s >= 1
    s, _e = stack(LS.ok_json(), engine_addr=("127.0.0.1", LS.closed_port()))
    seen["unavailable"] = LS.Kit().client(s.base_url).chat(MSGS, purpose="g.stop", max_tokens=10, budget_s=20,
                                                           priority="interactive")
    assert seen["unavailable"].reason == "engine_down" and seen["unavailable"].retry_after_s == 30.0
    s, _e = stack(LS.ok_json())
    # CJK on purpose: one CJK character ~ one token in the estimate, so 70000 of them overflow the 64K window
    seen["rejected"] = LS.Kit().client(s.base_url).chat([{"role": "user", "content": "数" * 70000}], purpose="g.stop",
                                                        max_tokens=10, budget_s=30, priority="interactive")
    s, _e = stack(("json", 200, {"not": "a completion"}, {}))
    seen["error"] = LS.Kit().client(s.base_url).chat(MSGS, purpose="g.stop", max_tokens=10, budget_s=30,
                                                     priority="interactive")
    assert {k: v.stop_reason for k, v in seen.items()} == {
        "complete": "complete", "truncated": "truncated", "timeout": "timeout", "preempted": "preempted",
        "queue_full": "queue_full", "unavailable": "unavailable", "rejected": "rejected", "error": "error"}
    assert {k: v.failure for k, v in seen.items() if not v.ok} == {
        "timeout": "timeout", "preempted": "unavailable", "queue_full": "busy", "unavailable": "unavailable",
        "rejected": "context_overflow", "error": "bad_response"}
    assert {k: v.advice for k, v in seen.items() if not v.ok} == {
        "timeout": "fallback", "preempted": "defer_or_fallback", "queue_full": "defer_or_fallback",
        "unavailable": "defer_or_fallback", "rejected": "fallback", "error": "fallback"}
    assert set(CL.STOP_REASONS) == set(seen)
