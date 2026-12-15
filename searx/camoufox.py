# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared Camoufox sidecar client and CAPTCHA pass-through session registry."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import typing as t
from collections import OrderedDict
from dataclasses import dataclass, field

from searx import get_setting, logger
from searx.exceptions import SearxEngineCaptchaException, SearxEngineResponseException

log = logger.getChild("camoufox")

DEFAULT_CAPTCHA_TTL = 300


@dataclass
class CaptchaChallenge:
    """Represents an active visual CAPTCHA session awaiting human verification."""

    session_id: str
    engine_name: str
    provider: str
    url: str = ""
    created_at: float = field(default_factory=time.time)

    def is_expired(self, ttl: int = DEFAULT_CAPTCHA_TTL) -> bool:
        return (time.time() - self.created_at) > ttl


_lock = threading.Lock()
# Maps session_id -> CaptchaChallenge
_challenges_by_id: dict[str, CaptchaChallenge] = {}
# Maps engine_name -> session_id
_challenge_by_engine: dict[str, str] = {}

REDIRECT_TTL = 3600
MAX_REDIRECTS = 2000


@dataclass
class LazyRedirect:
    """Represents a click-time redirect to be lazily resolved via Camoufox."""

    provider: str
    target_url: str
    referer: str = ""
    created_at: float = field(default_factory=time.time)

    def is_expired(self, ttl: int = REDIRECT_TTL) -> bool:
        return (time.time() - self.created_at) > ttl


_redirects: OrderedDict[str, LazyRedirect] = OrderedDict()


def get_sidecar_url() -> str:
    url = str(get_setting("camoufox.url", "") or os.environ.get("SEARXNG_CAMOUFOX_URL", "")).strip().rstrip("/")
    return url


def get_sidecar_api_key() -> str:
    return str(get_setting("camoufox.api_key", "") or os.environ.get("SEARXNG_CAMOUFOX_API_KEY", "")).strip()


def get_sidecar_timeout() -> float:
    return float(get_setting("camoufox.timeout", 15.0) or 15.0)


def get_captcha_suspend_time() -> int:
    return int(get_setting("camoufox.captcha_suspend_time", 300) or 300)


def build_sidecar_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    api_key = get_sidecar_api_key()
    if api_key:
        headers["X-Camoufox-Key"] = api_key
    return headers


def build_fetch_request(
    params: dict[str, t.Any],
    *,
    provider: str,
    target_url: str,
    wait_selector: str | None = None,
    settle_ms: int = 400,
    accept_language: str | None = None,
) -> None:
    """Populate SearXNG ``OnlineParams`` to call the Camoufox sidecar ``/fetch`` endpoint."""
    sidecar_url = get_sidecar_url()
    if not sidecar_url:
        params["url"] = None
        return

    timeout_ms = int(max(3.0, get_sidecar_timeout() - 1.0) * 1000)
    payload: dict[str, t.Any] = {
        "provider": provider,
        "url": target_url,
        "timeout_ms": timeout_ms,
        "settle_ms": settle_ms,
    }
    if wait_selector:
        payload["wait_selector"] = wait_selector
    if accept_language:
        payload["accept_language"] = accept_language

    params["url"] = f"{sidecar_url}/fetch"
    params["method"] = "POST"
    params["json"] = payload
    params["headers"].update(build_sidecar_headers())
    params["raise_for_httperror"] = False


def parse_sidecar_response(resp: t.Any, *, engine_name: str, provider: str) -> str:
    """Extract rendered HTML from a sidecar ``/fetch`` response, or raise on CAPTCHA/error."""
    if resp.status_code >= 500:
        raise SearxEngineResponseException(f"Camoufox sidecar HTTP {resp.status_code}")

    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise SearxEngineResponseException(f"Invalid JSON from Camoufox sidecar: {exc}") from exc

    status = data.get("status")
    if status == "captcha":
        session_id = str(data.get("session_id") or "")
        log.warning("Camoufox CAPTCHA required for %s (session=%s, url=%s)", engine_name, session_id, data.get("url", ""))
        if session_id:
            register_captcha(
                session_id=session_id,
                engine_name=engine_name,
                provider=provider,
                url=str(data.get("url") or ""),
            )
        raise SearxEngineCaptchaException(
            suspended_time=get_captcha_suspend_time(),
            message=f"Visual CAPTCHA required ({provider})",
        )

    if status != "ok":
        err = data.get("error") or f"Camoufox fetch failed with status={status!r}"
        log.warning("Camoufox error for %s: %s", engine_name, err)
        raise SearxEngineResponseException(str(err))

    # Successful fetch clears any stale CAPTCHA challenge for this engine
    clear_captcha_for_engine(engine_name)
    return str(data.get("html") or "")


def register_captcha(*, session_id: str, engine_name: str, provider: str, url: str = "") -> CaptchaChallenge:
    """Record an active visual CAPTCHA session for an engine."""
    challenge = CaptchaChallenge(
        session_id=session_id,
        engine_name=engine_name,
        provider=provider,
        url=url,
    )
    with _lock:
        old_id = _challenge_by_engine.get(engine_name)
        if old_id and old_id != session_id:
            _challenges_by_id.pop(old_id, None)
        _challenges_by_id[session_id] = challenge
        _challenge_by_engine[engine_name] = session_id
    return challenge


def get_captcha(session_id: str) -> CaptchaChallenge | None:
    with _lock:
        challenge = _challenges_by_id.get(session_id)
        if challenge and challenge.is_expired():
            _challenges_by_id.pop(session_id, None)
            if _challenge_by_engine.get(challenge.engine_name) == session_id:
                _challenge_by_engine.pop(challenge.engine_name, None)
            return None
        return challenge


def get_active_captchas(engine_names: t.Iterable[str] | None = None) -> list[CaptchaChallenge]:
    """Return active non-expired CAPTCHA challenges, optionally filtered by engine names."""
    filter_set = set(engine_names) if engine_names is not None else None
    result: list[CaptchaChallenge] = []
    with _lock:
        expired_ids: list[str] = []
        for sid, challenge in _challenges_by_id.items():
            if challenge.is_expired():
                expired_ids.append(sid)
                continue
            if filter_set is None or challenge.engine_name in filter_set:
                result.append(challenge)
        for sid in expired_ids:
            ch = _challenges_by_id.pop(sid, None)
            if ch and _challenge_by_engine.get(ch.engine_name) == sid:
                _challenge_by_engine.pop(ch.engine_name, None)
    return result


def clear_captcha_for_engine(engine_name: str) -> None:
    with _lock:
        sid = _challenge_by_engine.pop(engine_name, None)
        if sid:
            _challenges_by_id.pop(sid, None)


def clear_captcha_and_resume_engine(session_id: str) -> str | None:
    """Clear a solved/cancelled CAPTCHA session and immediately unsuspend its SearXNG engine."""
    engine_name: str | None = None
    with _lock:
        challenge = _challenges_by_id.pop(session_id, None)
        if challenge is not None:
            engine_name = challenge.engine_name
            if _challenge_by_engine.get(engine_name) == session_id:
                _challenge_by_engine.pop(engine_name, None)

    if engine_name:
        try:
            from searx.search.processors import PROCESSORS  # pylint: disable=import-outside-toplevel

            proc = PROCESSORS.get(engine_name)
            if proc is not None:
                proc.suspended_status.resume()
                log.info("Resumed engine '%s' after CAPTCHA resolution", engine_name)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("Failed to resume engine '%s': %s", engine_name, exc)

    return engine_name


def register_redirect(*, provider: str, target_url: str, referer: str = "") -> str:
    """Register a lazy click-time redirect and return the local SearXNG URL (or ``target_url`` if no base_url)."""
    base_url = get_setting("server.base_url", False)
    if not base_url or not isinstance(base_url, str):
        return target_url

    token = secrets.token_hex(12)
    entry = LazyRedirect(provider=provider, target_url=target_url, referer=referer)
    with _lock:
        _redirects[token] = entry
        while len(_redirects) > MAX_REDIRECTS:
            _redirects.popitem(last=False)

    return f"{base_url.rstrip('/')}/camoufox/go/{token}"


def get_redirect(token: str) -> LazyRedirect | None:
    with _lock:
        entry = _redirects.get(token)
        if entry is None:
            return None
        if entry.is_expired():
            _redirects.pop(token, None)
            return None
        return entry


def resolve_redirect(token: str) -> str | None:
    """Resolve a registered lazy redirect token via the Camoufox sidecar."""
    entry = get_redirect(token)
    if entry is None:
        return None
    try:
        resp = proxy_sidecar_request(
            "POST",
            "/resolve",
            json_body={
                "provider": entry.provider,
                "url": entry.target_url,
                "referer": entry.referer,
            },
            timeout=8.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            resolved = str(data.get("url") or "")
            if resolved.startswith(("http://", "https://")):
                return resolved
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("Camoufox lazy redirect error: %s", exc)
    return entry.target_url


def proxy_sidecar_request(
    method: str,
    path: str,
    *,
    json_body: dict[str, t.Any] | None = None,
    timeout: float = 15.0,
) -> t.Any:
    """Send a direct HTTP request to the local Camoufox sidecar (bypassing external proxies)."""
    from curl_cffi import requests as cffi_requests  # pylint: disable=import-outside-toplevel

    sidecar_url = get_sidecar_url()
    if not sidecar_url:
        raise RuntimeError("camoufox.url is not configured")
    url = f"{sidecar_url}{path}"
    headers = build_sidecar_headers()
    return cffi_requests.request(
        method=method,
        url=url,
        json=json_body,
        headers=headers,
        timeout=timeout,
        proxies={},
    )
