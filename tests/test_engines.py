# -*- coding: utf-8 -*-
"""Engine adapters (`local_llm.engines`): the server command line + env, the `/v1/settings` the health check compares, readiness rules.

Expected command lines are **hand-written full literals** (never derived from the code under test): every segment is a trade-off
measured on friday (see the header comments of engines/*.py); changing any segment must be a deliberate change here.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from local_llm import engines as EN  # noqa: E402
from local_llm import models as M  # noqa: E402
from local_llm.engines import mlx_dspark, mlx_vlm, omlx, strata_inkling  # noqa: E402

MODEL = M.chat_model("qwen3.8-27b-8bit")
KW = dict(home="/h", venv_bin="/v/bin", host="127.0.0.1", port=18081, engine_key="SECRET", slots=1)


def test_vlm_dflash2_argv_and_env_exactly():
    """Name the Break: missing `--max-kv-size` (= native 262K) / missing `--max-num-seqs` (two simultaneous requests share one prefill batch) /
    missing `--prefill-step-size` (chunk back to 2048, interactive waits longer) / key in argv (visible in ps) / APC on disk / missing HF_HUB_OFFLINE -> red."""
    argv, env = EN.argv(MODEL, MODEL.profile("vlm-dflash2"), **KW)
    assert argv == ["/v/bin/mlx_vlm.server", "--model", "/h/models/Qwen3.8-27B-8bit", "--host", "127.0.0.1",
                    "--port", "18081", "--max-kv-size", "65536", "--max-num-seqs", "1", "--prefill-step-size", "512",
                    "--draft-model", "/h/models/Qwen3.8-27B-DFlash2", "--draft-kind", "dflash"]
    assert env == {"HF_HUB_OFFLINE": "1", "MLX_VLM_SERVER_API_KEY": "SECRET", "APC_ENABLED": "1",
                   "APC_DISK_ENABLED": "0", "APC_CHECKPOINT_ENTRIES": "8", "APC_MEMORY_MAX_GB": "12.0"}


def test_vlm_without_speculation_has_no_draft_model():
    argv, env = EN.argv(MODEL, MODEL.profile("vlm"), **KW)
    assert argv == ["/v/bin/mlx_vlm.server", "--model", "/h/models/Qwen3.8-27B-8bit", "--host", "127.0.0.1",
                    "--port", "18081", "--max-kv-size", "65536", "--max-num-seqs", "1", "--prefill-step-size", "512"]
    assert env["MLX_VLM_SERVER_API_KEY"] == "SECRET" and "SECRET" not in argv


def test_dspark_dflash2_argv_and_env_exactly():
    """mlx-dspark only accepts the `--api-key` flag (the health check masks the value). Name the Break: missing `--no-thinking` / missing drafter -> red."""
    argv, env = EN.argv(MODEL, MODEL.profile("dspark-dflash2"), **KW)
    assert argv == ["/v/bin/mlx-dspark", "serve", "--model", "/h/models/Qwen3.8-27B-8bit", "--mode", "dflash",
                    "--host", "127.0.0.1", "--port", "18081", "--api-key", "SECRET", "--context-window", "65536",
                    "--no-thinking", "--drafter", "/h/models/Qwen3.8-27B-DFlash2"]
    assert env == {"HF_HUB_OFFLINE": "1"}


def test_dspark_baseline_argv_exactly():
    argv, _env = EN.argv(MODEL, MODEL.profile("dspark-baseline"), **KW)
    assert argv == ["/v/bin/mlx-dspark", "serve", "--model", "/h/models/Qwen3.8-27B-8bit", "--mode", "baseline",
                    "--host", "127.0.0.1", "--port", "18081", "--api-key", "SECRET", "--context-window", "65536",
                    "--no-thinking"]


def test_vlm_engine_takes_as_many_sequences_as_the_proxy_has_slots():
    """(ported from "the engine, like the proxy, runs one at a time") Name the Break: `--max-num-seqs` hard-coded instead of following slots -> the slots=3 case goes red."""
    argv, _ = EN.argv(MODEL, MODEL.profile("vlm-dflash2"), **dict(KW, slots=3))
    assert argv[argv.index("--max-num-seqs") + 1] == "3"


def test_vlm_engine_prefills_in_chunks_shorter_than_the_engine_default():
    """Interactive preemption waits for the preempted request to finish its current prefill chunk => chunk length = how long Gideon waits. 2048 = mlx-vlm default
    (copied by hand from mlx_vlm/generate/common.py). Name the Break: no `--prefill-step-size` / given but not shorter than the default -> red."""
    for name in ("vlm", "vlm-dflash2"):
        argv, _env = EN.argv(MODEL, MODEL.profile(name), **KW)
        assert int(argv[argv.index("--prefill-step-size") + 1]) < 2048


def test_engine_env_and_the_settings_check_carry_the_same_declaration():
    """The engine starts from env and the health check compares `settings_want` -- two separate copies would mean "declaration changed, check compares another number".
    Name the Break: env hard-codes a value different from settings_want / a setting is missing / dspark profiles get compared too -> red."""
    want = EN.settings_want(MODEL, MODEL.profile("vlm-dflash2"))
    assert want == {"apc_enabled": True, "apc_disk_enabled": False, "apc_checkpoint_entries": 8,
                    "apc_memory_max_gb": 12.0}
    _argv, env = EN.argv(MODEL, MODEL.profile("vlm-dflash2"), **KW)
    reported = {"apc_enabled": env["APC_ENABLED"] == "1", "apc_disk_enabled": env["APC_DISK_ENABLED"] == "1",
                "apc_checkpoint_entries": int(env["APC_CHECKPOINT_ENTRIES"]),
                "apc_memory_max_gb": float(env["APC_MEMORY_MAX_GB"])}
    assert reported == want
    assert EN.settings_want(MODEL, MODEL.profile("dspark-dflash2")) == {}
    assert "APC_CHECKPOINT_ENTRIES" not in EN.argv(MODEL, MODEL.profile("dspark-dflash2"), **KW)[1]


def test_a_model_without_apc_parameters_does_not_turn_apc_on():
    no_apc = dataclasses.replace(MODEL, apc=None)
    _argv, env = EN.argv(no_apc, no_apc.profile("vlm"), **KW)
    assert env == {"HF_HUB_OFFLINE": "1", "MLX_VLM_SERVER_API_KEY": "SECRET"}
    assert EN.settings_want(no_apc, no_apc.profile("vlm")) == {}


def test_a_speculative_profile_without_a_drafter_refuses():
    no_draft = dataclasses.replace(MODEL, drafter=None)
    for name in ("vlm-dflash2", "dspark-dflash2"):
        with pytest.raises(ValueError):
            EN.argv(no_draft, no_draft.profile(name), **KW)


def test_unknown_engine_is_a_key_error():
    with pytest.raises(KeyError):
        EN.adapter("llama.cpp")


def test_is_ready_per_engine_by_hand():
    """Each engine reports readiness differently on `/health`. Name the Break: both adapters share one rule -> one side is never "ready" -> red."""
    assert mlx_vlm.is_ready({"status": "healthy", "loaded_model": "/h/models/x"}) is True
    assert mlx_vlm.is_ready({"status": "healthy", "loaded_model": None}) is False
    assert mlx_vlm.is_ready({"status": "ok"}) is False
    assert mlx_dspark.is_ready({"status": "ok"}) is True
    assert mlx_dspark.is_ready({"status": "healthy"}) is False


# ═══════════ Strata(Inkling-2-Mini)═══════════
INK = M.chat_model("inkling-2-mini-sq20")


def _strata_tree(tmp_path, version="0.1.70"):
    """A fake Strata directory: `terminal/current` -> `terminal/<version>` (a real symlink; the adapter must resolve its real path)."""
    root = tmp_path / "strata"
    term = root / "terminal" / version
    (term / "python" / "bin").mkdir(parents=True)
    (term / "serve").mkdir()
    os.symlink(str(term), str(root / "terminal" / "current"))
    return {"root": str(root), "data_dir": str(tmp_path / "models")}, str(term)


def test_strata_argv_and_env_exactly(tmp_path):
    """Name the Break: key in argv (visible in ps) / using the `terminal/current` symlink instead of the versioned real path (health check misses Control upgrades) /
    missing `--offline` (the engine would fetch images from external links) / `--parallel` not following slots / shutdown drain longer than pm2 kill_timeout -> red."""
    dirs, term = _strata_tree(tmp_path)
    argv, env = EN.argv(INK, INK.profile("strata-metal"), **dict(KW, dirs=dirs))
    assert argv == [term + "/python/bin/python3", term + "/serve/server.py", "--engine", "strata",
                    "--config", dirs["root"] + "/install/local-llm-inkling-2-mini-sq20.json",
                    "--host", "127.0.0.1", "--port", "18081", "--parallel", "1", "--offline", "--shutdown-timeout", "20"]
    assert env == {"STRATA_API_KEY": "SECRET", "HF_HUB_OFFLINE": "1"} and "SECRET" not in " ".join(argv)
    assert strata_inkling.SHUTDOWN_TIMEOUT_S < 30          # kill_timeout in deploy/friday/ecosystem.config.js


def test_strata_run_config_exactly(tmp_path):
    """The run config this repo writes for Strata. Name the Break: window not following the model profile (64K) / vision file missing / draft not off (Strata leaves it off by default on M5 Pro) /
    "no effort = no thinking" not written (Anthropic-style paths would think at low) / file named strata-*.json (strata models list would treat it as an installed model) -> red."""
    dirs, term = _strata_tree(tmp_path)
    got = EN.files(INK, INK.profile("strata-metal"), host="127.0.0.1", port=18081, slots=1, dirs=dirs)
    path = dirs["root"] + "/install/local-llm-inkling-2-mini-sq20.json"
    assert list(got) == [path]
    m = dirs["data_dir"] + "/models/inkling-2-mini/"
    assert json.loads(got[path]) == {
        "exe": "component:strata-inkling",
        "args": ["--native", m + "Inkling-2-Mini-SQv2-20.strata", "--max-context", "65536",
                 "--vision", m + "Inkling-2-Mini-Vision-v2.strata"],
        "cwd": term, "tokenizer": dirs["data_dir"] + "/packs/inkling-2-mini-sq-20/tokenizer",
        "model_name": "inkling-2-mini-sq20", "arch": "inkling2_loop",
        "log": dirs["root"] + "/install/local-llm-inkling-2-mini-sq20.log", "lib_dirs": [], "port": 18081,
        "host": "127.0.0.1", "drafting": "off", "parallel": 1, "backend": "metal", "open_browser": False,
        "reasoning_effort": "none"}
    assert not os.path.basename(path).startswith("strata-")


def test_strata_required_paths_and_cwd(tmp_path):
    dirs, term = _strata_tree(tmp_path)
    m = dirs["data_dir"]
    assert EN.required_paths(INK, INK.profile("strata-metal"), dirs) == [
        term + "/python/bin/python3", term + "/serve/server.py", m + "/models/inkling-2-mini/Inkling-2-Mini-SQv2-20.strata",
        m + "/packs/inkling-2-mini-sq-20/tokenizer", m + "/models/inkling-2-mini/Inkling-2-Mini-Vision-v2.strata"]
    assert EN.cwd(INK, INK.profile("strata-metal"), dirs) == term
    assert EN.files(MODEL, MODEL.profile("vlm-dflash2"), host="127.0.0.1", port=1, slots=1) == {}
    assert EN.required_paths(MODEL, MODEL.profile("vlm-dflash2")) == [] and EN.cwd(MODEL, MODEL.profile("vlm")) == ""


def _control_component(root, folder, *, version=None, whole=True, pointer=True, claim=None, executable=True):
    """New layout: `components/control/<folder>/` (VERSION holds `version`) + pointer `components/control/active.json` (`claim` = version written in the pointer).
    `executable=False`: the interpreter exists but is not executable (Strata's handover execve fails and falls back to terminal)."""
    c = os.path.join(root, "components", "control", folder)
    os.makedirs(os.path.join(c, "python", "bin"))
    os.makedirs(os.path.join(c, "strata_control"))
    files = ["python/bin/python3", "strata.py"] + (["serve/server.py"] if whole else [])
    for rel in files:
        os.makedirs(os.path.dirname(os.path.join(c, rel)) or c, exist_ok=True)
        open(os.path.join(c, rel), "w").close()
    os.chmod(os.path.join(c, "python", "bin", "python3"), 0o755 if executable else 0o644)
    if version is not None:
        with open(os.path.join(c, "VERSION"), "w") as fh:
            fh.write(version + "\n")
    if pointer:
        with open(os.path.join(root, "components", "control", "active.json"), "w") as fh:
            json.dump({"version": claim or version or folder, "folder": folder, "sha256": "ab" * 32}, fh)
    return c


def test_strata_control_follows_the_components_pointer(tmp_path):
    """From Strata 0.2.24 (Control 0.1.72) `strata update` installs the new Control into `components/control/<version>/` and writes `active.json`; `terminal/` is no longer touched.
    Name the Break: looking only at `terminal/current` (the engine always runs the originally installed server.py, upgrades do nothing; the auto-updater reads back the old version and concludes "not switched") -> red."""
    dirs, term = _strata_tree(tmp_path)
    with open(os.path.join(term, "VERSION"), "w") as fh:
        fh.write("0.1.70\n")
    c = _control_component(dirs["root"], "0.1.72", version="0.1.72")
    assert strata_inkling.control_now(dirs["root"]) == strata_inkling.Control(c, "0.1.72", "components")
    argv, _env = EN.argv(INK, INK.profile("strata-metal"), **dict(KW, dirs=dirs))
    assert argv[:2] == [c + "/python/bin/python3", c + "/serve/server.py"]
    assert EN.cwd(INK, INK.profile("strata-metal"), dirs) == c
    got = EN.files(INK, INK.profile("strata-metal"), host="127.0.0.1", port=18081, slots=1, dirs=dirs)
    assert json.loads(list(got.values())[0])["cwd"] == c


#: (case, terminal VERSION (None = no such file), expected "terminal" / "components", expect a problem?, expect stuck?)
_HANDOVER_CASES = [
    ("older", "0.1.70", "terminal", False, False),
    ("equal", "0.1.70", "terminal", False, False),
    ("four-part-equal", "0.1.72", "terminal", False, False),       # 0.1.72.0 == 0.1.72 (padded to 4 parts)
    ("prerelease-below-release", "0.1.70", "terminal", False, False),  # 0.1.70-rc1 < 0.1.70
    ("release-above-prerelease", "0.1.72-rc1", "components", False, False),
    ("bundle-json-version", "0.1.70", "components", False, False),   # no VERSION; BUNDLE.json says 0.1.72
    ("terminal-without-version", None, "terminal", False, True),   # terminal version undecidable -> Strata does not hand over (nothing behind the pointer is usable)
    ("source-tree", "0.1.70", "terminal", False, True),            # terminal is a source tree (has .git) -> Strata does not hand over
    ("incomplete", "0.1.70", "terminal", True, False),
    ("not-executable", "0.1.70", "terminal", True, False),         # interpreter present but not executable: handover execve fails, falls back to terminal
    ("unreadable-version", "0.1.70", "terminal", True, False),     # both the dir VERSION and the pointer version are malformed
    ("escapes", "0.1.70", "terminal", True, False),
    ("symlink-escapes", "0.1.70", "terminal", True, False),
    ("bad-json", "0.1.70", "terminal", False, False),
    ("version-file-wins", "0.1.70", "terminal", False, False),     # dir VERSION 0.1.69, pointer claims 0.1.99
]


@pytest.mark.parametrize("case,term_version,want,problem,stuck", _HANDOVER_CASES)
def test_strata_control_hands_over_exactly_when_strata_would(tmp_path, case, term_version, want, problem, stuck):
    """Matches Strata's own handover rules (`strata_cli/handover.py::find_target` / `version_key`): not newer than terminal, incomplete dir, name or symlink escaping the control dir,
    unreadable -> stays on the terminal version; the VERSION / BUNDLE.json in the dir beats the pointer's claim; versions padded to 4 parts, pre-releases sort before the release; if terminal
    cannot determine its own version there is no handover. Name the Break: following any pointer / loose tuple comparison / not checking where symlinks lead (engine starts on a Control Strata itself would never use) -> red."""
    dirs, term = _strata_tree(tmp_path)
    root = dirs["root"]
    if term_version is not None:
        with open(os.path.join(term, "VERSION"), "w") as fh:
            fh.write(term_version + "\n")
    ptr = os.path.join(root, "components", "control", "active.json")
    if case == "older":
        c = _control_component(root, "0.1.69", version="0.1.69")
    elif case == "equal":
        c = _control_component(root, "0.1.70", version="0.1.70")
    elif case == "four-part-equal":
        c = _control_component(root, "0.1.72.0", version="0.1.72.0")
    elif case == "prerelease-below-release":
        c = _control_component(root, "0.1.70-rc1", version="0.1.70-rc1")
    elif case == "release-above-prerelease":
        c = _control_component(root, "0.1.72", version="0.1.72")
    elif case == "bundle-json-version":
        c = _control_component(root, "0.1.72", claim="0.1.50")
        with open(os.path.join(c, "BUNDLE.json"), "w") as fh:
            json.dump({"version": "0.1.72"}, fh)
    elif case == "terminal-without-version":
        c = _control_component(root, "0.1.72", version="0.1.72")
    elif case == "source-tree":
        os.makedirs(os.path.join(term, ".git"))
        c = _control_component(root, "0.1.72", version="0.1.72")
    elif case == "incomplete":
        c = _control_component(root, "0.1.72", version="0.1.72", whole=False)
    elif case == "not-executable":
        c = _control_component(root, "0.1.72", version="0.1.72", executable=False)
    elif case == "unreadable-version":
        c = _control_component(root, "0.1.72", version="latest", claim="newest")
    elif case == "escapes":
        c = _control_component(root, "0.1.72", version="0.1.72", pointer=False)
        with open(ptr, "w") as fh:
            json.dump({"version": "0.1.99", "folder": ".."}, fh)
    elif case == "symlink-escapes":
        outside = _control_component(str(tmp_path / "elsewhere"), "0.1.72", version="0.1.72", pointer=False)
        os.makedirs(os.path.join(root, "components", "control"), exist_ok=True)
        os.symlink(outside, os.path.join(root, "components", "control", "0.1.72"))
        with open(ptr, "w") as fh:
            json.dump({"version": "0.1.72", "folder": "0.1.72"}, fh)
        c = outside
    elif case == "bad-json":
        c = _control_component(root, "0.1.72", version="0.1.72", pointer=False)
        with open(ptr, "w") as fh:
            fh.write("{not json")
    else:
        c = _control_component(root, "0.1.72", version="0.1.69", claim="0.1.99")
    got = strata_inkling.control_now(root)
    assert (got.dir, got.layout) == ((c, "components") if want == "components" else (term, "terminal"))
    assert (got.problem is not None) is problem and (got.stuck is not None) is stuck


def test_strata_version_key_orders_like_strata():
    """Handover version key (copied from Strata `handover.py::version_key`). Name the Break: pre-release ranking wrong (rc before alpha) / pre-release after the release /
    not padded to 4 parts / accepting malformed versions (one part, five parts, leading v) -> disagrees with Strata -> red."""
    vk = strata_inkling.version_key
    ordered = ["0.1.72-alpha", "0.1.72-a.2", "0.1.72-beta.1", "0.1.72-b3", "0.1.72-rc1", "0.1.72-rc.2", "0.1.72-dev", "0.1.72",
               "0.1.72.1", "0.1.73-rc1", "0.2"]
    keys = [vk(v) for v in ordered]
    assert None not in keys and all(a < b for a, b in zip(keys, keys[1:]))
    assert vk("0.1.72") == vk("0.1.72.0") and vk(" 0.1.72\n") == vk("0.1.72")
    assert [vk(v) for v in ("1", "0.1.2.3.4", "v0.1.72", "latest", "", None, 72)] == [None] * 7


def test_strata_required_paths_follow_the_components_pointer(tmp_path):
    """Name the Break: `serve engine` checks files of the terminal version but starts the components version (missing parts only surface halfway through startup) -> red."""
    dirs, term = _strata_tree(tmp_path)
    with open(os.path.join(term, "VERSION"), "w") as fh:
        fh.write("0.1.70\n")
    c = _control_component(dirs["root"], "0.1.72", version="0.1.72")
    assert EN.required_paths(INK, INK.profile("strata-metal"), dirs)[:2] == [c + "/python/bin/python3", c + "/serve/server.py"]


def test_one_engine_start_resolves_the_control_once(tmp_path):
    """One `serve engine` start: argv / run config / working dir / required files all read the same Control version (`engines.pin_dirs`).
    Name the Break: each computed separately (someone runs `strata update` midway and moves the pointer -> server.py is new, working dir is old) -> red."""
    dirs, term = _strata_tree(tmp_path)
    with open(os.path.join(term, "VERSION"), "w") as fh:
        fh.write("0.1.70\n")
    pinned = EN.pin_dirs(INK.profile("strata-metal"), dirs)
    assert pinned == dict(dirs, control=term)
    c = _control_component(dirs["root"], "0.1.72", version="0.1.72")       # the pointer moves only after pinning
    argv, _env = EN.argv(INK, INK.profile("strata-metal"), **dict(KW, dirs=pinned))
    assert argv[:2] == [term + "/python/bin/python3", term + "/serve/server.py"]
    assert EN.cwd(INK, INK.profile("strata-metal"), pinned) == term
    assert EN.cwd(INK, INK.profile("strata-metal"), dirs) == c                # unpinned dirs follow the current state
    assert EN.pin_dirs(MODEL.profile("vlm"), {}) == {}


def test_strata_without_its_directories_refuses():
    """No default dirs: without strata.root / data_dir in the deploy config it cannot start (says what is missing) and never guesses ~/.local/share/strata."""
    with pytest.raises(ValueError, match="strata.root"):
        EN.argv(INK, INK.profile("strata-metal"), **KW)
    with pytest.raises(ValueError, match="not installed by Strata"):
        strata_inkling.run_config(MODEL, MODEL.profile("vlm"), port=1, host="h", slots=1, dirs={"root": "/r", "data_dir": "/d"})


def test_strata_is_ready_needs_the_model_loaded():
    """Strata's server listens first and sets loaded=true only after the model loads. Name the Break: checking only status=ok -> requests let in during cold load -> red."""
    assert strata_inkling.is_ready({"status": "ok", "loaded": True, "service": "strata"}) is True
    assert strata_inkling.is_ready({"status": "ok", "loaded": False}) is False
    assert strata_inkling.is_ready({"status": "healthy", "loaded": True}) is False


# ═══════════ oMLX(Qwen4-35B-A3B-oQ8e)═══════════
QWEN4 = M.chat_model("qwen4-35b-a3b-oq8e")


def test_omlx_model_settings_and_argv(tmp_path):
    """oMLX adapter: command line, `OMLX_API_KEY`/`HF_HOME` env, atomic `<base_path>/model_settings.json`, required files and readiness.
    Name the Break: `a8_prefill_enabled` becomes True (repetitive high-effort thinking loop) / PLE SSD offload or MTP turned off / `enable_thinking` on by default /
    key in argv / `HF_HOME` not pointing at the external drive / missing dir not reported / `is_ready` treating loading as healthy -> red."""
    dirs = {"model_dir": str(tmp_path / "models"), "base_path": str(tmp_path / "base"),
            "cache_dir": str(tmp_path / "cache"), "cache_max_size": "512GB"}
    prof = QWEN4.profile("omlx-metal")
    argv, env = EN.argv(QWEN4, prof, **dict(KW, dirs=dirs))
    assert argv == [
        "/v/bin/omlx", "serve",
        "--model-dir", dirs["model_dir"],
        "--base-path", dirs["base_path"],
        "--host", "127.0.0.1",
        "--port", "18081",
        "--max-concurrent-requests", "1",
        "--paged-ssd-cache-dir", dirs["cache_dir"],
        "--paged-ssd-cache-max-size", "512GB",
        "--memory-guard", "balanced",
        "--no-hf-cache",
        "--headless",
    ]
    assert env == {
        "OMLX_API_KEY": "SECRET",
        "OMLX_HEADLESS": "1",
        "HF_HUB_OFFLINE": "1",
        "HF_HOME": os.path.join(dirs["base_path"], "hf-cache"),
    }
    assert "SECRET" not in " ".join(argv)
    files = EN.files(QWEN4, prof, host="127.0.0.1", port=18081, slots=1, dirs=dirs)
    want_path = os.path.join(dirs["base_path"], "model_settings.json")
    assert list(files) == [want_path]
    assert json.loads(files[want_path]) == {
        "version": 3,
        "models": {
            "Qwen4-35B-A3B-oQ8e-mtp": {
                "a8_prefill_enabled": False,
                "enable_thinking": False,
                "is_pinned": True,
                "max_context_window": 65536,
                "mtp_enabled": True,
                "qwen4_ple_ssd_offload": True,
                "trust_remote_code": True,
            },
        },
    }
    assert EN.settings_want(QWEN4, prof) == {}
    assert EN.required_paths(QWEN4, prof, dirs) == [
        os.path.join(dirs["model_dir"], "Qwen4-35B-A3B-oQ8e-mtp", "config.json"),
        os.path.join(dirs["model_dir"], "Qwen4-35B-A3B-oQ8e-mtp", "model.safetensors.index.json"),
    ]
    assert omlx.is_ready({"status": "healthy"}) is True
    assert omlx.is_ready({"status": "loading"}) is False
    assert omlx.is_ready({"status": "ok"}) is False
    for missing in ("model_dir", "base_path", "cache_dir", "cache_max_size"):
        bad = {k: v for k, v in dirs.items() if k != missing}
        with pytest.raises(ValueError, match=r"omlx\." + missing):
            EN.argv(QWEN4, prof, **dict(KW, dirs=bad))
    with pytest.raises(ValueError, match="not installed by oMLX"):
        omlx.model_settings(MODEL, MODEL.profile("vlm"))


def test_omlx_live_settings_extract_ignores_auth_and_tracks_cli_flags():
    """oMLX calls setproctitle("omlx-server") which overwrites ps argv, so the health check verifies PS_TITLE + 7 non-sensitive settings.json fields (never reads auth).
    Name the Break: wrong PS_TITLE / a CLI arg not compared / key from the auth block read in -> red."""
    dirs = {"model_dir": "/m", "base_path": "/b", "cache_dir": "/c", "cache_max_size": "512GB"}
    prof = QWEN4.profile("omlx-metal")
    assert EN.ps_title(prof) == "omlx-server" and EN.ps_title(MODEL.profile("vlm")) == ""
    want = EN.live_settings_want(QWEN4, prof, host="127.0.0.1", port=18081, slots=1, dirs=dirs)
    assert want == {
        "host": "127.0.0.1",
        "port": 18081,
        "model_dir": "/m",
        "memory_guard_tier": "balanced",
        "max_concurrent_requests": 1,
        "ssd_cache_dir": "/c",
        "ssd_cache_max_size": "512GB",
        "hf_cache_enabled": False,
    }
    raw = json.dumps({
        "server": {"host": "127.0.0.1", "port": 18081},
        "model": {"model_dir": "/m"},
        "memory": {"memory_guard_tier": "balanced"},
        "scheduler": {"max_concurrent_requests": 1},
        "cache": {"ssd_cache_dir": "/c", "ssd_cache_max_size": "512GB"},
        "huggingface": {"hf_cache_enabled": False},
        "auth": {"api_key": "DO_NOT_READ", "secret_key": "DO_NOT_READ_2"},
    })
    got = omlx.extract_live_settings(raw)
    assert got == want and "DO_NOT_READ" not in json.dumps(got)
    assert omlx.extract_live_settings(None) is None and omlx.extract_live_settings("{bad") is None
