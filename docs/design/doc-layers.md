# Doc layers: read this before adding anything to AGENTS.md / REVIEW_GUIDE.md

> Background (ported from a sibling dev-harness repo): that repo's AGENTS.md grew to 1MB with a 49,000-character longest line -- an agent **physically could not read it**
> (one Read is about 25k tokens, lines over 2000 characters are truncated, Read without a limit only returns the first 2000 lines), so the read gate could only prove "opened".
> Root cause: the docs-sync gate forced every behavior change to touch the navigation file, so details, history and incidents piled up in the navigation layer.
> This repo made "readable in one go" a machine gate from day one: `tests/test_doc_layers.py`, with the rules and exact limits in `devtools/lib/doclayers.py`
> (the numbers live only there; this doc does not repeat them).

## 1. What goes in each layer

| Layer | File | What goes there | What never goes there |
|---|---|---|---|
| (1) Repo navigation | `AGENTS.md` | What the repo is, directory -> design doc, hard gates (one line each), "I want to change X" routing, common commands, hard rules (one sentence each) | Any feature details, history, measurements |
| (2) Coding rules | `REVIEW_GUIDE.md` | Summaries of the rules / test hygiene / DoD (one paragraph each) + pointers to the rule code | The rule code itself (in `devtools/lib/`), long arguments |
| (3) Design docs | `docs/design/<feature>.md` · `docs/integration/<caller>.md` | All details: contracts, commands, flags, env, where rules live, why decisions were made, known limits, incident write-ups | -- no size limit, but no line over the limit (Read truncates) |
| (4) Model docs | `docs/models/<model>.md` | How measurements were done and the decision history; numbers point to `src/local_llm/models/<model>.py` | A second source of truth for model constants |
| (5) Pitfalls | `docs/pitfalls/<area>/<topic>.md` | Reusable implementation pitfalls (format and areas: `docs/pitfalls/README.md`) | Feature descriptions (those are (3)) |
| (5b) Knowledge-base indexes (generated) | `docs/README.md` (top index) · `docs/pitfalls/<area>/README.md` (area index) | Area table, each area's design docs / paths / tests / one line per card -- all computed by `devtools/kb render` from `devtools/lib/kb.py` + the cards | Anything hand-written (the next render overwrites it; lint flags `stale-render`) |
| (6) Release notes | `CHANGELOG.md` | One `## X.Y.Z` section per version: what changed, what callers must do | A development diary |
| (7) Human entry point | `README.md` | What it is, how to install, where to read | Operating details for agents |

## 2. Where new things go

| You are adding | Write it in | Also |
|---|---|---|
| A new feature / CLI subcommand / flag / env | (3) that feature's design doc (create one if missing) | A new design doc must belong to an area (`docs` in `kb.AREAS`, otherwise lint `orphan-doc`); docs-sync requires at least one `docs/**.md` change in the same commit (`docs/pitfalls/` and the generated `docs/README.md` don't count) |
| A new code file / directory | Code | A rule in `kb.ROUTES` must cover it (otherwise lint `unrouted`), then `devtools/kb render` |
| A new pitfall | (5) `docs/pitfalls/<area>/<topic>.md` | `devtools/kb render`; if the area is full, split it (§4) |
| A new hard gate (hook / lint / git hook) | A new section in `docs/design/dev-gates.md` | **One line** in AGENTS.md §1; one sentence in REVIEW_GUIDE.md if people changing code must know it |
| A new coding rule / test-hygiene rule | Rule code in `devtools/lib/`, explanation in `docs/design/dev-gates.md` | **A one-paragraph summary** + pointer in REVIEW_GUIDE.md |
| Measurements / incident write-ups / history of decisions | The matching section of (3) / (4) | Never into (1) or (2) |

## 3. How long

- One navigation line (a table row in (1)): entry point + design-doc path + one hard rule if needed; two sentences or more = belongs in a design doc.
- One rule (a paragraph in (2)): a sentence to a paragraph, pointers for the full text.
- Single lines: no md line in the repo may exceed the limit (the lint scans every md); break long sentences at sentence ends.
- Whole files: (1), (2), this file, and **every doc the read gate requires reading in full** (both kinds of (5b) index + each area's design docs) have byte and line limits
  (`devtools/lib/doclayers.py::size_governed`): anything the read gate makes you read in full must fit in one Read.
- One area: card count and "total bytes the read gate requires" are capped (`devtools/lib/kb.py::MAX_AREA_CARDS` / `MAX_AREA_READ_BYTES`, rationale in the header comment).

## 4. What to do when over the limit

1. **Move down, don't pile up**: move the overflowing part into (3) (or a new design doc) and leave a one-line pointer in its place.
   A design doc that is itself too big -> split it by section into two docs, both registered in that area (`kb.AREAS`).
   **Too many entries -> split the area**: an area with too many cards / too much to read -> split it into two areas (add a row to `AREAS`, split `ROUTES`, move the cards, `devtools/kb render`).
2. Never raise the limits in `devtools/lib/doclayers.py`, delete the lint or exempt a file -- the limits come from measuring the tools
   (what one Read can return); raising them = another "opened but not read".

## 5. Related machine gates

| Gate | What it checks | Rule |
|---|---|---|
| `tests/test_doc_layers.py` | Bytes / lines / line length of (1), (2), this file and the knowledge-base docs the read gate requires; line length of every md | `devtools/lib/doclayers.py` |
| `tests/test_kb.py` | Knowledge-base structure: areas, routes, doc ownership, area limits, generated indexes | `devtools/lib/kb.py` |
| `tests/test_md_tables.py` | Column counts of every md table in the repo | `devtools/lib/mdtables.py` |
| docs-sync (`bash_gate` + `githooks/commit-msg`) | Behavior changes must update a design doc in the same commit (which md count: `doclayers.is_feature_doc`) | `devtools/lib/docssync.py` |
| `tests/test_doc_flag_parity.py` / `tests/test_doc_default_parity.py` | Flags written in docs are accepted by the tool / restated numeric defaults match the code | `devtools/lib/docflags.py` / `docdefaults.py` |
