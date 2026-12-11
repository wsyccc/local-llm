# -*- coding: utf-8 -*-
"""docdefaults -- checks for "docs restating numeric defaults that live in code" (pure functions, lint `tests/test_doc_default_parity.py`).

Ported from the dev harness's `lib/docdefaults.py` (motivation: the default is in code and correct, but the md files explaining it each say something different --
prose can say four things at once without failing, a parity lock cannot). This repo's "numbers living in code" come in two kinds; the registry is **always read from code**:
  · CLI defaults: every `--flag` with a numeric default anywhere in the `local_llm.cli.build_parser()` tree (subcommands disagreeing -> not registered);
  · module-level numeric constants: top-level `NAME = <numeric literal>` in `src/local_llm/**.py` (ast scan, ⛔ no import). A constant name with
    different values in several modules -> only the qualified form is judged (`config.ENGINE_SLOTS` / `serve/config.py::ENGINE_SLOTS`), not the bare name.
Two legs:
  C `stale-default`: a "key -> value" claim extracted from a doc (`ENGINE_SLOTS = 1` / `ENGINE_SLOTS` (1) /
    `--days` (default 7) / `--days 7` (default)) must **equal** the code (numeric comparison; unit suffixes are stripped, not converted --
    code 900 (seconds) with a doc saying "15 minutes" = red; the right form is "default 900 s (= 15 minutes)").
  B `restated-default-without-pointer` (CLI flags only): the line claims a flag's default (the word "default" within 80 chars of it)
    but no value can be extracted ("defaults to a week") -> within 3 lines below it must point at the single source of truth (`cli.py` / `build_parser` / `--help`).
Escape hatch: `docflags: ok(<real reason>)` within the window (same marker as docflags).
Known limits: only the adjacent shapes above; tables / multi-value strings are not judged (a miss beats a false red -- this lint runs at pre-push).
Chinese forms (默认 = "default", 没有默认 = "no default", Chinese unit words) are still recognized alongside the English ones.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from typing import NamedTuple

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from docflags import exemption_reason  # noqa: E402


class Spec(NamedTuple):
    name: str                  # key name in error messages
    source: str                # where the single source of truth lives (for humans)
    tokens: tuple              # spellings that identify "this sentence is about it" (whole-word match)
    value: str                 # the value in code (stringified number)
    pointers: tuple            # anchors for leg B
    kind: str                  # "flag" | "const"


class Violation(NamedTuple):
    path: str
    lineno: int
    key: str
    kind: str
    detail: str
    line: str


NEAR_CHARS = 80
POINTER_WINDOW = 3
CLI_POINTERS = ("cli.py", "build_parser", "--help", "local_llm.cli")
_NUM = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_UNIT = r"[A-Za-z%秒分钟小时天次个条轮倍]*"  # ASCII units plus Chinese unit words (seconds / minutes / hours / days / times ...)


# ── registry ────────────────────────────────────────────────────────────────
def _walk_parsers(p: argparse.ArgumentParser, path=()):
    yield path, p
    for a in p._actions:  # noqa: SLF001
        if isinstance(a, argparse._SubParsersAction):  # noqa: SLF001
            for name, sp in a.choices.items():
                yield from _walk_parsers(sp, path + (name,))


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _fmt(v) -> str:
    return repr(v) if isinstance(v, float) else str(v)


def flag_specs(parser: argparse.ArgumentParser) -> dict:
    found: dict = {}
    for path, p in _walk_parsers(parser):
        for a in p._actions:  # noqa: SLF001
            if not _is_number(a.default):
                continue
            for opt in a.option_strings:
                if opt.startswith("--"):
                    found.setdefault(opt, {"vals": set(), "paths": []})
                    found[opt]["vals"].add(float(a.default))
                    found[opt]["paths"].append(" ".join(("local-llm",) + path))
    out = {}
    for opt, info in found.items():
        if len(info["vals"]) != 1:
            continue                              # subcommands disagree on the default -> undecidable, not registered
        v = next(iter(info["vals"]))
        out["local-llm " + opt] = Spec("local-llm " + opt, "src/local_llm/cli.py::build_parser(%s)"
                                       % ", ".join(info["paths"]), (opt,), _fmt(int(v) if v.is_integer() else v),
                                       CLI_POINTERS, "flag")
    return out


def module_constants(relpath: str, src: str) -> list:
    """Module top-level `NAME = <numeric literal>` (negatives included) -> [(NAME, value string, line_no)]."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    out = []
    for node in tree.body:
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub) and isinstance(value.operand, ast.Constant):
            num = -value.operand.value if _is_number(value.operand.value) else None
        elif isinstance(value, ast.Constant):
            num = value.value if _is_number(value.value) else None
        else:
            num = None
        if num is None:
            continue
        for t in targets:
            if isinstance(t, ast.Name) and re.match(r"^[A-Z][A-Z0-9_]*$", t.id) and "_" in t.id:
                out.append((t.id, _fmt(num), node.lineno))
    return out


def const_specs(sources: dict) -> dict:
    """{repo-relative path: source} (src/local_llm/**.py) -> specs."""
    by_name: dict = {}
    for rel, src in sorted(sources.items()):
        for name, val, ln in module_constants(rel, src):
            by_name.setdefault(name, []).append((rel, val, ln))
    out = {}
    stems = {}
    for rel in sources:
        stem = os.path.splitext(os.path.basename(rel))[0]
        stems[stem] = stems.get(stem, 0) + 1
    for name, sites in by_name.items():
        uniform = len({float(v) for _r, v, _l in sites}) == 1
        for rel, val, ln in sites:
            sub = rel[len("src/"):] if rel.startswith("src/") else rel
            stem = os.path.splitext(os.path.basename(rel))[0]
            dotted = sub[:-3].replace("/", ".")
            tokens = ["%s::%s" % (sub, name), "%s::%s" % (rel, name), "%s.%s" % (dotted, name)]
            if stems.get(stem) == 1:
                tokens += ["%s.%s" % (stem, name), "%s.py::%s" % (stem, name)]
            if uniform:
                tokens.append(name)
            key = name if uniform else "%s::%s" % (sub, name)
            if key in out:
                continue
            out[key] = Spec(key, "%s:%d" % (rel, ln), tuple(dict.fromkeys(tokens)), val, (rel, stem), "const")
    return out


def repo_sources(repo: str, root: str = "src/local_llm") -> dict:
    """{repo-relative path: source} (all .py under `root`) -- input for the constant registry (read only, no import)."""
    out = {}
    base = os.path.join(repo, root)
    for dp, dns, fns in os.walk(base):
        dns[:] = sorted(d for d in dns if d != "__pycache__")
        for fn in sorted(fns):
            if fn.endswith(".py"):
                p = os.path.join(dp, fn)
                with open(p, encoding="utf-8", errors="replace") as fh:
                    out[os.path.relpath(p, repo).replace(os.sep, "/")] = fh.read()
    return out


def build_registry(parser: argparse.ArgumentParser, sources: dict) -> dict:
    reg = const_specs(sources)
    reg.update(flag_specs(parser))
    return reg


# ── Claim extraction ────────────────────────────────────────────────────────
_KEYLIKE = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|(?<![\w-])--[a-z][a-z0-9-]*")
#: The word "default" (also 默认): ⛔ "no default" / "non-default" / "without a default" (and Chinese equivalents) are not claims.
_DEFAULT_WORD = re.compile(r"(?<!没有)(?<!没)(?<!无)(?<!不给)(?<!不设)(?<!非)默认"
                           r"|(?<![Nn]o )(?<![Nn]on-)(?<!without )(?<!without a )\b[Dd]efaults?\b")
#: Value + optional unit (stripped, not converted); followed by arithmetic like `* 1024` -> not a single value, not a claim.
_VALU = r"(?P<val>%s)(?!\s*[*/×x+]\s*\d)\s*%s" % (_NUM, _UNIT)
_CLAIM_AFTER_DEFAULT = re.compile(r"^(?:默认|[Dd]efaults?)(?:值|为|是|:|：|=| is| to| of)?\s*[`*]*\s*%s" % _VALU)
_KV = re.compile(r"^[`*]*\s*(?:=|＝|:|：)\s*[`*]*\s*%s(?![\w.])" % _VALU)
_PAREN = re.compile(r"^[`*]*\s*[(（]\s*(?:(?:默认|[Dd]efault)\s*[:：]?\s*)?%s\s*[)）;；,，]" % _VALU)
_VAL_THEN_DEFAULT = re.compile(r"%s\s*[`*]*\s*[(（]\s*(?:默认|[Dd]efault)\s*[)）]" % _VALU)
_FLAG_VALUE_DEFAULT = re.compile(r"^[`*]*\s*(?:=|\s)\s*%s\s*[`*]*\s*[(（]\s*(?:默认|[Dd]efault)\s*[)）]" % _VALU)

_DEFAULT_MENTION = re.compile(r"默认|[Dd]efault")


def _tok_iter(text: str, tok: str):
    return re.finditer(r"(?<![\w-])%s(?![\w-])" % re.escape(tok), text)


def claim(line: str, spec: Spec, others=()) -> tuple:
    """-> (value claimed on this line | None, whether this line claims its default). Looks ahead only up to the next key-like word."""
    text = line or ""
    for tok in spec.tokens:
        for m in _tok_iter(text, tok):
            start = m.end()
            cut = start + NEAR_CHARS
            km = _KEYLIKE.search(text, start)
            if km and km.start() > start:
                cut = min(cut, km.start())
            seg = text[start:cut]
            for rx in ((_KV, _PAREN) if spec.kind == "const" else (_PAREN, _FLAG_VALUE_DEFAULT)):
                v = rx.match(seg)
                if v and (spec.kind == "const" or rx is not _PAREN or _DEFAULT_MENTION.search(seg[:v.end()])):
                    return v.group("val"), True
            d = _DEFAULT_WORD.search(seg)
            if not d:
                continue
            vd = _VAL_THEN_DEFAULT.search(seg)
            if vd and vd.end() >= d.start() and vd.start() <= d.start():
                return vd.group("val"), True
            c = _CLAIM_AFTER_DEFAULT.match(seg[d.start():])
            if c:
                return c.group("val"), True
            return None, True
    return None, False


def _num(s: str):
    try:
        return float((s or "").replace(",", ""))
    except ValueError:
        return None


def scan_text(path: str, text: str, registry: dict) -> list:
    lines = (text or "").splitlines()
    cands = [s for s in registry.values() if any(t in (text or "") for t in s.tokens)]
    out = []
    for i, line in enumerate(lines):
        for spec in cands:
            if not any(t in line for t in spec.tokens):
                continue
            window = "\n".join(lines[i:i + 1 + POINTER_WINDOW])
            if exemption_reason(window):
                continue
            val, asserts = claim(line, spec)
            if val is not None:
                a, b = _num(val), _num(spec.value)
                if a is None or b is None or a != b:
                    out.append(Violation(path, i + 1, spec.name, "stale-default",
                                         "doc says `%s`, code has `%s` (single source of truth: %s)" % (val, spec.value, spec.source),
                                         line.strip()))
                continue
            if asserts and spec.kind == "flag" and not any(p in window for p in spec.pointers):
                out.append(Violation(path, i + 1, spec.name, "restated-default-without-pointer",
                                     "claims the default of %s but no value can be extracted -- code default is `%s`; either write the number or add a pointer: %s"
                                     % (spec.name, spec.value, " / ".join(spec.pointers[:3])), line.strip()))
    return out


def format_violation(v: Violation) -> str:
    return "%s:%d [%s] %s — %s\n      at: %s" % (v.path, v.lineno, v.kind, v.key, v.detail, v.line[:160])
