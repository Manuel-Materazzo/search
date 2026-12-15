# SPDX-License-Identifier: AGPL-3.0-or-later
"""Brave Search via Camoufox sidecar (parses standard JS-rendered desktop SERP)."""

from __future__ import annotations

import typing as t
from urllib.parse import urlencode

from lxml import html as lxml_html

from searx import logger as sxng_logger
from searx.camoufox import build_fetch_request, parse_sidecar_response
from searx.utils import eval_xpath, eval_xpath_list, extract_text

log = sxng_logger.getChild("brave_camoufox")

about = {
    "website": "https://search.brave.com",
    "wikidata_id": "Q107325686",
    "official_api_documentation": "https://brave.com/search/api/",
    "use_official_api": False,
    "require_api_key": False,
    "results": "HTML",
}

categories = ["general", "web"]
paging = True
max_page = 10
time_range_support = True
safesearch = False
enable_http = True
enable_http2 = False

time_range_dict = {
    "day": "pd",
    "week": "pw",
    "month": "pm",
    "year": "py",
}


def request(query: str, params: dict[str, t.Any]) -> None:
    q_params: dict[str, t.Any] = {
        "q": query,
        "source": "web",
    }
    pageno = int(params.get("pageno") or 1)
    if pageno > 1:
        q_params["offset"] = pageno - 1

    time_range = params.get("time_range")
    if time_range in time_range_dict:
        q_params["tf"] = time_range_dict[time_range]

    locale = str(params.get("searxng_locale") or "")
    accept_lang: str | None = None
    if locale and locale not in ("all", "auto"):
        lang_code = locale.split("-")[0]
        accept_lang = f"{locale},{lang_code};q=0.9"

    target_url = f"https://search.brave.com/search?{urlencode(q_params)}"
    build_fetch_request(
        params,
        provider="brave",
        target_url=target_url,
        wait_selector='div[data-type="web"], .snippet',
        settle_ms=600,
        accept_language=accept_lang,
    )


def _parse_brave_sveltekit_json(raw_html: str) -> list[dict[str, t.Any]]:
    """Extract results from Brave's embedded SvelteKit JSON payload when present."""
    try:
        from searx.engines.brave import extract_json_data  # pylint: disable=import-outside-toplevel

        json_data = extract_json_data(raw_html)
        data = json_data["data"][1]["data"]
        if data.get("noResults"):
            return []
        web_results = data["body"]["response"]["web"]["results"]
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("brave camoufox SvelteKit JSON parse skipped: %s", exc)
        return []

    parsed: list[dict[str, t.Any]] = []
    seen_urls: set[str] = set()
    for item in web_results:
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url.startswith(("http://", "https://")) or not title or url in seen_urls:
            continue
        seen_urls.add(url)
        parsed.append(
            {
                "url": url,
                "title": title,
                "content": str(item.get("description") or "").strip(),
            }
        )
    return parsed


def response(resp: t.Any) -> list[dict[str, t.Any]]:
    raw_html = parse_sidecar_response(resp, engine_name="brave camoufox", provider="brave")
    if not raw_html:
        return []

    # 1. Try Brave's embedded SvelteKit JSON payload
    svelte_results = _parse_brave_sveltekit_json(raw_html)
    dom = lxml_html.fromstring(raw_html)

    # 2. Also try rendered DOM XPath extraction if SvelteKit returned few/no results
    dom_results: list[dict[str, t.Any]] = []
    snippets = eval_xpath_list(dom, '//*[@data-type="web"]')
    if not snippets:
        snippets = eval_xpath_list(dom, '//*[@id="results"]//div[contains(@class, "snippet")]')

    if len(svelte_results) < 3:
        seen_urls: set[str] = set()
        for item in snippets:
            # Check all candidate <a> elements inside the snippet (preferred title links first, then any link)
            preferred_links = eval_xpath_list(
                item, './/a[@href][.//div[contains(@class, "title")] or .//span[contains(@class, "title")] or .//h3]'
            )
            all_links = eval_xpath_list(item, './/a[@href]')
            candidate_links = preferred_links + [lnk for lnk in all_links if lnk not in preferred_links]

            url = ""
            title = ""
            for link in candidate_links:
                href = link.attrib.get("href", "").strip()
                if href.startswith("/go/"):
                    href = f"https://search.brave.com{href}"
                if not href.startswith(("http://", "https://")):
                    continue
                if "search.brave.com/" in href and not href.startswith("https://search.brave.com/go/"):
                    continue
                if href in seen_urls:
                    continue
                title_nodes = eval_xpath_list(link, './/*[contains(@class, "title")] | .//h3')
                cand_title = extract_text(title_nodes[0] if title_nodes else link).strip()
                if cand_title:
                    url = href
                    title = cand_title
                    break

            if not url or not title:
                continue

            content = ""
            for xpath in (
                './/*[contains(@class, "snippet-description")]',
                './/*[contains(@class, "generic-snippet")]//div[contains(@class, "content")]',
                './/p[contains(@class, "snippet-description")]',
                './/div[contains(@class, "content")]',
                './/p',
            ):
                desc_nodes = eval_xpath_list(item, xpath)
                if desc_nodes:
                    cand = extract_text(desc_nodes[0]).strip()
                    if cand and cand != title:
                        content = cand
                        break

            seen_urls.add(url)
            dom_results.append(
                {
                    "url": url,
                    "title": title,
                    "content": content,
                }
            )

    results = list(svelte_results if len(svelte_results) >= len(dom_results) else dom_results)
    main_count = len(results)

    # Related queries
    for sug_node in eval_xpath_list(dom, '//div[@id="related-queries"]//a'):
        sug = extract_text(sug_node).strip()
        if sug:
            results.append({"suggestion": sug})

    if main_count <= 2:
        page_title = extract_text(eval_xpath(dom, '//title')).strip()
        sample_snippet = (
            lxml_html.tostring(snippets[0], encoding="unicode")[:400] if snippets else ""
        )
        log.warning(
            "brave camoufox low results (main=%d, svelte=%d, dom=%d, snippets=%d, title=%r, sample=%r)",
            main_count,
            len(svelte_results),
            len(dom_results),
            len(snippets),
            page_title,
            sample_snippet,
        )

    return results
