# -*- coding: utf-8 -*-
"""Loading and validating the deploy config (`serve/deploycfg.py`).

Expected values are always hand-written (⛔ never derived from the function under test). Before each assertion, think
through "which production change would turn it red" and write it under Name the Break.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import deploy_dict, make_deploy, omlx_deploy_dict, strata_deploy_dict  # noqa: E402
from local_llm.serve import deploycfg as D  # noqa: E402


def _parse(tmp_path, **over):
    return D.parse(deploy_dict(**over), path=str(tmp_path / "serve.json"), home=str(tmp_path))


def _without(key):
    d = deploy_dict()
    del d[key]
    return d


# ═══════════ required / unknown keys ═══════════
@pytest.mark.parametrize("key", ["machine", "lan_addr", "proxy_port", "allowed_peers", "model", "engine_profile",
                                 "callers", "key_dir", "usage_dir", "venv", "embed_venv", "pm2"])
def test_a_missing_required_key_is_an_error_naming_it(tmp_path, key):
    """Name the Break: some required key gets a default (silently runs on it) -> no longer an error -> red."""
    with pytest.raises(D.ConfigError, match=key):
        D.parse(_without(key), home=str(tmp_path))


def test_optional_keys_may_be_absent(tmp_path):
    """Missing optional keys still start; no `embed_model` = no embedding offered, no `heavy_lock_path` = no lock."""
    d = _parse(tmp_path)
    assert d.embed_model is not None and d.embed_model.name == "qwen3-embedding-0.6b"
    no_embed = deploy_dict()
    del no_embed["embed_model"]
    got = D.parse(no_embed, home=str(tmp_path))
    assert got.embed_model is None and got.heavy_lock_path == "" and got.pf_probes == ()


def test_an_unknown_top_level_key_is_an_error_not_silently_ignored(tmp_path):
    """Name the Break: unknown keys are ignored -> a misspelled `alowed_peers` silently runs on other values -> red."""
    with pytest.raises(D.ConfigError, match="alowed_peers"):
        _parse(tmp_path, alowed_peers={"x": "10.0.0.1"})


def test_an_unknown_caller_key_is_an_error(tmp_path):
    callers = dict(deploy_dict()["callers"])
    callers["work"] = dict(callers["work"], max_pendng=3)
    with pytest.raises(D.ConfigError, match="max_pendng"):
        _parse(tmp_path, callers=callers)


def test_top_level_must_be_an_object(tmp_path):
    with pytest.raises(D.ConfigError):
        D.parse([1, 2], home=str(tmp_path))


# ═══════════ callers ═══════════
def _one_caller(name="work", **c):
    base = {"default_priority": "background", "max_pending": 2}
    base.update(c)
    return {name: base}


@pytest.mark.parametrize("name", ["a b", "../etc", "a/b", "a.b", ""])
def test_caller_names_are_restricted_because_they_become_file_names(tmp_path, name):
    """A caller name is also a hash file name and a usage log dir name. Name the Break: loosen name validation -> `../etc`
    can write a hash outside the key dir -> red."""
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, callers=_one_caller(name))


def test_caller_names_with_dash_and_underscore_are_fine(tmp_path):
    d = _parse(tmp_path, callers=_one_caller("work-2_b"))
    assert d.caller_names() == ("work-2_b",)


@pytest.mark.parametrize("over", [
    {"default_priority": "urgent"},
    {"default_priority": None},
    {"max_pending": 0},
    {"max_pending": True},          # bool is not an integer
    {"max_pending": "4"},
    {"hash_refresh_cmd": []},
    {"hash_refresh_cmd": "bin/x hash"},
    {"hash_refresh_cmd": ["ok", ""]},
    {"embed": {"input_types": ["query", "image"], "default": "", "max_pending": 1}},
    {"embed": {"input_types": [], "default": "", "max_pending": 1}},
    {"embed": {"input_types": ["document"], "default": "query", "max_pending": 1}},
    {"embed": {"input_types": ["document"], "default": "", "max_pending": 0}},
    {"embed": ["document"]},
])
def test_bad_caller_fields_are_errors(tmp_path, over):
    """Name the Break: any field loosened (a default swallows the bad value) -> that case is no longer an error -> red."""
    c = {"default_priority": "background", "max_pending": 2}
    c.update(over)
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, callers={"work": c})


def test_a_missing_default_priority_or_cap_is_an_error_not_a_default(tmp_path):
    """(Ported from "every caller declares a priority and a quota".) A caller missing its priority / quota -> does not
    start, ⛔ rather than blowing up on the first request."""
    with pytest.raises(D.ConfigError, match="default_priority"):
        _parse(tmp_path, callers={"work": {"max_pending": 2}})
    with pytest.raises(D.ConfigError, match="max_pending"):
        _parse(tmp_path, callers={"work": {"default_priority": "interactive"}})


@pytest.mark.parametrize("extra", [{"hash_refresh_cmd": ["/bin/echo"]}, {"handoff": True},
                                   {"embed": {"input_types": ["document"], "default": "", "max_pending": 1}}])
def test_probe_callers_can_only_have_a_priority_and_a_cap(tmp_path, extra):
    """A probe caller's hash is written at run time and deleted afterwards. Name the Break: allow a probe with
    hash_refresh_cmd -> the refresh thread overwrites its temporary hash -> red."""
    c = {"default_priority": "interactive", "max_pending": 1, "probe": True}
    c.update(extra)
    with pytest.raises(D.ConfigError, match="probe caller"):
        _parse(tmp_path, callers={"work": {"default_priority": "background", "max_pending": 2}, "p": c})


def test_at_least_one_real_caller(tmp_path):
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, callers={"p": {"default_priority": "interactive", "max_pending": 1, "probe": True}})
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, callers={})


def test_caller_fields_land_in_the_dataclass(tmp_path):
    d = _parse(tmp_path, callers={
        "w": {"default_priority": "background", "max_pending": 3,
              "embed": {"input_types": ["query", "document"], "default": "", "max_pending": 5},
              "hash_refresh_cmd": ["/bin/fetch", "hash"]},
        "g": {"default_priority": "interactive", "max_pending": 1, "handoff": True},
        "p": {"default_priority": "background", "max_pending": 2, "probe": True}})
    w, g, p = d.callers["w"], d.callers["g"], d.callers["p"]
    assert (w.default_priority, w.max_pending, w.hash_refresh_cmd, w.handoff, w.probe) == \
        ("background", 3, ("/bin/fetch", "hash"), False, False)
    assert (w.embed.input_types, w.embed.default, w.embed.max_pending) == (("query", "document"), "", 5)
    assert (g.embed, g.hash_refresh_cmd, g.handoff) == (None, None, True)
    assert p.probe is True
    assert d.caller_names() == ("w", "g", "p") and d.caller_names(with_probe=False) == ("w", "g")
    assert d.caller_default_priority() == {"w": "background", "g": "interactive", "p": "background"}
    assert d.caller_max_pending() == {"w": 3, "g": 1, "p": 2}
    assert d.embed_callers() == ("w",) and d.embed_max_pending() == {"w": 5}
    assert d.probe_callers() == ("p",)


# ═══════════ ports / allowlist / pm2 / model ═══════════
@pytest.mark.parametrize("over", [
    {"proxy_port": 18081},                     # collides with the engine port
    {"embed_port": 18080},                     # collides with the proxy port
    {"proxy_port": 0},
    {"engine_port": 70000},
    {"proxy_port": "abc"},
    {"proxy_port": "18085"},                   # a string is not a port (wrong type = error, ⛔ no silent int())
    {"engine_port": True},
    {"embed_port": 18082.5},
])
def test_ports_must_be_three_distinct_valid_integers(tmp_path, over):
    """Name the Break: ports not checked for distinctness -> proxy and engine fight over one port; non-integers go straight
    through int() -> raises something other than ConfigError (CLI traceback) or silently truncates -> red."""
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, **over)


@pytest.mark.parametrize("over", [{"allowed_peers": {}}, {"allowed_peers": {"x": ""}}, {"allowed_peers": ["127.0.0.1"]},
                                  {"pm2": {"engine_app": "e"}}, {"pm2": {"proxy_app": "p"}},
                                  {"pf_probes": [{"ssh": "rusty"}]}, {"pf_probes": ["rusty"]}])
def test_whitelist_pm2_and_pf_probes_shapes(tmp_path, over):
    with pytest.raises(D.ConfigError):
        _parse(tmp_path, **over)


@pytest.mark.parametrize("peer", ["MacBook.local", "server-remote", "friday", "10.0.1"])
def test_allowlist_takes_ip_addresses_not_host_names(tmp_path, peer):
    """The allowlist only takes IPs: the proxy compares the source IP literally (a host name never matches -> that host gets
    403 forever); pfctl resolves host names only at load time and one unresolvable name fails the whole ruleset; a laptop
    away from home resolves to an outside address. Name the Break: only checking "non-empty string" -> host names accepted
    -> red; the error does not name the offending entry -> red."""
    with pytest.raises(D.ConfigError, match="mac=" + peer.replace(".", r"\.")):
        _parse(tmp_path, allowed_peers={"loopback": "127.0.0.1", "mac": peer})
    ok = _parse(tmp_path, allowed_peers={"loopback": "127.0.0.1", "server": "10.0.0.6", "v6": "::1"})
    assert ok.allowed() == ("10.0.0.6", "127.0.0.1", "::1")


@pytest.mark.parametrize("over, word", [({"model": "qwen-nope"}, "qwen-nope"),
                                        ({"engine_profile": "turbo"}, "turbo"),
                                        ({"embed_model": "ada-002"}, "ada-002")])
def test_unknown_model_or_profile_is_a_config_error(tmp_path, over, word):
    """(Ported from the "unknown engine profile" half.) Name the Break: an unknown model / profile falls back to some default -> red."""
    with pytest.raises(D.ConfigError, match=word):
        _parse(tmp_path, **over)


def test_paths_expand_against_the_given_home_and_derived_urls(tmp_path):
    home = str(tmp_path)
    d = _parse(tmp_path, heavy_lock_path="~/heavy.lock", pf_probes=[{"ssh": "rusty", "addr": "10.0.0.8"}])
    assert d.key_dir == os.path.join(home, "keys") and d.usage_dir == os.path.join(home, "usage")
    assert d.venv_bin == os.path.join(home, "venvs", "llm", "bin")
    assert d.embed_python == os.path.join(home, "venvs", "embed", "bin", "python")
    assert d.heavy_lock_path == os.path.join(home, "heavy.lock")
    assert d.repo_dir == os.path.join(home, "local_llm")
    assert d.pf_probes == (("rusty", "10.0.0.8"),)
    assert d.base_url() == "http://127.0.0.1:18080/v1"
    assert d.health_url() == "http://127.0.0.1:18080/healthz"
    assert d.capabilities_url() == "http://127.0.0.1:18080/v1/capabilities"
    assert d.embed_url() == "http://127.0.0.1:18080/v1/embeddings"
    assert d.engine_url() == "http://127.0.0.1:18081"
    assert d.served_model() == os.path.join(home, "models", "Qwen3.8-27B-8bit")
    assert (d.engine_app, d.proxy_app, d.machine) == ("t-engine", "t-proxy", "testhost")


def test_allowed_is_the_sorted_unique_set_of_addresses(tmp_path):
    d = _parse(tmp_path, allowed_peers={"b": "10.0.0.8", "a": "10.0.0.6", "self": "10.0.0.8"})
    assert d.allowed() == ("10.0.0.6", "10.0.0.8")


# ═══════════ problems (starts but something is off) ═══════════
def test_problems_clean_deploy_has_none(tmp_path):
    assert D.problems(_parse(tmp_path)) == []


def test_problems_flags_a_peak_measured_under_another_window(tmp_path):
    """The `vlm` profile's peak was measured at a 32768 window; the current window is 65536. Name the Break: problems
    ignores peak_problem -> red."""
    got = D.problems(_parse(tmp_path, engine_profile="vlm"))
    assert len(got) == 1 and "32768" in got[0] and "65536" in got[0]


def test_problems_flags_a_host_address_missing_from_the_whitelist(tmp_path):
    got = D.problems(_parse(tmp_path, lan_addr="10.0.0.9"))
    assert len(got) == 1 and "10.0.0.9" in got[0]


# ═══════════ load / resolve_path ═══════════
def test_load_reads_the_file_and_reports_bad_json_or_missing_file_as_config_errors(tmp_path):
    d = make_deploy(tmp_path)
    assert d.path == os.path.abspath(str(tmp_path / "serve.json")) and d.home == str(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(D.ConfigError, match="JSON"):
        D.load(str(bad), home=str(tmp_path))
    with pytest.raises(D.ConfigError):
        D.load(str(tmp_path / "missing.json"), home=str(tmp_path))


def test_resolve_path_flag_beats_env_and_nothing_given_is_empty():
    """⛔ Never guess from the host name: not given means not given."""
    assert D.resolve_path("/a.json", env={"LOCAL_LLM_DEPLOY": "/b.json"}) == ("/a.json", "flag")
    assert D.resolve_path("", env={"LOCAL_LLM_DEPLOY": " /b.json "}) == ("/b.json", "env")
    assert D.resolve_path("", env={}) == ("", "")


def test_load_roundtrip_keeps_json_order_of_callers(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(deploy_dict()), encoding="utf-8")
    assert D.load(str(p), home=str(tmp_path)).caller_names() == ("work", "gideon", "isolation-probe", "probe-bg")


def test_heavy_lock_holder_card_and_no_yield_prefixes_parse_and_are_validated(tmp_path):
    """Break: card / prefixes not read into Deploy; prefixes without a card (cannot tell who holds the lock) accepted;
    a card without a lock path accepted."""
    home = str(tmp_path)
    d = _parse(tmp_path, heavy_lock_path="~/h.lock", heavy_lock_holder_card="~/h.lock.holder.json",
               heavy_lock_no_yield_why_prefixes=["harness-prepush", "harness-pytest"])
    assert d.heavy_lock_holder_card == os.path.join(home, "h.lock.holder.json")
    assert d.heavy_lock_no_yield == ("harness-prepush", "harness-pytest")
    with pytest.raises(D.ConfigError, match="heavy_lock_holder_card"):
        _parse(tmp_path, heavy_lock_path="~/h.lock", heavy_lock_no_yield_why_prefixes=["harness-prepush"])
    with pytest.raises(D.ConfigError, match="heavy_lock_path"):
        _parse(tmp_path, heavy_lock_holder_card="~/h.lock.holder.json")
    with pytest.raises(D.ConfigError, match="array of non-empty strings"):
        _parse(tmp_path, heavy_lock_path="~/h.lock", heavy_lock_holder_card="~/c", heavy_lock_no_yield_why_prefixes=[""])



# ═══════════ Strata engine: strata block / venv, one or the other / notify_cmd ═══════════
def test_a_strata_deploy_needs_the_strata_block_not_a_venv(tmp_path):
    """Name the Break: a Strata profile starts without a strata block (engine dirs guessed) / still insists on venv (after
    switching over, deleting the old venv stops it from starting) -> red."""
    d = D.parse(strata_deploy_dict(), path=str(tmp_path / "s.json"), home=str(tmp_path))
    assert (d.model.id, d.profile.name, d.venv_bin) == ("inkling-2-mini-sq20", "strata-metal", "")
    assert d.engine_dirs() == {"root": str(tmp_path / "strata"), "data_dir": str(tmp_path / "models-ext" / "strata")}
    assert (d.strata_update_cron, d.served_model()) == ("20 4 * * *", "inkling-2-mini-sq20")
    no_block = strata_deploy_dict()
    del no_block["strata"]
    with pytest.raises(D.ConfigError, match="strata"):
        D.parse(no_block, home=str(tmp_path))


@pytest.mark.parametrize("block,word", [
    ({"root": "~/s", "data_dir": "~/d"}, "update_cron"),
    ({"root": "~/s", "data_dir": "~/d", "update_cron": "daily"}, "cron"),
    ({"root": "~/s", "data_dir": "~/d", "update_cron": "20 4 * * *", "feed": "x"}, "feed"),
    ({"root": "", "data_dir": "~/d", "update_cron": "20 4 * * *"}, "root"),
])
def test_strata_block_has_no_defaults(tmp_path, block, word):
    with pytest.raises(D.ConfigError, match=word):
        D.parse(strata_deploy_dict(strata=block), home=str(tmp_path))


def test_an_mlx_deploy_still_needs_its_venv_and_rejects_omlx_block_but_may_keep_strata(tmp_path):
    """Name the Break: an mlx profile accepted without venv (engine executable path becomes /bin/...) / accepted with an
    omlx block / validation skipped for a kept standby strata block -> red."""
    d = D.parse(deploy_dict(), home=str(tmp_path))
    assert d.engine_dirs() == {} and d.served_model() == str(tmp_path / "models" / "Qwen3.8-27B-8bit")
    with pytest.raises(D.ConfigError, match="should not have an omlx"):
        D.parse(deploy_dict(omlx={"model_dir": "~/m", "base_path": "~/b", "cache_dir": "~/c",
                                  "cache_max_size": "512GB"}), home=str(tmp_path))
    kept = D.parse(deploy_dict(strata={"root": "~/s", "data_dir": "~/d", "update_cron": "20 4 * * *"}), home=str(tmp_path))
    assert kept.engine_dirs() == {} and kept.strata_root == str(tmp_path / "s") and kept.strata_update_cron == "20 4 * * *"
    with pytest.raises(D.ConfigError, match="cron"):
        D.parse(deploy_dict(strata={"root": "~/s", "data_dir": "~/d", "update_cron": "daily"}), home=str(tmp_path))


def test_an_omlx_deploy_needs_venv_and_omlx_block_and_may_keep_strata_block(tmp_path):
    """Name the Break: an oMLX profile accepted without an omlx block or venv / dirs not expanded / served_model does not
    return model_id / a kept standby strata block is rejected or overrides engine_dirs -> red."""
    d = D.parse(omlx_deploy_dict(with_strata=True), path=str(tmp_path / "s.json"), home=str(tmp_path))
    assert (d.model.id, d.profile.name, d.served_model()) == ("qwen4-35b-a3b-oq8e", "omlx-metal", "Qwen4-35B-A3B-oQ8e-mtp")
    assert d.venv_bin == str(tmp_path / "venvs" / "omlx" / "bin")
    assert d.engine_dirs() == {
        "model_dir": str(tmp_path / "models-ext" / "omlx" / "models"),
        "base_path": str(tmp_path / "models-ext" / "omlx" / "base"),
        "cache_dir": str(tmp_path / "models-ext" / "omlx" / "cache"),
        "cache_max_size": "512GB",
    }
    assert (d.strata_root, d.strata_update_cron) == (str(tmp_path / "strata"), "20 4 * * *")
    no_omlx = omlx_deploy_dict()
    del no_omlx["omlx"]
    with pytest.raises(D.ConfigError, match="omlx"):
        D.parse(no_omlx, home=str(tmp_path))
    no_venv = omlx_deploy_dict()
    del no_venv["venv"]
    with pytest.raises(D.ConfigError, match="venv"):
        D.parse(no_venv, home=str(tmp_path))
    for bad, word in (
        ({"model_dir": "~/m", "base_path": "~/b", "cache_max_size": "512GB"}, "cache_dir"),
        ({"model_dir": "~/m", "base_path": "~/b", "cache_dir": "~/c"}, "cache_max_size"),
        ({"model_dir": "~/m", "base_path": "~/b", "cache_dir": "~/c", "cache_max_size": "auto"}, "cache_max_size"),
        ({"model_dir": "~/m", "base_path": "~/b", "cache_dir": "~/c", "cache_max_size": "0GB"}, "cache_max_size"),
        ({"model_dir": "", "base_path": "~/b", "cache_dir": "~/c", "cache_max_size": "512GB"}, "model_dir"),
        ({"model_dir": "~/m", "base_path": "~/b", "cache_dir": "~/c", "cache_max_size": "512GB", "extra": "x"}, "extra"),
    ):
        with pytest.raises(D.ConfigError, match=word):
            D.parse(omlx_deploy_dict(omlx=bad), home=str(tmp_path))


def test_notify_cmd_is_an_argv_with_a_file_slot(tmp_path):
    d = D.parse(strata_deploy_dict(notify_cmd=["~/bin/notify-cli", "dm", "--markdown", "@{file}"]), home=str(tmp_path))
    assert d.notify_cmd == (str(tmp_path / "bin" / "notify-cli"), "dm", "--markdown", "@{file}")
    assert D.parse(strata_deploy_dict(), home=str(tmp_path)).notify_cmd == ()
    for bad in (["notify-cli", "dm", "--text", "hi"], "notify-cli dm", [], ["x", ""]):
        with pytest.raises(D.ConfigError, match="notify_cmd"):
            D.parse(strata_deploy_dict(notify_cmd=bad), home=str(tmp_path))
