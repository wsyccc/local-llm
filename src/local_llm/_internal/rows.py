# -*- coding: utf-8 -*-
"""One reconciliation row of a health check (the output unit of `serve check`; plain data).

Four verdicts: match / pending (declaration changed, needs a human restart to take effect) / drift (needs a human fix) / unjudgeable (⛔ unjudgeable != match).
`fix` = a copy-pasteable fix command that **states which host to run it on** (hard requirement); `want` / `got` go into logs -- ⛔ never put key values in them.
The one-line summary shape matches the consumer family (the dev harness's `deploy-check`): `<marker> <OK|PENDING|DRIFT|UNKNOWN|SKIP> [ok=N pending=N drift=N unknown=N] <body>`.
"""
from __future__ import annotations

import dataclasses
from typing import Iterable, List, Tuple

MATCH, PENDING, DRIFT, UNJUDGEABLE = "match", "pending", "drift", "unjudgeable"
VERDICTS = (MATCH, PENDING, DRIFT, UNJUDGEABLE)
STATUS_OK, STATUS_PENDING, STATUS_DRIFT, STATUS_UNKNOWN, STATUS_SKIP = "OK", "PENDING", "DRIFT", "UNKNOWN", "SKIP"
_STATUS = {MATCH: STATUS_OK, PENDING: STATUS_PENDING, DRIFT: STATUS_DRIFT, UNJUDGEABLE: STATUS_UNKNOWN}
_SEVERITY = {STATUS_OK: 0, STATUS_PENDING: 1, STATUS_UNKNOWN: 2, STATUS_DRIFT: 3}


@dataclasses.dataclass(frozen=True)
class Row:
    subject: str
    facet: str
    want: str
    got: str
    verdict: str
    why: str = ""
    fix: str = ""

    @property
    def one(self) -> str:
        head = "%s[%s]" % (self.subject, self.facet)
        if self.verdict == MATCH:
            return "%s match (%s)" % (head, self.want)
        if self.verdict == UNJUDGEABLE:
            return "%s **unjudgeable**: %s" % (head, self.why or "(no reason given)")
        body = "%s declared=%s actual=%s" % (head, self.want or "(empty)", self.got or "(empty)")
        return body + (" —— " + self.why if self.why else "")

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def status(rows: Iterable[Row]) -> str:
    """Overall status word: the most severe one (DRIFT > UNKNOWN > PENDING > OK); empty = SKIP."""
    rows = list(rows or ())
    if not rows:
        return STATUS_SKIP
    worst = STATUS_OK
    for r in rows:
        s = _STATUS.get(r.verdict, STATUS_UNKNOWN)
        if _SEVERITY[s] > _SEVERITY[worst]:
            worst = s
    return worst


def render_oneline(marker: str, rows: Iterable[Row], *, skip_note: str = "", ok_note: str = "") -> Tuple[str, str]:
    rows = list(rows or ())
    st = status(rows)
    c = {v: sum(1 for r in rows if r.verdict == v) for v in VERDICTS}
    head = "%s %s [ok=%d pending=%d drift=%d unknown=%d] " % (marker, st, c[MATCH], c[PENDING], c[DRIFT],
                                                               c[UNJUDGEABLE])
    if not rows:
        return st, head + (skip_note or "(nothing to reconcile)")
    bad: List[Row] = [r for r in rows if r.verdict != MATCH]
    if not bad:
        return st, head + (ok_note or "all match")
    body = "; ".join(r.one for r in bad)
    fixes = list(dict.fromkeys(r.fix for r in bad if r.fix))
    if fixes:
        body += " ‖ fix: " + " | ".join(fixes)
    return st, " ".join((head + body).split("\n"))
