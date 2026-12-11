"""FastAPI surface for model health, fixture discovery, and match probabilities."""

from __future__ import annotations

import mimetypes
import os
from collections import deque
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from football_predictor.betting_views import BettingForecast, build_betting_forecast
from football_predictor.domain import Competition
from football_predictor.fixture_cache import FixtureCacheMiss, FixtureDateCache
from football_predictor.history_paths import runtime_history_path
from football_predictor.live_fixtures import (
    FixtureProvider,
    FixtureProviderError,
    LiveFixture,
    fixture_provider_from_environment,
)
from football_predictor.market_odds import (
    MarketOddsError,
    TheOddsApiProvider,
)
from football_predictor.prediction import (
    FixtureToPredict,
    MatchPrediction,
    PredictionComponents,
    PredictionContext,
    PredictionEngine,
)
from football_predictor.request_budget import DailyAllowance, GoalRequestLimit, goal_request_scope
from football_predictor.team_names import canonical_team_name


class PublicDemoLimits:
    """Bound expensive public API traffic without trusting forwarded IP headers."""

    def __init__(self, app):
        self.app = app
        self.requests: deque[float] = deque()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in {
            "/predict", "/scorecard/results", "/ready", "/teams",
        }:
            await self.app(scope, receive, send)
            return
        now = monotonic()
        while self.requests and self.requests[0] <= now - 60:
            self.requests.popleft()
        if len(self.requests) >= 60:
            await JSONResponse(
                {"detail": "Demo is busy. Try again shortly."},
                status_code=429,
                headers={"Retry-After": "60"},
            )(scope, receive, send)
            return
        self.requests.append(now)
        if scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > 128 * 1024:
                await JSONResponse(
                    {"detail": "Demo request too large."}, status_code=413
                )(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


class PredictionRequest(BaseModel):
    competition: Competition
    kickoff_date: date
    kickoff_at: datetime | None = None
    home_team: str = Field(min_length=1)
    away_team: str = Field(min_length=1)
    odds_home: float | None = Field(default=None, gt=1.0)
    odds_draw: float | None = Field(default=None, gt=1.0)
    odds_away: float | None = Field(default=None, gt=1.0)

    @model_validator(mode="after")
    def market_odds_must_be_complete(self) -> PredictionRequest:
        supplied = (self.odds_home, self.odds_draw, self.odds_away)
        if any(value is not None for value in supplied) and any(
            value is None for value in supplied
        ):
            raise ValueError("provide all three decimal odds: home, draw, and away")
        if self.kickoff_at is not None:
            if self.kickoff_at.tzinfo is None or self.kickoff_at.utcoffset() is None:
                raise ValueError("kickoff_at must include a timezone offset")
            if self.kickoff_at.date() != self.kickoff_date:
                raise ValueError("kickoff_at must fall on kickoff_date")
        return self


class MarketOddsResponse(BaseModel):
    home_fair_odds: float
    draw_fair_odds: float
    away_fair_odds: float
    bookmaker_count: int
    source: str
    fetched_at: datetime
    oldest_quote_at: datetime | None = None
    newest_quote_at: datetime | None = None
    timestamped_bookmaker_count: int = 0
    bookmakers: tuple[str, ...] = ()


class ScorecardFixtureRequest(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    competition: Competition
    kickoff_date: date
    home_team: str = Field(min_length=1)
    away_team: str = Field(min_length=1)


class ScorecardResultsRequest(BaseModel):
    fixtures: list[ScorecardFixtureRequest] = Field(max_length=500)


class ScorecardResultResponse(BaseModel):
    id: str
    result: str | None
    home_goals: int | None = None
    away_goals: int | None = None
    source: str | None = None
    check_status: Literal["confirmed", "pending", "deferred", "unavailable"] = "pending"


class PredictionResponse(BaseModel):
    competition: Competition
    kickoff_date: date
    kickoff_at: datetime | None
    home_team: str
    away_team: str
    home_win_probability: float
    draw_probability: float
    away_win_probability: float
    model_policy: str
    history_through: date
    history_age_days: int
    forecasted_at: datetime
    model_home_win_probability: float
    model_draw_probability: float
    model_away_win_probability: float
    market_home_win_probability: float | None
    market_draw_probability: float | None
    market_away_win_probability: float | None
    context: PredictionContext
    components: PredictionComponents
    betting: BettingForecast


class LiveFixtureResponse(BaseModel):
    fixture_id: str
    competition: Competition
    kickoff_at: str
    home_team: str
    away_team: str
    home_badge_url: str | None = None
    away_badge_url: str | None = None
    status: str = "SCHEDULED"
    venue: str | None = None
    home_goals: int | None = None
    away_goals: int | None = None


def create_app(
    *,
    engine: PredictionEngine | None = None,
    fixture_provider: FixtureProvider | None = None,
    market_odds_provider: TheOddsApiProvider | None = None,
    web_dist_path: Path | None = None,
    journal_goal_daily_limit: int = 100,
) -> FastAPI:
    app = FastAPI(title="European Football Prediction Engine", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    demo_mode = os.environ.get("TOUCHLINE_PUBLIC_DEMO") == "1"
    if demo_mode:
        app.add_middleware(PublicDemoLimits)
    configured_engine = engine
    configured_provider = fixture_provider
    configured_market_odds_provider = market_odds_provider
    engine_lock = Lock()
    journal_allowance = DailyAllowance(journal_goal_daily_limit)
    fixture_dates = FixtureDateCache(
        lambda competition, day: get_fixture_provider().list_fixtures(competition, day)
    )
    team_badge_cache: dict[Competition, tuple[datetime, dict[str, str]]] = {}
    provider_cache_lock = Lock()

    def get_engine() -> PredictionEngine:
        nonlocal configured_engine
        if configured_engine is None:
            with engine_lock:
                if configured_engine is None:
                    history_path = runtime_history_path()
                    configured_engine = PredictionEngine.from_csv(history_path)
        return configured_engine

    def get_fixture_provider() -> FixtureProvider:
        nonlocal configured_provider
        if demo_mode:
            raise FixtureProviderError("Live fixtures are disabled in the public demo.")
        if configured_provider is None:
            configured_provider = fixture_provider_from_environment()
        return configured_provider

    def get_market_odds_provider() -> TheOddsApiProvider:
        nonlocal configured_market_odds_provider
        if demo_mode:
            raise MarketOddsError("Live odds not configured for the public demo.")
        if configured_market_odds_provider is None:
            configured_market_odds_provider = TheOddsApiProvider.from_environment()
        return configured_market_odds_provider

    def get_cached_fixtures(competition: Competition, match_date: date) -> list[LiveFixture]:
        """Share date lookups across fixture discovery and journal checks."""
        return fixture_dates.get(competition, match_date)

    def get_cached_team_badges(competition: Competition) -> dict[str, str]:
        """Team catalogues change rarely; cache badge requests for one day."""
        now = datetime.now(UTC)
        with provider_cache_lock:
            cached = team_badge_cache.get(competition)
            if cached and cached[0] > now:
                return cached[1]
        badges = get_fixture_provider().list_team_badges(competition)
        with provider_cache_lock:
            team_badge_cache[competition] = (now + timedelta(hours=24), badges)
        return badges

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> JSONResponse:
        try:
            status = get_engine().readiness()
        except (OSError, ValueError, RuntimeError, EOFError):
            return JSONResponse(
                {"ready": False, "status": "not_ready", "engine": "unavailable",
                 "detail": "Historical data could not be loaded or fitted."},
                status_code=503,
            )
        status["providers"] = {
            "fixtures": bool(configured_provider or os.environ.get("GOAL_API_KEY")
                             or os.environ.get("API_FOOTBALL_KEY")),
            "odds": bool(configured_market_odds_provider or os.environ.get("THE_ODDS_API_KEY")),
        }
        if demo_mode:
            status["providers"] = {"fixtures": False, "odds": False}
        return JSONResponse(status, status_code=200 if status["ready"] else 503)

    @app.get("/teams", response_model=list[str])
    def teams(competition: Competition) -> list[str]:
        try:
            return get_engine().available_teams(competition)
        except (FileNotFoundError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/team-badges", response_model=dict[str, str])
    def team_badges(competition: Competition) -> dict[str, str]:
        try:
            provider_badges = get_cached_team_badges(competition)
            available = set(get_engine().available_teams(competition))
        except FixtureProviderError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except (FileNotFoundError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

        badges: dict[str, str] = {}
        for provider_name, badge_url in provider_badges.items():
            canonical = canonical_team_name(provider_name, competition)
            if canonical in available:
                badges[canonical] = badge_url
        return badges

    @app.get("/fixtures/next", response_model=LiveFixtureResponse | None)
    def next_fixture(
        competition: Competition,
        from_date: date = Query(alias="from"),
        days_ahead: int = Query(default=21, ge=1, le=31),
    ) -> LiveFixtureResponse | None:
        now = datetime.now(UTC)
        try:
            for offset in range(days_ahead):
                match_date = from_date + timedelta(days=offset)
                fixtures_for_day = get_cached_fixtures(competition, match_date)
                upcoming = [
                    fixture
                    for fixture in fixtures_for_day
                    if _as_utc(fixture.kickoff_at) > now
                    and fixture.result is None
                    and fixture.status.upper()
                    not in {
                        "PST",
                        "POSTPONED",
                        "CANC",
                        "CANCELLED",
                        "CANCELED",
                        "SUSP",
                        "SUSPENDED",
                        "ABD",
                        "ABANDONED",
                        "FINISHED",
                        "FT",
                        "AET",
                        "PEN",
                        "PENALTIES",
                    }
                ]
                if upcoming:
                    first_fixture = min(upcoming, key=lambda item: _as_utc(item.kickoff_at))
                    return _fixture_response(first_fixture)
        except FixtureProviderError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        return None

    @app.get("/fixtures", response_model=list[LiveFixtureResponse])
    def fixtures(
        competition: Competition,
        fixture_date: date = Query(alias="date"),
    ) -> list[LiveFixtureResponse]:
        try:
            live_fixtures = get_cached_fixtures(competition, fixture_date)
        except FixtureProviderError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        return [_fixture_response(fixture) for fixture in live_fixtures]

    @app.get("/odds", response_model=MarketOddsResponse)
    def odds(
        competition: Competition,
        fixture_id: str,
        home_team: str,
        away_team: str,
        kickoff_at: datetime,
    ) -> MarketOddsResponse:
        if kickoff_at.tzinfo is None or kickoff_at.utcoffset() is None:
            raise HTTPException(status_code=422, detail="kickoff_at must include a timezone offset")
        if kickoff_at <= datetime.now(UTC):
            raise HTTPException(
                status_code=400,
                detail="Market odds are available for upcoming fixtures only",
            )
        try:
            quote = get_market_odds_provider().get_match_odds(
                competition, home_team, away_team, kickoff_at
            )
        except MarketOddsError as error:
            status = 503 if "not configured" in str(error) else 502
            raise HTTPException(status_code=status, detail=str(error)) from error
        return MarketOddsResponse(
            home_fair_odds=quote.home_fair_odds,
            draw_fair_odds=quote.draw_fair_odds,
            away_fair_odds=quote.away_fair_odds,
            bookmaker_count=quote.bookmaker_count,
            source="The Odds API · bookmaker consensus, margin removed",
            fetched_at=quote.fetched_at,
            oldest_quote_at=getattr(quote, "oldest_quote_at", None),
            newest_quote_at=getattr(quote, "newest_quote_at", None),
            timestamped_bookmaker_count=getattr(quote, "timestamped_bookmaker_count", 0),
            bookmakers=getattr(quote, "bookmakers", ()),
        )

    @app.post("/predict", response_model=PredictionResponse)
    def predict(request: PredictionRequest) -> PredictionResponse:
        try:
            prediction = get_engine().predict(FixtureToPredict(**request.model_dump()))
        except (FileNotFoundError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _prediction_response(prediction)

    @app.post("/scorecard/results", response_model=list[ScorecardResultResponse])
    def scorecard_results(request: ScorecardResultsRequest) -> list[ScorecardResultResponse]:
        if len({fixture.id for fixture in request.fixtures}) != len(request.fixtures):
            raise HTTPException(status_code=422, detail="scorecard fixture ids must be unique")
        engine = get_engine()
        keys = [
            (
                fixture.id,
                fixture.competition.value,
                fixture.kickoff_date,
                canonical_team_name(fixture.home_team, fixture.competition),
                canonical_team_name(fixture.away_team, fixture.competition),
            )
            for fixture in request.fixtures
        ]
        results = engine.find_results(keys)
        scores = engine.find_scores(keys)
        sources = {
            key: "bundled_history" if value is not None else None for key, value in results.items()
        }
        today_utc = datetime.now(UTC).date()
        pending_fixtures = [
            fixture
            for fixture in request.fixtures
            if results[fixture.id] is None and fixture.kickoff_date <= today_utc
        ]
        match_to_ids: dict[tuple[Competition, date, str, str], list[str]] = {}
        for fixture in pending_fixtures:
            key = (
                fixture.competition,
                fixture.kickoff_date,
                canonical_team_name(fixture.home_team, fixture.competition),
                canonical_team_name(fixture.away_team, fixture.competition),
            )
            match_to_ids.setdefault(key, []).append(fixture.id)

        statuses = {
            key: "confirmed" if value is not None else "pending" for key, value in results.items()
        }
        groups = sorted(
            {(fixture.competition, fixture.kickoff_date) for fixture in pending_fixtures},
            key=lambda key: (
                fixture_dates.refresh_priority(*key),
                -key[1].toordinal(),
                key[0].value,
            ),
        )
        remaining_dates = 8
        # A date query may paginate or resolve a league id: cap real Goal HTTP
        # attempts too, and share a small daily allowance across journal calls.
        with goal_request_scope(8, journal_allowance):
            for competition, match_date in groups:
                group_ids = [
                    fixture_id
                    for key, ids in match_to_ids.items()
                    if key[:2] == (competition, match_date)
                    for fixture_id in ids
                ]
                try:
                    try:
                        live_fixtures = fixture_dates.get(
                            competition, match_date, allow_fetch=False
                        )
                    except FixtureCacheMiss:
                        if remaining_dates == 0:
                            raise
                        remaining_dates -= 1
                        live_fixtures = fixture_dates.get(competition, match_date)
                except (FixtureCacheMiss, GoalRequestLimit):
                    remaining_dates = 0
                    for fixture_id in group_ids:
                        statuses[fixture_id] = "deferred"
                    continue
                except FixtureProviderError:
                    for fixture_id in group_ids:
                        statuses[fixture_id] = "unavailable"
                    continue
                for live_fixture in live_fixtures:
                    home, away = live_fixture.home_goals, live_fixture.away_goals
                    if (
                        live_fixture.result is None
                        or live_fixture.status.upper()
                        not in {"FINISHED", "FT", "AET", "PEN", "PENALTIES"}
                        or live_fixture.competition != competition
                        or _as_utc(live_fixture.kickoff_at).date() != match_date
                        or _as_utc(live_fixture.kickoff_at) > datetime.now(UTC)
                        or type(home) is not int
                        or type(away) is not int
                        or home < 0
                        or away < 0
                    ):
                        continue
                    outcome = "H" if home > away else "A" if away > home else "D"
                    if outcome != live_fixture.result:
                        continue
                    live_key = (
                        competition,
                        match_date,
                        canonical_team_name(live_fixture.home_team, competition),
                        canonical_team_name(live_fixture.away_team, competition),
                    )
                    for fixture_id in match_to_ids.get(live_key, []):
                        results[fixture_id] = outcome
                        scores[fixture_id] = (home, away)
                        sources[fixture_id] = "live_provider"
                        statuses[fixture_id] = "confirmed"
        return [
            ScorecardResultResponse(
                id=fixture.id,
                result=results[fixture.id],
                home_goals=scores[fixture.id][0]
                if results[fixture.id] and scores[fixture.id]
                else None,
                away_goals=scores[fixture.id][1]
                if results[fixture.id] and scores[fixture.id]
                else None,
                source=sources[fixture.id],
                check_status=statuses[fixture.id],
            )
            for fixture in request.fixtures
        ]

    resolved_web_dist = web_dist_path or Path(os.environ.get("WEB_DIST_PATH", "web/dist"))
    if resolved_web_dist.is_dir():
        resolved_web_root = resolved_web_dist.resolve()

        @app.get("/{requested_path:path}", include_in_schema=False)
        async def frontend(requested_path: str) -> Response:
            requested_file = (resolved_web_root / requested_path).resolve()
            if (
                requested_path
                and requested_file.is_relative_to(resolved_web_root)
                and requested_file.is_file()
            ):
                media_type = mimetypes.guess_type(requested_file)[0]
                return Response(requested_file.read_bytes(), media_type=media_type)
            if (
                not requested_file.is_relative_to(resolved_web_root)
                or requested_path.split("/", 1)[0] in {
                    "api", "assets", "health", "ready", "predict", "teams", "team-badges",
                    "fixtures", "odds", "scorecard",
                }
                or Path(requested_path).suffix
            ):
                raise HTTPException(status_code=404, detail="Not found")
            index_file = resolved_web_root / "index.html"
            if not index_file.is_file():
                raise HTTPException(status_code=503, detail="Dashboard build is unavailable")
            return Response(index_file.read_bytes(), media_type="text/html")

    return app


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _fixture_response(fixture: LiveFixture) -> LiveFixtureResponse:
    return LiveFixtureResponse(
        fixture_id=fixture.fixture_id,
        competition=fixture.competition,
        kickoff_at=fixture.kickoff_at.isoformat(),
        home_team=canonical_team_name(fixture.home_team, fixture.competition),
        away_team=canonical_team_name(fixture.away_team, fixture.competition),
        home_badge_url=fixture.home_badge_url,
        away_badge_url=fixture.away_badge_url,
        status=fixture.status,
        venue=fixture.venue,
        home_goals=fixture.home_goals,
        away_goals=fixture.away_goals,
    )


def _prediction_response(prediction: MatchPrediction) -> PredictionResponse:
    return PredictionResponse(
        competition=prediction.fixture.competition,
        kickoff_date=prediction.fixture.kickoff_date,
        kickoff_at=prediction.fixture.kickoff_at,
        home_team=prediction.fixture.home_team,
        away_team=prediction.fixture.away_team,
        home_win_probability=prediction.home_win_probability,
        draw_probability=prediction.draw_probability,
        away_win_probability=prediction.away_win_probability,
        model_policy=prediction.model_policy,
        history_through=prediction.history_through,
        history_age_days=prediction.history_age_days,
        forecasted_at=prediction.forecasted_at,
        model_home_win_probability=prediction.model_probabilities[0],
        model_draw_probability=prediction.model_probabilities[1],
        model_away_win_probability=prediction.model_probabilities[2],
        market_home_win_probability=(
            prediction.market_probabilities[0] if prediction.market_probabilities else None
        ),
        market_draw_probability=(
            prediction.market_probabilities[1] if prediction.market_probabilities else None
        ),
        market_away_win_probability=(
            prediction.market_probabilities[2] if prediction.market_probabilities else None
        ),
        context=prediction.context,
        components=prediction.components,
        betting=build_betting_forecast(
            prediction.model_probabilities,
            prediction.components.scoreline_home_goal_rate
            if prediction.components.scoreline_home_goal_rate is not None
            else prediction.components.home_goal_rate,
            prediction.components.scoreline_away_goal_rate
            if prediction.components.scoreline_away_goal_rate is not None
            else prediction.components.away_goal_rate,
        ),
    )


app = create_app()
