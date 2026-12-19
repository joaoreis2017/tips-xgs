"""Scrape today's fixtures list from xGScore.

Two extraction paths are tried, controlled by config.yaml's
``xgscore.fixtures`` section:

1. **Embedded JSON** (preferred, more stable): if ``json_list_path`` is
   set, it's a JMESPath expression evaluated against the embedded JSON
   blobs found on the fixtures page; it must resolve to a list of
   fixture objects. Each field rule's ``json_path`` is then a JMESPath
   expression evaluated *relative to one fixture item*.
2. **CSS selectors**: ``list_item_selector`` matches one element per
   fixture card/row; each field rule's ``selector``/``attr`` is
   evaluated relative to that element.

See docs/CALIBRATION.md for how to figure out which path applies and fill
in the actual selectors/paths after inspecting the live page.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import jmespath
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

from ..browser import BrowserSession
from ..config import AppConfig, PageConfig
from ..extract import extract_by_selectors, find_embedded_json
from ..models import Fixture

logger = logging.getLogger(__name__)

# Real incident (2026-09-11 live runs, recurred 2026-12-18): the
# homepage's "top value bets" XHR widget flaked (one run found 9
# fixtures, the very next found 0 with an identical config). Unlike
# betclic/odds.py's own listing scrape, nothing here ever gave a flaky
# empty result a second chance -- see the retry added below, same
# rationale/delay as that one.
_FIXTURES_RETRY_DELAY_SECONDS = 30

# Marker that's present in /predictions (today/tomorrow/week) page markup
# but not in the old homepage's "top value bets" widget page -- used to
# pick the right extraction path in _visit() below without needing a new
# config.yaml flag.
_PREDICTIONS_PAGE_MARKER = "xgs-category-forecast-fixture"

_KICKOFF_DATE_RE = re.compile(r"^[A-Za-z]{3}\s+\d{1,2}$")
_KICKOFF_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")


def _slugify(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def _preview_url(cfg: AppConfig, league: str, home: str, away: str) -> str:
    slug = f"{_slugify(home)}-{_slugify(away)}"
    return urljoin(cfg.xgscore.base_url, f"/{_slugify(league)}/{slug}/preview")


def _fixtures_from_json(cfg: AppConfig, page_cfg: PageConfig, blobs: list[dict]) -> list[Fixture]:
    if not page_cfg.json_list_path:
        return []
    items: list[dict] = []
    for blob in blobs:
        try:
            found = jmespath.search(page_cfg.json_list_path, blob)
        except jmespath.exceptions.JMESPathError:
            continue
        # Only accept a *non-empty* match -- a page often fires several
        # unrelated JSON responses, and json_list_path may resolve to an
        # empty list against one of those (rather than erroring) before
        # reaching the blob that actually holds the fixtures.
        if isinstance(found, list) and found:
            items = found
            break

    fixtures = []
    for item in items:
        row = {}
        for rule in page_cfg.fields:
            if not rule.json_path:
                continue
            try:
                value = jmespath.search(rule.json_path, item)
            except jmespath.exceptions.JMESPathError:
                value = None
            if value is not None:
                row[rule.key] = value
        fx = _row_to_fixture(cfg, row)
        if fx:
            fixtures.append(fx)
    return fixtures


def _fixtures_from_css(cfg: AppConfig, page_cfg: PageConfig, html: str) -> list[Fixture]:
    if not page_cfg.list_item_selector:
        return []
    rows = extract_by_selectors(html, page_cfg.fields, root_selector=page_cfg.list_item_selector)
    fixtures = []
    for row in rows:
        fx = _row_to_fixture(cfg, row)
        if fx:
            fixtures.append(fx)
    return fixtures


def _row_to_fixture(cfg: AppConfig, row: dict) -> Fixture | None:
    home = row.get("home_team")
    away = row.get("away_team")
    league = row.get("league", "unknown")
    if not home or not away:
        return None

    preview_url = row.get("preview_url")
    if preview_url and not str(preview_url).startswith("http"):
        preview_url = urljoin(cfg.xgscore.base_url, str(preview_url))
    if not preview_url:
        preview_url = _preview_url(cfg, str(league), str(home), str(away))

    kickoff = None
    kickoff_raw = row.get("kickoff")
    if kickoff_raw:
        try:
            kickoff = dateparser.parse(str(kickoff_raw))
        except (ValueError, OverflowError):
            logger.debug("could not parse kickoff time %r", kickoff_raw)

    # Prefer the site's own real slug (e.g. config.yaml's `slug` field
    # from game.slug) over re-deriving one from team display names --
    # display names are often shortened ("Union" vs. "Union Berlin") and
    # would silently drift from the real preview URL's own slug.
    slug = row.get("slug") or _slugify(f"{home}-{away}")

    return Fixture(
        slug=str(slug),
        league=_slugify(str(league)),
        home_team=str(home),
        away_team=str(away),
        kickoff=kickoff,
        preview_url=str(preview_url),
    )


def _fixtures_from_predictions_html(cfg: AppConfig, html: str) -> list[Fixture]:
    """Real incident (2026-12-18): xgscore.io's homepage started serving an
    interactive Cloudflare "confirm you're not a robot" challenge that
    reappears on every retry, even inside the same browser context, right
    after it's solved -- durable automation block, not a one-time human
    check. /predictions (its "Today"/"Tomorrow"/"Week" toggle), by
    contrast, loaded cleanly (confirmed via scripts/inspect_site.py
    --show): no challenge, server-rendered markup (ng-server-context="ssr"),
    so the data is present immediately -- no XHR-timing flakiness either.

    This page's markup doesn't fit the generic CSS field-mapping model
    (extract_by_selectors): team names are two of several sibling <span>s
    under one <a> (home = first, away = last, with a separator span
    between), kickoff date/time are two separate text nodes with no year,
    and league isn't attached to each fixture row at all (only to a
    separate header element shared by several rows) -- but IS embedded in
    the fixture's own preview URL (e.g. "/serie-a/frosinone-lazio/preview"),
    used here instead of needing to associate each row with whichever
    header precedes it.
    """
    soup = BeautifulSoup(html, "lxml")
    today = datetime.now()
    fixtures: list[Fixture] = []

    for el in soup.select(_PREDICTIONS_PAGE_MARKER):
        anchor = el.select_one("a.xgs-category-forecast-fixture_teams")
        if anchor is None:
            continue
        href = anchor.get("href")
        if not href:
            continue
        spans = anchor.find_all("span", recursive=False)
        if len(spans) < 2:
            continue
        home = spans[0].get_text(strip=True)
        away = spans[-1].get_text(strip=True)
        if not home or not away:
            continue

        parts = [p for p in str(href).strip("/").split("/") if p]
        league = parts[0] if parts else "unknown"
        slug = parts[1] if len(parts) >= 2 else _slugify(f"{home}-{away}")
        preview_url = urljoin(cfg.xgscore.base_url, str(href))

        kickoff = None
        datetime_el = el.select_one(".xgs-fixture_datetime")
        if datetime_el is not None:
            pieces = [d.get_text(strip=True) for d in datetime_el.find_all("div")]
            date_text = next((p for p in pieces if _KICKOFF_DATE_RE.match(p)), None)
            time_text = next((p for p in pieces if _KICKOFF_TIME_RE.match(p)), None)
            if date_text and time_text:
                try:
                    kickoff = dateparser.parse(f"{date_text} {today.year} {time_text}")
                except (ValueError, OverflowError):
                    kickoff = None
                else:
                    # A "Jan" fixture parsed while today is still in
                    # December belongs to next year, not this one.
                    if kickoff.month == 1 and today.month == 12:
                        kickoff = kickoff.replace(year=today.year + 1)

        fixtures.append(
            Fixture(
                slug=slug,
                league=league,
                home_team=home,
                away_team=away,
                kickoff=kickoff,
                preview_url=preview_url,
            )
        )
    return fixtures


def load_fixtures_from_html_file(cfg: AppConfig, path: str) -> list[Fixture]:
    """Parse a locally-saved copy of xgscore.io/predictions/today (or
    /tomorrow, /week) instead of scraping it live.

    Manual workaround (added 2026-12-18) for xGScore's Cloudflare block on
    Playwright/CDP-driven browsers, which neither headless nor non-headless
    -- nor solving the interactive challenge by hand -- reliably gets past
    (see browser.py's _STEALTH_INIT_SCRIPT comment for the full story).
    The user's own everyday browser isn't automation-flagged the same way,
    so when the live scrape comes back with 0 fixtures: open
    https://xgscore.io/predictions/today in that browser, save the fully
    rendered page (Ctrl+S, "Webpage, Complete", or copy the page source
    after it's loaded) to a file, and pass that file's path here (``tipsxgs
    run --fixtures-html <path>``) instead of re-running the live scrape.
    """
    with open(path, encoding="utf-8") as f:
        html = f.read()
    fixtures = _fixtures_from_predictions_html(cfg, html)
    if not fixtures:
        logger.warning(
            "No fixtures extracted from the saved HTML file %s -- make sure it was saved "
            "*after* the page fully loaded (xGScore's predictions page renders its fixture "
            "list server-side, so a half-loaded save or a Cloudflare challenge page instead "
            "of the real site would both come up empty here).",
            path,
        )
    return fixtures


def scrape_today_fixtures(cfg: AppConfig, session: BrowserSession | None = None) -> list[Fixture]:
    """Return every fixture listed for today on xGScore's homepage/fixtures
    page. Requires ``config.yaml``'s ``xgscore.fixtures`` section to be
    calibrated (see docs/CALIBRATION.md) -- until then this logs a clear
    warning and returns an empty list rather than crashing the pipeline.
    """
    page_cfg = cfg.xgscore.page("fixtures")
    url = page_cfg.url or cfg.xgscore.base_url
    if not url:
        raise RuntimeError("xgscore.fixtures.url (or xgscore.base_url) is not set in config.yaml")

    def _visit() -> list:
        html, blobs_captured = session.get_html_and_captured_json(
            url, wait_ms=page_cfg.wait_ms if page_cfg.wait_ms is not None else 2000
        )
        if _PREDICTIONS_PAGE_MARKER in html:
            fixtures = _fixtures_from_predictions_html(cfg, html)
            if fixtures:
                return fixtures
        blobs = blobs_captured + find_embedded_json(html, page_cfg.embedded_json_hints)
        fixtures = _fixtures_from_json(cfg, page_cfg, blobs)
        if not fixtures:
            fixtures = _fixtures_from_css(cfg, page_cfg, html)
        return fixtures

    own_session = session is None
    if own_session:
        session = BrowserSession(headless=cfg.headless, user_agent=cfg.user_agent, cdp_endpoint=cfg.cdp_endpoint).__enter__()
    try:
        fixtures = _visit()
        if not fixtures:
            logger.warning(
                "No fixtures extracted from %s -- retrying once after %ds "
                "(known flakiness: the page's own XHR widget doesn't always fire in time).",
                url,
                _FIXTURES_RETRY_DELAY_SECONDS,
            )
            time.sleep(_FIXTURES_RETRY_DELAY_SECONDS)
            fixtures = _visit()

        if not fixtures:
            logger.warning(
                "Still no fixtures extracted from %s after retry. config.yaml's "
                "xgscore.fixtures section likely needs calibration -- see "
                "docs/CALIBRATION.md and scripts/inspect_site.py.",
                url,
            )
        return fixtures
    finally:
        if own_session:
            session.__exit__(None, None, None)


def filter_today(fixtures: list[Fixture], today: datetime) -> list[Fixture]:
    """Keep only fixtures whose kickoff falls on ``today`` (fixtures with
    no parsed kickoff time are kept -- better a false positive shown in
    the report than a silently dropped game)."""
    out = []
    for fx in fixtures:
        if fx.kickoff is None or fx.kickoff.date() == today.date():
            out.append(fx)
    return out
