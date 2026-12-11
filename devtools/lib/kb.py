# -*- coding: utf-8 -*-
"""kb -- structural checks for this repo's **knowledge base** (`docs/`) (pure functions + read-only IO, stdlib only).

Design decision: the developer agent must know the knowledge base for this code, enforced as a hard gate (read first), and split
into indexes when it gets too long to read. This module answers four questions, all as code, ⛔ not prose:
  1. **Areas** (`AREAS`): knowledge is partitioned by "which code you are changing". Each area = one area index (`docs/pitfalls/<area>/README.md`, generated)
     + area design docs (`Area.docs`, the read gate requires reading them in full) + the area's pitfall cards (`docs/pitfalls/<area>/<topic>.md`).
  2. **Path -> area** (`ROUTES`, **first matching rule wins**): every code file must fall under some rule (lint `unrouted`).
  3. **What the read gate requires** (`required_docs`): before writing a code file, the session must have fully read the top index `KB_INDEX` + each owning area's index + its design docs.
     The read gate itself, `devtools/hooks/read_gate.py` (checks in `readgate.py`), only calls into here.
  4. **Indexes are generated** (`render_all`, written by `devtools/kb render`): the top index and every area index are computed from these tables + each card's H1 / `Also in:`;
     lint `stale-render` compares against the copy on disk -- indexes can never drift from cards / tables (⛔ hand edits go red).

## Size and partitioning ("split it when it is too long to read")
- Every file the read gate requires (top index, area indexes, `Area.docs`) is under `doclayers` size control (`doclayers.scan` calls `size_governed`):
  not readable in one Read = red.
- An area with more than `MAX_AREA_CARDS` cards -> `area-too-many-cards`: split it into two areas (add a row to `AREAS`, split `ROUTES`,
  move cards, `devtools/kb render`). Why this number: the read gate makes every change in the area re-read the area index; one pitfall row ~ 200 bytes,
  20 rows ~ 4KB ~ 2k tokens -- beyond that it turns from "skim the rules" into "read a long document", and the area covers too much code.
- An area whose total read-gate bytes (area index + area design docs) exceed `MAX_AREA_READ_BYTES` -> `area-reading-too-big`:
  split the area or split the design docs. Why this number: = 2 full Reads (`doclayers.MAX_BYTES`); that caps what you must read before touching one piece of code.
- Cards may only live exactly one level under `docs/pitfalls/<area>/` (`unpartitioned` / `too-deep` / `unknown-area-dir`).

## Every finding of the lint (`tests/test_kb.py`, runs in the full pre-push suite)
`unknown-area-dir` · `unpartitioned` · `too-deep` · `bad-secondary` (`Also in:` names a nonexistent area / its own area) ·
`area-too-many-cards` · `area-reading-too-big` · `missing-doc` (a file named in `Area.docs` is missing) · `orphan-doc` (a design doc under `docs/`
belongs to no area and is not in `REFERENCE_DOCS`) · `unrouted` (a code file matches no `ROUTES` rule) · `dead-route` (a rule matches no file) ·
`unknown-route-area` · `stale-render` (index on disk != freshly computed).
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

KB_INDEX = "docs/README.md"
PITFALL_ROOT = "docs/pitfalls"
#: How to write pitfall cards + partitioning rules (hand-written, not an index).
FORMAT_GUIDE = "docs/pitfalls/README.md"
AREA_INDEX_NAME = "README.md"
GENERATED_MARK = ("<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / "
                  "REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->")
MAX_AREA_CARDS = 20
#: = 2 x `doclayers.MAX_BYTES` (what one full Read can take); `tests/test_kb.py` locks this relation.
MAX_AREA_READ_BYTES = 80_000

#: "Code" = writing it requires reading REVIEW_GUIDE.md + the knowledge base (`.md` excluded). The read gate `readgate` uses exactly these two tables.
CODE_PREFIXES = ("src/", "bin/", "devtools/", "tests/", "deploy/", "githooks/", ".claude/")
CODE_ROOT_FILES = ("pyproject.toml", "pytest.ini", "requirements-dev.txt")
#: Skipped when walking the repo (runtime / deps / build output / nested worktrees; pre-push runs in a `git archive` copy with no .git, ⛔ so no git).
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "build", "dist",
                       "worktrees"})
#: Files that are not code (local files listed in `.gitignore`).
SKIP_FILES = frozenset({".DS_Store", "settings.local.json"})
_SKIP_SUFFIXES = (".pyc", ".md")


@dataclass(frozen=True)
class Area:
    name: str                 # = directory name docs/pitfalls/<name>/
    title: str                # one line: what this area covers
    docs: Tuple[str, ...]     # area design docs (read gate requires reading them fully; each must fit in one Read)


AREAS: Tuple[Area, ...] = (
    Area("serve", "Server: authenticating forwarding proxy, fair scheduling, usage, health checks, pf allowlist, key hashing, probes",
         ("docs/design/serve.md",)),
    Area("deploy", "Deploy config (one serve.json + pm2 declaration per host)", ("docs/design/deploy-config.md",)),
    Area("embedding", "Embedding: gateway, worker, client, embedding model profiles",
         ("docs/design/embedding.md", "docs/models/qwen3-embedding-0.6b.md")),
    Area("client", "Stdlib client: failure classes, retries, context budget, reachability, key sources, capability table (and caller contract)",
         ("docs/design/client.md", "docs/integration/gideon.md")),
    Area("agent", "Letting models use tools: tool loop, code sandbox, Pi (config, install, relay, sessions, device-profile tool-loop guard)",
         ("docs/design/agent.md", "docs/design/pi-loop.md")),
    Area("websearch", "Web search: the proxy's search gate (NAS SearXNG backend), client, the web_search tool for models",
         ("docs/design/websearch.md",)),
    Area("models", "Generation model profiles (single source of model facts) and engine adapters",
         ("docs/models/qwen4-35b-a3b-oq8e.md", "docs/models/inkling-2-mini-sq20.md", "docs/models/qwen3.8-27b-8bit.md")),
    Area("ops", "CLI entry points and operations (serve subcommands, code swaps, switches, health checks)", ("docs/design/operations.md",)),
    Area("internal", "Shared small parts: atomic writes, process tree, memory probing, SSE end detection, node lookup, row format", ()),
    Area("devtools", "Machine gates for coding discipline, test infrastructure, doc layering, the knowledge base itself, releases",
         ("docs/design/dev-gates.md", "docs/design/doc-layers.md")),
)

#: Path -> area. **First match wins** (so specific rules go first); globs match by path segment (`*` does not cross `/`, `**` = zero or more segments).
ROUTES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    # embedding (the few files scattered across serve / client / models)
    ("src/local_llm/serve/embedgate.py", ("embedding",)),
    ("src/local_llm/serve/embedworker.py", ("embedding",)),
    ("src/local_llm/client/embed.py", ("embedding",)),
    ("src/local_llm/models/qwen3_embedding_0_6b.py", ("embedding",)),
    ("src/local_llm/models/bge_m3.py", ("embedding",)),
    ("tests/test_embedgate.py", ("embedding",)),
    ("tests/test_client_embed.py", ("embedding",)),
    # websearch (files scattered across serve / client / agent; the tool also needs the tool loop)
    ("src/local_llm/serve/websearch.py", ("websearch", "serve")),
    ("src/local_llm/client/websearch.py", ("websearch", "client")),
    ("src/local_llm/agent/websearch.py", ("websearch", "agent")),
    ("tests/test_websearch_*.py", ("websearch",)),
    # deploy
    ("src/local_llm/serve/deploycfg.py", ("deploy",)),
    ("deploy/**", ("deploy",)),
    ("tests/test_deploycfg.py", ("deploy",)),
    ("tests/test_deploy_files.py", ("deploy",)),
    # serve (the capability table is computed from model profiles -> also needs models)
    ("src/local_llm/serve/capabilities.py", ("serve", "models")),
    ("src/local_llm/serve/**", ("serve",)),
    ("tests/test_capabilities_serve.py", ("serve", "models")),
    ("tests/test_proxy.py", ("serve",)),
    ("tests/test_sched.py", ("serve",)),
    ("tests/test_usage.py", ("serve",)),
    ("tests/test_health.py", ("serve",)),
    ("tests/test_keys.py", ("serve",)),
    ("tests/test_pf.py", ("serve",)),
    ("tests/test_probe.py", ("serve",)),
    ("tests/test_strataupdate.py", ("serve",)),
    ("tests/test_live_probes.py", ("serve",)),
    ("tests/test_pitfalls_serve.py", ("serve",)),
    ("tests/llmstack.py", ("serve",)),
    # client
    ("src/local_llm/client/**", ("client",)),
    ("tests/test_client.py", ("client",)),
    ("tests/test_client_capabilities.py", ("client",)),
    ("tests/test_context.py", ("client",)),
    ("tests/test_reach.py", ("client",)),
    ("tests/test_keysource.py", ("client",)),
    ("tests/test_pitfalls_client.py", ("client",)),
    ("tests/test_gideon_contract.py", ("client",)),
    # agent
    ("src/local_llm/agent/**", ("agent",)),
    ("tests/test_toolloop.py", ("agent",)),
    ("tests/test_pi.py", ("agent",)),
    ("tests/test_pi_session.py", ("agent",)),
    ("tests/test_relay.py", ("agent",)),
    ("tests/test_sandbox.py", ("agent",)),
    ("tests/test_pi_loop.py", ("agent",)),
    # models / engines
    ("src/local_llm/models/**", ("models",)),
    ("src/local_llm/engines/**", ("models",)),
    ("tests/test_models.py", ("models",)),
    ("tests/test_engines.py", ("models",)),
    # internal
    ("src/local_llm/_internal/**", ("internal",)),
    ("tests/test_pitfalls_memory.py", ("internal",)),
    # ops (CLI entry points)
    ("src/local_llm/cli.py", ("ops",)),
    ("src/local_llm/__main__.py", ("ops",)),
    ("bin/**", ("ops",)),
    ("tests/test_cli_serve.py", ("ops",)),
    # devtools (coding discipline, test infrastructure, releases: `__version__` belongs to releases)
    ("src/local_llm/__init__.py", ("devtools",)),
    ("devtools/**", ("devtools",)),
    ("githooks/**", ("devtools",)),
    (".claude/**", ("devtools",)),
    ("pyproject.toml", ("devtools",)),
    ("pytest.ini", ("devtools",)),
    ("requirements-dev.txt", ("devtools",)),
    ("tests/conftest.py", ("devtools",)),
    ("tests/devtools_kit.py", ("devtools",)),
    ("tests/helpers.py", ("devtools",)),
    ("tests/test_devtools_*.py", ("devtools",)),
    ("tests/test_doc_*.py", ("devtools",)),
    ("tests/test_md_tables.py", ("devtools",)),
    ("tests/test_kb.py", ("devtools",)),
    ("tests/test_pitfalls_index.py", ("devtools",)),
    ("tests/test_test_hygiene.py", ("devtools",)),
    ("tests/test_atomic_write.py", ("devtools",)),
    ("tests/test_conftest_seal.py", ("devtools",)),
    ("tests/test_release.py", ("devtools",)),
)

#: Docs listed in the top index but owned by no area (not required by the read gate): (path, one line). ⛔ Do not park an area's design doc here to dodge the read gate.
REFERENCE_DOCS: Tuple[Tuple[str, str], ...] = (
    ("docs/models/qwen3.8-flash-next-trial.md",
     "Qwen3.8-Flash-Next (Strata IQ3_S) trial, 2026-11-01 on friday: measurements and switch checklist for replacing the 27B (not in production, no model profile)"),
    ("docs/models/qwen3.8-flash-next-q4-trial.md",
     "Qwen3.8-Flash-Next 4-bit (UD-Q4_K_XL) evaluation, 2026-11-01 on friday: speed, load and 108 paired quality questions vs 27B / IQ3_S, MTP / DFlash 2 (not in production)"),
)

_SECONDARY = re.compile(r"^\s*>?\s*Also in\s*:\s*(.+?)\s*$")
_SPLIT = re.compile(r"[,,、·\s]+")
_H1 = re.compile(r"^#\s+(.+?)\s*$")


# ───────────────────────── Pure functions ─────────────────────────
def area_names() -> Tuple[str, ...]:
    return tuple(a.name for a in AREAS)


def area(name: str) -> Area:
    for a in AREAS:
        if a.name == name:
            return a
    raise KeyError(name)


def area_index(name: str) -> str:
    return "%s/%s/%s" % (PITFALL_ROOT, name, AREA_INDEX_NAME)


def norm(rel: str) -> str:
    rp = os.path.normpath(rel or "").replace(os.sep, "/")
    return rp[2:] if rp.startswith("./") else rp


def seg_match(pattern: str, rel: str) -> bool:
    """Glob match by path segment (`*` does not cross `/`; `**` = zero or more segments; a trailing `**` eats at least one)."""
    ps, rs = pattern.split("/"), rel.split("/")

    def m(i: int, j: int) -> bool:
        if i == len(ps):
            return j == len(rs)
        if ps[i] == "**":
            lo = 1 if i == len(ps) - 1 else 0
            return any(m(i + 1, k) for k in range(j + lo, len(rs) + 1))
        return j < len(rs) and fnmatch.fnmatchcase(rs[j], ps[i]) and m(i + 1, j + 1)

    return m(0, 0)


def is_code(rel: str) -> bool:
    """Does this repo-relative path count as "writing code" (-> read gate requires REVIEW_GUIDE.md + knowledge base)."""
    rp = norm(rel)
    if rp.lower().endswith(".md"):
        return False
    return rp in CODE_ROOT_FILES or any(rp.startswith(p) for p in CODE_PREFIXES)


def route(rel: str) -> Optional[Tuple[str, ...]]:
    """Path -> owning areas (first matching rule); no rule matches -> None."""
    rp = norm(rel)
    for pat, names in ROUTES:
        if seg_match(pat, rp):
            return names
    return None


def required_docs(rel: str) -> List[str]:
    """Knowledge-base docs this session must have fully read before writing this file (repo-relative, ordered, deduplicated). Not code -> empty.
    Not in any area (new file, rule not added yet) -> only the top index (lint `unrouted` forces adding a rule at pre-push)."""
    if not is_code(rel):
        return []
    out = [KB_INDEX]
    for name in route(rel) or ():
        for d in (area_index(name),) + area(name).docs:
            if d not in out:
                out.append(d)
    return out


def secondary_areas(text: str) -> List[str]:
    """The `Also in: a, b` line within a card's first 12 lines -> [a, b] (first occurrence only; none -> empty)."""
    for line in (text or "").splitlines()[:12]:
        m = _SECONDARY.match(line)
        if m:
            return [x for x in _SPLIT.split(m.group(1)) if x]
    return []


def card_title(text: str) -> str:
    for line in (text or "").splitlines():
        m = _H1.match(line)
        if m:
            return m.group(1)
    return ""


def _cell(s: str) -> str:
    """For a table cell: escape pipes (otherwise an extra column appears and lint `tests/test_md_tables.py` goes red)."""
    return (s or "").replace("|", "\\|")


# ───────────────────────── Reading the repo ─────────────────────────
def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def walk(repo: str, top: str = "") -> List[str]:
    """Files in the repo (or under subdirectory `top`), repo-relative, sorted. ⛔ Not via git (the pre-push archive copy has no .git)."""
    out = []
    base = os.path.join(repo, top) if top else repo
    for dp, dns, fns in os.walk(base):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in fns:
            if fn in SKIP_FILES:
                continue
            out.append(norm(os.path.relpath(os.path.join(dp, fn), repo)))
    return sorted(out)


def code_files(repo: str) -> List[str]:
    return [r for r in walk(repo) if is_code(r) and not r.endswith(_SKIP_SUFFIXES)]


def cards(repo: str) -> List[Dict]:
    """Cards under `docs/pitfalls/` (excluding README.md at each level) -> [{rel, area (directory; top level = ""), depth, name}]."""
    out = []
    for rel in walk(repo, PITFALL_ROOT):
        if not rel.endswith(".md") or os.path.basename(rel) == AREA_INDEX_NAME:
            continue
        parts = rel[len(PITFALL_ROOT) + 1:].split("/")
        out.append({"rel": rel, "area": parts[0] if len(parts) > 1 else "", "depth": len(parts) - 1,
                    "name": parts[-1]})
    return out


def _card_rows(repo: str) -> Dict[str, Dict]:
    rows = {}
    for c in cards(repo):
        text = _read(os.path.join(repo, c["rel"])) or ""
        rows[c["rel"]] = dict(c, title=card_title(text), secondary=secondary_areas(text))
    return rows


def size_governed(repo: str) -> List[str]:
    """The files the read gate requires reading fully (-> `doclayers` size control). `repo` is kept for future on-disk extension."""
    out = [KB_INDEX] + [area_index(a.name) for a in AREAS]
    for a in AREAS:
        for d in a.docs:
            if d not in out:
                out.append(d)
    return out


# ───────────────────────── Generating indexes ─────────────────────────
def _paths_of(name: str) -> List[str]:
    return [pat for pat, names in ROUTES if name in names and not pat.startswith("tests/")]


def _tests_of(name: str) -> List[str]:
    return [pat for pat, names in ROUTES if name in names and pat.startswith("tests/test_")]


def render_area_index(repo: str, name: str, rows: Optional[Dict[str, Dict]] = None) -> str:
    a = area(name)
    rows = _card_rows(repo) if rows is None else rows
    own = sorted((r for r in rows.values() if r["area"] == name and r["depth"] == 1), key=lambda r: r["name"])
    also = sorted((r for r in rows.values() if r["area"] != name and name in r["secondary"]), key=lambda r: r["rel"])
    out = ["# Knowledge area %s -- %s" % (name, a.title), "", GENERATED_MARK, "",
           "> Read gate: before writing code in this area, the session must fully read `%s` (top index), this page, and every doc under \"Area design docs\" below." % KB_INDEX,
           "> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.", ""]
    out += ["## Area design docs (read gate requires reading them fully)", ""]
    out += ["- `%s`" % d for d in a.docs] or ["- (No separate design doc for this area: the rules live in the cards below.)"]
    out += ["", "## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)", ""]
    out += ["- `%s`" % p for p in _paths_of(name)] or ["- (test files only)"]
    out += ["", "## Run at least these after a change", ""]
    out += ["- `%s`" % t for t in _tests_of(name)] or ["- full suite `.venv/bin/python -m pytest -q -n 4`"]
    out += ["", "## Pitfalls in this area (%d cards; format in `%s`)" % (len(own), FORMAT_GUIDE), ""]
    if own:
        out += ["| Card | One line |", "|---|---|"]
        out += ["| [%s](%s) | %s |" % (r["name"], r["name"], _cell(r["title"])) for r in own]
    else:
        out += ["(None yet.)"]
    if also:
        out += ["", "## Pitfalls from other areas that also apply here (cards that say `Also in: %s`)" % name, "", "| Card | One line |", "|---|---|"]
        for r in also:
            sub = r["rel"][len(PITFALL_ROOT) + 1:]
            out.append("| [%s](../%s) | %s |" % (sub, sub, _cell(r["title"])))
    return "\n".join(out) + "\n"


def render_kb_index(repo: str, rows: Optional[Dict[str, Dict]] = None) -> str:
    rows = _card_rows(repo) if rows is None else rows
    out = ["# local_llm knowledge base -- top index (read me before changing code)", "", GENERATED_MARK, "",
           "> **Read gate**: before writing code files such as `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` or `pyproject.toml`,",
           "> the session must fully read: this page + the index of the area being changed + that area's design docs (table below). Not read -> `devtools/hooks/read_gate.py` exits 2.",
           "> Which area a path belongs to and what to read: `devtools/kb which <path>`. Checks in `devtools/lib/kb.py` (area table, path rules, limits).",
           "> \"Read\" = the Read tool on the whole file (no offset / limit, or a range covering it all), or Bash `cat` / `bat` / `nl` / `less` / `more` on it;",
           "> `grep` / `head` / `sed -n` only read part of it and do not count (checks in `devtools/lib/readgate.py`).",
           "> How to write cards and how to split areas when they grow: `%s`. What each doc layer holds and how long: `docs/design/doc-layers.md`." % FORMAT_GUIDE, "",
           "## Areas", "",
           "| Area | Covers | Area index | Area design docs (read fully) | Cards |", "|---|---|---|---|---|"]
    for a in AREAS:
        n = sum(1 for r in rows.values() if r["area"] == a.name and r["depth"] == 1)
        docs = " · ".join("`%s`" % d for d in a.docs) or "—"
        out.append("| %s | %s | [%s](pitfalls/%s/%s) | %s | %d |" % (
            a.name, _cell(a.title), area_index(a.name), a.name, AREA_INDEX_NAME, docs, n))
    out += ["", "## Other entry points", "",
            "- `AGENTS.md` -- repo navigation and hard gates; `REVIEW_GUIDE.md` -- iron rules and DoD for code changes (also required by the read gate).",
            "- `CHANGELOG.md` -- what each release changed and what callers must do."]
    out += ["- `%s` -- %s" % (p, s) for p, s in REFERENCE_DOCS]
    return "\n".join(out) + "\n"


def render_all(repo: str) -> Dict[str, str]:
    rows = _card_rows(repo)
    out = {KB_INDEX: render_kb_index(repo, rows)}
    for a in AREAS:
        out[area_index(a.name)] = render_area_index(repo, a.name, rows)
    return out


def write(repo: str) -> List[str]:
    """Write the generated indexes (skip unchanged) -> which files changed."""
    changed = []
    for rel, text in render_all(repo).items():
        p = os.path.join(repo, rel)
        if _read(p) == text:
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        changed.append(rel)
    return changed


# ───────────────────────── lint ─────────────────────────
def _f(kind: str, path: str, detail: str) -> Dict[str, str]:
    return {"kind": kind, "path": path, "detail": detail}


def _size(repo: str, rel: str, rendered: Dict[str, str]) -> int:
    text = rendered.get(rel)
    if text is None:
        text = _read(os.path.join(repo, rel)) or ""
    return len(text.encode("utf-8"))


def scan(repo: str) -> List[Dict[str, str]]:
    found: List[Dict[str, str]] = []
    names = set(area_names())
    rows = _card_rows(repo)
    rendered = render_all(repo)
    # area directories and card placement
    try:
        dirs = sorted(d for d in os.listdir(os.path.join(repo, PITFALL_ROOT))
                      if os.path.isdir(os.path.join(repo, PITFALL_ROOT, d)) and d not in SKIP_DIRS)
    except OSError:
        dirs = []
    for d in dirs:
        if d not in names:
            found.append(_f("unknown-area-dir", "%s/%s" % (PITFALL_ROOT, d),
                            "not an area in AREAS (%s)" % " / ".join(sorted(names))))
    for r in rows.values():
        if r["depth"] == 0:
            found.append(_f("unpartitioned", r["rel"], "cards must live in an area directory: docs/pitfalls/<area>/%s" % r["name"]))
        elif r["depth"] > 1:
            found.append(_f("too-deep", r["rel"], "cards may only live one level under docs/pitfalls/<area>/"))
        for s in r["secondary"]:
            if s not in names:
                found.append(_f("bad-secondary", r["rel"], "Also in: names a nonexistent area %r" % s))
            elif s == r["area"]:
                found.append(_f("bad-secondary", r["rel"], "Also in: names the card's own area %r" % s))
    # area limits
    for a in AREAS:
        n = sum(1 for r in rows.values() if r["area"] == a.name and r["depth"] == 1)
        if n > MAX_AREA_CARDS:
            found.append(_f("area-too-many-cards", area_index(a.name),
                            "%d cards > limit %d: split this area in two (add a row to AREAS, split ROUTES, move cards, devtools/kb render)"
                            % (n, MAX_AREA_CARDS)))
        total = sum(_size(repo, d, rendered) for d in (area_index(a.name),) + a.docs)
        if total > MAX_AREA_READ_BYTES:
            found.append(_f("area-reading-too-big", area_index(a.name),
                            "read-gate total %d bytes > limit %d: split the area, or split the design docs" % (total, MAX_AREA_READ_BYTES)))
        for d in a.docs:
            if not os.path.isfile(os.path.join(repo, d)):
                found.append(_f("missing-doc", d, "design doc of area %s is missing" % a.name))
    # every design doc must belong to some area (or be listed as reference)
    claimed = {d for a in AREAS for d in a.docs} | {p for p, _ in REFERENCE_DOCS}
    for rel in walk(repo, "docs"):
        if not rel.endswith(".md") or rel.startswith(PITFALL_ROOT + "/") or rel == KB_INDEX:
            continue
        if rel not in claimed:
            found.append(_f("orphan-doc", rel, "not a design doc of any area and not in REFERENCE_DOCS: the read gate will never ask anyone to read it"))
    # path rules
    files = code_files(repo)
    for rel in files:
        if route(rel) is None:
            found.append(_f("unrouted", rel, "no ROUTES rule matches it: add one to devtools/lib/kb.py::ROUTES"))
    for pat, ns in ROUTES:
        if not any(seg_match(pat, rel) for rel in files):
            found.append(_f("dead-route", pat, "this rule matches no file (deleted / renamed?)"))
        for n in ns:
            if n not in names:
                found.append(_f("unknown-route-area", pat, "rule points at a nonexistent area %r" % n))
    # generated indexes match the disk
    for rel, text in rendered.items():
        if _read(os.path.join(repo, rel)) != text:
            found.append(_f("stale-render", rel, "differs from the freshly computed index: run devtools/kb render (⛔ do not hand-edit generated indexes)"))
    return found


def deny_text(found: Sequence[Dict[str, str]]) -> str:
    lines = ["Knowledge base structure has %d problem(s) (checks in devtools/lib/kb.py, rules in %s):" % (len(found), FORMAT_GUIDE)]
    for f in list(found)[:40]:
        lines.append("  [%s] %s -- %s" % (f["kind"], f["path"], f["detail"]))
    if len(found) > 40:
        lines.append("  ...%d in total" % len(found))
    lines.append("Fix: change AREAS / ROUTES / card placement, then devtools/kb render; ⛔ do not raise the limits or hand-edit generated indexes.")
    return "\n".join(lines)
