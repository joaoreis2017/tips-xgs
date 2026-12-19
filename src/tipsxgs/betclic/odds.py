"""Scrape today's football odds from Betclic.

Mirrors xgscore/fixtures.py + xgscore/preview.py: a list page
(``betclic.fixtures``) gives us the day's matches + a link to each
match's own odds page, and a detail page (``betclic.odds``) gives us the
full set of markets for one match (1X2 alone is rarely enough to find
value bets -- BTTS, over/under lines and correct score usually live on
the match's own page).

If a list-page row already carries every market you care about (Betclic
sometimes shows 1X2 + O/U 2.5 inline), you can skip the detail-page hop
entirely by leaving ``betclic.odds.url`` unset -- ``scrape_today_odds``
will just use whatever the list page gave it.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import urljoin

import jmespath
from dateutil import parser as dateparser

from ..browser import BrowserSession, polite_delay
from ..config import AppConfig, HandicapMatrixRule, PageConfig, SelectionMatrixRule
from ..extract import extract_by_selectors, extract_json_path, find_embedded_json, parse_odds, slugify
from ..markets import merge_markets, normalize_markets
from ..models import OddsOffer

logger = logging.getLogger(__name__)


def _items_from_json(page_cfg: PageConfig, blobs: list[dict], seen_match_ids: set) -> list[dict]:
    """Collect every item ``page_cfg.json_list_path`` resolves to across
    *all* of ``blobs``, deduped by ``matchId`` against ``seen_match_ids``
    (shared across calls when scraping several pages/URLs -- see
    ``_scrape_list`` -- so an overlapping match found on two different
    pages/blobs is only kept once).
    """
    if not page_cfg.json_list_path:
        return []

    # Merge items from *every* blob that matches, not just the first one
    # found -- an infinite-scroll list (see betclic.fixtures.scroll_count)
    # fires a separate XHR per page as you scroll, so each additional page
    # shows up as its own blob in `blobs`, holding a *different* slice of
    # matches rather than a bigger one. Taking only the first match here
    # silently threw away every page after the first (confirmed live:
    # scrolling changed which matches turned up, but the total count
    # stayed flat at one page's worth until this fix).
    items: list[dict] = []
    for blob in blobs:
        try:
            found = jmespath.search(page_cfg.json_list_path, blob)
        except jmespath.exceptions.JMESPathError:
            continue
        # Only accept a *non-empty* match -- see the identical guard in
        # xgscore/fixtures.py for why (a page can fire several unrelated
        # JSON responses, and json_list_path may resolve to an empty list
        # against one of those before reaching the real fixtures blob).
        if not isinstance(found, list) or not found:
            continue
        for item in found:
            match_id = item.get("matchId") if isinstance(item, dict) else None
            if match_id is not None:
                if match_id in seen_match_ids:
                    continue
                seen_match_ids.add(match_id)
            items.append(item)
    return items


def _items_to_rows(page_cfg: PageConfig, items: list[dict]) -> list[dict]:
    rows = []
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
        rows.append(row)
    return rows


def _rows_from_css(page_cfg: PageConfig, html: str) -> list[dict]:
    if not page_cfg.list_item_selector:
        return []
    return extract_by_selectors(html, page_cfg.fields, root_selector=page_cfg.list_item_selector)


# See the "Real bug report (2026-10-25)" comment inside _scrape_list
# below for why a competition page gets a single retry when it comes
# back with zero matches.
_LISTING_RETRY_DELAY_SECONDS = 30


def _scrape_list(cfg: AppConfig, session: BrowserSession) -> list[dict]:
    page_cfg = cfg.betclic.page("fixtures")
    # `urls` (several competition-specific pages -- more reliable than one
    # generic "all football" page's unpredictable infinite-scroll
    # coverage) takes precedence over the single `url` fallback.
    urls = list(page_cfg.urls) or ([page_cfg.url] if page_cfg.url else [])
    if not urls and cfg.betclic.base_url:
        urls = [cfg.betclic.base_url]
    if not urls:
        raise RuntimeError("betclic.fixtures.url/urls (or betclic.base_url) is not set in config.yaml")

    seen_match_ids: set = set()
    all_items: list[dict] = []
    css_rows: list[dict] = []
    # Per-URL (html length, title, JSON blob count) -- purely diagnostic,
    # only ever logged when the loop below ends up with zero rows. Real
    # bug report (2026-10-02): this came back empty in the GitHub Actions
    # run but not in a local run of the exact same code/config, which
    # smells like Betclic (a Portugal-licensed operator) geo-blocking the
    # runner's non-Portuguese datacenter IP rather than a page-structure
    # change -- a near-empty HTML/title here (vs. the real page title and
    # a nonzero blob count) would confirm that on the next failure.
    diagnostics: list[tuple[str, int, str | None, int]] = []

    def _visit(url: str) -> tuple[list[dict], list[dict], tuple[str, int, str | None, int]]:
        html, blobs_captured = session.get_html_and_captured_json(
            url,
            wait_ms=page_cfg.wait_ms if page_cfg.wait_ms is not None else 2000,
            scroll_count=page_cfg.scroll_count,
            scroll_pause_ms=page_cfg.scroll_pause_ms,
        )
        blobs = blobs_captured + find_embedded_json(html, page_cfg.embedded_json_hints)
        title_match = re.search(r"<title[^>]*>([^<]*)</title>", html, re.IGNORECASE)
        diag = (url, len(html), title_match.group(1).strip() if title_match else None, len(blobs))
        items = _items_from_json(page_cfg, blobs, seen_match_ids)
        css = _rows_from_css(page_cfg, html) if not items else []
        return items, css, diag

    for i, url in enumerate(urls, start=1):
        # One line per competition page -- with 17+ of these visited
        # sequentially (each with its own wait_ms + polite_delay), a run
        # can easily take several minutes with *zero* log output between
        # "Scraping Betclic odds..." and the final count otherwise, which
        # looks indistinguishable from a genuine hang. This is purely
        # visibility, no behavior change.
        logger.info("Visiting Betclic competition page %d/%d: %s", i, len(urls), url)
        items, css, diag = _visit(url)

        # Real bug report (2026-10-25): Serie A, Ligue 1 and Argentina's
        # competition pages each came back with literally zero matches
        # that day (vs. dozens for every other page visited in the same
        # run), yet nothing was logged -- the diagnostic below only ever
        # fired when *every* URL's total came back empty, not any single
        # one of them. A whole competition silently missing means every
        # one of its fixtures goes unmatched (and logs a confusing
        # "closest candidate" from some unrelated league instead), so
        # this single retry (after a real pause, same reasoning as the
        # detail-page hop retry below) gives a one-off render/response
        # glitch a second chance, and the diagnostic now always prints
        # on a still-empty page so the next failure is actually visible.
        if not items and not css:
            logger.warning(
                "0 matches extracted from %s: html length=%d, <title>=%r, JSON blobs captured=%d "
                "-- retrying once after %ds...",
                diag[0],
                diag[1],
                diag[2],
                diag[3],
                _LISTING_RETRY_DELAY_SECONDS,
            )
            time.sleep(_LISTING_RETRY_DELAY_SECONDS)
            items, css, diag = _visit(url)
            if not items and not css:
                logger.warning(
                    "Still 0 matches extracted from %s after retry: html length=%d, <title>=%r, "
                    "JSON blobs captured=%d.",
                    diag[0],
                    diag[1],
                    diag[2],
                    diag[3],
                )

        diagnostics.append(diag)
        all_items.extend(items)
        css_rows.extend(css)

        if len(urls) > 1:
            with polite_delay(cfg.betclic.request_delay_seconds):
                pass

    rows = _items_to_rows(page_cfg, all_items) + css_rows

    if not rows:
        for url, html_len, title, blob_count in diagnostics:
            logger.warning(
                "Diagnostic for %s: html length=%d, <title>=%r, JSON blobs captured=%d "
                "-- a short html length/generic or blocking-looking title with few/no "
                "blobs suggests Betclic blocked or redirected this request (e.g. "
                "geo-blocking a non-Portuguese IP) rather than a page-structure change.",
                url,
                html_len,
                title,
                blob_count,
            )
        logger.warning(
            "No matches extracted from %s. config.yaml's betclic.fixtures "
            "section likely needs calibration -- see docs/CALIBRATION.md "
            "and scripts/inspect_site.py.",
            urls,
        )
    return rows


def _selection_name_and_odds(selection: dict) -> tuple[str | None, float | None]:
    """One entry of a Betclic ``selectionMatrix`` row's ``selections`` --
    either the flat ``{name, odds}`` shape or the
    ``{selectionOneof: {selection: {name, odds}}}`` wrapped shape both
    seen in real data (see config.yaml's ``betclic.odds`` comments)."""
    if not isinstance(selection, dict):
        return None, None
    if "selectionOneof" in selection:
        selection = selection.get("selectionOneof", {}).get("selection", {}) or {}
    return selection.get("name"), selection.get("odds")


def _expand_selection_matrix_markets(
    blobs: list[dict], rules: list[SelectionMatrixRule]
) -> dict[str, dict[str, float]]:
    """See :class:`SelectionMatrixRule` -- expand every line of a whole
    Betclic market's ``selectionMatrix`` into canonical
    ``market.outcome`` odds, e.g. every over/under total-goals line
    Betclic offers instead of the one line an ``ExtractRule`` happened
    to be hand-written for.
    """
    out: dict[str, dict[str, float]] = {}
    for rule in rules:
        rows = extract_json_path(blobs, rule.json_path)
        if not isinstance(rows, list):
            continue
        pattern = re.compile(rule.name_pattern)
        for row in rows:
            selections = row.get("selections") if isinstance(row, dict) else None
            if not isinstance(selections, list):
                continue
            for selection in selections:
                name, odd = _selection_name_and_odds(selection)
                if not name or odd is None:
                    continue
                m = pattern.match(name)
                if not m:
                    continue
                outcome = rule.direction_map.get(m.group("direction"))
                if not outcome:
                    continue
                line = m.group("line").replace(",", ".")
                market = rule.market_template.format(line=line)
                try:
                    out.setdefault(market, {})[outcome] = float(odd)
                except (TypeError, ValueError):
                    continue
    return out


# Real bug report (2026-11-16): Betclic's two per-team "<Team> - Total
# de golos" markets were picked out by *array position* within
# subCategories[].markets[] ([0] assumed home, [1] assumed away -- see
# config.yaml's git history), confirmed against one real dump (Inter -
# Udinese) where the home team's market genuinely came first. A second
# real match (Greece - Serbia) proved that assumption wrong: Greece's
# (home) market came *second*, so the dashboard showed Greece's real
# odds labelled as Serbia's "away_total" and vice-versa -- a silent,
# plausible-looking swap (both are real, well-formed goals-total
# markets, just for the wrong team), not an extraction failure that
# would have been caught by "0 markets found".
#
# Fixed by matching each market to its team by NAME instead of
# position: the market's own name is "<team> - Total de golos", and
# home_team/away_team are already known (same contestants[].name the
# fixtures-list page already gave us) by the time this runs -- no
# array-order assumption needed at all.
_PER_TEAM_TOTAL_GOALS_SUFFIX = " - Total de golos"
_PER_TEAM_TOTAL_GOALS_SELECTION_RE = re.compile(r"^(?P<direction>Acima|Abaixo) de (?P<line>[\d,]+)$")
_PER_TEAM_TOTAL_GOALS_DIRECTION_MAP = {"Acima": "over", "Abaixo": "under"}


def _expand_per_team_total_markets(
    blobs: list[dict], home_team: str | None, away_team: str | None
) -> dict[str, dict[str, float]]:
    """Expand Betclic's two "<Team> - Total de golos" markets into
    ``home_total_<line>``/``away_total_<line>`` odds, matching each one
    to ``home_team``/``away_team`` by name -- see the real-bug comment
    above for why this can't be done by array position. A market whose
    name matches neither team (or ``home_team``/``away_team`` not
    given at all) is skipped rather than guessed at.
    """
    out: dict[str, dict[str, float]] = {}
    if not home_team or not away_team:
        return out
    home_key, away_key = str(home_team).strip().casefold(), str(away_team).strip().casefold()

    markets = extract_json_path(blobs, "*.response.payload.match.subCategories[].markets[]")
    if not isinstance(markets, list):
        return out

    for market in markets:
        if not isinstance(market, dict):
            continue
        name = market.get("name") or ""
        if not name.endswith(_PER_TEAM_TOTAL_GOALS_SUFFIX):
            continue
        team_name = name[: -len(_PER_TEAM_TOTAL_GOALS_SUFFIX)].strip().casefold()
        if team_name == home_key:
            market_prefix = "home_total"
        elif team_name == away_key:
            market_prefix = "away_total"
        else:
            continue  # neither team matched -- skip rather than guess

        for row in market.get("selectionMatrix") or []:
            selections = row.get("selections") if isinstance(row, dict) else None
            if not isinstance(selections, list):
                continue
            for selection in selections:
                sel_name, odd = _selection_name_and_odds(selection)
                if not sel_name or odd is None:
                    continue
                m = _PER_TEAM_TOTAL_GOALS_SELECTION_RE.match(sel_name)
                if not m:
                    continue
                outcome = _PER_TEAM_TOTAL_GOALS_DIRECTION_MAP.get(m.group("direction"))
                if not outcome:
                    continue
                line = m.group("line").replace(",", ".")
                try:
                    out.setdefault(f"{market_prefix}_{line}", {})[outcome] = float(odd)
                except (TypeError, ValueError):
                    continue
    return out


def _asian_line(sign: str, magnitude: float) -> float:
    """Convert one Betclic 3-way handicap selection's own sign+magnitude
    (e.g. ``"+", 2.0`` from ``"Udinese (+2)"``) into the equivalent
    xGScore Asian half-line -- see :class:`HandicapMatrixRule`'s
    docstring for the derivation and its real-data confirmation."""
    return magnitude - 0.5 if sign == "+" else -(magnitude + 0.5)


def _format_line(value: float) -> str:
    # Always ends in .5 by construction (see _asian_line), so plain
    # str() already gives "-2.5"/"1.5"/"0.5" etc., matching xGScore's
    # own h1/h2 array row labels (config.yaml's array_markets comment).
    return str(value)


def _expand_handicap_matrix_markets(
    blobs: list[dict], rules: list[HandicapMatrixRule]
) -> dict[str, dict[str, float]]:
    """See :class:`HandicapMatrixRule` -- expand every line of Betclic's
    3-way handicap market into ``handicap_home``/``handicap_away`` odds
    keyed by the xGScore-equivalent Asian half-line, from the home/away
    selections' own trailing ``"(<sign><N>)"`` (team names, which vary
    by match and sit *before* that suffix, are ignored entirely)."""
    out: dict[str, dict[str, float]] = {}
    for rule in rules:
        rows = extract_json_path(blobs, rule.json_path)
        if not isinstance(rows, list):
            continue
        pattern = re.compile(rule.selection_pattern)
        for row in rows:
            selections = row.get("selections") if isinstance(row, dict) else None
            if not isinstance(selections, list) or len(selections) < 3:
                continue
            # Confirmed real ordering: home selection first, draw
            # second (skipped -- no Asian-handicap equivalent), away
            # selection third.
            for market_key, selection in (("handicap_home", selections[0]), ("handicap_away", selections[2])):
                name, odd = _selection_name_and_odds(selection)
                if not name or odd is None:
                    continue
                m = pattern.search(name)
                if not m:
                    continue
                try:
                    magnitude = float(m.group("line").replace(",", "."))
                    odd_value = float(odd)
                except (TypeError, ValueError):
                    continue
                line = _asian_line(m.group("sign"), magnitude)
                out.setdefault(market_key, {})[_format_line(line)] = odd_value
    return out


def _scrape_detail_markets(
    cfg: AppConfig,
    match_url: str,
    session: BrowserSession,
    home_team: str | None = None,
    away_team: str | None = None,
) -> dict[str, dict[str, float]]:
    page_cfg = cfg.betclic.page("odds")
    if (
        not page_cfg.url
        and not page_cfg.fields
        and not page_cfg.selection_matrix_markets
        and not page_cfg.handicap_matrix_markets
    ):
        return {}

    html, blobs_captured = session.get_html_and_captured_json(
        match_url, wait_ms=page_cfg.wait_ms if page_cfg.wait_ms is not None else 2000
    )
    blobs = blobs_captured + find_embedded_json(html, page_cfg.embedded_json_hints)

    raw: dict = {}
    for rule in page_cfg.fields:
        if rule.json_path:
            value = extract_json_path(blobs, rule.json_path)
            if value is not None:
                raw[rule.key] = value

    css_fields = [r for r in page_cfg.fields if r.selector]
    if css_fields:
        css_raw = extract_by_selectors(html, css_fields)
        raw.update({k: v for k, v in css_raw.items() if k not in raw})

    odds = parse_odds(raw)
    markets = normalize_markets(odds, page_cfg.market_aliases)

    if page_cfg.selection_matrix_markets:
        markets = merge_markets(markets, _expand_selection_matrix_markets(blobs, page_cfg.selection_matrix_markets))
    if page_cfg.handicap_matrix_markets:
        markets = merge_markets(markets, _expand_handicap_matrix_markets(blobs, page_cfg.handicap_matrix_markets))
    markets = merge_markets(markets, _expand_per_team_total_markets(blobs, home_team, away_team))

    if not markets:
        # Real bug report (2026-10-11): every match that day got full
        # btts/over-under/handicap/totals coverage from this hop EXCEPT
        # three Primeira Liga (Betclic's own domestic league) matches,
        # which silently kept only their inline 1x2 odds -- no exception
        # was raised (that's logged separately, at the call site), this
        # page just had nothing for any configured rule to match. Same
        # diagnostic shape as _scrape_list's own -- html length/<title>/
        # blob count -- to tell "page structure differs for this
        # competition" apart from "Betclic just hasn't published these
        # markets yet for this match" without needing live access to
        # re-inspect it.
        title_match = re.search(r"<title[^>]*>([^<]*)</title>", html, re.IGNORECASE)
        logger.warning(
            "No detail-page markets (btts/over-under/handicap/totals) extracted from %s: "
            "html length=%d, <title>=%r, JSON blobs captured=%d.",
            match_url,
            len(html),
            title_match.group(1).strip() if title_match else None,
            len(blobs),
        )

    return markets


def _build_match_url(cfg: AppConfig, row: dict) -> str | None:
    """Build a match detail page URL from Betclic's own routing template
    (confirmed 2026-09-11 straight from the site's ``metatags`` payload:
    ``"/{sportName}-s{sportId}/{competitionName}-c{competitionId}/{matchName}-m{matchId}"``).

    Requires ``match_id`` and ``competition_id`` fields to be configured
    on ``betclic.fixtures.fields`` (see config.yaml) -- without those we
    have no way to build the URL, and this returns ``None`` so the
    pipeline just skips the detail-page hop (1X2 from the listing still
    works either way).

    NOTE: the *slug* text (competition/match name -> lowercase,
    hyphenated, accents stripped) is our best-effort reproduction of
    Betclic's own slugification -- confirmed for the URL *shape*, not
    yet verified character-for-character against a live rendered link.
    """
    match_id = row.get("match_id")
    competition_id = row.get("competition_id")
    home = row.get("home_team")
    away = row.get("away_team")
    league = row.get("league")
    if not (match_id and competition_id and home and away and league):
        return None
    sport_slug = "futebol-s1"
    competition_slug = f"{slugify(str(league))}-c{competition_id}"
    match_slug = f"{slugify(str(home))}-{slugify(str(away))}-m{match_id}"
    return f"/{sport_slug}/{competition_slug}/{match_slug}"


def _row_to_offer(cfg: AppConfig, row: dict) -> tuple[OddsOffer, str | None] | None:
    home = row.get("home_team")
    away = row.get("away_team")
    if not home or not away:
        return None

    match_url = row.get("match_url") or _build_match_url(cfg, row)
    if match_url and not str(match_url).startswith("http"):
        match_url = urljoin(cfg.betclic.base_url, str(match_url))

    kickoff = None
    kickoff_raw = row.get("kickoff")
    if kickoff_raw:
        try:
            kickoff = dateparser.parse(str(kickoff_raw))
        except (ValueError, OverflowError):
            logger.debug("could not parse kickoff time %r", kickoff_raw)

    list_page_cfg = cfg.betclic.page("fixtures")
    inline_odds = parse_odds(
        {
            k: v
            for k, v in row.items()
            if k not in ("home_team", "away_team", "kickoff", "match_url", "league", "match_id", "competition_id")
        }
    )
    inline_markets = normalize_markets(inline_odds, list_page_cfg.market_aliases)

    offer = OddsOffer(
        bookmaker="betclic",
        home_team=str(home),
        away_team=str(away),
        kickoff=kickoff,
        markets=inline_markets,
        url=str(match_url) if match_url else None,
        scraped_at=datetime.now(timezone.utc),
    )
    return offer, (str(match_url) if match_url else None)


# Explicitly requested (2026-10-15): live runs on 2026-10-14/15 showed
# Betclic's detail-page bot-block hit in a contiguous run of matches
# rather than independently per match -- once tripped it blocked almost
# every subsequent hop for a while, then cleared up on its own -- so
# scrape_today_odds below retries matches that got no detail-page
# markets at all, after a real pause (not just request_delay_seconds),
# rather than giving up on the first 403. This can't force Betclic to
# unblock sooner, so it's a mitigation, not a guarantee of 100% coverage.
_DETAIL_HOP_RETRY_PASSES = 2
_DETAIL_HOP_RETRY_DELAY_SECONDS = 60


def scrape_today_odds(
    cfg: AppConfig, session: BrowserSession | None = None, day: date | None = None
) -> list[OddsOffer]:
    """Return every football match + odds Betclic lists for today.

    Requires ``config.yaml``'s ``betclic`` section to be calibrated (see
    docs/CALIBRATION.md) -- until then this logs a clear warning and
    returns an empty list rather than crashing the pipeline.
    """
    own_session = session is None
    if own_session:
        # proxy=cfg.betclic_proxy is None unless BETCLIC_PROXY_SERVER is
        # set -- see AppConfig.betclic_proxy's docstring. xGScore's own
        # session (xgscore/preview.py, xgscore/fixtures.py) deliberately
        # never gets this -- only Betclic has ever been geo-blocked.
        session = BrowserSession(
            headless=cfg.headless,
            user_agent=cfg.user_agent,
            proxy=cfg.betclic_proxy,
            cdp_endpoint=cfg.cdp_endpoint,
        ).__enter__()
    try:
        rows = _scrape_list(cfg, session)
        parsed_rows = [p for p in (_row_to_offer(cfg, row) for row in rows) if p]

        # Each competition page lists *every* upcoming fixture for that
        # league (days or weeks out), not just today's -- confirmed live:
        # 219 matches parsed from 17 competition pages when only ~15
        # xGScore fixtures (and so at most ~15-20 relevant Betclic ones)
        # were for today. The listing itself is cheap (already fetched
        # above), but hopping to each match's own detail page for
        # BTTS/over-under is not -- so only do that for matches actually
        # kicking off today; every offer is still kept in the returned
        # list either way (a non-today one just keeps only its inline 1X2
        # odds, no BTTS/O-U) -- matching.py's own day-mismatch penalty
        # already keeps it from being wrongly paired, and the "closest
        # candidate" diagnostic logging there is more useful with the
        # full pool than without it. An offer with no parsed kickoff
        # counts as "today" rather than being skipped, same "false
        # positive over silent drop" tradeoff as xgscore.fixtures.filter_today.
        today = day or datetime.now(timezone.utc).date()

        def _is_today(offer: OddsOffer) -> bool:
            return offer.kickoff is None or offer.kickoff.date() == today

        todays_hops = sum(1 for offer, match_url in parsed_rows if match_url and _is_today(offer))
        skipped = sum(1 for offer, match_url in parsed_rows if match_url and not _is_today(offer))
        if skipped:
            logger.info(
                "Skipping the detail-page hop for %d Betclic match(es) not kicking off today (%s)",
                skipped,
                today.isoformat(),
            )

        logger.info("Betclic listing done -- hopping to each today's match's detail page for BTTS/over-under...")

        def _hop(offer: OddsOffer, match_url: str) -> dict[str, dict[str, float]]:
            try:
                return _scrape_detail_markets(cfg, match_url, session, offer.home_team, offer.away_team)
            except Exception:
                logger.exception("failed to scrape betclic odds detail for %s", match_url)
                return {}

        offers = []
        hop_i = 0
        failed_hops: list[tuple[OddsOffer, str]] = []
        for offer, match_url in parsed_rows:
            if match_url and _is_today(offer):
                hop_i += 1
                # Same visibility reasoning as the competition-page loop
                # above -- one of these per match kicking off today, each
                # with its own wait + polite_delay.
                logger.info(
                    "Fetching Betclic match odds %d/%d: %s - %s",
                    hop_i,
                    todays_hops,
                    offer.home_team,
                    offer.away_team,
                )
                with polite_delay(cfg.betclic.request_delay_seconds):
                    detail_markets = _hop(offer, match_url)
                if detail_markets:
                    for market, outcomes in detail_markets.items():
                        offer.markets.setdefault(market, {}).update(outcomes)
                else:
                    failed_hops.append((offer, match_url))
            offers.append(offer)

        # See _DETAIL_HOP_RETRY_PASSES's own docstring above for why this
        # retries rather than accepting the first failure.
        for retry_round in range(1, _DETAIL_HOP_RETRY_PASSES + 1):
            if not failed_hops:
                break
            logger.info(
                "Retry pass %d/%d: waiting %ds before re-fetching %d match(es) with no detail-page markets...",
                retry_round,
                _DETAIL_HOP_RETRY_PASSES,
                _DETAIL_HOP_RETRY_DELAY_SECONDS,
                len(failed_hops),
            )
            time.sleep(_DETAIL_HOP_RETRY_DELAY_SECONDS)
            still_failed: list[tuple[OddsOffer, str]] = []
            for i, (offer, match_url) in enumerate(failed_hops, start=1):
                logger.info(
                    "Retrying Betclic match odds %d/%d: %s - %s",
                    i,
                    len(failed_hops),
                    offer.home_team,
                    offer.away_team,
                )
                with polite_delay(cfg.betclic.request_delay_seconds):
                    detail_markets = _hop(offer, match_url)
                if detail_markets:
                    for market, outcomes in detail_markets.items():
                        offer.markets.setdefault(market, {}).update(outcomes)
                else:
                    still_failed.append((offer, match_url))
            failed_hops = still_failed

        if failed_hops:
            logger.warning(
                "%d match(es) still have no detail-page markets after %d retry pass(es): %s",
                len(failed_hops),
                _DETAIL_HOP_RETRY_PASSES,
                ", ".join(f"{offer.home_team} - {offer.away_team}" for offer, _ in failed_hops),
            )

        return offers
    finally:
        if own_session:
            session.__exit__(None, None, None)
