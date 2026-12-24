# SPDX-License-Identifier: AGPL-3.0-or-later
"""Startpage Search via Camoufox sidecar (parses standard JS-rendered desktop SERP)."""

from __future__ import annotations

import typing as t
from urllib.parse import urlencode

from lxml import etree
from lxml import html as lxml_html

from searx.camoufox import build_fetch_request, parse_sidecar_response
from searx.utils import eval_xpath_list, extract_text

about = {
    "website": "https://www.startpage.com",
    "wikidata_id": "Q2333295",
    "official_api_documentation": None,
    "use_official_api": False,
    "require_api_key": False,
    "results": "HTML",
}

categories = ["general", "web"]
paging = True
max_page = 20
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


def request(query: str, params: dict[str, t.Any]) -> None:
    q_params: dict[str, t.Any] = {
        "query": query,
        "cat": "web",
        "pl": "ext-ff",
    }
    pageno = int(params.get("pageno") or 1)
    if pageno > 1:
        q_params["page"] = pageno

    time_range = params.get("time_range")
    if time_range in time_range_dict:
        q_params["with_date"] = time_range_dict[time_range]

    locale = str(params.get("searxng_locale") or "")
    accept_lang: str | None = None
    if locale and locale not in ("all", "auto"):
        lang_code = locale.split("-")[0]
        accept_lang = f"{locale},{lang_code};q=0.9"

    target_url = f"https://www.startpage.com/sp/search?{urlencode(q_params)}"
    build_fetch_request(
        params,
        provider="startpage",
        target_url=target_url,
        wait_selector=".w-gl .result, .result-title, .w-gl__result",
        settle_ms=500,
        accept_language=accept_lang,
    )


def response(resp: t.Any) -> list[dict[str, t.Any]]:
    raw_html = parse_sidecar_response(resp, engine_name="startpage camoufox", provider="startpage")
    if not raw_html:
        return []

    dom = lxml_html.fromstring(raw_html)
    # Until hydration, inline <style> elements sit inside the result nodes and would leak into the text
    etree.strip_elements(dom, "style", "script", with_tail=False)
    results: list[dict[str, t.Any]] = []
    seen_urls: set[str] = set()

    containers = eval_xpath_list(
        dom,
        '//div[contains(@class, "w-gl")]//div[contains(@class, "result") and not(contains(@class, "result-"))]',
    )
    if not containers:
        containers = eval_xpath_list(dom, '//div[contains(@class, "w-gl__result")]')

    for block in containers:
        link_nodes = eval_xpath_list(block, './/a[contains(@class, "result-title") or contains(@class, "result-link")][@href][1]')
        if not link_nodes:
            link_nodes = eval_xpath_list(block, './/a[@href][.//h2 or .//h3][1]')
        if not link_nodes:
            continue

        url = link_nodes[0].attrib.get("href", "").strip()
        if not url.startswith(("http://", "https://")) or url in seen_urls:
            continue

        title = extract_text(link_nodes[0]).strip()
        if not title:
            heading = eval_xpath_list(block, './/h2 | .//h3')
            title = extract_text(heading[0]).strip() if heading else ""
        if not title:
            continue

        content = ""
        for xpath in (
            './/p[contains(@class, "description")]',
            './/p[contains(@class, "w-gl__description")]',
            './/div[contains(@class, "description")]',
        ):
            desc_nodes = eval_xpath_list(block, xpath)
            if desc_nodes:
                content = extract_text(desc_nodes[0]).strip()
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

    return results
