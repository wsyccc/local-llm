# -*- coding: utf-8 -*-
"""local_llm.models -- model profiles (**the single source of truth for model facts**).

One model = one file (`qwen3_8_27b_8bit.py` ...) + one line in the registry below. Model facts (context length, thinking
switch field, valid effort levels, vision support, draft model, prefix-cache parameters, measured peak memory per engine
profile) live **only in the profiles**; the server (`local_llm.serve`) picks one model + one engine profile from the
deploy config and hands these facts to callers via `GET /v1/capabilities` (`local_llm.client` reads them from there;
callers never hard-code them).

Adding a model: write `models/<id>.py` (same shape as the existing ones; numbers must be **measured**, never estimated)
-> register one line in `CHAT_MODELS` / `EMBED_MODELS` -> switch `model` / `engine_profile` in the deploy config.
Locked by `tests/test_models.py` (registry matches files one-to-one, every profile has a measured peak).
"""
from __future__ import annotations

import dataclasses
from typing import Dict, Optional, Tuple


@dataclasses.dataclass(frozen=True)
class Thinking:
    """How the model's "thinking" is switched on and leveled (measured facts; sources are cited in each model profile)."""
    #: Switch field (request **top level**). The engine ignores it inside `chat_template_kwargs` (see `ignored_fields`).
    switch_field: str
    #: Effort field (request top level).
    effort_field: str
    #: Valid effort levels (any other value makes the engine return 500).
    efforts: Tuple[str, ...]
    #: Whether giving only the effort field (no switch) turns thinking on.
    effort_implies_on: bool
    #: Whether thinking is on when neither field is given.
    default_on: bool
    #: Fields the engine **does not read** (no effect; the client never sends them, so readers are not misled into thinking they work).
    ignored_fields: Tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class ThinkingWire:
    """How the engine side expresses thinking -- when the engine **does not read** the caller-facing fields (`Thinking`),
    the proxy translates with this before forwarding (`engine_body`). The caller contract is unchanged
    (`/v1/capabilities` still returns `Thinking`); None = the engine reads the caller fields directly, no translation."""
    #: Effort field the engine reads (request top level).
    effort_field: str
    #: Value written to `effort_field` when thinking is off (switch = false, or neither field given).
    off: str
    #: Caller effort -> engine effort (only those in `Thinking.efforts`; unknown values pass through and the engine rejects them).
    efforts: Dict[str, str]
    #: Effort to use when only switch = true is given (caller-side effort name).
    on_default: str
    #: Top-level fields removed before forwarding (the engine ignores them; leaving them would mislead log readers).
    drop: Tuple[str, ...]
    #: Keys removed from `chat_template_kwargs` (the engine reading them would bypass translation; drop the field if it ends up empty).
    drop_template_kwargs: Tuple[str, ...]
    #: Set when the engine also reads a top-level boolean switch (e.g. oMLX `enable_thinking`; "" = the switch is expressed
    #: only through `effort_field`, as in Strata). When set: off -> `switch_field=False` and `effort_field` removed;
    #: on -> `switch_field=True` and `effort_field=want`.
    switch_field: str = ""


def engine_body(wire: Optional["ThinkingWire"], thinking: "Thinking", body: Dict) -> Dict:
    """Caller request body -> engine request body (pure; only touches the thinking fields; does not mutate the input).
    `wire` None -> returned unchanged. Rules: switch = false -> off; else an effort given -> that effort; only
    switch = true -> `on_default`; neither given -> off (server semantics: no thinking by default)."""
    if wire is None or not isinstance(body, dict):
        return body
    out = dict(body)
    switch = out.get(thinking.switch_field)
    effort = out.get(thinking.effort_field)
    off = switch is False or (switch is None and effort in (None, ""))
    if off:
        want = wire.off
    elif effort not in (None, ""):
        want = wire.efforts.get(effort, effort) if isinstance(effort, str) else effort
    else:
        want = wire.efforts.get(wire.on_default, wire.on_default)
    for k in wire.drop:
        out.pop(k, None)
    ctk = out.get("chat_template_kwargs")
    if isinstance(ctk, dict):
        ctk = {k: v for k, v in ctk.items() if k not in wire.drop_template_kwargs}
        if ctk:
            out["chat_template_kwargs"] = ctk
        else:
            out.pop("chat_template_kwargs", None)
    if wire.switch_field:
        out[wire.switch_field] = not off
        if off:
            out.pop(wire.effort_field, None)
        else:
            out[wire.effort_field] = want
    else:
        out[wire.effort_field] = want
    return out


@dataclasses.dataclass(frozen=True)
class StrataBuild:
    """A model installed by Strata (downloaded by `strata install`, verified against its pinned sha256). Paths are relative to the deploy config's `strata.data_dir`."""
    family: str          # `strata install --family`
    size: str            # `strata install --model`
    arch: str            # run config `arch` (Strata picks the engine shape from it)
    exe: str             # run config `exe` (`component:<name>`: resolves to the newest installed version at each start)
    shape: str           # shape name in the Strata components dir (`components/shapes/<shape>/engine/<version>-...`; the auto-updater uses it to find installed versions)
    model: str           # main weights file
    vision: str          # vision file ("" = no vision)
    tokenizer: str       # tokenizer dir exported by setup
    drafter: str         # DFlash 2 draft file (the engine finds it next to the main file; only used here to check it exists)
    sha256: str          # sha256 of the main file (= the one pinned in the Strata catalog; the auto-updater uses it to detect a changed model package)


@dataclasses.dataclass(frozen=True)
class OmlxBuild:
    """A model hosted by oMLX (directory at the deploy config's `omlx.model_dir/<model_id>`)."""
    model_id: str                 # subdirectory under model_dir; also the model id oMLX recognizes
    ple_ssd_offload: bool         # offload the Qwen4 PLE N-gram table to SSD
    a8_prefill: bool              # INT8-activation prefill (measured to trigger long repetitive thinking on Qwen4 8-bit; forced off)
    mtp: bool                     # built-in Lightning MTP speculative decoding
    trust_remote_code: bool       # tokenizer ships Python code in the repo (e.g. encoding_qwen4.py)
    memory_guard: str             # safe / balanced / aggressive / off


@dataclasses.dataclass(frozen=True)
class Drafter:
    """Draft model for speculative decoding (local weights pinned to a revision)."""
    repo: str
    revision: str
    rel: str            # local dir (relative to HOME)
    kind: str           # draft kind the engine accepts (mlx-vlm `--draft-kind`)


@dataclasses.dataclass(frozen=True)
class Apc:
    """Prefix-cache (APC) parameters (mlx-vlm reads them only from env; see the model profile for why these numbers)."""
    checkpoint_entries: int
    memory_max_gb: float
    #: Always False: KV snapshots are derived from caller prompts and must never be written to disk.
    disk_enabled: bool = False


@dataclasses.dataclass(frozen=True)
class EngineProfile:
    """An engine profile = one way to start serving (engine x speculative decoding on/off). `vision` / `peak_gb` are **measured**."""
    name: str
    engine: str          # key of `local_llm.engines.ENGINES`
    mode: str            # mlx-dspark --mode; "" for mlx-vlm profiles
    speculative: bool    # whether the draft model (the model's `drafter`) is attached
    vision: bool         # whether this profile accepts images (measured; decided by the engine, not just the model)
    #: Engine process `phys_footprint_peak` (GB, including cold load). No default on purpose: an unmeasured profile fails
    #: at construction instead of silently budgeting 0 GB.
    peak_gb: float
    #: Context window `peak_gb` was measured at; differs from the current window = the peak is unusable (`peak_problem`).
    peak_ctx: int
    why: str


@dataclasses.dataclass(frozen=True)
class ChatModel:
    id: str
    repo: str
    rel: str                       # local weights dir (relative to HOME)
    native_context: int            # native model context
    #: Window given to the engine at deploy time (`--max-kv-size` / `--context-window`; per-request input + output cap).
    context_window: int
    thinking: Thinking
    drafter: Optional[Drafter]
    apc: Optional[Apc]
    #: Tokens per prefill chunk for mlx-vlm profiles (`--prefill-step-size`).
    prefill_step_size: int
    profiles: Dict[str, EngineProfile]
    #: Measured caveats callers must know (returned verbatim by `/v1/capabilities`).
    caveats: Tuple[str, ...]
    #: Engine-side thinking wire format (None = the engine reads `thinking` directly; the proxy does not translate).
    wire: Optional[ThinkingWire] = None
    #: Strata-installed model (None = not a Strata model; `rel` is relative to HOME). When set, `rel` = `strata.model`,
    #: relative to `strata.data_dir`.
    strata: Optional[StrataBuild] = None
    #: oMLX-hosted model (None = not an oMLX model). When set, the engine identifies the model by `omlx.model_id` and the
    #: settings go to `<omlx.base_path>/model_settings.json`.
    omlx: Optional[OmlxBuild] = None

    def profile(self, name: str) -> EngineProfile:
        if name not in self.profiles:
            raise KeyError("model %s has no engine profile %r (available: %s)" % (self.id, name, ", ".join(self.profiles)))
        return self.profiles[name]


@dataclasses.dataclass(frozen=True)
class EmbedModel:
    """An embedding model = local weights pinned to a revision + how to use them. All numbers are **measured**."""
    name: str
    repo: str
    revision: str
    rel: str                 # local dir (relative to HOME)
    dim: int                 # native dimension
    mrl: bool                # whether the first N dims can be taken directly (Matryoshka); never truncate models that cannot
    query_prompt: str        # instruction prepended to queries; "" = none
    doc_prompt: str          # prefix prepended to documents; "" = none
    #: Worker process `phys_footprint_peak` (GB; do not use ru_maxrss instead -- MPS memory is not fully counted in RSS).
    peak_gb: float
    why: str


def peak_problem(profile: EngineProfile, window: int) -> str:
    """Whether this profile's measured peak can be used for memory budgeting (pure) -> "" = yes; otherwise a one-line
    reason. Rule: the window at measurement time equals the current window."""
    if int(profile.peak_ctx) == int(window):
        return ""
    return "profile %s: peak %sGB was measured at window %d; the current window %d was never measured" % (
        profile.name, profile.peak_gb, profile.peak_ctx, int(window))


from local_llm.models import bge_m3 as _bge_m3  # noqa: E402
from local_llm.models import inkling_2_mini_sq20 as _inkling  # noqa: E402
from local_llm.models import qwen3_8_27b_8bit as _qwen27  # noqa: E402
from local_llm.models import qwen3_embedding_0_6b as _qwen_embed  # noqa: E402
from local_llm.models import qwen4_35b_a3b_oq8e as _qwen4_oq8e  # noqa: E402

#: Registry: adding a model = one new file + one line here.
CHAT_MODELS: Dict[str, ChatModel] = {m.id: m for m in (_qwen27.MODEL, _inkling.MODEL, _qwen4_oq8e.MODEL)}
EMBED_MODELS: Dict[str, EmbedModel] = {m.name: m for m in (_qwen_embed.MODEL, _bge_m3.MODEL)}


def chat_model(model_id: str) -> ChatModel:
    """-> the named chat model; unknown -> KeyError (no fallback, never silently swap models)."""
    if model_id not in CHAT_MODELS:
        raise KeyError("unknown model %r (known: %s)" % (model_id, ", ".join(CHAT_MODELS)))
    return CHAT_MODELS[model_id]


def embed_model(name: str) -> EmbedModel:
    """-> the named embedding model; unknown -> KeyError (no fallback)."""
    if name not in EMBED_MODELS:
        raise KeyError("unknown embedding model %r (known: %s)" % (name, ", ".join(EMBED_MODELS)))
    return EMBED_MODELS[name]
