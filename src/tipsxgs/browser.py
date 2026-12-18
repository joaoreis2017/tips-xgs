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
    ):
        self.headless = headless
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms
        # Playwright's own launch-option shape: {"server": ..., optionally
        # "username"/"password"} -- see config.AppConfig.betclic_proxy for
        # why/when this is set (geo-blocking workaround, Betclic only).
        self.proxy = proxy
        self._playwright = None
        self._browser = None
        self._context = None

    def __enter__(self) -> "BrowserSession":
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=self.headless, proxy=self.proxy)
        self._context = self._browser.new_context(user_agent=self.user_agent)
        self._context.set_default_timeout(self.timeout_ms)
        return self

    def __exit__(self, *exc):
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
