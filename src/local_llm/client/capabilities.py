# -*- coding: utf-8 -*-
"""local_llm.client.capabilities -- reads the server's `GET /v1/capabilities` (model facts + protocol constants); callers ⛔ never hard-code them.

The server side is `local_llm.serve.capabilities.build`; when the shape changes the server bumps `api_version`, and this only accepts `SUPPORTED_API_VERSIONS`.
`Caps` is the parsed immutable snapshot (the client caches it for `Client.caps_ttl_s`).
"""
from __future__ import annotations

import dataclasses
import http.client
import json
from typing import Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

#: Answer-shape versions this client version understands.
SUPPORTED_API_VERSIONS = (1,)
CAPABILITIES_PATH = "/v1/capabilities"


@dataclasses.dataclass(frozen=True)
class Caps:
    api_version: int
    server_version: str
    model_id: str
    context_window: int
    vision: bool
    engine_profile: str
    thinking_switch_field: str
    thinking_effort_field: str
    thinking_efforts: Tuple[str, ...]
    thinking_ignored_fields: Tuple[str, ...]
    priorities: Tuple[str, ...]
    priority_header: str
    queue_budget_header: str
    queue_wait_max_s: Dict[str, float]
    reasons: Tuple[str, ...]
    caveats: Tuple[str, ...]
    embed: Optional[dict]
    #: Web search (not configured on the server / old server = None; shape in docs/design/websearch.md §4).
    web_search: Optional[dict] = None


class CapsError(RuntimeError):
    """Server capabilities unavailable / unrecognizable. `kind` in unreachable / forbidden / incompatible / bad_response."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


def parse(obj: Mapping) -> Caps:
    """Answer -> `Caps` (pure); unknown version / missing fields -> `CapsError(kind="incompatible")`."""
    try:
        v = int(obj.get("api_version"))
    except (TypeError, ValueError):
        raise CapsError("no api_version in the answer (server too old?)", "incompatible") from None
    if v not in SUPPORTED_API_VERSIONS:
        raise CapsError("server capabilities version %s, this client only understands %s -- upgrade local_llm" % (v, SUPPORTED_API_VERSIONS), "incompatible")
    try:
        m = obj["model"]
        th = m["thinking"]
        return Caps(
            api_version=v, server_version=str(obj.get("server_version") or ""), model_id=str(m["id"]),
            context_window=int(m["context_window"]), vision=bool(m["vision"]),
            engine_profile=str(m.get("engine_profile") or ""),
            thinking_switch_field=str(th["switch_field"]), thinking_effort_field=str(th["effort_field"]),
            thinking_efforts=tuple(th["efforts"]), thinking_ignored_fields=tuple(th.get("ignored_fields") or ()),
            priorities=tuple(obj["priorities"]), priority_header=str(obj["priority_header"]),
            queue_budget_header=str(obj["queue_budget_header"]),
            queue_wait_max_s={str(k): float(x) for k, x in dict(obj["queue_wait_max_s"]).items()},
            reasons=tuple(obj.get("reasons") or ()), caveats=tuple(m.get("caveats") or ()),
            embed=dict(obj["embed"]) if isinstance(obj.get("embed"), Mapping) else None,
            web_search=dict(obj["web_search"]) if isinstance(obj.get("web_search"), Mapping) else None)
    except (KeyError, TypeError, ValueError) as e:
        raise CapsError("capabilities answer is missing fields / has the wrong shape: %s" % e, "incompatible") from None


def fetch(base_url: str, *, timeout: float) -> Caps:
    """GET `<proxy>/v1/capabilities` (no key). `base_url` = the caller's configured `http://<host>:<port>/v1`."""
    u = urlsplit(base_url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        try:
            conn.request("GET", CAPABILITIES_PATH, headers={"Connection": "close"})
            r = conn.getresponse()
            raw = r.read(1 << 20)
        except (OSError, http.client.HTTPException) as e:
            raise CapsError("%s: %s" % (type(e).__name__, e), "unreachable") from None
        if r.status == 403:
            raise CapsError("the proxy says the source host is not allowlisted (403)", "forbidden")
        if r.status == 404:
            raise CapsError("the proxy has no %s (server too old, not local_llm >= 0.1.0?)" % CAPABILITIES_PATH, "incompatible")
        if r.status != 200:
            raise CapsError("capabilities endpoint answered HTTP %d" % r.status, "unreachable" if r.status >= 500 else "bad_response")
        try:
            return parse(json.loads(raw.decode("utf-8", "replace")))
        except ValueError:
            raise CapsError("capabilities answer is not JSON", "bad_response") from None
    finally:
        conn.close()
