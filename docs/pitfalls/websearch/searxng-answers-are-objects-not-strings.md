# In the NAS's SearXNG JSON, `answers` is a list of objects, not strings: validating them as strings makes every query with an instant answer fail entirely

## Symptom (2026-11-01, friday → NAS, measured)
- "avg 1 2 3": `answers` = `[{"url": null, "engine": "answerer: avg", "parsed_url": null, "template": "answer/legacy.html",
  "answer": "[en] avg(1, 2, 3) = 2 "}]`, `results` empty; "sha256 hello": one `answers` entry with `engine: "plugin: hash_plugin"`, plus 20 results.
- The copied validation (Gideon's current `gateway/websearch.py`: "answers must be a list of strings; explicit null is bad too") judged this response structurally broken ⇒
  whenever SearXNG returns an instant answer (calculation / hash / conversion / some entity questions), the whole search is `search_failed` and the 20 results are thrown away with it.

## Root cause
Newer SearXNG models answers as a structured result type; in JSON output each answer is an object (text in `answer`, some with `url`); older versions used strings.

## Rule
- Accept both shapes in `answers`: a string, or an object with a string `answer`; other items (answer types like translation / weather that may lack `answer`, null, numbers) are **dropped and counted**
  (`x_web_search.answers_dropped`) — an auxiliary field ⛔ must not sink the whole search; only `answers` not being a list is structurally broken:
  `src/local_llm/serve/websearch.py::_answers` (called by `parse_output`). Externally it's still a list of strings (`answers` truncated to `config.WEB_SEARCH_MAX_ANSWER_CHARS`).
- Before changing the SearXNG version / switching backends, check the shape of `answers` with a query that produces an instant answer (e.g. `avg 1 2 3`).
- Gideon's current copy has the same hole (it goes away once it switches to this library; if fixing before then, follow this card).

## Locks
- Lock: tests/test_websearch_serve.py::test_answers_are_objects_on_the_real_searxng_and_strings_on_old_ones
- Mutation: `ws-answers-strings-only` in `devtools/mutation-specs/pitfalls.json`

## Source
- Raised as a suspicion in adversarial review round 1 ("newer SearXNG answers are objects", unverified); confirmed on friday
  by running "avg 1 2 3" and "sha256 hello" once each against the NAS's SearXNG via `ssh nas`.
