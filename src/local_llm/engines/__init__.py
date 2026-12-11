# -*- coding: utf-8 -*-
"""local_llm.engines -- inference engine adapters (one file per engine + one line in the registry).

Each adapter provides (pure functions):
- `argv(model, profile, *, home, venv_bin, host, port, engine_key, slots[, dirs])` -> `(argv, extra env)`: the exact
  command that starts the server;
- `settings_want(model, profile)` -> what `current` of the running engine's `GET /v1/settings` **should** contain (only
  settings passed via env and invisible on the command line; the command line itself is compared by
  `local_llm.serve.health.argv_drift`). Engines without this endpoint -> {} (nothing to compare).
- optional `files(...)` -> `{path: content}`: files to write before starting (Strata's run config; written atomically
  by `serve engine`, compared against the on-disk copy by the health check);
  optional `required_paths(...)` / `cwd(...)`: files that must exist before starting, and the server's working
  directory. Neither mlx adapter has them (= no files, no directory change).
- `dirs` = engine directories from the deploy config for this host (Strata: `{"root", "data_dir"}`; mlx engines do
  not use it, `{}`).

Engines listen on loopback only; the key is supplied by the proxy (`serve.keys.ensure_engine_key`); engines are never
exposed to the LAN.
"""
from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Tuple

from local_llm.engines import mlx_dspark, mlx_vlm, omlx, strata_inkling
from local_llm.models import ChatModel, EngineProfile

#: Registry: `EngineProfile.engine` -> adapter module.
ENGINES = {"mlx_vlm": mlx_vlm, "mlx_dspark": mlx_dspark, "omlx": omlx, "strata_inkling": strata_inkling}
#: Engines that need a `strata` directory block in the deploy config (`deploycfg.parse` requires `strata` for them and
#: waives `venv`).
STRATA_ENGINES = ("strata_inkling",)
#: Engines that need an `omlx` directory block in the deploy config (`deploycfg.parse` requires both `venv` and `omlx`).
OMLX_ENGINES = ("omlx",)
#: Engines whose `argv()` takes the `dirs` argument.
DIR_ENGINES = STRATA_ENGINES + OMLX_ENGINES


def adapter(name: str):
    if name not in ENGINES:
        raise KeyError("unknown engine %r (known: %s)" % (name, ", ".join(ENGINES)))
    return ENGINES[name]


def pin_dirs(profile: EngineProfile, dirs: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Before one engine start, pin "the currently active version" into `dirs` (Strata: `control` = the directory from
    `strata_inkling.control_now`); argv / files / working dir / required paths then all read this copy => one engine
    start never mixes paths from two Control versions (if someone runs `strata update` midway). Other engines are
    returned unchanged. Missing `root` -> ValueError."""
    out = dict(dirs or {})
    if profile.engine in STRATA_ENGINES and dirs:
        out["control"] = strata_inkling.control_now(strata_inkling.need_dir(out, "root")).dir
    return out


def argv(model: ChatModel, profile: EngineProfile, *, home: str, venv_bin: str, host: str, port: int,
         engine_key: str, slots: int, dirs: Optional[Mapping[str, str]] = None) -> Tuple[List[str], Dict[str, str]]:
    a = adapter(profile.engine)
    kw = dict(home=home, venv_bin=venv_bin, host=host, port=port, engine_key=engine_key, slots=slots)
    if profile.engine in DIR_ENGINES:
        kw["dirs"] = dict(dirs or {})
    return a.argv(model, profile, **kw)


def files(model: ChatModel, profile: EngineProfile, *, host: str, port: int, slots: int,
          dirs: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    a = adapter(profile.engine)
    if not hasattr(a, "files"):
        return {}
    return a.files(model, profile, host=host, port=port, slots=slots, dirs=dict(dirs or {}))


def required_paths(model: ChatModel, profile: EngineProfile, dirs: Optional[Mapping[str, str]] = None) -> List[str]:
    a = adapter(profile.engine)
    return a.required_paths(model, profile, dict(dirs or {})) if hasattr(a, "required_paths") else []


def cwd(model: ChatModel, profile: EngineProfile, dirs: Optional[Mapping[str, str]] = None) -> str:
    """Working directory of the server process ("" = unchanged, inherit the caller's)."""
    a = adapter(profile.engine)
    return a.cwd(model, profile, dict(dirs or {})) if hasattr(a, "cwd") else ""


def settings_want(model: ChatModel, profile: EngineProfile) -> Dict[str, object]:
    return adapter(profile.engine).settings_want(model, profile)


def ps_title(profile) -> str:
    """Whether the engine rewrites its `ps` command line with `setproctitle`: if so, the process name (e.g.
    `"omlx-server"`), else `""`."""
    return str(getattr(adapter(profile.engine), "PS_TITLE", "") or "")


def live_settings_want(model, profile, *, host: str, port: int, slots: int, dirs: Mapping[str, str]) -> Dict[str, object]:
    """Expected non-sensitive startup args the engine saves to a local JSON (e.g. oMLX `<base_path>/settings.json`);
    `{}` if the engine has no such mechanism."""
    fn = getattr(adapter(profile.engine), "live_settings_want", None)
    return fn(model, profile, host=host, port=port, slots=slots, dirs=dirs) if fn else {}


def read_live_settings(profile, dirs: Mapping[str, str]):
    """Read back the non-sensitive startup args the engine saved (never reads key fields); no such mechanism or
    unreadable -> None."""
    mod = adapter(profile.engine)
    path_fn = getattr(mod, "settings_json_path", None)
    ext_fn = getattr(mod, "extract_live_settings", None)
    if not path_fn or not ext_fn:
        return None
    try:
        with open(path_fn(dirs), encoding="utf-8") as fh:
            raw = fh.read()
    except (OSError, ValueError):
        return None
    return ext_fn(raw)
