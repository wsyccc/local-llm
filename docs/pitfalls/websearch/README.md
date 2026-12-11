# Knowledge area websearch -- Web search: the proxy's search gate (NAS SearXNG backend), client, the web_search tool for models

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/websearch.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/serve/websearch.py`
- `src/local_llm/client/websearch.py`
- `src/local_llm/agent/websearch.py`

## Run at least these after a change

- `tests/test_websearch_*.py`

## Pitfalls in this area (3 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [citation-check-must-match-whole-urls.md](citation-check-must-match-whole-urls.md) | Don't check "the answer cites a returned URL" by substring: with the trailing `/` stripped, `https://www.examplepay.com` is a prefix of `https://www.examplepay.com.cn/` |
| [searxng-answers-are-objects-not-strings.md](searxng-answers-are-objects-not-strings.md) | In the NAS's SearXNG JSON, `answers` is a list of objects, not strings: validating them as strings makes every query with an instant answer fail entirely |
| [searxng-bing-returns-off-topic-junk.md](searxng-bing-returns-off-topic-junk.md) | The NAS SearXNG's bing engine returns off-topic junk for normal queries (adult sites without safesearch): send `safesearch` in the form and always treat results as untrusted material |

## Pitfalls from other areas that also apply here (cards that say `Also in: websearch`)

| Card | One line |
|---|---|
| [agent/toolloop-stop-keeps-the-last-tool-step.md](../agent/toolloop-stop-keeps-the-last-tool-step.md) | When the tool loop stops right after a tool-call step, `out.result` is that step's ok result with empty text: check `stop_reason` before judging the answer |
