# -*- coding: utf-8 -*-
"""local_llm.serve.deploycfg -- loading and validating the deploy config (one JSON per host, `deploy/<machine>/serve.json`)
(pure functions + one file read).

The deploy config answers "how does **this host** run": which address / ports to listen on, who may connect (allowlist),
which callers exist (each caller's default priority / quota / embedding rules / where its key hash comes from), which model
and profile stay resident, and where keys / usage logs / venvs live. **Model facts** are not here (see `local_llm.models`);
**protocol constants** (paths, headers, queue timings) are not here (see `local_llm.serve.config`).

⛔ No default may swallow "not declared": a missing required field -> `load` raises and the service does not start
(`ConfigError`). Shape: `deploy/friday/serve.json` (the live one) and `docs/design/deploy-config.md`.
⛔ The deploy config never holds a plaintext key (only where the hash files live / how they are refreshed).
"""
from __future__ import annotations

import dataclasses
import ipaddress
import json
import os
import re
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from local_llm import models as M
from local_llm.serve import config as C


class ConfigError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class EmbedRule:
    """Which `input_type`s a caller may use, and which applies when a request omits it ("" = must be explicit, ⛔ no default)."""
    input_types: Tuple[str, ...]
    default: str
    max_pending: int


@dataclasses.dataclass(frozen=True)
class WebSearchBackend:
    """Web-search backend (deploy config top-level `web_search`; design doc docs/design/websearch.md): from the host,
    `ssh <ssh>` and POST `url` (SearXNG) locally on that machine. `slots` = max concurrent searches service-wide;
    `per_min` / `per_hour` = max searches per minute / hour service-wide."""
    ssh: str
    url: str
    slots: int
    per_min: int
    per_hour: int


@dataclasses.dataclass(frozen=True)
class WebSearchRule:
    """A caller's web-search quota (`callers.<name>.web_search`): max running + queued, max per minute / per hour."""
    max_pending: int
    per_min: int
    per_hour: int


@dataclasses.dataclass(frozen=True)
class Caller:
    name: str
    #: Used when the request header carries no priority (⛔ new clients always send it explicitly, see `local_llm.client`;
    #: this only covers old clients).
    default_priority: str
    #: Max generation requests in flight at once (running + queued); one more -> 429.
    max_pending: int
    #: Embedding rules; None = this caller may not use embeddings (403).
    embed: Optional[EmbedRule]
    #: How the key hash is refreshed: None = only read the local `<key_dir>/<name>.sha256` (written by the caller / ops via
    #: `serve keys set-hash`); an argv = the proxy runs it periodically and caches the stdout JSON
    #: `{"sha256": "<64 hex chars>", "rev": <optional>}` (for callers whose source of truth lives elsewhere).
    hash_refresh_cmd: Optional[Tuple[str, ...]]
    #: First handoff: `serve keys init` generates a key and writes the plaintext exactly once to `<key_dir>/<name>.key` (600);
    #: the caller picks it up and deletes it.
    handoff: bool
    #: Temporary caller used by probes (hash file written at run time, deleted afterwards; `keys.temp_callers`).
    probe: bool
    #: Web-search quota; None = this caller may not use web search (403).
    web_search: Optional[WebSearchRule] = None


@dataclasses.dataclass(frozen=True)
class Deploy:
    path: str
    machine: str                      # host name (alerts / fix commands say "on which host")
    repo_dir: str                     # this repo's checkout on the host (fix commands `cd` here)
    lan_addr: str
    proxy_port: int
    engine_port: int
    embed_port: int
    allowed_peers: Dict[str, str]     # name -> address (names are for humans; checks only look at addresses)
    model: M.ChatModel
    profile: M.EngineProfile
    embed_model: Optional[M.EmbedModel]
    callers: Dict[str, Caller]
    key_dir: str                      # absolute path (~ expanded)
    usage_dir: str
    venv_bin: str                     # bin/ of the engine venv
    embed_python: str                 # interpreter of the embedding worker (separate venv)
    heavy_lock_path: str              # host "heavy work lock" file ("" = none; batch embedding yields based on it)
    engine_app: str                   # pm2 app name
    proxy_app: str
    home: str
    #: Hosts the pf self-check probes over ssh from the host: `((ssh alias, its address), ...)`; address on the allowlist ->
    #: must pass, otherwise -> must be blocked.
    pf_probes: Tuple[Tuple[str, str], ...] = ()
    #: Holder card of the heavy lock (JSON `{"pid", "host", "why", ...}`; "" = no card => yield to whoever holds the lock).
    heavy_lock_holder_card: str = ""
    #: Holders whose card `why` has one of these prefixes (exactly, or `<prefix>:...`) are **not** yielded to (work on the host
    #: that takes the lock only to queue behind each other, e.g. the operator's own full test runs).
    heavy_lock_no_yield: Tuple[str, ...] = ()
    #: Web-search backend; None = this proxy offers no web search (that path returns 404).
    web_search: Optional[WebSearchBackend] = None
    #: Strata directories (`strata` block; required when the resident profile is Strata; may also be kept when it is not,
    #: only so the Strata software keeps auto-updating).
    strata_root: str = ""
    strata_data_dir: str = ""
    #: pm2 cron expression for the Strata auto-update (`strata.update_cron`; `deploy/<machine>/ecosystem.config.js` starts
    #: `<engine_app>-update` from it).
    strata_update_cron: str = ""
    #: oMLX engine directories and cache cap (`omlx` block; required when the resident profile is oMLX): model parent dir,
    #: config/state root, SSD KV cache dir (all on the external volume) and an explicit cache cap (e.g. `"512GB"`).
    omlx_model_dir: str = ""
    omlx_base_path: str = ""
    omlx_cache_dir: str = ""
    omlx_cache_max_size: str = ""
    #: Command that notifies the owner (argv; `{file}` is replaced by a temp markdown file holding the message).
    #: "" = not configured => notifications only go to stdout / the exit code.
    notify_cmd: Tuple[str, ...] = ()

    # ── derived (pure functions) ──
    def base_url(self) -> str:
        """The OpenAI-compatible URL callers configure."""
        return "http://%s:%d/v1" % (self.lan_addr, self.proxy_port)

    def health_url(self) -> str:
        return "http://%s:%d/healthz" % (self.lan_addr, self.proxy_port)

    def capabilities_url(self) -> str:
        return "http://%s:%d%s" % (self.lan_addr, self.proxy_port, C.CAPABILITIES_PATH)

    def embed_url(self) -> str:
        return self.base_url() + "/embeddings"

    def engine_url(self) -> str:
        return "http://%s:%d" % (C.ENGINE_HOST, self.engine_port)

    def allowed(self) -> Tuple[str, ...]:
        return tuple(sorted(set(self.allowed_peers.values())))

    def served_model(self) -> str:
        """The model name the engine accepts = the model directory's absolute path (Strata = the model id; oMLX =
        `omlx.model_id`, i.e. the subdirectory name under model_dir). The proxy pins every request body's `model` to it;
        callers can never pick the model themselves."""
        if self.model.omlx is not None:
            return self.model.omlx.model_id
        if self.model.strata is not None:
            return self.model.id
        return os.path.join(self.home, self.model.rel)

    def engine_dirs(self) -> Dict[str, str]:
        """Directories for the resident engine adapter (`engines.argv(..., dirs=)`); engines that take no dirs -> {}."""
        from local_llm import engines as EN  # noqa: PLC0415
        if self.profile.engine in EN.STRATA_ENGINES:
            return {"root": self.strata_root, "data_dir": self.strata_data_dir} if self.strata_root else {}
        if self.profile.engine in EN.OMLX_ENGINES:
            return {"model_dir": self.omlx_model_dir, "base_path": self.omlx_base_path,
                    "cache_dir": self.omlx_cache_dir, "cache_max_size": self.omlx_cache_max_size} if self.omlx_model_dir else {}
        return {}

    def caller_names(self, *, with_probe: bool = True) -> Tuple[str, ...]:
        return tuple(n for n, c in self.callers.items() if with_probe or not c.probe)

    def caller_default_priority(self) -> Dict[str, str]:
        return {n: c.default_priority for n, c in self.callers.items()}

    def caller_max_pending(self) -> Dict[str, int]:
        return {n: c.max_pending for n, c in self.callers.items()}

    def embed_callers(self) -> Tuple[str, ...]:
        return tuple(n for n, c in self.callers.items() if c.embed is not None)

    def embed_max_pending(self) -> Dict[str, int]:
        return {n: c.embed.max_pending for n, c in self.callers.items() if c.embed is not None}

    def probe_callers(self) -> Tuple[str, ...]:
        return tuple(n for n, c in self.callers.items() if c.probe)

    def web_search_callers(self) -> Tuple[str, ...]:
        return tuple(n for n, c in self.callers.items() if c.web_search is not None)

    def web_search_rules(self) -> Dict[str, WebSearchRule]:
        return {n: c.web_search for n, c in self.callers.items() if c.web_search is not None}


_REQUIRED = ("machine", "repo_dir", "lan_addr", "proxy_port", "engine_port", "embed_port", "allowed_peers", "model",
             "engine_profile", "callers", "key_dir", "usage_dir", "embed_venv", "pm2")


#: Known optional keys (⛔ any unknown key is an error: a misspelled key = silently running on defaults, exactly what this
#: prevents). `venv` is only for mlx engines (one of `venv` / `strata` is required depending on the resident profile's engine,
#: see `_engine_home`).
_OPTIONAL = ("_doc", "python", "embed_model", "heavy_lock_path", "heavy_lock_holder_card",
             "heavy_lock_no_yield_why_prefixes", "pf_probes", "web_search", "venv", "strata", "omlx", "notify_cmd")
_STRATA_KEYS = ("root", "data_dir", "update_cron")
_OMLX_KEYS = ("model_dir", "base_path", "cache_dir", "cache_max_size")
#: oMLX SSD cache cap format (must be explicitly bounded, e.g. "512GB" / "1TB"; ⛔ "auto" is rejected).
_SIZE_RE = re.compile(r"[1-9][0-9]*(MB|GB|TB)")
#: Shape of a pm2 cron expression (five fields: minute hour day month weekday; only digits, `*`, `,` `-` `/`).
_CRON_RE = re.compile(r"[0-9*,/-]+( [0-9*,/-]+){4}")

#: Shape of an ssh alias (it goes into ssh's argv: ⛔ must not start with `-` and be taken as an option, no whitespace /
#: shell metacharacters).
_SSH_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
#: The web-search backend address may only be that host's **own loopback** (SearXNG binds loopback only; ⛔ the deploy
#: config cannot send queries anywhere else).
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_WS_KEYS = ("ssh", "url", "slots", "per_min", "per_hour")
_WS_RULE_KEYS = ("max_pending", "per_min", "per_hour")


def _loopback_http_url(url) -> bool:
    """Pure function: is `url` "an http URL with a port on that host's own loopback" (it gets embedded in a fixed remote
    script: ⛔ no quotes / backslashes / whitespace / userinfo / query string / fragment; a malformed port makes
    `urlsplit(...).port` raise, folded into False here)."""
    if not isinstance(url, str) or any(ch.isspace() or ch in "'\"\\@" for ch in url):
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "http" and u.hostname in _LOOPBACK_HOSTS and bool(port) and not u.query and not u.fragment
            and (u.path or "/").startswith("/"))


def _pos_int(v, what: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise ConfigError("%s must be a positive integer (⛔ no default)" % what)
    return v


def _web_search_backend(w) -> WebSearchBackend:
    """Top-level `web_search` -> `WebSearchBackend` (pure function; invalid -> ConfigError)."""
    if not isinstance(w, Mapping):
        raise ConfigError("web_search must be an object")
    miss = [k for k in _WS_KEYS if k not in w]
    extra = sorted(k for k in w if k not in _WS_KEYS)
    if miss or extra:
        raise ConfigError("web_search is missing %s / has unknown keys %s (known: %s; ⛔ no defaults)"
                          % (", ".join(miss) or "—", ", ".join(extra) or "—", ", ".join(_WS_KEYS)))
    ssh = w["ssh"]
    if not isinstance(ssh, str) or not _SSH_ALIAS_RE.fullmatch(ssh):
        raise ConfigError("web_search.ssh must be an ssh alias (starts alphanumeric, only alphanumerics . _ -), got %r" % (ssh,))
    url = w["url"]
    if not _loopback_http_url(url):
        raise ConfigError("web_search.url must be an http URL with a port on that host's own loopback (e.g. "
                          "http://127.0.0.1:<port>/search; no userinfo / query string / whitespace / quotes), got %r" % (url,))
    return WebSearchBackend(ssh=ssh, url=url, slots=_pos_int(w["slots"], "web_search.slots"),
                            per_min=_pos_int(w["per_min"], "web_search.per_min"),
                            per_hour=_pos_int(w["per_hour"], "web_search.per_hour"))


def _web_search_rule(name: str, w) -> WebSearchRule:
    if not isinstance(w, Mapping):
        raise ConfigError("caller %s: web_search must be an object" % name)
    miss = [k for k in _WS_RULE_KEYS if k not in w]
    extra = sorted(k for k in w if k not in _WS_RULE_KEYS)
    if miss or extra:
        raise ConfigError("caller %s: web_search is missing %s / has unknown keys %s (known: %s; ⛔ no defaults)"
                          % (name, ", ".join(miss) or "—", ", ".join(extra) or "—", ", ".join(_WS_RULE_KEYS)))
    return WebSearchRule(max_pending=_pos_int(w["max_pending"], "caller %s: web_search.max_pending" % name),
                         per_min=_pos_int(w["per_min"], "caller %s: web_search.per_min" % name),
                         per_hour=_pos_int(w["per_hour"], "caller %s: web_search.per_hour" % name))


def _parse_strata_block(st, home: str) -> Tuple[str, str, str]:
    if not isinstance(st, Mapping):
        raise ConfigError("strata must be an object {root, data_dir, update_cron} (⛔ no defaults)")
    miss = [k for k in _STRATA_KEYS if not st.get(k)]
    extra = sorted(k for k in st if k not in _STRATA_KEYS)
    if miss or extra:
        raise ConfigError("strata is missing %s / has unknown keys %s (known: %s; ⛔ no defaults)"
                          % (", ".join(miss) or "—", ", ".join(extra) or "—", ", ".join(_STRATA_KEYS)))
    cron = st["update_cron"]
    if not isinstance(cron, str) or not _CRON_RE.fullmatch(cron):
        raise ConfigError("strata.update_cron must be a five-field cron expression (minute hour day month weekday), got %r" % (cron,))
    return _expand(str(st["root"]), home), _expand(str(st["data_dir"]), home), cron


def _parse_omlx_block(ox, home: str) -> Tuple[str, str, str, str]:
    if not isinstance(ox, Mapping):
        raise ConfigError("omlx must be an object {model_dir, base_path, cache_dir, cache_max_size} (⛔ no defaults)")
    miss = [k for k in _OMLX_KEYS if not ox.get(k)]
    extra = sorted(k for k in ox if k not in _OMLX_KEYS)
    if miss or extra:
        raise ConfigError("omlx is missing %s / has unknown keys %s (known: %s; ⛔ no defaults)"
                          % (", ".join(miss) or "—", ", ".join(extra) or "—", ", ".join(_OMLX_KEYS)))
    cap = ox["cache_max_size"]
    if not isinstance(cap, str) or not _SIZE_RE.fullmatch(cap):
        raise ConfigError("omlx.cache_max_size must be an explicit positive size (e.g. '512GB' / '1TB'; ⛔ 'auto' is rejected), got %r" % (cap,))
    return (_expand(str(ox["model_dir"]), home), _expand(str(ox["base_path"]), home),
            _expand(str(ox["cache_dir"]), home), cap)


def _engine_home(obj: Mapping, engine: str, home: str) -> Tuple[str, str, str, str, str, str, str, str]:
    """Which directories the resident profile's engine needs -> `(venv, strata_root, strata_data_dir, strata_update_cron,
    omlx_model_dir, omlx_base_path, omlx_cache_dir, omlx_cache_max_size)`.
    - Strata engine: `strata` block required, no `venv` needed; an `omlx` block is not allowed;
    - oMLX engine: `venv` and `omlx` block required; a `strata` block may be kept (only so Strata keeps auto-updating);
    - other mlx engines: `venv` required; no `omlx` block; a `strata` block may be kept. ⛔ No defaults anywhere."""
    from local_llm import engines as EN  # noqa: PLC0415  (engines imports models in turn; imported here to avoid a cycle)
    strata_root, strata_data, strata_cron = ("", "", "")
    if "strata" in obj:
        strata_root, strata_data, strata_cron = _parse_strata_block(obj["strata"], home)
    elif engine in EN.STRATA_ENGINES:
        raise ConfigError("resident engine %s is Strata and needs a strata block {root, data_dir, update_cron} (⛔ no defaults)" % engine)

    omlx_model, omlx_base, omlx_cache, omlx_cache_max = ("", "", "", "")
    if engine in EN.OMLX_ENGINES:
        if "omlx" not in obj:
            raise ConfigError("resident engine %s is oMLX and needs an omlx block {model_dir, base_path, cache_dir, cache_max_size} (⛔ no defaults)" % engine)
        omlx_model, omlx_base, omlx_cache, omlx_cache_max = _parse_omlx_block(obj["omlx"], home)
    elif "omlx" in obj:
        raise ConfigError("resident engine %s is not oMLX and should not have an omlx block (misspelled resident profile?)" % engine)

    if engine not in EN.STRATA_ENGINES and "venv" not in obj:
        raise ConfigError("resident engine %s needs venv (the engine executable lives in <venv>/bin/; ⛔ no default)" % engine)
    venv = _expand(obj["venv"], home) if obj.get("venv") else ""
    return venv, strata_root, strata_data, strata_cron, omlx_model, omlx_base, omlx_cache, omlx_cache_max


def _notify_cmd(v, home: str) -> Tuple[str, ...]:
    if v is None:
        return ()
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v) or not any("{file}" in x for x in v):
        raise ConfigError("notify_cmd must be a non-empty string array (argv) with one element containing {file} "
                          "(replaced by a temp file holding the message)")
    return tuple([_expand(v[0], home)] + list(v[1:]))


def _is_ip(v: str) -> bool:
    try:
        ipaddress.ip_address(v)
    except ValueError:
        return False
    return True


def _expand(p: str, home: str) -> str:
    p = str(p or "")
    if p == "~" or p.startswith("~/"):
        return os.path.join(home, p[2:]) if p != "~" else home
    return p


def parse(obj: Mapping, *, path: str = "", home: Optional[str] = None) -> Deploy:
    """JSON object -> `Deploy`; invalid -> `ConfigError` (pure function; `home` is only used to expand `~`)."""
    home = home if home is not None else os.path.expanduser("~")
    if not isinstance(obj, Mapping):
        raise ConfigError("deploy config top level must be an object")
    miss = [k for k in _REQUIRED if k not in obj]
    if miss:
        raise ConfigError("deploy config is missing %s (⛔ no defaults)" % ", ".join(miss))
    extra = sorted(k for k in obj if k not in _REQUIRED and k not in _OPTIONAL)
    if extra:
        raise ConfigError("deploy config has unknown keys %s (misspelled? known: %s)" % (", ".join(extra), ", ".join(_REQUIRED + _OPTIONAL)))
    try:
        model = M.chat_model(str(obj["model"]))
        profile = model.profile(str(obj["engine_profile"]))
        embed_model = M.embed_model(str(obj["embed_model"])) if obj.get("embed_model") else None
    except KeyError as e:
        raise ConfigError(str(e.args[0] if e.args else e)) from None
    peers = obj["allowed_peers"]
    if not isinstance(peers, Mapping) or not peers or not all(isinstance(v, str) and v for v in peers.values()):
        raise ConfigError("allowed_peers must be a non-empty {name: address}")
    hosts = sorted("%s=%s" % (k, v) for k, v in peers.items() if not _is_ip(v))
    if hosts:
        # Host names cannot go on the allowlist: the proxy compares the source IP literally (a host name never matches);
        # pfctl resolves host names only at load time, and one unresolvable name fails the whole ruleset;
        # a laptop away from home resolves to an outside address (pitfall docs/pitfalls/client/outside-the-allowlist-is-a-silent-drop.md)
        raise ConfigError("allowed_peers only accepts IP addresses (no host names): %s" % ", ".join(hosts))
    callers: Dict[str, Caller] = {}
    raw_callers = obj["callers"]
    if not isinstance(raw_callers, Mapping) or not raw_callers:
        raise ConfigError("callers must be a non-empty object")
    for name, c in raw_callers.items():
        callers[name] = _caller(str(name), c)
    if not any(not c.probe for c in callers.values()):
        raise ConfigError("at least one real caller (probe=false) is required")
    pm2 = obj["pm2"]
    if not isinstance(pm2, Mapping) or not pm2.get("engine_app") or not pm2.get("proxy_app"):
        raise ConfigError("pm2 needs engine_app / proxy_app")
    ports = [obj["proxy_port"], obj["engine_port"], obj["embed_port"]]
    # ⛔ No silent int(): "abc" would raise a bare ValueError (not ConfigError, the CLI prints a traceback), and
    # "18085" / 18080.5 / true would be silently accepted
    if not all(isinstance(p, int) and not isinstance(p, bool) for p in ports):
        raise ConfigError("proxy_port / engine_port / embed_port must be integers")
    if len(set(ports)) != 3 or not all(0 < p < 65536 for p in ports):
        raise ConfigError("proxy_port / engine_port / embed_port must be three distinct valid ports")
    venv, strata_root, strata_data, strata_cron, omlx_model, omlx_base, omlx_cache, omlx_cache_max = _engine_home(obj, profile.engine, home)
    card = str(obj.get("heavy_lock_holder_card") or "")
    no_yield = obj.get("heavy_lock_no_yield_why_prefixes") or []
    if not isinstance(no_yield, list) or not all(isinstance(x, str) and x for x in no_yield):
        raise ConfigError("heavy_lock_no_yield_why_prefixes must be an array of non-empty strings")
    if (card or no_yield) and not obj.get("heavy_lock_path"):
        raise ConfigError("heavy_lock_holder_card / heavy_lock_no_yield_why_prefixes require heavy_lock_path")
    if no_yield and not card:
        raise ConfigError("heavy_lock_no_yield_why_prefixes is judged from the holder card; heavy_lock_holder_card is required too")
    pf_probes = []
    for x in obj.get("pf_probes") or ():
        if not isinstance(x, Mapping) or not x.get("ssh") or not x.get("addr"):
            raise ConfigError("each pf_probes item needs ssh (alias) and addr (its address)")
        pf_probes.append((str(x["ssh"]), str(x["addr"])))
    web_search = _web_search_backend(obj["web_search"]) if obj.get("web_search") is not None else None
    ws_callers = sorted(n for n, c in callers.items() if c.web_search is not None)
    if ws_callers and web_search is None:
        raise ConfigError("callers %s have web_search rules, but no top-level web_search backend is configured" % ", ".join(ws_callers))
    return Deploy(
        path=path, machine=str(obj["machine"]), repo_dir=_expand(obj["repo_dir"], home),
        lan_addr=str(obj["lan_addr"]), proxy_port=ports[0], engine_port=ports[1], embed_port=ports[2],
        allowed_peers={str(k): str(v) for k, v in peers.items()}, model=model, profile=profile,
        embed_model=embed_model, callers=callers, key_dir=_expand(obj["key_dir"], home),
        usage_dir=_expand(obj["usage_dir"], home), venv_bin=os.path.join(venv, "bin") if venv else "",
        embed_python=os.path.join(_expand(obj["embed_venv"], home), "bin", "python"),
        heavy_lock_path=_expand(obj.get("heavy_lock_path") or "", home),
        heavy_lock_holder_card=_expand(card, home), heavy_lock_no_yield=tuple(no_yield),
        engine_app=str(pm2["engine_app"]), proxy_app=str(pm2["proxy_app"]), home=home, pf_probes=tuple(pf_probes),
        web_search=web_search, strata_root=strata_root, strata_data_dir=strata_data, strata_update_cron=strata_cron,
        omlx_model_dir=omlx_model, omlx_base_path=omlx_base, omlx_cache_dir=omlx_cache,
        omlx_cache_max_size=omlx_cache_max,
        notify_cmd=_notify_cmd(obj.get("notify_cmd"), home))


_CALLER_KEYS = ("default_priority", "max_pending", "embed", "hash_refresh_cmd", "handoff", "probe", "web_search")


def _caller(name: str, c: Mapping) -> Caller:
    if not isinstance(c, Mapping):
        raise ConfigError("caller %s must be an object" % name)
    extra = sorted(k for k in c if k not in _CALLER_KEYS)
    if extra:
        raise ConfigError("caller %s has unknown keys %s (known: %s)" % (name, ", ".join(extra), ", ".join(_CALLER_KEYS)))
    if not name or not all(ch.isalnum() or ch in "-_" for ch in name):
        raise ConfigError("caller name %r may only contain alphanumerics and - _ (it is also the hash file name and usage log dir name)" % name)
    prio = c.get("default_priority")
    if prio not in C.PRIORITIES:
        raise ConfigError("caller %s: default_priority must be one of %s (⛔ no default)" % (name, " / ".join(C.PRIORITIES)))
    mp = c.get("max_pending")
    if not isinstance(mp, int) or isinstance(mp, bool) or mp < 1:
        raise ConfigError("caller %s: max_pending must be a positive integer" % name)
    embed = None
    e = c.get("embed")
    if e is not None:
        if not isinstance(e, Mapping):
            raise ConfigError("caller %s: embed must be an object" % name)
        types = tuple(e.get("input_types") or ())
        if not types or not all(t in C.EMBED_INPUT_TYPE_NAMES for t in types):
            raise ConfigError("caller %s: embed.input_types must be among %s" % (name, " / ".join(C.EMBED_INPUT_TYPE_NAMES)))
        default = str(e.get("default") or "")
        if default and default not in types:
            raise ConfigError("caller %s: embed.default must be one of input_types" % name)
        emp = e.get("max_pending")
        if not isinstance(emp, int) or isinstance(emp, bool) or emp < 1:
            raise ConfigError("caller %s: embed.max_pending must be a positive integer" % name)
        embed = EmbedRule(types, default, emp)
    cmd = c.get("hash_refresh_cmd")
    if cmd is not None and (not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd)):
        raise ConfigError("caller %s: hash_refresh_cmd must be a non-empty string array (argv)" % name)
    probe = bool(c.get("probe"))
    ws = _web_search_rule(name, c["web_search"]) if c.get("web_search") is not None else None
    if probe and (cmd or c.get("handoff") or embed is not None or ws is not None):
        raise ConfigError("probe caller %s may only have a priority and a quota (its hash is written at run time)" % name)
    return Caller(name, str(prio), int(mp), embed, tuple(cmd) if cmd else None, bool(c.get("handoff")), probe,
                  web_search=ws)


def load(path: str, *, home: Optional[str] = None) -> Deploy:
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
    except OSError as e:
        raise ConfigError("cannot read deploy config %s: %s" % (path, e)) from None
    except ValueError as e:
        raise ConfigError("deploy config %s is not valid JSON: %s" % (path, e)) from None
    home = home if home is not None else os.path.expanduser("~")
    return parse(obj, path=os.path.abspath(path), home=home)


#: Where the deploy config comes from: command-line `--config` > env `CONFIG_ENV`; neither = not given (⛔ never guessed from the host name).
CONFIG_ENV = "LOCAL_LLM_DEPLOY"


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def resolve_path(explicit: str = "", env: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """-> `(path, source)`; source = flag / env / "" (neither given). ⛔ Never guess from the host name: not given means not
    given (the service does not start and says what to provide)."""
    if explicit:
        return explicit, "flag"
    e = os.environ if env is None else env
    v = str(e.get(CONFIG_ENV) or "").strip()
    if v:
        return v, "env"
    return "", ""


def problems(d: Deploy) -> List[str]:
    """Things in the deploy config that "start but are off" (pure function; the health check reports DRIFT)."""
    out: List[str] = []
    pp = M.peak_problem(d.profile, d.model.context_window)
    if pp:
        out.append("resident profile's peak memory is unusable: " + pp + " (the memory budget would be under-reserved; "
                   "re-measure under the new window and update the model profile)")
    if d.lan_addr not in d.allowed():
        out.append("the host's own LAN address %s is not in allowed_peers (local callers coming in via the LAN address get 403)" % d.lan_addr)
    if d.web_search is not None and not d.web_search_callers():
        out.append("a web_search backend is configured, but no caller has a callers.<name>.web_search rule (nobody can use it)")
    return out
