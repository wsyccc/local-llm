# Don't check "the answer cites a returned URL" by substring: with the trailing `/` stripped, `https://www.examplepay.com` is a prefix of `https://www.examplepay.com.cn/`

## Symptom (2026-11-01 on friday, Qwen searching "Example Cloud (ZETA)" through the tool loop)
- The answer's sources listed only `https://www.examplepay.com.cn/` and an encyclopedia entry, yet `ans.cited` also contained `https://www.examplepay.com/` (which was never written).
- With the same comparison, `https://x.example/` is also "cited" by `https://x.example/abc`; an answer that writes no real returned URL, only a longer one,
  slips past "an answer that cites none of the returned URLs is invalid".

## Root cause
The copied criterion was "the returned URL is a substring of the answer"; to tolerate the model dropping the trailing `/` it also compared with `/` stripped ⇒ any URL with it as a prefix counted.
On the other side: models often write percent-encoded URLs back as decoded non-ASCII text (`/wiki/Caf%C3%A9` → `/wiki/Café`), which substring comparison misses as a real citation.

## Rule
- Search the answer for several spellings of each **returned** URL (as is / trailing `/` stripped / after decoding **only** non-ASCII percent sequences — reserved characters such as `%2F` stay encoded, since decoding them would equate
  different resources); after the match the URL must end (after skipping trailing punctuation / slashes: end of text, whitespace, or a stop character; `(` `'` `_` `~` do not end a URL — they are common
  in Wikipedia-style URLs, and a missed citation is better than a false one): `src/local_llm/agent/websearch.py::cited` (`_forms` / `_url_ends_at` / `_URL_STOP`). ⛔ No substring comparison;
  and don't "extract URLs from the answer and normalize them" either — when the two sides normalize asymmetrically, URLs copied verbatim with quotes / brackets / full-width parentheses fail to match (measured in adversarial review round 2).
- Callers that use `ans.cited` to label "public source" + URL get exactly the URLs the answer really wrote; ⛔ don't re-match by substring yourself.

## Locks
- Lock: tests/test_websearch_agent.py::test_cited_matches_whole_urls_not_prefixes
- Lock: tests/test_websearch_agent.py::test_cited_keeps_parentheses_and_reserved_escapes
- Mutation: `ws-cited-by-substring` in `devtools/mutation-specs/pitfalls.json`

## Source
- End-to-end test on friday, 2026-11-01 (temporary proxy → the NAS's SearXNG; generation through the production proxy at background priority).
- Design doc `docs/design/websearch.md` §6.1 / §9.
