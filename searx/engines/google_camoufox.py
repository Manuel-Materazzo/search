# SPDX-License-Identifier: AGPL-3.0-or-later
"""Google Search via Camoufox sidecar (parses standard JS-rendered desktop SERP)."""

from __future__ import annotations

import typing as t
from urllib.parse import parse_qs, urlencode, urlparse

from lxml import html as lxml_html

from searx import logger as sxng_logger
from searx.camoufox import build_fetch_request, parse_sidecar_response
from searx.utils import eval_xpath, eval_xpath_list, extract_text

log = sxng_logger.getChild("google_camoufox")

about = {
    "website": "https://www.google.com",
    "wikidata_id": "Q9366",
    "official_api_documentation": "https://developers.google.com/custom-search/",
    "use_official_api": False,
    "require_api_key": False,
    "results": "HTML",
}

categories = ["general", "web"]
paging = True
max_page = 50
time_range_support = True
safesearch = True
enable_http = True
enable_http2 = False

time_range_dict = {
    "day": "qdr:d",
    "week": "qdr:w",
    "month": "qdr:m",
    "year": "qdr:y",
}

safesearch_dict = {
    0: "off",
    1: "medium",
    2: "active",
}


def _clean_google_url(href: str) -> str | None:
    if not href:
        return None
    if href.startswith("/goto?url="):
        return f"https://www.google.com{href}"
    if href.startswith("/url?") or (
        href.startswith(("http://", "https://")) and urlparse(href).path == "/url" and "google." in urlparse(href).netloc
    ):
        qs = parse_qs(urlparse(href).query)
        href = (qs.get("q") or qs.get("url") or [""])[0]
    if not href.startswith(("http://", "https://")):
        return None
    parsed = urlparse(href)
    if parsed.netloc.endswith(".google.com") and parsed.path.startswith(
        ("/search", "/sorry", "/preferences", "/aclk", "/imgres")
    ):
        return None
    return href


def _resolve_goto_urls(results: list[dict[str, t.Any]]) -> None:
    """Resolve Google's ``/goto?url=`` redirect links to their true destination URLs when possible."""
    goto_items = [r for r in results if r.get("url", "").startswith("https://www.google.com/goto?url=")]
    if not goto_items:
        return
    try:
        from concurrent.futures import ThreadPoolExecutor  # pylint: disable=import-outside-toplevel
        from curl_cffi import requests as cffi_requests  # pylint: disable=import-outside-toplevel

        def _resolve_one(item: dict[str, t.Any]) -> None:
            try:
                r = cffi_requests.get(
                    item["url"],
                    allow_redirects=False,
                    timeout=2.5,
                    impersonate="chrome",
                )
                loc = r.headers.get("location") or r.headers.get("Location")
                if loc and loc.startswith(("http://", "https://")):
                    item["url"] = loc
            except Exception:  # pylint: disable=broad-except
                pass

        with ThreadPoolExecutor(max_workers=min(8, len(goto_items))) as pool:
            list(pool.map(_resolve_one, goto_items, timeout=4.0))
    except Exception:  # pylint: disable=broad-except
        pass


def request(query: str, params: dict[str, t.Any]) -> None:
    q_params: dict[str, t.Any] = {
        "q": query,
        "udm": "14",
        "pws": "0",
        "ie": "utf8",
        "oe": "utf8",
    }
    pageno = int(params.get("pageno") or 1)
    if pageno > 1:
        q_params["start"] = (pageno - 1) * 10

    time_range = params.get("time_range")
    if time_range in time_range_dict:
        q_params["tbs"] = time_range_dict[time_range]

    safe = int(params.get("safesearch") or 0)
    if safe in safesearch_dict:
        q_params["safe"] = safesearch_dict[safe]

    locale = str(params.get("searxng_locale") or "")
    accept_lang: str | None = None
    if locale and locale not in ("all", "auto"):
        lang_code = locale.split("-")[0]
        q_params["hl"] = lang_code
        accept_lang = f"{locale},{lang_code};q=0.9"

    target_url = f"https://www.google.com/search?{urlencode(q_params)}"
    build_fetch_request(
        params,
        provider="google",
        target_url=target_url,
        wait_selector="#search, #rso",
        settle_ms=400,
        accept_language=accept_lang,
    )


def response(resp: t.Any) -> list[dict[str, t.Any]]:
    raw_html = parse_sidecar_response(resp, engine_name="google camoufox", provider="google")
    if not raw_html:
        return []

    dom = lxml_html.fromstring(raw_html)
    results: list[dict[str, t.Any]] = []
    seen_urls: set[str] = set()

    # Resilient class-agnostic extraction:
    # 1. <a> wrapping <h3> (classic desktop)
    # 2. <h3> wrapping <a> (alternate layout)
    # 3. <a> wrapping role="heading" inside #rso/#search
    anchors = eval_xpath_list(dom, '//div[@id="rso"]//a[@href][.//h3] | //div[@id="rso"]//h3//a[@href]')
    if not anchors:
        anchors = eval_xpath_list(dom, '//div[@id="search"]//a[@href][.//h3] | //div[@id="search"]//h3//a[@href]')
    if not anchors:
        anchors = eval_xpath_list(
            dom,
            '//div[@id="rso" or @id="search"]//a[@href][.//*[@role="heading"]]',
        )
    if not anchors:
        anchors = eval_xpath_list(dom, '//a[@href][.//h3] | //h3//a[@href]')

    for anchor in anchors:
        url = _clean_google_url(anchor.attrib.get("href", ""))
        if not url or url in seen_urls:
            continue

        h3_nodes = eval_xpath_list(anchor, './/h3[1] | .//*[@role="heading"][1]')
        title = extract_text(h3_nodes[0]).strip() if h3_nodes else extract_text(anchor).strip()
        if not title:
            continue

        # Walk up to the actual top-level result card (never match arbitrary classes containing the letter 'g')
        content = ""
        parent_blocks = eval_xpath_list(
            anchor,
            'ancestor::div[contains(concat(" ", normalize-space(@class), " "), " MjjYud ") '
            'or contains(concat(" ", normalize-space(@class), " "), " g ") or @data-rpos][1]',
        )
        if not parent_blocks:
            parent_blocks = eval_xpath_list(anchor, 'ancestor::div[parent::div[@id="rso"]][1]')
        block = parent_blocks[0] if parent_blocks else anchor.getparent()
        if block is not None:
            for xpath in (
                './/div[contains(@class, "VwiC3b")]',
                './/div[@data-sncf="1"]',
                './/div[@data-sncf="2"]',
                './/div[contains(@style, "-webkit-line-clamp")]',
                './/span[contains(@class, "aCOpRe")]',
                './/div[contains(@class, "IsZvec")]',
            ):
                snippet_nodes = eval_xpath_list(block, xpath)
                if snippet_nodes:
                    cand = extract_text(snippet_nodes[0]).strip()
                    if cand and cand != title:
                        content = cand
                        break

            # Generic fallback: pick the longest descriptive text div/span inside the card not containing the link
            if not content:
                best = ""
                for cand_el in eval_xpath_list(block, './/*[(self::div or self::span) and not(.//h3) and not(.//a) and not(.//cite)]'):
                    txt = extract_text(cand_el).strip()
                    if len(txt) > len(best) and txt != title and not txt.startswith(("http://", "https://")):
                        best = txt
                if len(best) >= 20:
                    content = best

        seen_urls.add(url)
        results.append(
            {
                "url": url,
                "title": title,
                "content": content,
            }
        )

    # Resolve /goto?url=... redirects to direct destination URLs (falls back gracefully)
    _resolve_goto_urls(results)

    # Related searches / suggestions
    for sug_node in eval_xpath_list(dom, '//div[@id="botstuff"]//a//div[contains(@class, "s75CSd")]'):
        sug = extract_text(sug_node).strip()
        if sug:
            results.append({"suggestion": sug})

    # Spelling correction
    corr_node = eval_xpath(dom, '//a[@id="fprsl"]')
    if corr_node:
        corr_text = extract_text(corr_node).strip()
        if corr_text:
            results.append({"correction": corr_text})

    if not results:
        page_title = extract_text(eval_xpath(dom, '//title')).strip()
        rso_cnt = len(eval_xpath_list(dom, '//div[@id="rso"]'))
        h3_nodes = eval_xpath_list(dom, '//h3')
        sample_h3 = [extract_text(n).strip()[:50] for n in h3_nodes[:3]]
        sample_hrefs = [a.attrib.get("href", "")[:80] for a in anchors[:3]]
        log.warning(
            "google camoufox parsed 0 results (html_len=%d, title=%r, rso=%d, h3=%d, anchors=%d, sample_h3=%r, sample_hrefs=%r)",
            len(raw_html),
            page_title,
            rso_cnt,
            len(h3_nodes),
            len(anchors),
            sample_h3,
            sample_hrefs,
        )

    return results
