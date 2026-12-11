# -*- coding: utf-8 -*-
"""Model profile registry (`local_llm.models`): registry matches files one-to-one, every profile has a measured peak, unknown names raise. Expected values are hand-written."""
from __future__ import annotations

import dataclasses
import glob
import importlib
import os
import sys

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)

from local_llm import engines as EN  # noqa: E402
from local_llm import models as M  # noqa: E402


def test_registry_names_by_hand():
    """Name the Break: a model left out of the registry / id changed (the deploy config refers to models by id; friday would fail to start) -> red."""
    assert set(M.CHAT_MODELS) == {"qwen3.8-27b-8bit", "inkling-2-mini-sq20", "qwen4-35b-a3b-oq8e"}
    assert set(M.chat_model("inkling-2-mini-sq20").profiles) == {"strata-metal"}
    assert set(M.chat_model("qwen4-35b-a3b-oq8e").profiles) == {"omlx-metal"}
    assert set(M.EMBED_MODELS) == {"qwen3-embedding-0.6b", "bge-m3"}
    assert set(M.chat_model("qwen3.8-27b-8bit").profiles) == {"dspark-dflash2", "dspark-baseline", "vlm", "vlm-dflash2"}


def test_every_model_file_is_registered_and_every_registered_model_has_a_file():
    """One model = one file + one registry line. Name the Break: `models/<id>.py` added but not registered (unreachable from the deploy config) -> red."""
    files = sorted(os.path.basename(p)[:-3] for p in glob.glob(os.path.join(SRC, "local_llm", "models", "*.py"))
                   if not p.endswith("__init__.py"))
    registered = list(M.CHAT_MODELS.values()) + list(M.EMBED_MODELS.values())
    from_files = [importlib.import_module("local_llm.models." + f).MODEL for f in files]
    assert sorted(id(m) for m in from_files) == sorted(id(m) for m in registered)


def test_unknown_names_raise_instead_of_falling_back():
    with pytest.raises(KeyError):
        M.chat_model("qwen")
    with pytest.raises(KeyError):
        M.embed_model("text-embedding-3-small")
    with pytest.raises(KeyError):
        M.chat_model("qwen3.8-27b-8bit").profile("turbo")


def test_every_profile_has_a_measured_peak_and_a_known_engine():
    """An unmeasured profile fails at construction (peak_gb has no default). Name the Break: giving peak_gb a default of 0 -> memory budget silently counts 0 -> red."""
    for m in M.CHAT_MODELS.values():
        for p in m.profiles.values():
            assert p.peak_gb > 0 and p.peak_ctx > 0, p.name
            assert p.engine in EN.ENGINES, p.name
    for e in M.EMBED_MODELS.values():
        assert e.peak_gb > 0 and e.dim > 0, e.name
    with pytest.raises(TypeError):
        M.EngineProfile("x", "mlx_vlm", "", False, True, peak_ctx=1, why="")      # noqa  peak_gb missing


def test_qwen27b_facts_by_hand():
    """Profile facts (what callers see via /v1/capabilities). Name the Break: window / thinking fields / efforts changed without re-measuring -> red (changing it is deliberate)."""
    m = M.chat_model("qwen3.8-27b-8bit")
    assert m.context_window == 65536 and m.native_context == 262144 and m.prefill_step_size == 512
    t = m.thinking
    assert (t.switch_field, t.effort_field, t.efforts) == ("enable_thinking", "reasoning_effort", ("low", "medium", "xhigh"))
    assert (t.effort_implies_on, t.default_on, t.ignored_fields) == (True, False, ("chat_template_kwargs",))
    assert (m.apc.checkpoint_entries, m.apc.memory_max_gb, m.apc.disk_enabled) == (8, 12.0, False)
    vision = {n: p.vision for n, p in m.profiles.items()}
    assert vision == {"dspark-dflash2": False, "dspark-baseline": False, "vlm": True, "vlm-dflash2": True}
    spec = {n: p.speculative for n, p in m.profiles.items()}
    assert spec == {"dspark-dflash2": True, "dspark-baseline": False, "vlm": False, "vlm-dflash2": True}


def test_apc_never_goes_to_disk_by_default():
    """KV snapshots are derived from caller prompts and must never be written to disk. Name the Break: Apc.disk_enabled default changed to True -> red."""
    assert M.Apc(checkpoint_entries=1, memory_max_gb=1.0).disk_enabled is False


def test_peak_problem_only_accepts_a_peak_measured_at_the_current_window():
    m = M.chat_model("qwen3.8-27b-8bit")
    assert M.peak_problem(m.profile("vlm-dflash2"), 65536) == ""
    got = M.peak_problem(m.profile("vlm"), 65536)
    assert "vlm" in got and "32768" in got and "65536" in got
    other = dataclasses.replace(m.profile("vlm-dflash2"), peak_ctx=32768)
    assert M.peak_problem(other, 65536) != ""


def test_embed_models_by_hand():
    q, b = M.embed_model("qwen3-embedding-0.6b"), M.embed_model("bge-m3")
    assert (q.dim, q.mrl, q.doc_prompt) == (1024, True, "")
    assert q.query_prompt.startswith("Instruct: ") and q.query_prompt.endswith("\nQuery:")
    assert (b.dim, b.mrl, b.query_prompt, b.doc_prompt) == (1024, False, "", "")


def test_inkling_facts_by_hand():
    """Inkling-2-Mini SQ-20 profile (the side callers see via /v1/capabilities is unchanged: the same top-level fields).
    Name the Break: window is not the 64K Gideon needs / caller-side thinking fields renamed (breaks every old client) / engine-side "off" is not none / vision off -> red."""
    m = M.chat_model("inkling-2-mini-sq20")
    assert m.context_window == 65536 and m.drafter is None and m.apc is None
    t = m.thinking
    assert (t.switch_field, t.effort_field) == ("enable_thinking", "reasoning_effort")
    assert t.efforts == ("minimal", "low", "medium", "high", "xhigh")
    assert (t.effort_implies_on, t.default_on, t.ignored_fields) == (True, False, ("chat_template_kwargs",))
    w = m.wire
    assert (w.effort_field, w.off, w.on_default, w.drop) == ("reasoning_effort", "none", "medium", ("enable_thinking",))
    assert set(w.efforts) == set(t.efforts)
    p = m.profile("strata-metal")
    assert (p.engine, p.vision, p.speculative, p.peak_ctx) == ("strata_inkling", True, False, 65536)
    b = m.strata
    assert (b.family, b.size, b.shape, b.exe) == ("inkling-2-mini", "SQ-20", "inkling2", "component:strata-inkling")
    assert m.rel == b.model == "models/inkling-2-mini/Inkling-2-Mini-SQv2-20.strata"
    assert p.peak_gb == 25.0 and len(m.caveats) == 4 and "227711" in m.caveats[0]


#: Caller request top level (thinking fields only) -> what Strata receives (hand-written: each row is semantics measured / read from source on 2026-11-29).
WIRE_TABLE = [
    ({"enable_thinking": False}, {"reasoning_effort": "none"}),                                      # off
    ({}, {"reasoning_effort": "none"}),                                                              # neither given = off
    ({"enable_thinking": True, "reasoning_effort": "medium"}, {"reasoning_effort": "medium"}),
    ({"reasoning_effort": "xhigh"}, {"reasoning_effort": "xhigh"}),                                  # effort only = on
    ({"enable_thinking": True}, {"reasoning_effort": "medium"}),                                     # switch only = on_default
    ({"enable_thinking": False, "reasoning_effort": "high"}, {"reasoning_effort": "none"}),          # off wins
    ({"enable_thinking": False, "chat_template_kwargs": {"enable_thinking": True}}, {"reasoning_effort": "none"}),
    ({"chat_template_kwargs": {"reasoning_effort": "high", "x": 1}}, {"reasoning_effort": "none",
                                                                       "chat_template_kwargs": {"x": 1}}),
    ({"reasoning_effort": "turbo"}, {"reasoning_effort": "turbo"}),                                  # unknown -> passed through to the engine (which returns 400)
]


@pytest.mark.parametrize("given,want", WIRE_TABLE)
def test_engine_body_translates_the_callers_thinking_fields(given, want):
    """Strata does not read top-level enable_thinking, and no effort = thinks at low (docs/models/inkling-2-mini-sq20.md §2).
    Name the Break: no translation / "neither given" translated to on / effort left in place when off / thinking keys in chat_template_kwargs not removed (bypassing translation) -> red."""
    m = M.chat_model("inkling-2-mini-sq20")
    body = dict(given, model="x", messages=[])
    got = M.engine_body(m.wire, m.thinking, body)
    assert got == dict(want, model="x", messages=[])
    assert body == dict(given, model="x", messages=[])                 # input not mutated


def test_engine_body_leaves_models_without_a_wire_alone():
    """27B (mlx-vlm reads the top-level fields directly): unchanged. Name the Break: models without a wire get rewritten too -> red."""
    m = M.chat_model("qwen3.8-27b-8bit")
    body = {"enable_thinking": False, "model": "x"}
    assert M.engine_body(m.wire, m.thinking, body) is body


def test_qwen4_oq8e_facts_by_hand():
    """Profile facts for Qwen4-35B-A3B-oQ8e-mtp (oMLX 0.8.5).
    Name the Break: window not 64K / `a8_prefill` turned on by mistake (550087 repetitive high-effort thinking loop at temperature 0) / PLE SSD offload off (64GB OOM) /
    MTP off / vision off / thinking wire without an explicit `switch_field` -> red."""
    m = M.chat_model("qwen4-35b-a3b-oq8e")
    assert m.context_window == 65536 and m.native_context == 262144 and m.drafter is None and m.apc is None
    t = m.thinking
    assert (t.switch_field, t.effort_field) == ("enable_thinking", "reasoning_effort")
    assert t.efforts == ("low", "medium", "high", "xhigh")
    assert (t.effort_implies_on, t.default_on, t.ignored_fields) == (True, False, ("chat_template_kwargs",))
    w = m.wire
    assert (w.switch_field, w.effort_field, w.off, w.on_default) == ("enable_thinking", "reasoning_effort", "", "high")
    assert dict(w.efforts) == {"low": "low", "medium": "high", "high": "high", "xhigh": "xhigh"}
    p = m.profile("omlx-metal")
    assert (p.engine, p.vision, p.speculative, p.peak_gb, p.peak_ctx) == ("omlx", True, True, 43.0, 65536)
    b = m.omlx
    assert (b.model_id, b.ple_ssd_offload, b.a8_prefill, b.mtp, b.trust_remote_code, b.memory_guard) == (
        "Qwen4-35B-A3B-oQ8e-mtp", True, False, True, True, "balanced")
    assert m.rel == b.model_id and len(m.caveats) == 4


#: Caller request top level -> what oMLX 0.8.5 receives (hand-written: each row is protocol semantics measured on 2026-12-05).
OMLX_WIRE_TABLE = [
    ({"enable_thinking": False}, {"enable_thinking": False}),
    ({}, {"enable_thinking": False}),
    ({"enable_thinking": True, "reasoning_effort": "low"}, {"enable_thinking": True, "reasoning_effort": "low"}),
    ({"enable_thinking": True, "reasoning_effort": "medium"}, {"enable_thinking": True, "reasoning_effort": "high"}),
    ({"reasoning_effort": "medium"}, {"enable_thinking": True, "reasoning_effort": "high"}),
    ({"reasoning_effort": "xhigh"}, {"enable_thinking": True, "reasoning_effort": "xhigh"}),
    ({"enable_thinking": True}, {"enable_thinking": True, "reasoning_effort": "high"}),
    ({"enable_thinking": False, "reasoning_effort": "high"}, {"enable_thinking": False}),
    ({"enable_thinking": False, "chat_template_kwargs": {"enable_thinking": True}}, {"enable_thinking": False}),
    ({"chat_template_kwargs": {"reasoning_effort": "high", "x": 1}},
     {"enable_thinking": False, "chat_template_kwargs": {"x": 1}}),
    ({"reasoning_effort": "turbo"}, {"enable_thinking": True, "reasoning_effort": "turbo"}),
]


@pytest.mark.parametrize("given,want", OMLX_WIRE_TABLE)
def test_engine_body_translates_omlx_thinking_fields(given, want):
    """When oMLX has `enable_thinking: false` in `model_settings.json` as the default-off fallback, sending only `reasoning_effort` does not turn thinking on;
    the proxy must add the switch explicitly via `ThinkingWire(switch_field="enable_thinking")` and translate `medium` to `high`.
    Name the Break: `enable_thinking: true` not added (sending only `reasoning_effort` is silently thinking-off) / `reasoning_effort` left in place when off /
    `medium` not translated to `high` / thinking keys in `chat_template_kwargs` not cleared -> red."""
    m = M.chat_model("qwen4-35b-a3b-oq8e")
    body = dict(given, model="x", messages=[])
    got = M.engine_body(m.wire, m.thinking, body)
    assert got == dict(want, model="x", messages=[])
    assert body == dict(given, model="x", messages=[])
