# Knowledge area devtools -- Machine gates for coding discipline, test infrastructure, doc layering, the knowledge base itself, releases

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/dev-gates.md`
- `docs/design/doc-layers.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/__init__.py`
- `devtools/**`
- `githooks/**`
- `.claude/**`
- `pyproject.toml`
- `pytest.ini`
- `requirements-dev.txt`

## Run at least these after a change

- `tests/test_devtools_*.py`
- `tests/test_doc_*.py`
- `tests/test_md_tables.py`
- `tests/test_kb.py`
- `tests/test_pitfalls_index.py`
- `tests/test_test_hygiene.py`
- `tests/test_atomic_write.py`
- `tests/test_conftest_seal.py`
- `tests/test_release.py`

## Pitfalls in this area (2 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [fake-engine-busy-time-is-an-event-not-a-sleep-sum.md](fake-engine-busy-time-is-an-event-not-a-sleep-sum.md) | Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times |
| [release-tag-must-be-on-remote-main.md](release-tag-must-be-on-remote-main.md) | A release tag must be on remote main: in a repo where only the tag was pushed, callers' pip install by tag dies at `git rev-parse HEAD` |
