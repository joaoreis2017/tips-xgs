"""Orchestrates one full daily run: scrape -> match -> compute -> store -> report."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime

from .betclic.odds import scrape_today_odds
from .calibration import DEFAULT_MIN_CALIBRATION_SAMPLE_SIZE, load_accumulated_calibration
from .config import AppConfig
from .markets import market_family
from .matching import match_fixtures_to_odds
from .models import MatchedGame
from .report import render_dashboard, render_index, render_real_report
from .storage import load_day, save_day
from .valuebets import compute_all
from .xgscore.fixtures import filter_today, load_fixtures_from_html_file, scrape_today_fixtures
from .xgscore.preview import scrape_previews

logger = logging.getLogger(__name__)


def _count_with_data(predictions: dict) -> int:
    """How many of ``scrape_previews``'s results actually got real
    market data, as opposed to an empty ``Prediction`` returned because
    that page's extraction found nothing (see
    ``xgscore.preview.scrape_preview`` -- it returns an empty Prediction
    rather than raising, so one bad page doesn't abort the whole run).
    ``len(predictions)`` alone can't tell these apart -- a real run once
    logged "Scraped 15/15 previews successfully" while 12 of those 15
    had individually logged "No preview data extracted" warnings just
    above it, which is what this now feeds into a less misleading count.
    """
    return sum(1 for p in predictions.values() if p.markets)


def _betclic_coverable_markets(cfg: AppConfig) -> set[str]:
    """The set of canonical market *families* Betclic's own calibration
    could ever carry a real odd for, given config.yaml as it stands (as
    of writing: ``1x2``, ``btts``, ``over_under``) -- passed to the
    dashboard's odds-optional "top probability" list so it doesn't fill
    up with markets config.yaml has no extraction rule for at all
    (handicap, per-team totals, ...), which can never be paired with a
    real odd no matter how good the fixture<->offer matching is -- see
    valuebets.top_probability_bets_today's ``coverable_markets`` param.

    Three sources, all reduced to a *family* via ``markets.market_family``
    rather than an exact market string, since a family can cover many
    concrete lines without config.yaml needing to spell out every one:
    - ``market_aliases`` (fixtures' inline odds + the match-detail
      page's fixed-shape markets, e.g. ``1x2.home`` -> family ``1x2``).
    - ``selection_matrix_markets`` (a whole market expanded line by
      line, e.g. ``market_template: "over_under_{line}"`` -> family
      ``over_under``, covering every line that rule expands into without
      needing to enumerate them here).
    - ``home_total``/``away_total``: unconditionally coverable, since
      ``betclic/odds.py``'s ``_expand_per_team_total_markets`` extracts
      these by matching each "<Team> - Total de golos" market to
      home_team/away_team *by name* in code, not via a config.yaml
      selection_matrix_markets rule (see its own real-bug comment for
      why: array position wasn't a reliable home/away signal) -- so
      there's no config-side rule to detect here, unlike the others.
    """
    aliases = {**cfg.betclic.page("fixtures").market_aliases, **cfg.betclic.page("odds").market_aliases}
    families = {market_family(canonical.rsplit(".", 1)[0]) for canonical in aliases.values()}
    for rule in cfg.betclic.page("odds").selection_matrix_markets:
        template_sample = re.sub(r"\{[^}]+\}", "0", rule.market_template)
        families.add(market_family(template_sample))
    # HandicapMatrixRule always produces exactly these two fixed market
    # names (the *line* is the outcome, not part of the market key --
    # see config.yaml's xgscore.preview.array_markets h1/h2 comment).
    if cfg.betclic.page("odds").handicap_matrix_markets:
        families.add("handicap_home")
        families.add("handicap_away")
    # Same "is the detail page even configured at all" guard
    # _scrape_detail_markets itself uses before it would ever reach
    # _expand_per_team_total_markets.
    odds_page = cfg.betclic.page("odds")
    if odds_page.url or odds_page.fields or odds_page.selection_matrix_markets or odds_page.handicap_matrix_markets:
        families.add("home_total")
        families.add("away_total")
    return families


def run_daily(
    cfg: AppConfig,
    day: date | None = None,
    skip_betclic: bool = False,
    fixtures_html_path: str | None = None,
) -> list[MatchedGame]:
    """Run the whole pipeline for ``day`` (default: today) and write both
    the JSON snapshot and the HTML dashboard to ``cfg.data_dir``.

    ``fixtures_html_path`` (added 2026-12-18, see
    xgscore.fixtures.load_fixtures_from_html_file's own docstring): when
    given, today's fixture list is parsed from that locally-saved HTML
    file instead of scraping xgscore.io/predictions/today live -- the
    manual workaround for its Cloudflare block on Playwright/CDP-driven
    browsers. Everything downstream (preview/odds scraping, matching,
    report rendering) is unaffected.

    ``skip_betclic`` (explicitly requested, 2026-11-27, for
    ``.github/workflows/daily.yml`` running unattended while away from a
    Portuguese IP for a week): Betclic geo-blocks GitHub Actions'
    datacenter IPs outright (confirmed: a literal "Error 403 Forbidden"
    page, see browser.py/betclic/odds.py's own diagnostics) -- every
    request would just fail/retry for nothing. Rather than let that
    happen silently, skip the Betclic scrape entirely when this is set,
    so the run still captures today's xGScore fixtures/predictions (and
    updates docs/CALIBRATION.md-tracked history once ``calibrate`` is
    also run) with no wasted requests and no odds-shaped games -- the
    dashboard just shows every game with no matched Betclic offer, same
    as a normal run that found zero offers.

    Returns the list of :class:`MatchedGame` produced, for callers (tests,
    the CLI) that want to inspect the result directly.
    """
    today = day or datetime.now().date()
    logger.info("=== tipsxgs daily run for %s ===", today)

    # Real incident (2026-11-28): a local run that morning matched
    # 26/35 fixtures to real Betclic odds; a scheduled/dispatched
    # --skip-betclic Actions run later that SAME day then silently
    # overwrote it with its own intentionally odds-less 0/27 snapshot --
    # exactly the race daily.yml's own history already warned about,
    # just reproduced through skip_betclic instead of a blocked scrape.
    # skip_betclic promises "no odds attempted", not "safe to overwrite
    # whatever's already there" -- so refuse to touch today's save at
    # all when it already has at least one real match, rather than
    # downgrading a better local run.
    if skip_betclic:
        existing = load_day(today, cfg.data_dir)
        existing_matched = sum(1 for g in existing if g.odds is not None)
        if existing_matched > 0:
            logger.info(
                "Skipping this run entirely: %s already has %d/%d fixture(s) matched to a real Betclic "
                "offer (presumably from an earlier local run) -- skip_betclic=True must never overwrite "
                "that with an intentionally odds-less snapshot.",
                today.isoformat(),
                existing_matched,
                len(existing),
            )
            return existing

    if fixtures_html_path:
        logger.info("Loading xGScore fixtures from saved HTML file %s...", fixtures_html_path)
        fixtures = load_fixtures_from_html_file(cfg, fixtures_html_path)
    else:
        logger.info("Scraping xGScore fixtures...")
        fixtures = scrape_today_fixtures(cfg)
    fixtures = filter_today(fixtures, datetime.combine(today, datetime.min.time()))
    logger.info("Found %d fixtures for today", len(fixtures))

    logger.info("Scraping xGScore previews (probabilities) for each fixture...")
    predictions = scrape_previews(cfg, fixtures)
    # len(predictions) alone doesn't mean "got real data" -- scrape_preview
    # returns an *empty* Prediction (not an exception) for a page whose
    # extraction found nothing, so this counts non-empty ones specifically
    # rather than repeat the same "successfully" claim the per-page "No
    # preview data extracted" warnings above already contradict.
    with_data = _count_with_data(predictions)
    logger.info("Scraped %d/%d previews with real data", with_data, len(fixtures))
    if with_data < len(fixtures):
        logger.warning(
            "%d/%d fixture(s) got no xGScore preview data at all -- see the "
            "'No preview data extracted' warning(s) above for which ones; "
            "config.yaml's xgscore.preview.wait_ms may need raising further.",
            len(fixtures) - with_data,
            len(fixtures),
        )

    if skip_betclic:
        logger.info("Skipping Betclic odds (skip_betclic=True) -- geo-blocked here, not even attempting it.")
        odds_offers = []
    else:
        logger.info("Scraping Betclic odds...")
        odds_offers = scrape_today_odds(cfg, day=today)
        logger.info("Found %d Betclic odds offers", len(odds_offers))

    logger.info("Matching fixtures to odds offers...")
    games = match_fixtures_to_odds(
        fixtures, predictions, odds_offers, min_confidence=cfg.min_match_confidence
    )
    matched = sum(1 for g in games if g.odds is not None)
    logger.info("Matched %d/%d fixtures to a Betclic offer", matched, len(games))

    logger.info("Loading accumulated calibration (previous days' predictions vs. actual results)...")
    calibration_buckets = load_accumulated_calibration(cfg.data_dir, min_confidence=cfg.min_match_confidence)
    calibrated_bands = sum(1 for b in calibration_buckets if b.count >= DEFAULT_MIN_CALIBRATION_SAMPLE_SIZE)
    logger.info(
        "%d market+outcome+band(s) have enough accumulated history (>=%d games) to override the model's own "
        "probability in value_ratio/edge -- see calibration.py",
        calibrated_bands,
        DEFAULT_MIN_CALIBRATION_SAMPLE_SIZE,
    )

    logger.info("Computing value bets...")
    compute_all(games, value_bet_threshold=cfg.value_bet_threshold, calibration_buckets=calibration_buckets)

    logger.info("Saving results...")
    json_path = save_day(today, games, cfg.data_dir)
    # Repeat the match count on this same line (not just the separate
    # "Matched X/Y" line above) so a pasted log tail always carries both
    # numbers *and* the file path together -- a real point of confusion
    # once: a games.json pasted separately from its own run's log looked
    # like a 100%-unmatched regression, when it was actually just a
    # leftover file from an earlier run that day (config.data_dir is the
    # same across runs, so each run's save overwrites the previous one's
    # games.json -- only the freshest run's file and its own "Saved" line
    # ever agree).
    logger.info("Saved %s (%d/%d fixtures matched to a Betclic offer this run)", json_path, matched, len(games))

    # Explicitly requested (2026-11-27): on a day with zero Betclic
    # matches at all (--skip-betclic, or Betclic itself just failed),
    # the model's own probabilities should still show -- a "—" row is
    # only noise when SOME games that day did get a real odd and this
    # one just missed; when NONE did, there's nothing to compare it
    # against anyway, so hiding every event leaves the page empty for
    # no good reason. See build_context/build_real_context's own
    # require_odd docstring notes.
    require_odd = matched > 0

    logger.info("Rendering dashboard...")
    html_path = render_dashboard(
        today,
        games,
        cfg.reports_dir,
        value_bet_threshold=cfg.value_bet_threshold,
        min_probability=cfg.report_min_probability,
        betclic_markets=_betclic_coverable_markets(cfg),
        high_probability_min=cfg.report_high_probability_min,
        mid_probability_min=cfg.report_mid_probability_min,
        mid_probability_max=cfg.report_mid_probability_max,
        high_odd_min=cfg.report_high_odd_min,
        high_odd_max=cfg.report_high_odd_max,
        mid_odd_min=cfg.report_mid_odd_min,
        mid_odd_max=cfg.report_mid_odd_max,
        min_value_ratio=cfg.report_min_value_ratio,
        multiple_stake=cfg.report_multiple_stake,
        mid_single_stake=cfg.report_mid_single_stake,
        has_real_report=True,
        require_odd=require_odd,
    )
    logger.info("Rendering 'apostas por taxa real' page...")
    real_path = render_real_report(
        today,
        games,
        calibration_buckets,
        cfg.reports_dir,
        min_probability=cfg.report_min_probability,
        betclic_markets=_betclic_coverable_markets(cfg),
        high_probability_min=cfg.report_high_probability_min,
        mid_probability_min=cfg.report_real_mid_probability_min,
        mid_probability_max=cfg.report_mid_probability_max,
        high_odd_min=cfg.report_high_odd_min,
        high_odd_max=cfg.report_high_odd_max,
        mid_odd_min=cfg.report_real_mid_odd_min,
        mid_odd_max=cfg.report_real_mid_odd_max,
        min_value_ratio=cfg.report_min_value_ratio,
        multiple_stake=cfg.report_multiple_stake,
        mid_single_stake=cfg.report_mid_single_stake,
        require_odd=require_odd,
        multiple_leg_cap=cfg.report_real_multiple_leg_cap,
    )
    render_index(cfg.reports_dir)
    logger.info("Rendered %s and %s", html_path, real_path)

    return games
