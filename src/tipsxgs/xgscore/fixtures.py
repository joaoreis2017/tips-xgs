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
from dateutil import parser as dateparser

from ..browser import BrowserSession
from ..config import AppConfig, PageConfig
from ..extract import extract_by_selectors, find_embedded_json
from ..models import Fixture

logger = logging.getLogger(__name__)

# Real incident (2026-12-18): a run came back with 0 fixtures, same
# flakiness already documented in config.yaml's xgscore.fixtures
# comment since 2026-09-11 ("one run found 9 fixtures, the very next
# run found 0 with an identical config") -- the homepage's "top value
# bets" XHR widget doesn't always fire in time. Unlike
# betclic/odds.py's own listing scrape, nothing here ever gave a flaky
# empty result a second chance -- see the retry added below, same
# rationale/delay as that one.
_FIXTURES_RETRY_DELAY_SECONDS = 30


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
        blobs = blobs_captured + find_embedded_json(html, page_cfg.embedded_json_hints)
        fixtures = _fixtures_from_json(cfg, page_cfg, blobs)
        if not fixtures:
            fixtures = _fixtures_from_css(cfg, page_cfg, html)
        return fixtures

    own_session = session is None
    if own_session:
        session = BrowserSession(headless=cfg.headless, user_agent=cfg.user_agent).__enter__()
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
