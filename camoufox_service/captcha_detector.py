# SPDX-License-Identifier: AGPL-3.0-or-later
"""CAPTCHA and anti-bot challenge detection heuristics for supported search providers.

This module only *detects* when a provider serves a visual CAPTCHA or verification
challenge so the sidecar can pause the browser page and hand visual control to the
human user via the SearXNG UI. It never attempts to solve or bypass challenges.
"""

from __future__ import annotations

from urllib.parse import urlparse

# Generic challenge indicators across providers
_GENERIC_HTML_MARKERS = (
    "g-recaptcha",
    "recaptcha/api.js",
    "h-captcha",
    "hcaptcha.com/1/api.js",
    "cf-turnstile",
    "challenges.cloudflare.com",
    "verify you are human",
    "unusual traffic from your computer network",
)

# Provider-specific URL substrings that indicate a CAPTCHA/challenge page
_PROVIDER_URL_MARKERS: dict[str, tuple[str, ...]] = {
    "google": (
        "/sorry/index",
        "/sorry/",
        "consent.google.com",
    ),
    "startpage": (
        "/sp/captcha",
        "/do/captcha",
        "captcha",
    ),
    "duckduckgo": (
        "anomaly",
        "/challenge",
    ),
    "brave": (
        "/challenge",
        "pow-challenge",
        "captcha",
    ),
}

# Provider-specific HTML markers that indicate a CAPTCHA/challenge page
_PROVIDER_HTML_MARKERS: dict[str, tuple[str, ...]] = {
    "google": (
        'id="captcha-form"',
        'action="/sorry/index"',
        "our systems have detected unusual traffic",
        "recaptcha",
        "consent.google.com/save",
        "before you continue to google",
        "prima di continuare su google",
        "avant d'accéder à google",
        "bevor sie zu google weitergehen",
    ),
    "startpage": (
        "sp-captcha",
        "captcha-container",
        "please complete the captcha",
        "verify you are not a robot",
        "suspicious activity",
    ),
    "duckduckgo": (
        "anomaly-modal",
        "challenge-form",
        "select all squares containing a duck",
        "bots use duckduckgo too",
        "please complete the following challenge",
    ),
    "brave": (
        "brave-captcha",
        "captcha-box",
        "proof-of-work",
        "verify you are human",
        "are you a robot",
        "checking your browser",
        "challenge-running",
        "just a moment",
    ),
}

# Provider-specific HTML markers that indicate real search results are present
_PROVIDER_RESULT_MARKERS: dict[str, tuple[str, ...]] = {
    "google": (
        'id="search"',
        'id="rso"',
    ),
    "startpage": (
        "w-gl",
        "result-title",
        "search-results",
    ),
    "duckduckgo": (
        'data-testid="result"',
        "react-results--main",
    ),
    "brave": (
        'data-type="web"',
        'id="results"',
    ),
}


def is_captcha_page(provider: str, url: str, html: str, status_code: int = 200) -> bool:
    """Return True if the fetched page appears to be a CAPTCHA or verification gate."""
    provider_key = provider.lower().strip()
    url_lower = (url or "").lower()
    html_lower = (html or "").lower()

    # 1. Explicit URL challenge patterns take highest precedence
    for marker in _PROVIDER_URL_MARKERS.get(provider_key, ()):
        if marker in url_lower:
            return True

    parsed = urlparse(url_lower)
    if "sorry" in parsed.path or "captcha" in parsed.path:
        return True

    # 2. If real results are already present on a 200 page, it's not blocked
    if status_code == 200:
        result_markers = _PROVIDER_RESULT_MARKERS.get(provider_key, ())
        if result_markers and any(marker in html_lower for marker in result_markers):
            return False

    # 3. Provider-specific HTML markers
    for marker in _PROVIDER_HTML_MARKERS.get(provider_key, ()):
        if marker in html_lower:
            return True

    # 4. Generic CAPTCHA markers
    for marker in _GENERIC_HTML_MARKERS:
        if marker in html_lower:
            return True

    # 5. HTTP 429 / 403 / 503 without results often present a challenge UI
    if status_code in (403, 429, 503) and len(html_lower) > 0:
        return True

    return False
