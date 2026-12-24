# SPDX-License-Identifier: AGPL-3.0-or-later
"""DuckDuckGo Search via Camoufox sidecar (parses standard JS-rendered desktop SERP)."""

from __future__ import annotations

import typing as t
from urllib.parse import urlencode

from lxml import html as lxml_html

from searx.camoufox import build_fetch_request, parse_sidecar_response
from searx.utils import eval_xpath_list, extract_text

about = {
    "website": "https://duckduckgo.com",
    "wikidata_id": "Q12805",
    "official_api_documentation": "https://duckduckgo.com/api",
    "use_official_api": False,
    "require_api_key": False,
    "results": "HTML",
}

categories = ["general", "web"]
paging = False
time_range_support = True
safesearch = True
enable_http = True
enable_http2 = False

time_range_dict = {
    "day": "d",
    "week": "w",
    "month": "m",
    "year": "y",
}

safesearch_dict = {
    0: "-2",
    1: "-1",
    2: "1",
}


def request(query: str, params: dict[str, t.Any]) -> None:
    q_params: dict[str, t.Any] = {
        "q": query,
        "ia": "web",
    }

    time_range = params.get("time_range")
    if time_range in time_range_dict:
        q_params["df"] = time_range_dict[time_range]

    safe = int(params.get("safesearch") or 0)
    if safe in safesearch_dict:
        q_params["kp"] = safesearch_dict[safe]

    locale = str(params.get("searxng_locale") or "")
    accept_lang: str | None = None
    if locale and locale not in ("all", "auto"):
        lang_code = locale.split("-")[0]
        accept_lang = f"{locale},{lang_code};q=0.9"

    target_url = f"https://duckduckgo.com/?{urlencode(q_params)}"
    build_fetch_request(
        params,
        provider="duckduckgo",
        target_url=target_url,
        # don't wait for the list container: it can be mounted before the results are
        wait_selector='article[data-testid="result"], [class*="anomaly-modal"]',
        accept_language=accept_lang,
    )


def response(resp: t.Any) -> list[dict[str, t.Any]]:
    raw_html = parse_sidecar_response(resp, engine_name="duckduckgo camoufox", provider="duckduckgo")
    if not raw_html:
        return []

    dom = lxml_html.fromstring(raw_html)
    results: list[dict[str, t.Any]] = []
    seen_urls: set[str] = set()

    articles = eval_xpath_list(dom, '//article[@data-testid="result"]')
    if not articles:
        articles = eval_xpath_list(dom, '//ol[contains(@class, "react-results--main")]//li//article')

    for article in articles:
        link_nodes = eval_xpath_list(article, './/a[@data-testid="result-title-a"][@href][1]')
        if not link_nodes:
            link_nodes = eval_xpath_list(article, './/h2//a[@href][1]')
        if not link_nodes:
            continue

        url = link_nodes[0].attrib.get("href", "").strip()
        if not url.startswith(("http://", "https://")) or url in seen_urls:
            continue

        title = extract_text(link_nodes[0]).strip()
        if not title:
            continue

        content = ""
        for xpath in (
            './/*[@data-result="snippet"]',
            './/div[contains(@data-testid, "result-snippet")]',
            './/span[contains(@class, "kY2IgmnCmOGjharHErah")]',
        ):
            snippet_nodes = eval_xpath_list(article, xpath)
            if snippet_nodes:
                content = extract_text(snippet_nodes[0]).strip()
                if content:
                    break

        seen_urls.add(url)
        results.append(
            {
                "url": url,
                "title": title,
                "content": content,
            }
        )

    # Related searches
    for rel_node in eval_xpath_list(dom, '//section[@data-testid="related-searches"]//a'):
        sug = extract_text(rel_node).strip()
        if sug:
            results.append({"suggestion": sug})

    return results
