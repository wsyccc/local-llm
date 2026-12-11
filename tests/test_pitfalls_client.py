# -*- coding: utf-8 -*-
"""Locks for pitfall cards (client side; `local_llm.client.core` + pure functions of the Pi relay), each matching a `docs/pitfalls/<topic>.md`:

- `run-blanks-the-text-on-invalid-output.md`: when `run` is still invalid after one correction round it blanks the text; a caller who wants to see what the model last wrote
  must record it in `validate` itself => `validate` must receive each round's text (in order).
- `zero-is-not-missing.md`: values that start at 0 (a pinned seed 0, `Retry-After: 0`, `retry_after: 0` in a stream) ⛔ must not be swallowed by `x or default`.

Real proxy -> fake engine (`tests/llmstack.py`), expectations hand-written.
"""
from __future__ import annotations

import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.agent.pi import relay as RL  # noqa: E402
from local_llm.client import core as CL  # noqa: E402

MSGS = LS.MSGS
BUSY_NOW = ("json", 503, {"error": {"message": "loading"}}, {"Retry-After": "0"})


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(*script):
        e = LS.FakeEngine(script)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e)
        made.append((s, e))
        return s, e
    yield make
    for s, e in made:
        s.close()
        e.close()


def test_run_validate_sees_every_rounds_text_though_the_result_is_blanked(stack):
    """Both rounds invalid: the result's `text` is blanked (invalid text ⛔ does not leak out), but `validate` received both rounds' raw text in order -- so the caller can tell
    "criteria too strict or model not listening". Name the Break: the correction round no longer calls validate / validate gets a different round's text -> red;
    invalid text left in the result -> red."""
    s, e = stack(LS.ok_json("Draft 1: deployment checklist"), LS.ok_json("Draft 2: still a deployment checklist"))
    seen = []

    def validate(text):
        seen.append(text)
        return ["remove the word \"deployment\""]
    r = LS.Kit().client(s.base_url).run(MSGS, validate=validate, purpose="t.blank", max_tokens=50, budget_s=60,
                                        priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and r.text == ""
    assert seen == ["Draft 1: deployment checklist", "Draft 2: still a deployment checklist"]
    assert len(e.seen) == 2


def test_pinned_seed_zero_and_retry_after_zero_are_values_not_missing(stack):
    """Name the Break: `seed or random` -> a pinned seed 0 gets replaced every time (callers needing reproducibility cannot reproduce) -> red; `Retry-After: 0` treated as
    "not given" -> falls back to the backoff sequence and waits for nothing -> red; `retry_after: 0` in a stream dropped -> red; the relay treats Pi's own pinned seed 0 as unpinned -> red."""
    s, e = stack(BUSY_NOW, LS.ok_json("OK"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.zero", max_tokens=10, budget_s=60, priority="interactive", seed=0)
    assert r.ok and r.seed == 0 and [b["seed"] for b in e.bodies()] == [0, 0]
    assert k.slept == [0.0]
    assert CL.parse_retry_after("0") == 0.0 and CL.backoff_s(0, 0.0) == 0.0
    assert CL.error_fields({"code": 503, "retry_after": 0, "reason": "preempted"})[1] == 0.0
    kw = dict(switch_field="enable_thinking", effort_field="reasoning_effort", efforts=("low", "medium", "xhigh"))
    assert RL.rewrite_body({"seed": 0}, thinking="off", seed=7, **kw)["seed"] == 0
