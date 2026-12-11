# -*- coding: utf-8 -*-
"""local_llm.client -- client for the local model service (standard library only). Design doc: `docs/design/client.md`.

    from local_llm.client import Client, KeyFile
    c = Client(base_url="http://<proxy-host>:<port>/v1", key=KeyFile("~/.config/<you>/llm.key"), caller="<you>")
    r = c.chat(msgs, purpose="x.y", max_tokens=800, budget_s=120, priority="interactive")
"""
from local_llm.client.capabilities import Caps, CapsError  # noqa: F401
from local_llm.client.core import (  # noqa: F401
    ADVICE_DEFER, ADVICE_FALLBACK, CONFIG_FAILURES, FAILURES, STOP_REASONS, TRANSIENT, Client, Result, advice_for,
    image_part, text_part)
from local_llm.client.embed import EmbedResult  # noqa: F401
from local_llm.client.keysource import KeyFile  # noqa: F401
from local_llm.client.reach import Route  # noqa: F401
from local_llm.client.websearch import WebSearchResult  # noqa: F401
