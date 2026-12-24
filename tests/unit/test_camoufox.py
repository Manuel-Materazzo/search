# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for the Camoufox sidecar client, CAPTCHA detector, and engines."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

from searx import camoufox
from searx.engines import (
    brave_camoufox,
    duckduckgo_camoufox,
    google_camoufox,
    startpage_camoufox,
)
from searx.exceptions import SearxEngineCaptchaException, SearxEngineResponseException


def _load_captcha_detector():
    detector_path = Path(__file__).resolve().parents[2] / "camoufox_service" / "captcha_detector.py"
    spec = importlib.util.spec_from_file_location("camoufox_captcha_detector", detector_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _MockResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class TestCaptchaDetector(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.detector = _load_captcha_detector()

    def test_google_captcha_and_results(self):
        self.assertTrue(
            self.detector.is_captcha_page(
                "google",
                "https://www.google.com/sorry/index?continue=...",
                "<html><body>Unusual traffic</body></html>",
                429,
            )
        )
        self.assertFalse(
            self.detector.is_captcha_page(
                "google",
                "https://www.google.com/search?q=python",
                '<html><body><div id="rso"><div class="g"><h3>Python</h3></div></div></body></html>',
                200,
            )
        )

    def test_startpage_captcha_and_results(self):
        self.assertTrue(
            self.detector.is_captcha_page(
                "startpage",
                "https://www.startpage.com/sp/captcha",
                "<html><body>Please complete the captcha</body></html>",
                200,
            )
        )
        self.assertFalse(
            self.detector.is_captcha_page(
                "startpage",
                "https://www.startpage.com/sp/search?query=python",
                '<html><body><div class="w-gl"><div class="result"></div></div></body></html>',
                200,
            )
        )

    def test_duckduckgo_captcha_and_results(self):
        self.assertTrue(
            self.detector.is_captcha_page(
                "duckduckgo",
                "https://duckduckgo.com/?q=test",
                '<html><body><div class="anomaly-modal">Select all squares containing a duck</div></body></html>',
                200,
            )
        )
        self.assertFalse(
            self.detector.is_captcha_page(
                "duckduckgo",
                "https://duckduckgo.com/?q=python",
                '<html><body><article data-testid="result"></article></body></html>',
                200,
            )
        )

    def test_brave_captcha_and_results(self):
        self.assertTrue(
            self.detector.is_captcha_page(
                "brave",
                "https://search.brave.com/search?q=test",
                "<html><body>Verify you are human</body></html>",
                429,
            )
        )
        self.assertFalse(
            self.detector.is_captcha_page(
                "brave",
                "https://search.brave.com/search?q=python",
                '<html><body><div id="results"><div data-type="web"></div></div></body></html>',
                200,
            )
        )


class TestCamoufoxClientAndEngines(unittest.TestCase):
    def setUp(self):
        super().setUp()
        for eng in ("google camoufox", "startpage camoufox", "duckduckgo camoufox", "brave camoufox"):
            camoufox.clear_captcha_for_engine(eng)

    def _base_params(self, **overrides):
        params = {
            "headers": {},
            "pageno": 1,
            "time_range": None,
            "safesearch": 0,
            "searxng_locale": "en-US",
        }
        params.update(overrides)
        return params

    @mock.patch("searx.camoufox.get_sidecar_url", return_value="http://camoufox:8191")
    @mock.patch("searx.camoufox.get_sidecar_api_key", return_value="secret-key")
    def test_google_camoufox_request_and_response(self, _mock_key, _mock_url):
        params = self._base_params(pageno=2, time_range="week", safesearch=2)
        google_camoufox.request("python searxng", params)

        self.assertEqual(params["url"], "http://camoufox:8191/fetch")
        self.assertEqual(params["method"], "POST")
        self.assertEqual(params["headers"]["X-Camoufox-Key"], "secret-key")
        self.assertEqual(params["json"]["provider"], "google")
        self.assertIn("udm=14", params["json"]["url"])
        self.assertIn("pws=0", params["json"]["url"])
        self.assertIn("start=10", params["json"]["url"])
        self.assertIn("tbs=qdr%3Aw", params["json"]["url"])
        self.assertIn("safe=active", params["json"]["url"])

        html = """
        <html><body>
          <div id="rso">
            <div class="MjjYud">
              <a href="https://example.org/searxng"><h3>SearXNG Docs</h3></a>
              <div class="VwiC3b">Privacy-respecting metasearch engine.</div>
            </div>
          </div>
          <a id="fprsl">python searxng docs</a>
          <div id="botstuff"><a href="#"><div class="s75CSd">searxng docker</div></a></div>
        </body></html>
        """
        results = google_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(results[0]["url"], "https://example.org/searxng")
        self.assertEqual(results[0]["title"], "SearXNG Docs")
        self.assertEqual(results[0]["content"], "Privacy-respecting metasearch engine.")
        self.assertIn({"suggestion": "searxng docker"}, results)
        self.assertIn({"correction": "python searxng docs"}, results)

    @mock.patch("searx.camoufox.get_sidecar_url", return_value="http://camoufox:8191")
    def test_startpage_camoufox_request_and_response(self, _mock_url):
        params = self._base_params(pageno=2, time_range="month")
        startpage_camoufox.request("linux kernel", params)

        self.assertEqual(params["json"]["provider"], "startpage")
        self.assertIn("page=2", params["json"]["url"])
        self.assertIn("with_date=m", params["json"]["url"])

        html = """
        <html><body>
          <div class="w-gl">
            <div class="result">
              <a class="result-title" href="https://kernel.org"><h2>The Linux Kernel Archives</h2></a>
              <p class="description">Official Linux kernel source tree.</p>
            </div>
          </div>
        </body></html>
        """
        results = startpage_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://kernel.org")
        self.assertEqual(results[0]["title"], "The Linux Kernel Archives")
        self.assertEqual(results[0]["content"], "Official Linux kernel source tree.")

    @mock.patch("searx.camoufox.get_sidecar_url", return_value="http://camoufox:8191")
    def test_duckduckgo_camoufox_request_and_response(self, _mock_url):
        params = self._base_params(time_range="day", safesearch=2)
        duckduckgo_camoufox.request("camoufox", params)

        self.assertEqual(params["json"]["provider"], "duckduckgo")
        self.assertIn("df=d", params["json"]["url"])
        self.assertIn("kp=1", params["json"]["url"])

        html = """
        <html><body>
          <ol class="react-results--main">
            <li>
              <article data-testid="result">
                <h2><a data-testid="result-title-a" href="https://camoufox.com">Camoufox Browser</a></h2>
                <div data-result="snippet">Anti-detect Firefox build for Playwright.</div>
              </article>
            </li>
          </ol>
          <section data-testid="related-searches"><a href="#">camoufox docker</a></section>
        </body></html>
        """
        results = duckduckgo_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(results[0]["url"], "https://camoufox.com")
        self.assertEqual(results[0]["title"], "Camoufox Browser")
        self.assertEqual(results[0]["content"], "Anti-detect Firefox build for Playwright.")
        self.assertIn({"suggestion": "camoufox docker"}, results)

    @mock.patch("searx.camoufox.get_sidecar_url", return_value="http://camoufox:8191")
    def test_brave_camoufox_request_and_response(self, _mock_url):
        params = self._base_params(pageno=3, time_range="year")
        brave_camoufox.request("rust language", params)

        self.assertEqual(params["json"]["provider"], "brave")
        self.assertIn("offset=2", params["json"]["url"])
        self.assertIn("tf=py", params["json"]["url"])

        html = """
        <html><body>
          <div id="results">
            <div class="snippet" data-type="web">
              <a href="https://www.rust-lang.org"><div class="title">Rust Programming Language</div></a>
              <div class="snippet-description">A language empowering everyone to build reliable software.</div>
            </div>
          </div>
          <div id="related-queries"><a href="#">rust book</a></div>
        </body></html>
        """
        results = brave_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(results[0]["url"], "https://www.rust-lang.org")
        self.assertEqual(results[0]["title"], "Rust Programming Language")
        self.assertIn("reliable software", results[0]["content"])
        self.assertIn({"suggestion": "rust book"}, results)

    @mock.patch("searx.camoufox.get_sidecar_url", return_value="http://camoufox:8191")
    def test_engines_do_not_request_a_fixed_settle_delay(self, _mock_url):
        for engine in (google_camoufox, startpage_camoufox, duckduckgo_camoufox, brave_camoufox):
            params = self._base_params()
            engine.request("searxng", params)
            self.assertEqual(params["json"]["settle_ms"], 0, engine.__name__)
            self.assertTrue(params["json"]["wait_selector"], engine.__name__)

    def test_startpage_camoufox_ignores_inline_styles(self):
        # Before hydration Startpage still has emotion <style> elements inside the result nodes
        html = """
        <html><body><div class="w-gl"><div class="result">
          <a class="result-title" href="https://kernel.org"><style>.css-1{color:red;}</style><h2>Linux Kernel</h2></a>
          <p class="description"><style>.css-2{margin:0;}</style>Kernel source tree.</p>
        </div></div></body></html>
        """
        results = startpage_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(results[0]["title"], "Linux Kernel")
        self.assertEqual(results[0]["content"], "Kernel source tree.")

    def test_captcha_registration_and_exception(self):
        resp = _MockResponse(
            {
                "status": "captcha",
                "session_id": "abcdef1234567890",
                "provider": "google",
                "url": "https://www.google.com/sorry/index",
            }
        )
        with self.assertRaises(SearxEngineCaptchaException):
            google_camoufox.response(resp)

        active = camoufox.get_active_captchas(["google camoufox"])
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].session_id, "abcdef1234567890")
        self.assertEqual(active[0].engine_name, "google camoufox")

        resumed = camoufox.clear_captcha_and_resume_engine("abcdef1234567890")
        self.assertEqual(resumed, "google camoufox")
        self.assertEqual(camoufox.get_active_captchas(["google camoufox"]), [])

    def test_sidecar_error_raises_response_exception(self):
        with self.assertRaises(SearxEngineResponseException):
            google_camoufox.response(_MockResponse({"status": "error", "error": "timeout"}))

    def test_google_camoufox_goto_url_handling(self):
        html = """
        <html><body>
          <div id="rso">
            <div class="MjjYud">
              <a href="/goto?url=CAESVwHEIkXXKOXXJHIZVbw"><h3>Speedtest by Ookla</h3></a>
              <div class="VwiC3b">Test your internet speed.</div>
            </div>
          </div>
        </body></html>
        """
        results = google_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://www.google.com/goto?url=CAESVwHEIkXXKOXXJHIZVbw")
        self.assertEqual(results[0]["title"], "Speedtest by Ookla")
        self.assertEqual(results[0]["content"], "Test your internet speed.")

    def test_brave_camoufox_go_v1_links(self):
        html = """
        <html><body>
          <div class="snippet" data-pos="1" data-type="web">
            <a href="/go/v1#ARmpePYSgDDcayG2vAHf0"><div class="title">Brave Redirect Result</div></a>
            <div class="content">A snippet using Brave /go/v1 token.</div>
          </div>
        </body></html>
        """
        results = brave_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://search.brave.com/go/v1#ARmpePYSgDDcayG2vAHf0")
        self.assertEqual(results[0]["title"], "Brave Redirect Result")
        self.assertEqual(results[0]["content"], "A snippet using Brave /go/v1 token.")

    @mock.patch("searx.camoufox.get_setting", return_value="https://search.example.com/")
    @mock.patch("searx.camoufox.proxy_sidecar_request")
    def test_lazy_redirect_register_and_resolve(self, mock_proxy, _mock_setting):
        mock_proxy.return_value = _MockResponse({"url": "https://www.speedtest.net/", "resolved": True}, 200)
        local_url = camoufox.register_redirect(
            provider="google",
            target_url="https://www.google.com/goto?url=CAES123",
            referer="https://www.google.com/search?q=test",
        )
        self.assertTrue(local_url.startswith("https://search.example.com/camoufox/go/"))
        token = local_url.rsplit("/", 1)[-1]
        resolved = camoufox.resolve_redirect(token)
        self.assertEqual(resolved, "https://www.speedtest.net/")
        mock_proxy.assert_called_once()

    def test_brave_camoufox_skips_internal_and_empty_links(self):
        html = """
        <html><body>
          <div id="results">
            <div class="snippet" data-type="web">
              <a href="/search?q=internal"><img src="icon.png"/></a>
              <a href="https://example.com/page"><span>Example Page Title</span></a>
              <div class="content">Example description text.</div>
            </div>
          </div>
        </body></html>
        """
        results = brave_camoufox.response(_MockResponse({"status": "ok", "html": html}))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://example.com/page")
        self.assertEqual(results[0]["title"], "Example Page Title")
        self.assertEqual(results[0]["content"], "Example description text.")
