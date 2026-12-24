"""The brain's one web tool backend: a public web search behind a Dora screen.

``make_searcher()`` returns ``search(query)``, which answers ``Ok(answer, urls,
domains)`` or ``Refused(code)`` and never raises. The query is screened with
``dora_screen.screen`` FIRST: any failure (a deny word, a secret, an unreadable
deny list) is ``Refused("dora")`` and no backend is built or called. Only then
is the research adapter built (lazily, so importing this module or building a
searcher has no network effect); it grants the CLI exactly ``WebSearch`` and
nothing else (no fetch, no browser). A timeout is ``Refused("timeout")``; any
other failure is ``Refused("unavailable")``; partial text is never returned.
"""
from __future__ import annotations

import re
from collections import namedtuple
from urllib.parse import urlsplit

from jarvis import dora_screen

#: Seconds one search may take inside a brain turn (the research default, 180, is too long).
TIMEOUT_SECONDS = 60

Ok = namedtuple("Ok", "answer urls domains")
Refused = namedtuple("Refused", "code")


_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
#: A DNS name: ASCII labels (punycode xn-- included), at least one dot, a top label with a letter
#: that is not 0x<hex>, which a browser reads as a number (so no IP literal).
_HOST = re.compile(rf"(?:{_LABEL}\.)+(?!0x[0-9a-f]*\Z)(?=[a-z0-9-]*[a-z]){_LABEL}")
#: urlsplit silently drops tab/CR/LF (so "a.example\tsecret" parses as host "a.examplesecret"): such a URL is never trusted.
_RAW_BAD = re.compile(r"[\s\x00-\x1f\x7f\\]")


def _host(url):
    """The URL's host when it is a valid DNS name, else ``""``: never path, port, address or escape material."""
    # ASCII only: lower() maps e.g. KELVIN SIGN U+212A to "k", so a non-ASCII host could pass as another name
    if type(url) is not str or not url.isascii() or _RAW_BAD.search(url):
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except (ValueError, TypeError, AttributeError):
        return ""
    if "[" in parts.netloc:  # an IP literal; the parser hands out "[v1.example]" as the name "v1.example"
        return ""
    return host if type(host) is str and len(host) <= 253 and _HOST.fullmatch(host) else ""


def _domains(urls):
    """Valid host names only, lower case, first-seen order: no path, query or credentials."""
    return tuple(dict.fromkeys(host for host in map(_host, urls) if host))


def _default_factory(timeout):
    from jarvis import intent

    return intent.ClaudeResearchAdapter(timeout_seconds=timeout)


def make_searcher(adapter_factory=None, timeout=TIMEOUT_SECONDS):
    """``adapter_factory()`` builds the research adapter on the first screened query
    (tests pass a fake); None builds the real one with its defaults."""
    factory = adapter_factory or (lambda: _default_factory(timeout))

    def search(query):
        try:
            allowed, _label = dora_screen.screen(query)
        except Exception:  # the screen itself failing is a doubt, never a pass
            allowed = False
        if allowed is not True:
            return Refused("dora")
        try:
            return _search(factory(), query)
        except Exception as exc:  # adapter boundary: a typed refusal, never a raise
            # by name: importing subprocess here would add a process-spawning module to the allow-list
            return Refused("timeout" if type(exc).__name__ == "TimeoutExpired" else "unavailable")

    return search


def _search(adapter, query):
    from jarvis import intent
    from jarvis.connectors.claude_code import TIMEOUT_MESSAGE
    from jarvis.contracts import MODEL_ANSWER_RESULT_KEY, ActionScope, ModelAnswer, SessionState, Task
    from jarvis.destinations import DEFAULT_TASK_DESTINATION

    availability = adapter.availability()
    if not availability.available:
        return Refused("unavailable")
    task = Task(objective=query, capability="web_research",
                scope=ActionScope(action="research", destination=DEFAULT_TASK_DESTINATION))
    result = adapter.complete(task, SessionState(objective=query))
    if not result.ok:
        message = result.error.message if result.error is not None else ""
        return Refused("timeout" if message == TIMEOUT_MESSAGE else "unavailable")
    data = result.data if isinstance(result.data, dict) else {}
    answer = data.get(MODEL_ANSWER_RESULT_KEY)
    structured = data.get("structured") if isinstance(data.get("structured"), dict) else None
    if structured is None and (type(answer) is not ModelAnswer or not answer.present):
        return Refused("unavailable")
    links = [link for link in data.get("search_links") or [] if isinstance(link, dict) and type(link.get("url")) is str]
    reply, sources, _cited = intent.parse_research(structured if structured is not None else answer.content, links)
    if not reply:
        return Refused("unavailable")
    urls = tuple(source["url"] for source in sources if type(source.get("url")) is str and _host(source["url"]))
    return Ok(reply, urls, _domains(urls))
