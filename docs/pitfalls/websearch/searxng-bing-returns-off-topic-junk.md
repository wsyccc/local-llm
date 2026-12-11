# The NAS SearXNG's bing engine returns off-topic junk for normal queries (adult sites without safesearch): send `safesearch` in the form and always treat results as untrusted material

## Symptom (2026-11-01, friday → NAS, measured)
- Query "Contoso card issuing API": SearXNG returned 40 results; of the top 8 after normalization, 4 were adult sites from **bing** (titles / URLs unrelated to the query);
  the ones from duckduckgo / brave were on topic (`developer.contoso.example/docs/…`).
- The same query with `safesearch=2`: the adult sites were gone, but bing still mixed in 1 off-topic result (a supermarket product page).
- google was always in `unresponsive_engines` (`access denied` / `Suspended: access denied`).

## Root cause
SearXNG only aggregates results from its engines; on this instance the bing engine returns content unrelated to English proper-noun queries — this repo can't control upstream engine quality.
SearXNG's `safesearch` defaults to 0 (no filtering).

## Rule
- The fixed remote script's POST form always includes `safesearch` (value `src/local_llm/serve/config.py::WEB_SEARCH_SAFESEARCH`;
  script `src/local_llm/serve/websearch.py::remote_script`).
- Results are always untrusted material: the text returned to the model starts with an untrusted-content notice (`src/local_llm/agent/websearch.py::render`), and the answer cites only the URLs it actually used
  (`judge` only requires "cites at least one returned URL") — the model is free to ignore off-topic ones.
- Removing bing's off-topic results at the source = changing the NAS SearXNG's engine configuration (the NAS owner's job; ⛔ this repo doesn't touch the NAS). This repo ⛔ doesn't filter results by engine name
  (engines change and get fixed; a name list = keeping a second copy of upstream state here).

## Locks
- Lock: tests/test_websearch_serve.py::test_remote_script_posts_the_query_form_with_safesearch_and_never_follows_redirects
- Mutation: `ws-no-safesearch` in `devtools/mutation-specs/pitfalls.json`

## Source
- Measured on friday 2026-11-01: the same query once without and once with `safesearch=2`.
- Design doc `docs/design/websearch.md` §9 / §10.
