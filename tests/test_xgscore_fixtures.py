"""Regression test for the xGScore fixtures scraper against the real JSON
shape confirmed on xgscore.io (2026-09-11) -- see config.yaml's
xgscore.fixtures section for where this structure came from.

The homepage fires (at least) three unrelated JSON responses:
1. ``{"geo": "PT"}``
2. a plain array of ISO datetime strings
3. the actual "top value bets" array we care about (one bet per game)

``json_list_path: "[?game]"`` must pick out (3) regardless of the order
they're captured in -- this test deliberately puts the *decoy* blobs
first to lock that in.
"""

from datetime import datetime, timezone

from tipsxgs.config import load_config
from tipsxgs.xgscore.fixtures import load_fixtures_from_html_file, scrape_today_fixtures

GEO_BLOB = {"geo": "PT"}

DATES_BLOB = [
    "2026-09-12T13:00:00.000Z",
    "2026-09-14T19:00:00.000Z",
]

# Trimmed from the real captured payload -- two games, one of them with an
# apostrophe in a team name (Newell's OB) to prove we use xGScore's own
# `game.slug` rather than re-slugifying team names ourselves (a naive
# slugify would produce "newell-s-ob", not the real "newells-ob").
BETS_BLOB = [
    {
        "id": "933b0128-4b97-4c29-8f8f-c3741c9b3e01",
        "oddsCategory": "dc",
        "oddsLabel": "1x",
        "startCf": 1.43,
        "maxCf": 1.46,
        "chance": 0.783,
        "gameId": "f15a1c99-b6e5-4b98-9968-908ed8d9258b",
        "game": {
            "slug": "union-berlin-schalke",
            "datetime": "2026-09-11T18:30:00.000Z",
            "played": False,
            "tournament": {
                "id": "ger-1",
                "name": "Bundesliga",
                "slug": "bundesliga",
                "country": {"name": "Germany"},
            },
            "forecastScore": {"h": 1.94, "a": 1.23},
            "teams": {
                "h": {"name": "Union", "countryId": "ger"},
                "a": {"name": "Schalke", "countryId": "ger"},
            },
        },
        "valueBet": 0.08,
        "text": "Home No lose",
    },
    {
        "id": "2ed799ca-2c17-48dc-b70b-2082084151e5",
        "oddsCategory": "h2",
        "oddsLabel": "0",
        "startCf": 1.88,
        "maxCf": 1.95,
        "chance": 0.543,
        "gameId": "cf509dcc-feb2-4ce8-a9eb-98aac79b6b94",
        "game": {
            "slug": "newells-ob-velez-s",
            "datetime": "2026-09-11T20:00:00.000Z",
            "played": False,
            "tournament": {
                "id": "arg-1",
                "name": "Argentina Liga Profesional",
                "slug": "argentina-primera",
                "country": {"name": "Argentina"},
            },
            "forecastScore": {"h": 1.03, "a": 1.18},
            "teams": {
                "h": {"name": "Newell's OB", "countryId": "arg"},
                "a": {"name": "Vélez S.", "countryId": "arg"},
            },
        },
        "valueBet": 0.01,
        "text": "Away Handicap (0)",
    },
]


class FakeSession:
    def get_html_and_captured_json(self, url, url_substring_filter=None, wait_ms=2000):
        # Decoys deliberately captured *before* the real bets array.
        return "<html></html>", [GEO_BLOB, DATES_BLOB, BETS_BLOB]


def test_scrape_today_fixtures_against_real_xgscore_json_shape():
    cfg = load_config()  # repo-root config.yaml, calibrated for xgscore.fixtures
    fixtures = scrape_today_fixtures(cfg, session=FakeSession())

    assert len(fixtures) == 2
    by_slug = {fx.slug: fx for fx in fixtures}

    ub = by_slug["union-berlin-schalke"]
    assert ub.league == "bundesliga"
    assert ub.home_team == "Union"
    assert ub.away_team == "Schalke"
    assert ub.kickoff == datetime(2026, 9, 11, 18, 30, tzinfo=timezone.utc)
    assert ub.preview_url == "https://xgscore.io/bundesliga/union-berlin-schalke/preview"

    # The apostrophe case: xGScore's own game.slug ("newells-ob-velez-s"),
    # not our own naive re-slugification of "Newell's OB".
    newells = by_slug["newells-ob-velez-s"]
    assert newells.home_team == "Newell's OB"
    assert newells.preview_url == (
        "https://xgscore.io/argentina-primera/newells-ob-velez-s/preview"
    )


class FlakyThenGoodSession:
    """Real incident (2026-12-18): a run came back with 0 fixtures, same
    known flakiness documented in config.yaml's xgscore.fixtures section
    since 2026-09-11 (the homepage's own XHR widget doesn't always fire
    in time). scrape_today_fixtures must retry once on an empty result
    instead of giving up after a single attempt."""

    def __init__(self):
        self.calls = 0

    def get_html_and_captured_json(self, url, url_substring_filter=None, wait_ms=2000):
        self.calls += 1
        if self.calls == 1:
            return "<html></html>", [GEO_BLOB, DATES_BLOB]  # decoys only, no bets blob
        return "<html></html>", [GEO_BLOB, DATES_BLOB, BETS_BLOB]


def test_scrape_today_fixtures_retries_once_on_an_empty_result(monkeypatch):
    monkeypatch.setattr("tipsxgs.xgscore.fixtures.time.sleep", lambda s: None)
    cfg = load_config()
    session = FlakyThenGoodSession()

    fixtures = scrape_today_fixtures(cfg, session=session)

    assert session.calls == 2
    assert len(fixtures) == 2


# Trimmed from the real /predictions page capture (2026-12-18, after the
# homepage started serving an unsolvable Cloudflare challenge -- see
# config.yaml's xgscore.fixtures comment). Two fixtures, one of them
# deliberately in "Jan" while `today` is in December, to lock in the
# year-rollover handling in _fixtures_from_predictions_html.
PREDICTIONS_PAGE_HTML = """
<html><body>
<xgs-category-forecast-fixture class="xgs-panel -padding_small -pure">
  <div class="xgs-fixture xgs-category-forecast-fixture">
    <div class="xgs-category-forecast-fixture_game flex-4">
      <div class="pr-3 xgs-fixture_datetime -small">
        <div class="text-muted"> Dec 18 </div>
        <div class="text-muted"> 17:30 </div>
      </div>
      <span class="xgs-category-forecast-fixture_logos">
        <img alt="Frosinone"><img alt="Lazio">
      </span>
      <a class="xgs-category-forecast-fixture_teams" href="/serie-a/frosinone-lazio/preview">
        <span>Frosinone</span><span class="d-lg-none">&nbsp;-&nbsp;</span><span>Lazio</span>
      </a>
    </div>
  </div>
</xgs-category-forecast-fixture>
<xgs-category-forecast-fixture class="xgs-panel -padding_small">
  <div class="xgs-fixture xgs-category-forecast-fixture">
    <div class="xgs-category-forecast-fixture_game flex-4">
      <div class="pr-3 xgs-fixture_datetime -small">
        <div class="text-muted"> Jan 3 </div>
        <div class="text-muted"> 20:00 </div>
      </div>
      <span class="xgs-category-forecast-fixture_logos">
        <img alt="Benfica"><img alt="Porto">
      </span>
      <a class="xgs-category-forecast-fixture_teams" href="/primeira-liga/benfica-porto/preview">
        <span>Benfica</span><span class="d-lg-none">&nbsp;-&nbsp;</span><span>Porto</span>
      </a>
    </div>
  </div>
</xgs-category-forecast-fixture>
</body></html>
"""


class PredictionsPageSession:
    def get_html_and_captured_json(self, url, url_substring_filter=None, wait_ms=2000):
        return PREDICTIONS_PAGE_HTML, []


def test_scrape_today_fixtures_from_predictions_page(monkeypatch):
    monkeypatch.setattr("tipsxgs.xgscore.fixtures.datetime", _FixedToday)
    cfg = load_config()

    fixtures = scrape_today_fixtures(cfg, session=PredictionsPageSession())

    assert len(fixtures) == 2
    by_slug = {fx.slug: fx for fx in fixtures}

    lazio_game = by_slug["frosinone-lazio"]
    assert lazio_game.league == "serie-a"
    assert lazio_game.home_team == "Frosinone"
    assert lazio_game.away_team == "Lazio"
    assert lazio_game.kickoff == datetime(2026, 12, 18, 17, 30)
    assert lazio_game.preview_url == "https://xgscore.io/serie-a/frosinone-lazio/preview"

    # "Jan 3" parsed while `today` is in December belongs to next year.
    porto_game = by_slug["benfica-porto"]
    assert porto_game.league == "primeira-liga"
    assert porto_game.kickoff == datetime(2027, 1, 3, 20, 0)


class _FixedToday(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 18, 12, 0)


# --- Manual workaround for xGScore's Cloudflare block (2026-12-18) -------
#
# Real incident: neither headless nor non-headless (nor solving the
# interactive challenge by hand) reliably got past xgscore.io's Cloudflare
# check. load_fixtures_from_html_file lets the user save a copy of
# /predictions/today from their own everyday browser instead.


def test_load_fixtures_from_html_file_parses_a_saved_predictions_page(tmp_path, monkeypatch):
    monkeypatch.setattr("tipsxgs.xgscore.fixtures.datetime", _FixedToday)
    saved = tmp_path / "predictions.html"
    saved.write_text(PREDICTIONS_PAGE_HTML, encoding="utf-8")
    cfg = load_config()

    fixtures = load_fixtures_from_html_file(cfg, str(saved))

    assert len(fixtures) == 2
    assert {fx.slug for fx in fixtures} == {"frosinone-lazio", "benfica-porto"}


def test_load_fixtures_from_html_file_warns_on_an_empty_result(tmp_path, caplog):
    saved = tmp_path / "challenge.html"
    saved.write_text("<html><title>Just a moment...</title></html>", encoding="utf-8")
    cfg = load_config()

    with caplog.at_level("WARNING"):
        fixtures = load_fixtures_from_html_file(cfg, str(saved))

    assert fixtures == []
    assert any("No fixtures extracted from the saved HTML file" in r.message for r in caplog.records)
