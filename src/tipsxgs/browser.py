"""Thin Playwright wrapper used by every scraper.

Both xGScore and Betclic render their data client-side (SPA-style), so a
plain ``requests.get`` typically returns an near-empty HTML shell. We use a
real (headless) browser instead and wait for network activity to settle
before reading the DOM.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Iterator

from .extract import deep_parse_json_strings

logger = logging.getLogger(__name__)

# Real incident (2026-12-18): xgscore.io started serving a Cloudflare
# bot-challenge page ("Just a moment... Performing security
# verification") instead of the real site -- headless Chromium got a
# silent, never-resolving challenge every time (confirmed: 0 JSON
# blobs, a 45KB page with none of the real content); non-headless
# sometimes sails straight through unattended, but sometimes shows an
# interactive "confirm you're not a robot" widget that needs an actual
# human click -- no amount of waiting resolves that one by itself.
# These markers are straight from that captured challenge page's own
# title/body text.
_CLOUDFLARE_CHALLENGE_MARKERS = (
    "Just a moment",
    "Performing security verification",
    "cf-chl-widget",
)


def _looks_like_cloudflare_challenge(html: str) -> bool:
    return any(marker in html for marker in _CLOUDFLARE_CHALLENGE_MARKERS)


# Real incident (2026-12-18, same day as the above): even after a human
# manually solved the interactive challenge in a *visible* (non-headless)
# window and pressed Enter to continue, the very next page load in that
# same browser context showed the challenge again -- on every retry, on
# every xgscore.io page tried (homepage, then /predictions/today too).
# That rules out "one-time human verification" as the mechanism: Cloudflare
# is fingerprinting the Playwright/CDP-driven browser itself (not deciding
# "is a human present right now"), so solving the puzzle correctly doesn't
# durably clear anything -- the automation signal is still there on the
# next request regardless.
#
# This is a best-effort attempt to reduce the most common, well-documented
# CDP/automation fingerprints (the same set covered by the popular
# puppeteer-extra-plugin-stealth / playwright-stealth projects) directly
# via an init script, rather than adding a new third-party dependency we
# have no way to test here (no network access to xgscore.io from this
# sandbox). No guarantee this clears a modern Cloudflare check -- if it
# doesn't, _wait_out_cloudflare_challenge above is still the fallback.
_STEALTH_INIT_SCRIPT = """
() => {
  // 1. The single most common check: navigator.webdriver is true only on
  // an automated (CDP-controlled) browser. Real Chrome never sets this.
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

  // 2. Headless/automated Chrome has no window.chrome object at all (real
  // Chrome always does, even with no extensions installed).
  if (!window.chrome) {
    window.chrome = { runtime: {} };
  }

  // 3. navigator.plugins/mimeTypes are empty arrays on a bare automated
  // browser -- a real browser profile always has at least the built-in
  // PDF viewer plugin. Faking a non-empty, plausible-looking list.
  Object.defineProperty(navigator, 'plugins', {
    get: () => [
      { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' },
      { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
      { name: 'Native Client', filename: 'internal-nacl-plugin' },
    ],
  });

  // 4. navigator.languages is often empty ([]) in an automated context
  // even when a user_agent/locale was set -- real browsers always report
  // at least one language.
  Object.defineProperty(navigator, 'languages', { get: () => ['pt-PT', 'pt', 'en-US', 'en'] });

  // 5. Permissions.query('notifications') behaves differently (throws, or
  // reports "denied" oddly) in headless Chrome -- normalize it to the
  // ordinary Notification.permission value real Chrome reports.
  const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
  if (originalQuery) {
    window.navigator.permissions.query = (parameters) => (
      parameters && parameters.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : originalQuery(parameters)
    );
  }

  // 6. WebGL vendor/renderer strings from headless Chromium's software
  // rasterizer ("Google Inc." / "SwiftShader") are a well-known
  // fingerprinting tell -- report a plausible real-GPU string instead.
  const getParameterProto = WebGLRenderingContext.prototype.getParameter;
  WebGLRenderingContext.prototype.getParameter = function (parameter) {
    if (parameter === 37445) return 'Intel Inc.';
    if (parameter === 37446) return 'Intel Iris OpenGL Engine';
    return getParameterProto.call(this, parameter);
  };

  // 7. Playwright/Selenium leave "cdc_"-prefixed or "__playwright"/
  // "__pwInitScripts"-style marker properties on `document`/`window` in
  // some driver versions -- strip anything matching that pattern.
  for (const key of Object.keys(window)) {
    if (/^(cdc_|__playwright|__pw_)/.test(key)) {
      try { delete window[key]; } catch (e) { /* ignore */ }
    }
  }
}
"""


class BrowserSession:
    """A single reusable headless-browser context.

    Usage::

        with BrowserSession(headless=True) as session:
            html = session.get_html("https://xgscore.io/")
            data = session.get_html_and_json("https://xgscore.io/.../preview")
    """

    def __init__(
        self,
        headless: bool = True,
        user_agent: str | None = None,
        timeout_ms: int = 30_000,
        proxy: dict[str, str] | None = None,
        cdp_endpoint: str | None = None,
    ):
        self.headless = headless
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms
        # Playwright's own launch-option shape: {"server": ..., optionally
        # "username"/"password"} -- see config.AppConfig.betclic_proxy for
        # why/when this is set (geo-blocking workaround, Betclic only).
        self.proxy = proxy
        # See config.AppConfig.cdp_endpoint's own comment for the full
        # story: when set, attach to an already-running real Chrome (the
        # user's own, years-aged, non-automated profile -- which gets past
        # xgscore.io's Cloudflare check where a fresh Playwright-launched
        # browser, headless or not, stealth-patched or not, does not)
        # instead of launching our own fresh Chromium.
        self.cdp_endpoint = cdp_endpoint
        self._playwright = None
        self._browser = None
        self._context = None
        # True only when __enter__ reused an existing context from a
        # CDP-attached real browser -- __exit__ must never close that
        # context/browser (it's the user's actual Chrome, still in use
        # for their own normal browsing; closing it would end their
        # session entirely, not just this tool's).
        self._owns_browser = True

    def __enter__(self) -> "BrowserSession":
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()

        if self.cdp_endpoint:
            self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_endpoint)
            if not self._browser.contexts:
                raise RuntimeError(
                    f"Connected to the real Chrome at {self.cdp_endpoint!r} over CDP, but it has no open "
                    "browser context (no window/profile loaded) -- make sure Chrome was started with "
                    "--remote-debugging-port and has at least one window open (see "
                    "scripts/start_chrome_debug.ps1)."
                )
            # Reuse its one real, already-trusted context (cookies, profile,
            # history) rather than creating a fresh one -- a new context on
            # an attached browser would start with none of that trust.
            self._context = self._browser.contexts[0]
            self._context.set_default_timeout(self.timeout_ms)
            self._owns_browser = False
            return self

        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            proxy=self.proxy,
            # Chromium's own flag for the automation flag Cloudflare (and
            # most anti-bot vendors) check for most directly -- see
            # _STEALTH_INIT_SCRIPT's comment above for the rest.
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            # A real, common desktop viewport -- headless Chromium's
            # default (800x600) is itself a mild fingerprinting tell.
            viewport={"width": 1920, "height": 1080},
            locale="pt-PT",
        )
        self._context.set_default_timeout(self.timeout_ms)
        self._context.add_init_script(_STEALTH_INIT_SCRIPT)
        self._owns_browser = True
        return self

    def __exit__(self, *exc):
        if not self._owns_browser:
            # CDP-attached real browser: only disconnect Playwright's own
            # client, never close the context/browser itself.
            if self._playwright:
                self._playwright.stop()
            return
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    @contextmanager
    def _page(self):
        page = self._context.new_page()
        try:
            yield page
        finally:
            page.close()

    def _wait_out_cloudflare_challenge(self, page, url: str, wait_ms: int) -> None:
        """If ``page`` is currently showing a Cloudflare bot-challenge
        page, give it a chance to clear -- headless has no human to
        click anything, so just log and move on (it will almost
        certainly extract nothing); non-headless pauses for a human to
        solve it in the visible window before continuing. Called right
        after the initial navigation wait, before any extraction."""
        if not _looks_like_cloudflare_challenge(page.content()):
            return
        if self.headless:
            logger.warning(
                "%s is showing a Cloudflare bot-challenge page -- headless Chromium is "
                "usually blocked outright here (see config.py's TIPSXGS_HEADLESS env var "
                "to run non-headless instead). Continuing anyway; this will likely extract nothing.",
                url,
            )
            return
        logger.warning("%s is showing a Cloudflare challenge -- solve it in the browser window.", url)
        input(f"  [{url}] resolve o desafio na janela do browser e carrega Enter aqui para continuar... ")
        page.wait_for_timeout(wait_ms)

    def get_html(self, url: str, wait_selector: str | None = None, wait_ms: int = 1500) -> str:
        """Navigate to ``url`` and return the fully rendered HTML.

        ``wait_selector``, if given, is awaited before reading the DOM
        (use this once you know a real, stable selector for the page's
        main content -- see docs/CALIBRATION.md). Otherwise we just give
        the SPA ``wait_ms`` to finish its initial render after the DOM is
        ready.

        We wait for ``"domcontentloaded"`` rather than ``"networkidle"``:
        pages with live/polling data (odds, scores) or websockets --
        Betclic especially -- never go network-idle, so waiting for that
        just times out. If even ``domcontentloaded`` doesn't fire in time
        (slow site, redirect chain) we log it and fall back to whatever
        rendered so far instead of raising.
        """
        with self._page() as page:
            self._goto(page, url)
            if wait_selector:
                page.wait_for_selector(wait_selector)
            else:
                page.wait_for_timeout(wait_ms)
            self._wait_out_cloudflare_challenge(page, url, wait_ms)
            return page.content()

    def _goto(self, page, url: str) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            page.goto(url, wait_until="domcontentloaded")
        except PlaywrightTimeoutError:
            logger.warning(
                "Timed out waiting for %s to finish loading -- continuing with "
                "whatever rendered so far (the page may be incomplete).",
                url,
            )

    def get_html_and_captured_json(
        self,
        url: str,
        url_substring_filter: str | None = None,
        wait_ms: int = 2000,
        scroll_count: int = 0,
        scroll_pause_ms: int = 800,
        click_selector: str | None = None,
        click_wait_ms: int = 1500,
    ) -> tuple[str, list[dict]]:
        """Navigate to ``url``, capture any JSON XHR/fetch responses, and
        return ``(html, [decoded_json_bodies])``.

        Many sports-data SPAs fetch their prediction/odds payload from a
        dedicated JSON API rather than (or in addition to) embedding it in
        the HTML. ``url_substring_filter`` narrows capture to responses
        whose URL contains that substring (e.g. "api" or "predictions") --
        leave it unset to capture every JSON response, which is a good
        first step when calibrating (see scripts/inspect_site.py).

        ``scroll_count`` scrolls to the bottom of the page that many times
        (pausing ``scroll_pause_ms`` after each, to let a lazy-loading
        list fetch its next page) -- use this for an infinite-scroll list
        that renders only an initial batch of items regardless of how
        long you wait otherwise (a symptom that shows up as "coverage
        stays exactly the same no matter how high wait_ms goes").

        ``click_selector`` (explicitly requested, 2026-11-19, after a real
        case: xgscore.results' own "Week / Yesterday / Today" toggle was
        calibrated (2026-11-14) as defaulting to "Yesterday" with no page
        reload needed -- that default silently changed at some point, and
        a later run picked up "Today"'s (wrong) results instead without
        erroring, since nothing here was checking *which* tab was active,
        only that *some* JSON came back) -- when given, clicked once
        after the initial ``wait_ms``, with the response listener already
        attached so any JSON the click itself triggers (e.g. switching
        tabs re-fetching that tab's data) is still captured; ``html`` is
        then read only after ``click_wait_ms`` on top, so it reflects the
        post-click state too. Omit it to keep relying on the page's own
        default (today's behaviour) -- only pass it once you've found a
        selector that reliably lands on the tab you actually want (see
        scripts/inspect_site.py's own ``--click``), since clicking the
        wrong thing is worse than not clicking at all.
        """
        captured: list[dict] = []

        def _on_response(response):
            # A redirect (3xx) response has no readable body -- Playwright
            # raises on response.json() for those. Skip it up front rather
            # than hitting that exception on every single redirected
            # request (very common -- e.g. a built URL whose slug isn't
            # byte-for-byte what the site itself uses, so it 301s to the
            # real one before the real JSON response comes in on the
            # *next* response event).
            if 300 <= response.status < 400:
                return
            try:
                ct = response.headers.get("content-type", "")
                if "json" not in ct:
                    return
                if url_substring_filter and url_substring_filter not in response.url:
                    return
                captured.append(deep_parse_json_strings(response.json()))
            except Exception:  # noqa: BLE001 - best-effort capture
                logger.debug("could not decode JSON response from %s", response.url, exc_info=True)

        with self._page() as page:
            page.on("response", _on_response)
            self._goto(page, url)
            page.wait_for_timeout(wait_ms)
            self._wait_out_cloudflare_challenge(page, url, wait_ms)
            if click_selector:
                page.click(click_selector)
                page.wait_for_timeout(click_wait_ms)
            for _ in range(scroll_count):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(scroll_pause_ms)
            html = page.content()
        return html, captured


@contextmanager
def polite_delay(seconds: float) -> Iterator[None]:
    """Context manager that sleeps ``seconds`` on exit -- use between
    requests to the same host to avoid hammering it."""
    try:
        yield
    finally:
        time.sleep(max(0.0, seconds))
