# -*- coding: utf-8 -*-
"""Adapter for running Inkling-2-Mini on Strata (github.com/Niko1221/Strata): this repo writes a run config and `execve`s
into Strata's own Python server (`<Control dir>/serve/server.py --engine strata --config <run config>`), which then
starts the `strata-inkling` engine process.

Why it is started this way (2026-11-29 on friday: read the 0.2.23 source + measured; docs/models/inkling-2-mini-sq20.md):
- **The run config is written by this repo** (`files`): model files, window, vision, draft and parallelism are all
  computed from the model profile + deploy config; the one written by `strata install` is never used (it is setup's
  default and gets rewritten on upgrade / reinstall, which would break this repo's health check). File name
  `local-llm-<model id>.json`, next to Strata's `install/` but deliberately not named `strata-*.json`
  (`strata models list` only recognizes that name, so it will not mistake it for an installed model).
- `"reasoning_effort": "none"` in the run config = requests without an effort (Anthropic-style paths, legacy calls that
  bypass translation) do not think either; OpenAI-style paths are translated by the proxy (`models.engine_body`);
  both layers are in place.
- `exe = component:strata-inkling`: resolves to the **newest installed** engine at every start (once the auto-updater
  installs a new version, an engine restart picks it up; rollback = delete the new version).
- Strata's Python / server use the real path of **the currently active Control** (versioned; decided by `control_now`,
  both layouts supported): after a Control upgrade and before the engine restarts, the health check's `[argv]` sees a
  different version -> PENDING.
- The key goes via env `STRATA_API_KEY` (not visible in ps): once a key is set, `/v1/*` requires Bearer; `/health` does not.
- `--offline`: never downloads images from external links, never starts MCP / tool subprocesses (caller images are
  always data URLs; tools are executed by the caller).
- `--parallel` = number of slots the proxy lets through (on a Mac Inkling runs one at a time + FIFO; the queue lives in
  the proxy).
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
from typing import Dict, List, Mapping, Optional, Tuple

#: Upper bound for Strata to finish in-flight requests on shutdown (seconds; `server.py --shutdown-timeout`). Must be
#: smaller than the kill_timeout pm2 gives the engine (30s).
SHUTDOWN_TIMEOUT_S = 20


def _need(dirs: Mapping[str, str], key: str) -> str:
    v = str((dirs or {}).get(key) or "")
    if not v:
        raise ValueError("the Strata engine needs strata.%s in the deploy config (no default)" % key)
    return v


# ── The currently active Control ──────────────────────────────────────────────────────
def parse_version(v) -> Optional[Tuple[int, ...]]:
    """"0.1.70" / "0.1.70-macos-arm64-metal" -> (0, 1, 70); unrecognized -> None (shared by Strata version strings and
    component directory names)."""
    m = re.match(r"^v?(\d+(?:\.\d+)*)", str(v or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


#: Folder-name and version syntax in the Control pointer: copied from Strata `strata_cli/handover.py` (`_FOLDER` /
#: `_VERSION`). The folder must never escape `components/control/`.
_FOLDER = re.compile(r"^[\w.+-]+$")
_VERSION = re.compile(r"^[0-9]+(\.[0-9]+){1,3}(-[0-9A-Za-z][0-9A-Za-z.]*)?$")
#: A Control version is "complete" = all of these exist + a `strata_control/` directory + an executable interpreter
#: (Strata checks the first two and the directory before handing over, and falls back to the terminal version if the
#: interpreter cannot execve; `serve/server.py` is what this repo execs, so it cannot start without it -- an extra
#: requirement of this repo that Strata does not check).
CONTROL_PARTS = (("python", "bin", "python3"), ("strata.py",), ("serve", "server.py"))
#: The item in `CONTROL_PARTS` that must be executable (the interpreter).
CONTROL_EXEC = ("python", "bin", "python3")


def version_key(text) -> Optional[tuple]:
    """Version comparison key Strata uses when handing over (copied from `strata_cli/handover.py::version_key`: strict
    syntax, padded to 4 parts, pre-releases sort before the release of the same number); unrecognized -> None.
    Handover decisions use only this; `parse_version` is lenient (also accepts component dir names like
    `0.1.70-macos-arm64-metal`) and is used only by the auto-updater to compare against the feed."""
    if not isinstance(text, str) or not _VERSION.fullmatch(text.strip()):
        return None
    base, dash, pre = text.strip().partition("-")
    parts = [int(x) for x in base.split(".")]
    if not dash:
        return tuple(parts + [0] * (4 - len(parts))) + ((1, ()),)
    m = re.match(r"([A-Za-z]*)\.?([0-9]*)", pre)
    word, number = (m.group(1).lower(), int(m.group(2) or 0)) if m else ("", 0)
    rank = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2}.get(word, 3)
    return tuple(parts + [0] * (4 - len(parts))) + ((0, (rank, number)),)


@dataclasses.dataclass(frozen=True)
class Control:
    dir: str                       # real path of that version (versioned)
    version: Optional[str]         # unrecognized -> None
    layout: str                    # terminal (`<root>/terminal/current` symlink) / components (`components/control/active.json` pointer)
    problem: Optional[str] = None  # pointer names a Control version that is unusable (incomplete / unreadable version / escapes the dir) -> reason;
    #                              this repo does not use it (Strata checks less than this repo does, see `CONTROL_PARTS`)
    claimed: Optional[str] = None  # when there is a problem: the version the pointer claims
    stuck: Optional[str] = None    # pointer exists but the terminal version never hands over (own version unreadable / source tree) -> reason:
    #                              nothing installed behind the pointer can ever be used


class _Disk:
    """Default file I/O for `control_now`; `serve/strataupdate.Env` has the same four methods (tests swap in fakes)."""

    @staticmethod
    def realpath(path: str) -> str:
        return os.path.realpath(path)

    @staticmethod
    def read_text(path: str) -> Optional[str]:
        try:
            with open(path, encoding="utf-8-sig") as fh:
                return fh.read()
        except (OSError, ValueError):
            return None

    @staticmethod
    def isfile(path: str) -> bool:
        return os.path.isfile(path)

    @staticmethod
    def isdir(path: str) -> bool:
        return os.path.isdir(path)

    @staticmethod
    def isexec(path: str) -> bool:
        return os.access(path, os.X_OK)


def control_pointer_path(root: str) -> str:
    return os.path.join(root, "components", "control", "active.json")


def control_whole(io, folder: str) -> bool:
    """Whether this Control directory is complete (`CONTROL_PARTS` + `strata_control/` + executable interpreter; shared by
    the handover rule and rollback)."""
    return (all(io.isfile(os.path.join(folder, *p)) for p in CONTROL_PARTS) and io.isdir(os.path.join(folder, "strata_control"))
            and io.isexec(os.path.join(folder, *CONTROL_EXEC)))


def _folder_version(io, folder: str) -> Optional[str]:
    """Version recorded in the directory: `VERSION`, falling back to `BUNDLE.json` version (Strata `find_target` order);
    neither valid -> None."""
    v = (io.read_text(os.path.join(folder, "VERSION")) or "").strip()
    if version_key(v):
        return v
    try:
        b = json.loads(io.read_text(os.path.join(folder, "BUNDLE.json")) or "")
    except ValueError:
        return None
    bv = b.get("version") if isinstance(b, dict) else None
    return bv.strip() if version_key(bv) else None


def _claim(ptr: Mapping) -> Optional[str]:
    v = ptr.get("version")
    return v.strip() if isinstance(v, str) and v.strip() else None


def control_now(root: str, io=None) -> Control:
    """The Control version Strata **actually uses** right now (pure decision; I/O via `io`). Two layouts:
    - old: `strata update` swaps the `<root>/terminal/current` symlink -> Control = the directory it points to;
    - new (observed from Strata 0.2.24 / Control 0.1.72): `strata update` installs the new Control into
      `<root>/components/control/<folder>/` and writes the pointer `components/control/active.json`; `terminal/` is no
      longer touched; the `strata` on PATH (the terminal version) checks the pointer at startup and hands over if eligible.
    Eligibility mirrors Strata's `strata_cli/handover.py::find_target` (key `version_key`; the version in the directory
    wins over the one in the pointer); this repo additionally requires `serve/server.py` (`CONTROL_PARTS`; Strata does not
    check it => Strata's CLI still hands over to a version missing it, but this repo's engine cannot use it, so record a
    `problem`). Terminal version with unreadable VERSION / a source tree = Strata never hands over -> with a pointer,
    record `stuck` (upgrading Control can never take effect); its `version` falls back to the dir name, for reporting only.
    Do not look only at `terminal/current`: in the new layout it stays at the originally installed version forever
    (hit on friday 2026-12-02: after an upgrade it read back 0.1.70, concluded "not switched", and stopped the engine
    twice for nothing)."""
    io = io or _Disk
    term = io.realpath(os.path.join(root, "terminal", "current"))
    have = (io.read_text(os.path.join(term, "VERSION")) or "").strip()
    shown = have if version_key(have) else os.path.basename(term.rstrip("/"))
    terminal = Control(term, shown if parse_version(shown) else None, "terminal")
    try:
        ptr = json.loads(io.read_text(control_pointer_path(root)) or "")
    except ValueError:
        return terminal
    if not isinstance(ptr, dict):
        return terminal
    if version_key(have) is None or io.isdir(os.path.join(term, ".git")):
        why = "the terminal version (%s) %s, so Strata does not hand over" % (
            term, "is a source tree" if version_key(have) else "has an unreadable VERSION")
        return dataclasses.replace(terminal, stuck=why)
    base = os.path.join(root, "components", "control")
    name = ptr.get("folder")
    if not isinstance(name, str) or not _FOLDER.fullmatch(name) or name in (".", ".."):
        return dataclasses.replace(terminal, problem="pointer folder %r is not inside the control directory" % (name,), claimed=_claim(ptr))
    folder = io.realpath(os.path.join(base, name))
    if os.path.dirname(folder) != io.realpath(base):
        return dataclasses.replace(terminal, problem="pointer folder %s escapes the control directory" % folder, claimed=_claim(ptr))
    ver = _folder_version(io, folder) or _claim(ptr)
    if version_key(ver) is None:
        return dataclasses.replace(terminal, problem="cannot read the version of the pointer's Control (%r)" % (ver,), claimed=ver) if ver else terminal
    if version_key(ver) <= version_key(have):
        return terminal
    if not control_whole(io, folder):
        return dataclasses.replace(terminal, problem="Control %s (%s) is incomplete: missing interpreter (or not executable) / strata.py / serve/server.py / strata_control"
                                   % (ver, folder),
                                   claimed=_claim(ptr) or ver)
    return Control(folder, ver, "components")


def control_dir(dirs: Mapping[str, str]) -> str:
    """Real path of the currently active Strata Control: `dirs["control"]` (pinned once per engine start by
    `engines.pin_dirs`) first; if not pinned, computed now via `control_now`."""
    return str(dirs.get("control") or "") or control_now(_need(dirs, "root")).dir


#: Used by `engines.pin_dirs` (a missing key still raises ValueError; no default).
need_dir = _need


def run_config_path(model, dirs: Mapping[str, str]) -> str:
    return os.path.join(_need(dirs, "root"), "install", "local-llm-%s.json" % model.id)


def engine_log_path(model, dirs: Mapping[str, str]) -> str:
    return os.path.join(_need(dirs, "root"), "install", "local-llm-%s.log" % model.id)


def model_path(model, dirs: Mapping[str, str], rel: str) -> str:
    return os.path.join(_need(dirs, "data_dir"), rel)


def run_config(model, profile, *, port: int, host: str, slots: int, dirs: Mapping[str, str]) -> Dict[str, object]:
    """The run config this repo writes for Strata (pure; key names follow the one Strata setup writes)."""
    b = model.strata
    if b is None:
        raise ValueError("model %s is not installed by Strata (no strata profile); cannot start the strata_inkling engine" % model.id)
    args: List[str] = ["--native", model_path(model, dirs, b.model), "--max-context", str(int(model.context_window))]
    if profile.vision and b.vision:
        args += ["--vision", model_path(model, dirs, b.vision)]
    term = control_dir(dirs)
    return {"exe": b.exe, "args": args, "cwd": term, "tokenizer": model_path(model, dirs, b.tokenizer),
            "model_name": model.id, "arch": b.arch, "log": engine_log_path(model, dirs), "lib_dirs": [],
            "port": int(port), "host": host, "drafting": "dflash2" if profile.speculative else "off",
            "parallel": int(slots), "backend": "metal", "open_browser": False,
            "reasoning_effort": model.wire.off if model.wire is not None else "none"}


def files(model, profile, *, host: str, port: int, slots: int, dirs: Mapping[str, str]) -> Dict[str, str]:
    """Files to write before starting the engine -> `{path: content}` (pure; written atomically by `serve engine`)."""
    cfg = run_config(model, profile, port=port, host=host, slots=slots, dirs=dirs)
    return {run_config_path(model, dirs): json.dumps(cfg, ensure_ascii=False, indent=1, sort_keys=True) + "\n"}


def required_paths(model, profile, dirs: Mapping[str, str]) -> List[str]:
    """Files / directories that must exist before starting (`serve engine` exits rc 3 naming what is missing; never let
    Strata fail halfway through startup)."""
    b = model.strata
    out = [os.path.join(control_dir(dirs), "python", "bin", "python3"), os.path.join(control_dir(dirs), "serve", "server.py"),
           model_path(model, dirs, b.model), model_path(model, dirs, b.tokenizer)]
    if profile.vision and b.vision:
        out.append(model_path(model, dirs, b.vision))
    if profile.speculative:
        out.append(model_path(model, dirs, b.drafter))
    return out


def argv(model, profile, *, home: str, venv_bin: str, host: str, port: int, engine_key: str, slots: int,
         dirs: Mapping[str, str]) -> Tuple[List[str], Dict[str, str]]:
    del home, venv_bin  # Strata's interpreter and server both live in its own Control directory
    term = control_dir(dirs)
    out = [os.path.join(term, "python", "bin", "python3"), os.path.join(term, "serve", "server.py"),
           "--engine", "strata", "--config", run_config_path(model, dirs), "--host", host, "--port", str(port),
           "--parallel", str(int(slots)), "--offline", "--shutdown-timeout", str(SHUTDOWN_TIMEOUT_S)]
    return out, {"STRATA_API_KEY": engine_key, "HF_HUB_OFFLINE": "1"}


def cwd(model, profile, dirs: Mapping[str, str]) -> str:
    """Working directory of the server process (Strata's run-<model>.sh cds into the Control dir first; relative paths
    resolve against it)."""
    del model, profile
    return control_dir(dirs)


def settings_want(model, profile) -> Dict[str, object]:
    """Strata has no `GET /v1/settings`; settings passed via files are compared by the health check against the run
    config (`files`)."""
    del model, profile
    return {}


def is_ready(health: dict) -> bool:
    """`GET /health` -> ready or not (Strata: status=ok and loaded is true; `service` = strata)."""
    return health.get("status") == "ok" and health.get("loaded") is True
