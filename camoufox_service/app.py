# SPDX-License-Identifier: AGPL-3.0-or-later
"""Camoufox browser sidecar service for SearXNG.

Provides an HTTP API for fetching JavaScript-rendered search pages using a
persistent Camoufox browser instance, and passes through visual CAPTCHAs to
human users via interactive screenshot + input relay endpoints so solved
session cookies persist in the browser context.
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_lib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from captcha_detector import is_captcha_page

logging.basicConfig(
    level=os.environ.get("CAMOUFOX_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("camoufox_service")

# Configuration from environment
DATA_DIR = Path(os.environ.get("CAMOUFOX_DATA_DIR", "/data"))
COOKIES_DIR = DATA_DIR / "cookies"
CAPTCHA_TTL = int(os.environ.get("CAMOUFOX_CAPTCHA_TTL", "300"))
API_KEY = os.environ.get("CAMOUFOX_API_KEY", "").strip()
PROXY_URL = os.environ.get("CAMOUFOX_PROXY", "").strip()
HEADLESS_ENV = os.environ.get("CAMOUFOX_HEADLESS", "virtual").strip().lower()
VIEWPORT_WIDTH = int(os.environ.get("CAMOUFOX_VIEWPORT_WIDTH", "1280"))
VIEWPORT_HEIGHT = int(os.environ.get("CAMOUFOX_VIEWPORT_HEIGHT", "800"))


# Statuses that ``is_captcha_page`` always reports as a challenge, whatever the page content.
BLOCKED_STATUS_CODES = (403, 429, 503)

# True once the document is fully parsed and any element matches. Evaluated on every animation frame, since
# ``page.wait_for_selector`` backs off to 500ms between retries. The readyState check guards against reading a
# partially streamed result list when the page navigates again after the initial load.
WAIT_FOR_SELECTOR_JS = "sel => document.readyState !== 'loading' && document.querySelector(sel) !== null"


def _parse_headless(value: str) -> bool | Literal["virtual"]:
    if value == "virtual":
        return "virtual"
    if value in ("0", "false", "no"):
        return False
    return True


def verify_api_key(x_camoufox_key: str | None = Header(default=None)) -> None:
    if API_KEY and x_camoufox_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Camoufox-Key")


class FetchRequest(BaseModel):
    provider: str = Field(..., min_length=1, max_length=64)
    url: str = Field(..., min_length=1)
    wait_selector: str | None = None
    timeout_ms: int = Field(default=15000, ge=1000, le=60000)
    settle_ms: int = Field(default=0, ge=0, le=5000)
    accept_language: str | None = None


class FetchResponse(BaseModel):
    status: Literal["ok", "captcha", "error"]
    url: str = ""
    status_code: int = 200
    html: str = ""
    session_id: str | None = None
    provider: str = ""
    error: str | None = None


class ResolveRequest(BaseModel):
    provider: str = Field(..., min_length=1, max_length=64)
    url: str = Field(..., min_length=1)
    referer: str = ""


class ResolveResponse(BaseModel):
    url: str
    resolved: bool = False


class CaptchaInputRequest(BaseModel):
    action: Literal["click", "mousedown", "mousemove", "mouseup", "wheel", "keydown", "type", "reload", "back"]
    x: float | None = None
    y: float | None = None
    button: Literal["left", "right", "middle"] = "left"
    click_count: int = Field(default=1, ge=1, le=3)
    delta_x: float = 0.0
    delta_y: float = 0.0
    key: str | None = None
    text: str | None = None


@dataclass
class CaptchaSession:
    session_id: str
    provider: str
    original_url: str
    page: Any
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    state: Literal["pending", "solved", "expired"] = "pending"
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class BrowserManager:
    """Manages a single Camoufox browser with per-provider persistent contexts."""

    def __init__(self) -> None:
        self._cm: Any = None
        self._browser: Any = None
        self._contexts: dict[str, Any] = {}
        self._context_locks: dict[str, asyncio.Lock] = {}
        self._sessions: dict[str, CaptchaSession] = {}
        self._provider_session: dict[str, str] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready and self._browser is not None

    async def start(self) -> None:
        from camoufox.async_api import AsyncCamoufox  # pylint: disable=import-outside-toplevel

        COOKIES_DIR.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "headless": _parse_headless(HEADLESS_ENV),
            "humanize": True,
        }
        if PROXY_URL:
            kwargs["proxy"] = {"server": PROXY_URL}
            kwargs["geoip"] = True

        logger.info("Starting Camoufox browser (headless=%r, proxy=%s)...", kwargs["headless"], bool(PROXY_URL))
        self._cm = AsyncCamoufox(**kwargs)
        self._browser = await self._cm.__aenter__()
        self._ready = True
        self._reaper_task = asyncio.create_task(self._reaper_loop())
        logger.info("Camoufox browser ready.")

    async def stop(self) -> None:
        self._ready = False
        if self._reaper_task:
            self._reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper_task
        for session_id in list(self._sessions):
            await self.close_session(session_id)
        for provider in list(self._contexts):
            await self._save_cookies(provider)
            with contextlib.suppress(Exception):
                await self._contexts[provider].close()
        self._contexts.clear()
        if self._cm is not None:
            with contextlib.suppress(Exception):
                await self._cm.__aexit__(None, None, None)
            self._cm = None
            self._browser = None
        logger.info("Camoufox browser stopped.")

    def _cookie_path(self, provider: str) -> Path:
        safe_name = "".join(c for c in provider.lower() if c.isalnum() or c in ("-", "_"))
        return COOKIES_DIR / f"{safe_name}.json"

    async def _get_context(self, provider: str, accept_language: str | None = None) -> Any:
        provider_key = provider.lower().strip()
        if provider_key not in self._context_locks:
            self._context_locks[provider_key] = asyncio.Lock()

        async with self._context_locks[provider_key]:
            ctx = self._contexts.get(provider_key)
            if ctx is not None:
                return ctx

            context_kwargs: dict[str, Any] = {
                "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            }
            if accept_language:
                context_kwargs["extra_http_headers"] = {"Accept-Language": accept_language}

            ctx = await self._browser.new_context(**context_kwargs)
            cookie_file = self._cookie_path(provider_key)
            if cookie_file.exists():
                try:
                    cookies = json.loads(cookie_file.read_text(encoding="utf-8"))
                    if isinstance(cookies, list) and cookies:
                        await ctx.add_cookies(cookies)
                        logger.info("Loaded %d saved cookies for provider '%s'", len(cookies), provider_key)
                except Exception as exc:  # pylint: disable=broad-except
                    logger.warning("Failed to load cookies for '%s': %s", provider_key, exc)

            self._contexts[provider_key] = ctx
            return ctx

    async def _save_cookies(self, provider: str) -> None:
        provider_key = provider.lower().strip()
        ctx = self._contexts.get(provider_key)
        if ctx is None:
            return
        try:
            cookies = await ctx.cookies()
            self._cookie_path(provider_key).write_text(json.dumps(cookies), encoding="utf-8")
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Failed to save cookies for '%s': %s", provider_key, exc)

    def get_active_provider_session(self, provider: str) -> CaptchaSession | None:
        provider_key = provider.lower().strip()
        sid = self._provider_session.get(provider_key)
        if not sid:
            return None
        session = self._sessions.get(sid)
        if session is None or session.state != "pending":
            self._provider_session.pop(provider_key, None)
            return None
        return session

    async def resolve_redirect(self, req: ResolveRequest) -> ResolveResponse:
        """Lazily resolve a single Google ``/goto?url=`` or Brave ``/go/v1/`` link inside Camoufox."""
        if not self.ready:
            return ResolveResponse(url=req.url, resolved=False)

        allowed_prefixes = (
            "https://www.google.com/goto?url=",
            "https://search.brave.com/go/v1/",
            "https://search.brave.com/go/v1#",
        )
        if not req.url.startswith(allowed_prefixes):
            raise HTTPException(status_code=400, detail="URL is not an allowed redirect target")

        provider_key = req.provider.lower().strip()
        ctx = await self._get_context(provider_key)
        target = req.url
        if target.startswith("https://search.brave.com/go/v1#"):
            target = "https://search.brave.com/go/v1/" + target.split("#", 1)[1]

        headers: dict[str, str] = {
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        if req.referer:
            headers["Referer"] = req.referer

        try:
            resp = await ctx.request.get(target, headers=headers, max_redirects=0, timeout=5000)
            loc = resp.headers.get("location")
            if loc and loc.startswith(("http://", "https://")):
                return ResolveResponse(url=loc, resolved=True)

            # Fallback: check 200 HTML for meta refresh or JS window.location redirect
            body = await resp.text()
            meta_match = re.search(
                r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=([^"\'>\s]+)',
                body,
                re.IGNORECASE,
            )
            if meta_match:
                cand = html_lib.unescape(meta_match.group(1)).strip().strip("'\"")
                if cand.startswith(("http://", "https://")):
                    return ResolveResponse(url=cand, resolved=True)

            js_match = re.search(
                r'(?:window\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*["\'](https?://[^"\']+)["\']',
                body,
            )
            if js_match:
                return ResolveResponse(url=html_lib.unescape(js_match.group(1)), resolved=True)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Lazy redirect resolve failed for %s: %s", provider_key, exc)

        return ResolveResponse(url=req.url, resolved=False)

    async def _resolve_brave_go_urls(self, ctx: Any, page_html: str, referer_url: str) -> str:
        """Resolve Brave ``/go/v1#...`` / ``/go/v1/...`` redirect links using the browser context."""
        matches = list(dict.fromkeys(re.findall(r'href="(/go/v1[#/?][^"]+)"', page_html)))
        if not matches:
            return page_html

        sem = asyncio.Semaphore(8)

        async def _resolve_one(raw_href: str) -> tuple[str, str | None]:
            unescaped = html_lib.unescape(raw_href)
            token = unescaped[len("/go/v1") :].lstrip("#/?")
            if not token:
                return raw_href, None
            target = f"https://search.brave.com/go/v1/{token}"
            async with sem:
                try:
                    resp = await ctx.request.get(
                        target,
                        headers={"Referer": referer_url},
                        max_redirects=0,
                        timeout=3000,
                    )
                    loc = resp.headers.get("location")
                    if loc and loc.startswith(("http://", "https://")) and "search.brave.com/go/" not in loc:
                        return raw_href, loc
                except Exception:  # pylint: disable=broad-except
                    pass
            return raw_href, None

        resolved_pairs = await asyncio.gather(*(_resolve_one(m) for m in matches[:20]))
        updated = page_html
        resolved_count = 0
        for raw_href, loc in resolved_pairs:
            if loc:
                updated = updated.replace(f'href="{raw_href}"', f'href="{html_lib.escape(loc, quote=True)}"')
                resolved_count += 1
        logger.info("Resolved %d/%d Brave /go/v1 links", resolved_count, len(matches))
        return updated

    async def fetch(self, req: FetchRequest) -> FetchResponse:
        if not self.ready:
            raise HTTPException(status_code=503, detail="Camoufox browser not ready")

        provider_key = req.provider.lower().strip()

        # If this provider already has a pending CAPTCHA session, reuse it instead of opening duplicates
        existing = self.get_active_provider_session(provider_key)
        if existing is not None:
            return FetchResponse(
                status="captcha",
                url=existing.page.url,
                status_code=403,
                session_id=existing.session_id,
                provider=provider_key,
            )

        ctx = await self._get_context(provider_key, req.accept_language)
        page = await ctx.new_page()
        try:
            if req.accept_language:
                await page.set_extra_http_headers({"Accept-Language": req.accept_language})

            resp = await page.goto(req.url, wait_until="domcontentloaded", timeout=req.timeout_ms)
            status_code = resp.status if resp is not None else 200

            # A blocked page never yields results: go straight to the CAPTCHA hand-off
            if req.wait_selector and status_code not in BLOCKED_STATUS_CODES:
                with contextlib.suppress(Exception):
                    await page.wait_for_function(
                        WAIT_FOR_SELECTOR_JS,
                        arg=req.wait_selector,
                        polling="raf",
                        timeout=min(req.timeout_ms, 8000),
                    )

            if req.settle_ms > 0:
                await asyncio.sleep(req.settle_ms / 1000.0)

            final_url = page.url
            html = await page.content()

            if is_captcha_page(provider_key, final_url, html, status_code):
                session_id = uuid.uuid4().hex
                session = CaptchaSession(
                    session_id=session_id,
                    provider=provider_key,
                    original_url=req.url,
                    page=page,
                )
                self._sessions[session_id] = session
                self._provider_session[provider_key] = session_id
                logger.info("CAPTCHA detected for provider '%s' (session=%s, url=%s)", provider_key, session_id, final_url)
                return FetchResponse(
                    status="captcha",
                    url=final_url,
                    status_code=status_code,
                    session_id=session_id,
                    provider=provider_key,
                )

            if provider_key == "brave" and "/go/v1" in html:
                html = await self._resolve_brave_go_urls(ctx, html, final_url)

            await self._save_cookies(provider_key)
            await page.close()
            return FetchResponse(
                status="ok",
                url=final_url,
                status_code=status_code,
                html=html,
                provider=provider_key,
            )
        except Exception as exc:  # pylint: disable=broad-except
            with contextlib.suppress(Exception):
                await page.close()
            logger.error("Fetch error for provider '%s': %s", provider_key, exc)
            return FetchResponse(
                status="error",
                url=req.url,
                status_code=500,
                provider=provider_key,
                error=str(exc),
            )

    def get_session(self, session_id: str) -> CaptchaSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="CAPTCHA session not found or expired")
        return session

    async def check_session_solved(self, session: CaptchaSession) -> Literal["pending", "solved", "expired"]:
        if session.state != "pending":
            return session.state
        try:
            current_url = session.page.url
            html = await session.page.content()
            if not is_captcha_page(session.provider, current_url, html, 200):
                session.state = "solved"
                self._provider_session.pop(session.provider, None)
                await self._save_cookies(session.provider)
                logger.info("CAPTCHA solved for provider '%s' (session=%s)", session.provider, session.session_id)
                with contextlib.suppress(Exception):
                    await session.page.close()
        except Exception as exc:  # pylint: disable=broad-except
            logger.debug("Error checking session %s: %s", session.session_id, exc)
        return session.state

    async def screenshot(self, session_id: str) -> bytes:
        session = self.get_session(session_id)
        async with session.lock:
            session.last_activity = time.time()
            if session.state != "pending":
                raise HTTPException(status_code=410, detail=f"CAPTCHA session is {session.state}")
            return await session.page.screenshot(type="jpeg", quality=75)

    async def send_input(self, session_id: str, payload: CaptchaInputRequest) -> dict[str, Any]:
        session = self.get_session(session_id)
        async with session.lock:
            session.last_activity = time.time()
            if session.state != "pending":
                return {"state": session.state, "provider": session.provider}

            page = session.page
            x = max(0.0, min(float(VIEWPORT_WIDTH), payload.x)) if payload.x is not None else 0.0
            y = max(0.0, min(float(VIEWPORT_HEIGHT), payload.y)) if payload.y is not None else 0.0

            if payload.action == "click":
                await page.mouse.click(x, y, button=payload.button, click_count=payload.click_count)
            elif payload.action == "mousedown":
                await page.mouse.move(x, y)
                await page.mouse.down(button=payload.button)
            elif payload.action == "mousemove":
                await page.mouse.move(x, y)
            elif payload.action == "mouseup":
                await page.mouse.move(x, y)
                await page.mouse.up(button=payload.button)
            elif payload.action == "wheel":
                await page.mouse.move(x, y)
                await page.mouse.wheel(payload.delta_x, payload.delta_y)
            elif payload.action == "keydown" and payload.key:
                await page.keyboard.press(payload.key)
            elif payload.action == "type" and payload.text:
                await page.keyboard.type(payload.text)
            elif payload.action == "reload":
                with contextlib.suppress(Exception):
                    await page.reload(wait_until="domcontentloaded", timeout=10000)
            elif payload.action == "back":
                with contextlib.suppress(Exception):
                    await page.go_back(wait_until="domcontentloaded", timeout=10000)

            await asyncio.sleep(0.35)
            state = await self.check_session_solved(session)
            return {
                "state": state,
                "provider": session.provider,
                "url": "" if state != "pending" else page.url,
            }

    async def close_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        if self._provider_session.get(session.provider) == session_id:
            self._provider_session.pop(session.provider, None)
        if session.state == "pending":
            session.state = "expired"
            with contextlib.suppress(Exception):
                await session.page.close()

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            now = time.time()
            for sid, session in list(self._sessions.items()):
                age = now - session.last_activity
                if (session.state == "pending" and age > CAPTCHA_TTL) or (
                    session.state != "pending" and age > 60
                ):
                    logger.info("Expiring CAPTCHA session %s (provider=%s, state=%s)", sid, session.provider, session.state)
                    await self.close_session(sid)


manager = BrowserManager()


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    await manager.start()
    try:
        yield
    finally:
        await manager.stop()


app = FastAPI(title="SearXNG Camoufox Sidecar", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok" if manager.ready else "starting",
        "browser_ready": manager.ready,
        "active_captchas": sum(1 for s in manager._sessions.values() if s.state == "pending"),  # pylint: disable=protected-access
    }


@app.post("/fetch", response_model=FetchResponse, dependencies=[Depends(verify_api_key)])
async def fetch_page(req: FetchRequest) -> FetchResponse:
    return await manager.fetch(req)


@app.post("/resolve", response_model=ResolveResponse, dependencies=[Depends(verify_api_key)])
async def resolve_redirect(req: ResolveRequest) -> ResolveResponse:
    return await manager.resolve_redirect(req)


@app.get("/captcha/{session_id}/status", dependencies=[Depends(verify_api_key)])
async def captcha_status(session_id: str) -> dict[str, Any]:
    session = manager.get_session(session_id)
    async with session.lock:
        state = await manager.check_session_solved(session)
        return {
            "session_id": session.session_id,
            "provider": session.provider,
            "state": state,
            "url": "" if state != "pending" else session.page.url,
            "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
        }


@app.get("/captcha/{session_id}/screenshot", dependencies=[Depends(verify_api_key)])
async def captcha_screenshot(session_id: str) -> Response:
    img_bytes = await manager.screenshot(session_id)
    return Response(
        content=img_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.post("/captcha/{session_id}/input", dependencies=[Depends(verify_api_key)])
async def captcha_input(session_id: str, payload: CaptchaInputRequest) -> dict[str, Any]:
    return await manager.send_input(session_id, payload)


@app.delete("/captcha/{session_id}", dependencies=[Depends(verify_api_key)])
async def captcha_delete(session_id: str) -> dict[str, str]:
    await manager.close_session(session_id)
    return {"status": "closed"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host=os.environ.get("CAMOUFOX_HOST", "0.0.0.0"),
        port=int(os.environ.get("CAMOUFOX_PORT", "8191")),
        workers=1,
    )
