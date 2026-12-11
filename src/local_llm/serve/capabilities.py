# -*- coding: utf-8 -*-
"""local_llm.serve.capabilities -- the answer to `GET /v1/capabilities` (pure function): every **public fact** a caller needs, in one place.

Why it exists: the model will change (not only Qwen3.8-27B), so callers must not hard-code "how long the window is, what the
thinking field is called, which effort levels exist, whether it can see images, how many embedding dimensions". ⛔ Public facts only
(model profile + protocol constants + the few deployment cells a caller must configure); no keys, no caller list,
no allowlisted addresses. Answered without a key (still behind the source allowlist); a shape change bumps `API_VERSION` (clients use it to tell whether they understand it).
"""
from __future__ import annotations

from typing import Any, Dict

from local_llm import __version__
from local_llm.serve import config as C

#: Version of the answer shape: changing the meaning of an existing field / removing a field -> +1 (adding a field does not). The client (`local_llm.client.capabilities`) only accepts versions it knows.
API_VERSION = 1


def build(deploy) -> Dict[str, Any]:
    m, prof, em = deploy.model, deploy.profile, deploy.embed_model
    th = m.thinking
    out: Dict[str, Any] = {
        "api_version": API_VERSION,
        "server_version": __version__,
        "model": {
            "id": m.id,
            "context_window": int(m.context_window),
            "vision": bool(prof.vision),
            "speculative": bool(prof.speculative),
            "engine_profile": prof.name,
            "thinking": {
                "switch_field": th.switch_field, "effort_field": th.effort_field, "efforts": list(th.efforts),
                "effort_implies_on": bool(th.effort_implies_on), "default_on": bool(th.default_on),
                "ignored_fields": list(th.ignored_fields),
            },
            "caveats": list(m.caveats),
        },
        "priorities": list(C.PRIORITIES),
        "priority_header": C.PRIORITY_HEADER,
        "queue_budget_header": C.QUEUE_BUDGET_HEADER,
        "queue_wait_max_s": dict(C.QUEUE_WAIT_MAX_S),
        "engine_slots": C.ENGINE_SLOTS,
        "reasons": list(C.REASONS),
        "embed": None,
        "web_search": None,
    }
    if em is not None:
        out["embed"] = {
            "model": em.name, "dim": int(em.dim), "mrl": bool(em.mrl), "max_inputs": C.EMBED_MAX_INPUTS,
            "max_chars": C.EMBED_MAX_CHARS, "max_tokens": C.EMBED_MAX_TOKENS,
            "priorities": list(C.EMBED_PRIORITIES), "priority_header": C.EMBED_PRIORITY_HEADER,
            "input_types": list(C.EMBED_INPUT_TYPE_NAMES),
        }
    if deploy.web_search is not None:
        # Web search (docs/design/websearch.md §4): shape and limits only; where the backend lives and the call caps are deployment matters, ⛔ never exposed here
        out["web_search"] = {
            "path": C.WEB_SEARCH_PATH, "max_query_chars": C.WEB_SEARCH_MAX_QUERY_CHARS,
            "max_results": C.WEB_SEARCH_MAX_RESULTS, "max_snippet_chars": C.WEB_SEARCH_MAX_SNIPPET_CHARS,
            "max_url_chars": C.WEB_SEARCH_MAX_URL_CHARS, "timeout_s": C.WEB_SEARCH_TIMEOUT_S,
            "queue_wait_max_s": C.WEB_SEARCH_QUEUE_WAIT_MAX_S,
        }
    return out
