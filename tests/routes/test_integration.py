"""Integration test for the athlete's journey."""

import asyncio
import json
import uuid
from contextlib import AsyncExitStack
from datetime import date, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, delete, select
from starlette.requests import Request

from app.config import LanguageModel, Settings
from app.db import engine
from app.intervals.parser.activity import ParsedActivity
from app.intervals.parser.power_curve import ParsedPowerCurve, PowerCurvePoint
from app.intervals.parser.wellness import ParsedWellness
from app.main import app
from app.models.plan import LongTermPlanArtifact, TrainingPhase, TrainingPlan, WorkoutDelivery
from app.models.user import User
from app.planning.llm import LLMResponse
from app.routes import api as api_routes
from app.routes import settings as settings_routes
from app.routes import web as web_routes
from app.routes.planner_errors import PlannerErrorRoute
from app.services.long_term_planner import generate_long_term_plan_artifact

pytestmark = pytest.mark.usefixtures("clear_db")

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


class WeeklyPlannerRouteContext(NamedTuple):
    """Container for isolated planner route test state."""

    app: FastAPI
    engine: Engine
    route_user: User
    settings: Settings
    user_id: uuid.UUID


class SelectedWeekRouteContext(NamedTuple):
    """Container for a planner route context seeded with two weekly plans."""

    planner: WeeklyPlannerRouteContext
    current_week_start: date
    selected_week_start: date


@pytest.fixture
def clear_db() -> None:
    """Clears the database before each test."""
    with Session(engine) as session:
        session.exec(delete(LongTermPlanArtifact))
        session.exec(delete(WorkoutDelivery))
        session.exec(delete(TrainingPlan))
        session.exec(delete(TrainingPhase))
        session.exec(delete(User))
        session.commit()


def build_request(app_obj: FastAPI, *, method: str, path: str, body: bytes = b"", query_string: bytes = b"") -> Request:
    """Build a Starlette request for direct handler tests.

    Returns:
        A request object that can be passed to route handlers directly.
    """
    headers = []
    if body:
        headers = [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
        ]

    async def receive() -> dict[str, object]:
        await asyncio.sleep(0)
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string,
        "headers": headers,
        "app": app_obj,
    }
    return Request(scope, receive)


def _build_weekly_planner_route_context() -> WeeklyPlannerRouteContext:
    """Build isolated route-test state for the planner workflow.

    Returns:
        The isolated app, engine, authenticated route user, and settings.
    """
    test_app = FastAPI()
    test_app.include_router(web_routes.router)
    test_app.state.settings = {"settings": SimpleNamespace(LANGUAGE_MODEL="test-model"), "models": ["test-model"]}
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(test_engine)

    with Session(test_engine) as session:
        user = User()
        session.add(user)
        session.commit()
        session.refresh(user)
        user_id = user.id

    settings = MagicMock(spec=Settings)
    settings.INTERVALS_API_KEY = "test_api_key"
    settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    settings.CACHE_INTERVALS_HOURS = 0
    settings.DASHBOARD_CACHE_MINUTES = 0
    settings.ANALYSIS_DAYS = 120
    settings.LANGUAGE_MODEL = "test-model"
    settings.SYSTEM_PROMPT = "system default"
    settings.USER_PROMPT = "user default"
    route_user = User(id=user_id)
    return WeeklyPlannerRouteContext(
        app=test_app,
        engine=test_engine,
        route_user=route_user,
        settings=settings,
        user_id=user_id,
    )


def _configure_isolated_planner_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    test_engine: Engine,
    generate_plan_mock: MagicMock,
) -> None:
    """Point planner dependencies at the isolated engine and mocked services."""
    monkeypatch.setattr("app.routes.web.engine", test_engine)
    monkeypatch.setattr("app.services.plan_loader.engine", test_engine)
    monkeypatch.setattr("app.services.planner.orchestrator.engine", test_engine)
    monkeypatch.setattr("app.services.long_term_planner.engine", test_engine)
    monkeypatch.setattr("app.services.planner.orchestrator.IntervalsClient", MagicMock())
    generate_plan_mock.return_value = LLMResponse(
        plan="## Weekly Plan\n\n- Monday: Easy Run",
        prompt=[{"role": "user", "content": "test"}],
    )
    mock_analysis = MagicMock()
    mock_analysis.provider_results = {}
    mock_analysis.daily_records = []
    monkeypatch.setattr(
        "app.services.planner.orchestrator._get_analysis",
        lambda *_args, **_kwargs: mock_analysis,
    )


def _seed_long_term_phase(
    test_engine: Engine,
    *,
    user_id: uuid.UUID,
    primary_goal: str,
    start_date: date,
    target_date: date,
) -> None:
    """Persist an active phase and current long-term artifact for a route test."""
    with Session(test_engine) as session:
        phase = TrainingPhase(
            user_id=user_id,
            primary_goal=primary_goal,
            start_date=start_date,
            end_date=target_date,
            target_date=target_date,
            status="active",
        )
        session.add(phase)
        session.commit()
        generate_long_term_plan_artifact(session, phase=phase)
        session.commit()


@pytest.fixture
def selected_week_route_context(monkeypatch: pytest.MonkeyPatch) -> SelectedWeekRouteContext:
    """Provide an isolated route context with current and future weekly plans.

    Returns:
        The seeded planner route context and relevant week dates.
    """
    context = _build_weekly_planner_route_context()
    current_week_start = date(2026, 5, 11)
    selected_week_start = date(2026, 5, 18)
    monkeypatch.setattr("app.routes.web.engine", context.engine)
    monkeypatch.setattr("app.services.plan_loader.engine", context.engine)
    monkeypatch.setattr("app.routes.web._today", lambda: date(2026, 5, 12))

    with Session(context.engine) as session:
        phase = TrainingPhase(
            user_id=context.user_id,
            primary_goal="Peak for alpine gran fondo",
            start_date=date(2026, 5, 4),
            end_date=date(2026, 6, 1),
            target_date=date(2026, 6, 1),
            status="active",
        )
        session.add(phase)
        session.commit()
        generate_long_term_plan_artifact(session, phase=phase)
        session.add(
            TrainingPlan(
                phase_id=phase.id,
                week_start=current_week_start,
                raw_content="# Current Week Plan",
                prompt_history=[],
            )
        )
        session.add(
            TrainingPlan(
                phase_id=phase.id,
                week_start=selected_week_start,
                raw_content="# Selected Week Plan",
                prompt_history=[{"role": "user", "content": "selected"}],
            )
        )
        session.commit()

    return SelectedWeekRouteContext(
        planner=context,
        current_week_start=current_week_start,
        selected_week_start=selected_week_start,
    )


@pytest.fixture
def mock_activities() -> list[ParsedActivity]:
    """Provides mocked activities.

    Returns:
        A list of mocked activities.
    """
    return [
        ParsedActivity(
            date="2026-04-01",
            duration_h=0.5,
            training_stress=50.0,
            avg_power=100.0,
            type="Run",
            calories=400,
            avg_hr=120.0,
            max_hr=150.0,
            distance_km=5.0,
            elevation_gain=100.0,
            hr_zone_times=[0, 100, 200, 300, 0, 0, 0],
            power_zone_times=[{"secs": 100}],
            ftp=250,
        )
    ]


@pytest.fixture
def mock_wellness() -> list[ParsedWellness]:
    """Provides mocked wellness data.

    Returns:
        A list of mocked wellness data.
    """
    return [ParsedWellness(date="2026-04-01", hrv=60.0, resting_hr=50)]


@pytest.fixture
def mock_power_curves() -> list[ParsedPowerCurve]:
    """Provides mocked power curves.

    Returns:
        A list of mocked power curves.
    """
    return [
        ParsedPowerCurve(
            id="test",
            points=[PowerCurvePoint(secs=60, watts=300)],
        )
    ]


@pytest.fixture
def mock_llm_response() -> LLMResponse:
    """Provides mocked LLM response.

    Returns:
        A mocked LLM response.
    """
    return LLMResponse(
        plan="## Weekly Plan\n\n- Monday: Easy Run",
        prompt=[{"role": "user", "content": "test"}],
    )


@patch("app.services.dashboard_data.IntervalsClient")
@patch("app.services.dashboard_data.parse_activities")
@patch("app.services.dashboard_data.parse_wellness_list")
@patch("app.services.dashboard_data.compute_analysis")
def test_dashboard_flow(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
    mock_compute: MagicMock,
    mock_parse_w: MagicMock,
    mock_parse_a: MagicMock,
    mock_client_class: MagicMock,  # ruff: ignore[unused-function-parameter]
    mock_activities: list[ParsedActivity],
    mock_wellness: list[ParsedWellness],
) -> None:
    """Tests the Dashboard rendering with mocks.

    Args:
        mock_compute: Mock for compute_analysis.
        mock_parse_w: Mock for parse_wellness_list.
        mock_parse_a: Mock for parse_activities.
        mock_client_class: Mock for IntervalsClient class.
        mock_activities: Mocked activities.
        mock_wellness: Mocked wellness data.
    """
    # GIVEN an authenticated user
    user = User(id=uuid.uuid4())

    mock_parse_a.return_value = mock_activities
    mock_parse_w.return_value = mock_wellness

    # Setup mock analysis object with both dict and attribute access for the template
    mock_analysis = MagicMock()
    widgets = [
        {
            "name": "activity",
            "title": "Recent Training",
            "value": "100 TSS",
            "trend": "1.0 hours",
            "trend_positive": True,
        },
        {
            "name": "wellness",
            "title": "Wellness Trends",
            "custom_template": "widgets/wellness_chart.html",
            "display_group": "main",
            "data": {
                "dates": ["2026-04-01"],
                "hrv": [60.0],
                "hrv_7d": [60.0],
                "resting_hr": [50.0],
                "resting_hr_7d": [50.0],
                "avg_hrv": 60.0,
                "avg_resting_hr": 50.0,
                "hrv_trend": "stable",
            },
        },
        {
            "name": "pmc",
            "title": "Performance Management",
            "custom_template": "widgets/pmc_chart.html",
            "display_group": "main",
            "data": {
                "dates": ["2026-04-01"],
                "ctl": [42.0],
                "atl": [50.0],
                "tsb": [-8.0],
            },
        },
        {
            "name": "intensity",
            "title": "Intensity Distribution",
            "value": "85.7%",
            "trend": "Polarized",
            "trend_positive": True,
            "custom_template": "widgets/intensity_chart.html",
            "data": {
                "hr_zones": [25.0, 60.0, 5.0, 10.0, 0.0, 0.0, 0.0],
                "power_zones": [],
                "power_ss": 0.0,
                "style": "Highly Polarized",
                "polarized_score": 85.0,
            },
        },
        {
            "name": "power_curve",
            "title": "Critical Power Heatmap",
            "custom_template": "widgets/power_curve_chart.html",
            "data": {
                "recent_90d": [{"secs": 1, "watts": 1000}],
                "season": [{"secs": 1, "watts": 1100}],
                "all_time": [{"secs": 1, "watts": 1200}],
                "peak_20m": 250,
            },
        },
        {
            "name": "weekly_volume",
            "title": "Weekly Volume",
            "custom_template": "widgets/weekly_volume_chart.html",
            "data": {
                "weeks": ["2026-03-30", "2026-04-06"],
                "duration_by_type": {"Ride": [2.0, 3.0]},
                "tss_by_type": {"Ride": [100.0, 150.0]},
            },
        },
        {
            "name": "activity_history",
            "title": "Recent Activity History",
            "custom_template": "widgets/activity_history.html",
            "data": {
                "activities": [
                    {
                        "date": "2026-04-01",
                        "type": "Run",
                        "duration_h": 0.5,
                        "training_stress": 50.0,
                        "distance_km": 5.0,
                        "avg_power": 100.0,
                        "avg_hr": 120.0,
                        "max_hr": 150.0,
                        "elevation_gain": 100.0,
                        "ftp": 250.0,
                    }
                ]
            },
        },
    ]
    mock_analysis.widgets = widgets
    mock_analysis.to_dict.return_value = {
        "provider_results": {},
        "widgets": widgets,
    }
    mock_compute.return_value = mock_analysis

    # WHEN visiting the dashboard
    settings = MagicMock(spec=Settings)
    settings.INTERVALS_API_KEY = "test_api_key"
    settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    settings.CACHE_INTERVALS_HOURS = 0
    settings.DASHBOARD_CACHE_MINUTES = 0
    settings.ANALYSIS_DAYS = 120
    settings.DASHBOARD_DAYS = 42
    resp = web_routes.dashboard(build_request(app, method="GET", path="/dashboard"), user, settings)

    # THEN it should render successfully and contain widget info
    assert resp.status_code == 200
    body_text = bytes(resp.body).decode()
    assert "Your training rhythm" in body_text
    assert "Training load" in body_text
    assert "Recovery signals" in body_text
    assert "Supporting detail" in body_text
    assert "More charts and comparisons" not in body_text
    assert "control-toggle-group" in body_text
    assert "Open plan" in body_text
    assert 'class="next-session-day"' in body_text
    assert "Start with a fresh plan." in body_text
    assert "Recent Training" in body_text
    assert "Heart rate variability" in body_text
    assert "Training intensity" in body_text
    assert body_text.index("Your training rhythm") < body_text.index("Training load")
    assert body_text.index("Training load") < body_text.index("Recovery signals")
    assert body_text.index("Recovery signals") < body_text.index("Supporting detail")
    assert "100 TSS" in body_text
    assert "Highly Polarized" in body_text
    assert "Power curve" in body_text
    assert "Weekly volume" in body_text
    assert "Recent Activity History" in body_text
    assert "Weekly Plan" not in body_text


@pytest.mark.parametrize(
    ("requested_days", "expected_display_days", "expected_fetch_days"),
    [(7, 7, 120), (21, 21, 120), (90, 90, 120), (180, 180, 180), (365, 365, 365), (500, 365, 365), (-5, 7, 120)],
)
@patch("app.services.dashboard_data.IntervalsClient")
@patch("app.services.dashboard_data.parse_activities")
@patch("app.services.dashboard_data.parse_wellness_list")
@patch("app.services.dashboard_data.compute_analysis")
def test_dashboard_flow_passes_days_filter(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
    mock_compute: MagicMock,
    mock_parse_w: MagicMock,
    mock_parse_a: MagicMock,
    mock_client_class: MagicMock,
    mock_activities: list[ParsedActivity],
    mock_wellness: list[ParsedWellness],
    requested_days: int,
    expected_display_days: int,
    expected_fetch_days: int,
) -> None:
    """The requested Dashboard window sets an on-demand Intervals.icu lookback."""
    # GIVEN an authenticated user and mocked Intervals.icu analysis inputs.
    user = User(id=uuid.uuid4())
    mock_parse_a.return_value = mock_activities
    mock_parse_w.return_value = mock_wellness
    mock_analysis = MagicMock()
    mock_analysis.widgets = []
    mock_analysis.to_dict.return_value = {"provider_results": {}, "widgets": []}
    mock_compute.return_value = mock_analysis

    settings = MagicMock(spec=Settings)
    settings.INTERVALS_API_KEY = "test_api_key"
    settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    settings.CACHE_INTERVALS_HOURS = 0
    settings.DASHBOARD_CACHE_MINUTES = 0
    settings.ANALYSIS_DAYS = 120
    settings.DASHBOARD_DAYS = 42

    # WHEN the athlete requests any window, including an entire year.
    resp = web_routes.dashboard(
        build_request(app, method="GET", path="/dashboard"), user, settings, days=requested_days
    )

    # THEN only the necessary history is requested, and selections are bounded.
    assert resp.status_code == 200
    mock_client_class.return_value.activities.assert_called_once_with(days=expected_fetch_days)
    mock_client_class.return_value.wellness.assert_called_once_with(days=expected_fetch_days)
    mock_compute.assert_called_once()
    assert mock_compute.call_args.kwargs["display_days"] == expected_display_days
    assert f'value="{expected_display_days}"' in bytes(resp.body).decode()
    assert 'max="365"' in bytes(resp.body).decode()


@pytest.mark.parametrize(
    "cache_case",
    [
        (0, "dashboard_intervals_cache", timedelta(minutes=15)),
        (2, "intervals_cache", timedelta(hours=2)),
    ],
)
@patch("app.services.dashboard_data.CachedSession")
@patch("app.services.dashboard_data.IntervalsClient")
@patch("app.services.dashboard_data.compute_analysis")
def test_dashboard_uses_short_lived_interval_cache(
    mock_compute: MagicMock,
    mock_client_class: MagicMock,
    mock_cached_session: MagicMock,
    cache_case: tuple[int, str, timedelta],
) -> None:
    """The Dashboard caches repeated GETs and respects the existing global cache."""
    # GIVEN a configured dashboard cache and a mocked remote client.
    global_cache_hours, cache_name, duration = cache_case
    user = User(id=uuid.uuid4())
    settings = MagicMock(spec=Settings)
    settings.INTERVALS_API_KEY = "test_api_key"
    settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    settings.CACHE_INTERVALS_HOURS = global_cache_hours
    settings.DASHBOARD_CACHE_MINUTES = 15
    settings.ANALYSIS_DAYS = 120
    settings.DASHBOARD_DAYS = 42
    mock_analysis = MagicMock()
    mock_analysis.widgets = []
    mock_analysis.to_dict.return_value = {"provider_results": {}, "widgets": []}
    mock_compute.return_value = mock_analysis

    # WHEN the Dashboard requests its usual short view.
    response = web_routes.dashboard(build_request(app, method="GET", path="/dashboard"), user, settings)

    # THEN it uses a reusable per-URL cache instead of fetching an entire year.
    assert response.status_code == 200
    mock_cached_session.assert_called_once_with(cache_name, backend="sqlite", expire_after=duration)
    assert mock_client_class.call_args.kwargs["session"] is mock_cached_session.return_value
    mock_client_class.return_value.activities.assert_called_once_with(days=120)
    mock_client_class.return_value.wellness.assert_called_once_with(days=120)


@pytest.mark.asyncio
async def test_long_term_goal_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests the long-term goal flow through the planner handler."""
    # GIVEN an authenticated user and a stable planner start date
    test_app = FastAPI()
    test_app.include_router(web_routes.router)
    test_app.state.settings = {"settings": SimpleNamespace(LANGUAGE_MODEL="test-model"), "models": ["test-model"]}
    user = User(id=uuid.uuid4())
    with Session(engine) as session:
        session.add(user)
        session.commit()
        session.refresh(user)
    monkeypatch.setattr("app.routes.web._today", lambda: date(2026, 5, 15))

    class FakeRequest:
        def __init__(self, app: FastAPI) -> None:
            self.app = app

        async def form(self) -> dict[str, str]:  # ruff: ignore[unused-self]
            return {"primary_goal": "Peak for gravel race", "target_date": "2026-09-20"}

    # WHEN saving a long-term goal through the planner form
    resp = await web_routes.long_term_plan(cast("Request", FakeRequest(test_app)), user)

    # THEN the handler should redirect and persist the saved values
    assert resp.status_code == 303

    with Session(engine) as session:
        phase = session.exec(
            select(TrainingPhase).where(TrainingPhase.user_id == user.id, TrainingPhase.status == "active")
        ).one()

    assert phase.primary_goal == "Peak for gravel race"
    assert phase.target_date.isoformat() == "2026-09-20"
    assert phase.status == "active"


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_weekly_generation_uses_saved_long_term_goal(
    mock_generate_plan: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The weekly planner route should inject the saved long-term goal into the LLM prompt."""
    # GIVEN an authenticated user with a saved long-term goal and isolated planner state
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Peak for gravel race",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch,
        test_engine=context.engine,
        generate_plan_mock=mock_generate_plan,
    )

    # WHEN generating the weekly plan through the real web route
    resp = await web_routes.generate(
        build_request(
            context.app,
            method="POST",
            path="/generate",
            body=b"max_hours=10&max_sessions=5&week_start=2026-06-01",
        ),
        context.route_user,
        context.settings,
    )

    # THEN the generated LLM prompt should include the saved long-term goal and weekly brief
    assert resp.status_code == 200
    prompt_body = mock_generate_plan.call_args.kwargs["messages"][1]["content"]
    assert "Weekly Brief:" in prompt_body
    assert "Goal: Peak for gravel race" in prompt_body
    assert "Current Block:" in prompt_body
    assert "Week Of: 2026-06-01" in prompt_body


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_weekly_generation_rejects_invalid_selected_week(
    mock_generate_plan: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The weekly planner route should reject a malformed selected planning week."""
    # GIVEN an authenticated user with a saved long-term goal and isolated planner state
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Peak for gravel race",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch,
        test_engine=context.engine,
        generate_plan_mock=mock_generate_plan,
    )

    # WHEN generating the weekly plan with an invalid week value
    resp = await web_routes.generate(
        build_request(
            context.app,
            method="POST",
            path="/generate",
            body=b"max_hours=10&max_sessions=5&week_start=bad-date",
        ),
        context.route_user,
        context.settings,
    )

    # THEN the page should render a validation error without calling the LLM
    body_text = bytes(resp.body).decode()
    assert resp.status_code == 200
    assert "Selected planning week must be part of the active long-term plan." in body_text
    mock_generate_plan.assert_not_called()


@pytest.mark.asyncio
async def test_planner_exception_handler_renders_dedicated_page() -> None:
    """Unexpected planner failures should show their plain error message."""
    # GIVEN a planner route wrapper and a downstream handler that crashes
    test_app = FastAPI()
    test_app.state.settings = {"settings": SimpleNamespace(LANGUAGE_MODEL="test-model"), "models": ["test-model"]}
    test_app.state.render_planner_error_response = web_routes.render_planner_error_response

    async def explode(_request: Request) -> None:
        """Crash to exercise the planner error route wrapper.

        Raises:
            RuntimeError: Always, to simulate an unexpected planner failure.
        """
        await asyncio.sleep(0)
        message = "boom"
        raise RuntimeError(message)

    route = PlannerErrorRoute(path="/generate", endpoint=explode, methods=["POST"], name="explode")

    # WHEN the crashing route is handled by the planner wrapper
    request = build_request(test_app, method="POST", path="/generate")
    async with AsyncExitStack() as astack:
        request.scope["fastapi_inner_astack"] = astack
        request.scope["fastapi_function_astack"] = astack
        request.scope["fastapi_middleware_astack"] = astack
        resp = await route.get_route_handler()(request)

    # THEN the dedicated planner error page should show the plain error
    assert resp.status_code == 500
    body_text = bytes(resp.body).decode()
    assert "Planning error" in body_text
    assert "RuntimeError: boom" in body_text
    assert "Traceback" not in body_text


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_long_term_weekly_workflow_keeps_macro_artifact_stable(
    mock_generate_plan: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creating a goal, generating a week, and updating it should not mutate macro state."""
    # GIVEN an isolated planner stack and authenticated route user
    context = _build_weekly_planner_route_context()
    user_id = context.user_id
    _configure_isolated_planner_dependencies(
        monkeypatch,
        test_engine=context.engine,
        generate_plan_mock=mock_generate_plan,
    )
    monkeypatch.setattr("app.routes.web._today", lambda: date(2026, 5, 16))
    mock_generate_plan.side_effect = [
        LLMResponse(
            plan="## Weekly Plan\n\n- Tuesday: Threshold work",
            prompt=[{"role": "user", "content": "weekly"}],
        ),
        LLMResponse(
            plan="## Weekly Plan\n\n- Tuesday: Easier endurance work",
            prompt=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "weekly"},
                {"role": "user", "content": "Make Tuesday easier"},
                {"role": "assistant", "content": "updated"},
            ],
        ),
    ]

    # WHEN creating a long-term goal through the planner route
    goal_response = await web_routes.long_term_plan(
        build_request(
            context.app,
            method="POST",
            path="/long-term-plan",
            body=b"primary_goal=Peak+for+gravel+race&target_date=2026-09-20",
        ),
        context.route_user,
    )

    # THEN the goal save should redirect and create a single current artifact
    assert goal_response.status_code == 303
    with Session(context.engine) as session:
        phase = session.exec(select(TrainingPhase).where(TrainingPhase.user_id == user_id)).one()
        artifacts = session.exec(select(LongTermPlanArtifact).where(LongTermPlanArtifact.phase_id == phase.id)).all()
    assert len(artifacts) == 1
    artifact_id = artifacts[0].id

    # WHEN generating a weekly plan and then updating it tactically
    generate_response = await web_routes.generate(
        build_request(context.app, method="POST", path="/generate", body=b"max_hours=10&max_sessions=5"),
        context.route_user,
        context.settings,
    )
    update_response = await web_routes.update(
        build_request(
            context.app,
            method="POST",
            path="/update",
            body=b"feedback=Make+Tuesday+easier&week_start=2026-05-11",
        ),
        context.route_user,
        context.settings,
    )

    # THEN both weekly routes should succeed and preserve the macro artifact
    assert generate_response.status_code == 200
    assert update_response.status_code == 200
    with Session(context.engine) as session:
        phase = session.exec(select(TrainingPhase).where(TrainingPhase.user_id == user_id)).one()
        artifacts = session.exec(select(LongTermPlanArtifact).where(LongTermPlanArtifact.phase_id == phase.id)).all()
        plans = session.exec(select(TrainingPlan).where(TrainingPlan.phase_id == phase.id)).all()

    assert len(artifacts) == 1
    assert artifacts[0].id == artifact_id
    assert len(plans) == 1


@pytest.mark.asyncio
@patch("app.routes.api.generate_long_term_plan_for_user")
async def test_long_term_plan_api_flow(mock_generate_long_term: MagicMock) -> None:
    """Tests long-term plan creation and regeneration via API."""
    # GIVEN a mocked long-term planner service
    mock_generate_long_term.side_effect = [
        {"artifact_id": "artifact-1", "summary": "# Long-term plan\n\nFirst version"},
        {"artifact_id": "artifact-2", "summary": "# Long-term plan\n\nSecond version"},
    ]

    user = User(id=uuid.uuid4())

    # WHEN creating and then regenerating a long-term plan via the API handlers
    create_resp = await api_routes.create_long_term_plan_api(user)
    regenerate_resp = await api_routes.regenerate_long_term_plan_api(user)

    # THEN each handler should return the corresponding artifact payload
    assert create_resp["artifact_id"] == "artifact-1"
    assert "First version" in create_resp["summary"]
    assert regenerate_resp["artifact_id"] == "artifact-2"
    assert "Second version" in regenerate_resp["summary"]


@pytest.mark.asyncio
async def test_long_term_plan_api_creates_default_phase_for_fresh_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """The long-term API should create a default phase instead of failing for a fresh user."""
    # GIVEN a fresh authenticated user without an active phase
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(test_engine)

    with Session(test_engine) as session:
        user = User()
        session.add(user)
        session.commit()
        session.refresh(user)

    monkeypatch.setattr("app.services.long_term_planner.engine", test_engine)
    monkeypatch.setattr("app.services.planner.orchestrator.engine", test_engine)

    # WHEN the long-term API is called directly
    response = await api_routes.create_long_term_plan_api(user)

    # THEN it should create a default active phase and return an artifact payload
    assert "artifact_id" in response
    with Session(test_engine) as session:
        phase = session.exec(select(TrainingPhase).where(TrainingPhase.user_id == user.id)).one()

    assert phase.status == "active"
    assert phase.primary_goal == "Build FTP (Default)"


def test_home_page_renders_current_long_term_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """The home page should show the current long-term summary for the authenticated user."""
    # GIVEN an authenticated user with a current long-term summary to render
    test_app = FastAPI()
    test_app.include_router(web_routes.router)
    test_app.state.settings = {"settings": SimpleNamespace(LANGUAGE_MODEL="test-model"), "models": ["test-model"]}

    user = User(id=uuid.uuid4())

    monkeypatch.setattr("app.routes.web.engine", engine)
    monkeypatch.setattr("app.routes.web._get_active_phase", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.routes.web.load_user_plan",
        lambda _user, **_kwargs: SimpleNamespace(
            plan_html=None,
            long_term_summary_html="<h1>Long-term plan</h1><p>Current macro focus.</p>",
            prompt=None,
            delivery_status=None,
            delivery_last_error=None,
            week_start=None,
        ),
    )

    # WHEN the home page is rendered
    resp = web_routes.home(build_request(test_app, method="GET", path="/"), user)

    # THEN the current long-term summary should be present in the response body
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "Long-term plan" in body
    assert "Current macro focus." in body
    assert body.index("Goal & planning horizon") < body.index("Current plan status")
    assert "No weekly plan yet" in body
    assert "Generate a plan to see the week here." in body
    assert "Large Language model" in body
    assert "Include Readiness & Recovery (Wellness) Data" in body
    assert "control-button" in body
    assert 'href="/static/tailwind-light.css"' in body


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_manual_llm_prompt_and_import_preserve_selected_week(
    mock_generate_plan: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual preparation and import bypass the model API, but stage a normal plan."""
    # GIVEN a saved macro plan and isolated athlete data.
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Peak for gravel race",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch, test_engine=context.engine, generate_plan_mock=mock_generate_plan
    )
    monkeypatch.setattr("app.routes.web._today", lambda: date(2026, 5, 16))
    query = b"week_start=2026-06-01&max_hours=6&max_sessions=2&available_days_present=1&available_days=Tuesday"

    # WHEN generating the manual prompt (without requesting a model response).
    preview = await web_routes.manual_plan_page(
        build_request(context.app, method="GET", path="/manual-plan", query_string=query),
        context.route_user,
        context.settings,
    )
    prompt_html = bytes(preview.body).decode()
    # THEN the coach's full prompt is shown for the requested week with custom limits.
    assert preview.status_code == 200
    assert "system default" in prompt_html
    assert "Week Of: 2026-06-01" in prompt_html
    assert "Max Cycling Hours: 6" in prompt_html
    assert "Available cycling days: Tuesday" in prompt_html
    assert "REQUIRED JSON RESPONSE SCHEMA" in prompt_html
    mock_generate_plan.assert_not_called()

    pasted = {
        "plan_markdown": "# Manually imported plan",
        "workouts": [
            {
                "day": "Tuesday",
                "workout_name": "Endurance",
                "description": "Easy ride",
                "segments": [{"title": "Main", "repeats": 1, "steps": [{"duration_m": 30, "power_pct": "65-75"}]}],
            }
        ],
    }
    submitted = urlencode({
        "week_start": "2026-06-01",
        "max_hours": "6",
        "max_sessions": "2",
        "available_days_present": "1",
        "available_days": "Tuesday",
        "response_text": json.dumps(pasted),
    }).encode()
    # WHEN pasting valid structured JSON for the same selected week.
    response = await web_routes.import_manual_plan(
        build_request(context.app, method="POST", path="/manual-plan", body=submitted),
        context.route_user,
        context.settings,
    )
    # THEN it is persisted, staged for review and returned to that exact week.
    assert response.status_code == 303
    assert response.headers["location"] == "/?week_start=2026-06-01"
    mock_generate_plan.assert_not_called()
    with Session(context.engine) as session:
        plan = session.exec(select(TrainingPlan).where(TrainingPlan.week_start == date(2026, 6, 1))).one()
        deliveries = session.exec(select(WorkoutDelivery).where(WorkoutDelivery.training_plan_id == plan.id)).all()
        persisted_user = session.get(User, context.user_id)
    assert plan.raw_content == "# Manually imported plan"
    assert plan.workout_data[0]["day"] == "Tuesday"
    assert plan.prompt_history[0]["role"] == "system"
    assert len(deliveries) == 1
    assert persisted_user is not None
    assert persisted_user.available_cycling_days == ["Tuesday"]
    assert persisted_user.weekly_hours == 6
    assert persisted_user.weekly_sessions == 2

    # WHEN a later paste is malformed, the previously saved plan is not overwritten.
    bad_submission = urlencode({
        "week_start": "2026-06-01",
        "response_text": "not-json",
        "max_hours": "6",
        "max_sessions": "2",
        "available_days_present": "1",
        "available_days": "Tuesday",
    }).encode()
    invalid = await web_routes.import_manual_plan(
        build_request(context.app, method="POST", path="/manual-plan", body=bad_submission),
        context.route_user,
        context.settings,
    )
    # THEN the response stays visible for correction and no LLM call is made.
    assert invalid.status_code == 400
    assert "Cannot import this response" in bytes(invalid.body).decode()
    assert "not-json" in bytes(invalid.body).decode()
    with Session(context.engine) as session:
        saved = session.exec(select(TrainingPlan).where(TrainingPlan.week_start == date(2026, 6, 1))).one()
    assert saved.raw_content == "# Manually imported plan"
    mock_generate_plan.assert_not_called()


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_manual_llm_revision_uses_history_and_feedback(
    mock_generate_plan: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual Update Plan reuses prior context and saves only validated JSON."""
    # GIVEN a saved week with prompt history and feedback that must survive the handoff.
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Peak for gravel race",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch, test_engine=context.engine, generate_plan_mock=mock_generate_plan
    )
    monkeypatch.setattr("app.routes.web._today", lambda: date(2026, 5, 16))
    monkeypatch.setattr(
        "app.services.planner.orchestrator._fresh_revision_context",
        AsyncMock(return_value="Recent training and recovery context"),
    )
    with Session(context.engine) as session:
        phase = session.exec(select(TrainingPhase).where(TrainingPhase.user_id == context.user_id)).one()
        plan = TrainingPlan(
            phase_id=phase.id,
            week_start=date(2026, 6, 1),
            raw_content="# Original week",
            prompt_history=[
                {"role": "system", "content": "Coach system context"},
                {"role": "user", "content": "Original planning summary"},
            ],
        )
        session.add(plan)
        session.commit()
        original_id = plan.id

    request_data = urlencode({
        "mode": "update",
        "language_model": "manual",
        "week_start": "2026-06-01",
        "feedback": "Reduce the intensity on Thursday",
        "max_hours": "5",
        "max_sessions": "2",
        "available_days_present": "1",
        "available_days": "Thursday",
    }).encode()

    # WHEN the Update action prepares a copyable revision prompt.
    preview = await web_routes.prepare_manual_plan(
        build_request(context.app, method="POST", path="/manual-plan/prepare", body=request_data),
        context.route_user,
        context.settings,
    )
    # THEN it contains prior assistant response, feedback and updated availability.
    assert preview.status_code == 200
    preview_html = bytes(preview.body).decode()
    assert "ASSISTANT RESPONSE" in preview_html
    assert "# Original week" in preview_html
    assert "Reduce the intensity on Thursday" in preview_html
    assert "Recent training and recovery context" in preview_html
    assert "at most 2 cycling sessions and 5.0 cycling hours" in preview_html
    mock_generate_plan.assert_not_called()

    # WHEN the athlete imports a JSON revision.
    result_data = urlencode({
        "mode": "update",
        "language_model": "manual",
        "week_start": "2026-06-01",
        "feedback": "Reduce the intensity on Thursday",
        "max_hours": "5",
        "max_sessions": "2",
        "available_days_present": "1",
        "available_days": "Thursday",
        "response_text": json.dumps({"plan_markdown": "# Revised week", "workouts": []}),
    }).encode()
    saved = await web_routes.import_manual_plan(
        build_request(context.app, method="POST", path="/manual-plan", body=result_data),
        context.route_user,
        context.settings,
    )

    # THEN the same week's plan, stage and selected manual mode are persisted.
    assert saved.status_code == 303
    assert saved.headers["location"] == "/?week_start=2026-06-01"
    with Session(context.engine) as session:
        revised = session.exec(select(TrainingPlan).where(TrainingPlan.week_start == date(2026, 6, 1))).one()
        deliveries = session.exec(select(WorkoutDelivery).where(WorkoutDelivery.training_plan_id == revised.id)).all()
        athlete = session.get(User, context.user_id)
    assert revised.id == original_id
    assert revised.raw_content == "# Revised week"
    assert any(item["role"] == "assistant" and "# Original week" in item["content"] for item in revised.prompt_history)
    assert "Reduce the intensity on Thursday" in revised.prompt_history[-1]["content"]
    assert len(deliveries) == 1
    assert athlete is not None
    assert athlete.preferred_language_model == LanguageModel.MANUAL.value
    assert athlete.available_cycling_days == ["Thursday"]
    mock_generate_plan.assert_not_called()


def test_home_page_renders_selected_week_plan(selected_week_route_context: SelectedWeekRouteContext) -> None:
    """The home page should show an existing plan for the selected planning week."""
    # GIVEN an authenticated user with two persisted weekly plans
    context = selected_week_route_context.planner

    # WHEN loading the home page with a selected planning week
    resp = web_routes.home(
        build_request(
            context.app,
            method="GET",
            path="/",
            query_string=f"week_start={selected_week_route_context.selected_week_start.isoformat()}".encode(),
        ),
        context.route_user,
    )

    # THEN the selected week's plan should be rendered and selected
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "Selected Week Plan" in body
    assert "Current Week Plan" not in body
    assert (
        body.index("Goal & planning horizon") < body.index("Current plan status") < body.index("Weekly training plan")
    )
    assert body.index("Current plan status") < body.index("Planning week") < body.index("Generate Plan")
    assert body.index("Generate Plan") < body.index("Publish Workout") < body.index("Update Plan")
    assert "Large Language model" in body
    assert "Include Readiness & Recovery (Wellness) Data" in body
    assert "control-button" in body
    assert "control-button-warning" in body
    assert "control-select" in body
    assert '<select id="week_start" name="week_start"' in body
    assert 'name="week_start_view"' not in body
    assert '<input type="hidden" name="week_start" value="2026-05-18">' in body
    assert 'value="2026-05-18" selected' in body
    assert "Week 3 of 4 - 2026-05-18" in body


def test_home_page_shows_publishing_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """The home page should visually mark the workout publish flow as in progress."""
    # GIVEN an authenticated user with a plan currently publishing
    test_app = FastAPI()
    test_app.include_router(web_routes.router)
    test_app.state.settings = {"settings": SimpleNamespace(LANGUAGE_MODEL="test-model"), "models": ["test-model"]}

    user = User(id=uuid.uuid4())

    monkeypatch.setattr("app.routes.web.engine", engine)
    monkeypatch.setattr("app.routes.web._get_active_phase", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.routes.web.load_user_plan",
        lambda _user, **_kwargs: SimpleNamespace(
            plan_html="<h1>Weekly Plan</h1>",
            long_term_summary_html=None,
            prompt=None,
            delivery_status="publishing",
            delivery_last_error=None,
            week_start=None,
        ),
    )

    # WHEN the home page is rendered while publishing is in progress
    resp = web_routes.home(build_request(test_app, method="GET", path="/"), user)

    # THEN the publish action should be clearly marked as in progress
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "Publishing..." in body
    assert "control-button-warning" in body
    assert "control-disabled" in body


def test_home_page_rejects_out_of_plan_selected_week(
    selected_week_route_context: SelectedWeekRouteContext,
) -> None:
    """The home page should not render a plan for a week outside the long-term plan."""
    # GIVEN an authenticated user with a selected week outside the active long-term plan
    context = selected_week_route_context.planner

    # WHEN loading the home page with an invalid selected planning week
    resp = web_routes.home(
        build_request(
            context.app,
            method="GET",
            path="/",
            query_string=b"week_start=2026-06-08",
        ),
        context.route_user,
    )

    # THEN it should show the validation error instead of a saved weekly plan
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "Validation error" in body
    assert "Selected planning week must be part of the active long-term plan." in body
    assert "Selected Week Plan" not in body
    assert "Current Week Plan" not in body


def test_settings_preferences_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests the settings preferences storage flow."""
    # GIVEN an authenticated user in an isolated database
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr("app.routes.settings.engine", test_engine)

    user = User(id=uuid.uuid4())
    with Session(test_engine) as session:
        session.add(user)
        session.commit()
        user_id = user.id

    route_user = User(id=user_id)

    # WHEN storing user settings
    resp = settings_routes.store(
        settings_routes.StoreSettingsRequest(
            developer_mode_enabled=True,
        ),
        route_user,
    )

    # THEN it should be successful and persist the preferences
    assert resp == {"stored": True}
    with Session(test_engine) as session:
        stored_user = session.exec(select(User).where(User.id == user_id)).one()
    assert stored_user.developer_mode_enabled is True


def test_settings_developer_prompt_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests the developer prompt storage flow."""
    # GIVEN an authenticated developer user and isolated app settings
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr("app.routes.settings.engine", test_engine)

    user = User(
        id=uuid.uuid4(),
        developer_mode_enabled=True,
    )
    with Session(test_engine) as session:
        session.add(user)
        session.commit()
        user_id = user.id

    route_user = User(id=user_id)

    # WHEN storing the developer prompt through the settings endpoint
    resp = settings_routes.store(
        settings_routes.StoreSettingsRequest(
            form_type="developer_prompt",
            system_prompt="custom system",
            user_prompt="custom user",
        ),
        route_user,
    )

    # THEN it should persist profile-specific prompt overrides without changing app defaults
    assert resp == {"stored": True}
    with Session(test_engine) as session:
        stored_user = session.exec(select(User).where(User.id == user_id)).one()
    assert stored_user.developer_mode_enabled is True
    assert stored_user.system_prompt_override == "custom system"
    assert stored_user.user_prompt_override == "custom user"


def test_settings_page_renders_preferences(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings page should render the profile's preferences."""
    # GIVEN a profile with stored settings
    test_app = FastAPI()
    test_app.include_router(web_routes.router)
    test_app.state.settings = {
        "settings": SimpleNamespace(
            SYSTEM_PROMPT="system default", USER_PROMPT="user default", LANGUAGE_MODEL="test-model"
        ),
        "models": ["test-model"],
    }
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr("app.routes.web.engine", test_engine)

    user = User(
        id=uuid.uuid4(),
        developer_mode_enabled=True,
    )
    with Session(test_engine) as session:
        session.add(user)
        session.commit()
        user_id = user.id

    route_user = User(
        id=user_id,
        developer_mode_enabled=True,
    )

    # WHEN the settings page is rendered
    resp = web_routes.settings(build_request(test_app, method="GET", path="/settings"), route_user)

    # THEN the page should expose the profile settings
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "Settings" in body
    assert "Enable developer mode" in body
    assert "LLM prompts" in body
    assert "system default" in body
    assert "user default" in body


@pytest.mark.asyncio
async def test_publish_redirects_to_selected_week(
    selected_week_route_context: SelectedWeekRouteContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful Intervals publish retains the week the athlete was viewing."""
    context = selected_week_route_context.planner
    publish_mock = MagicMock()
    monkeypatch.setattr(web_routes, "publish_workout_delivery", publish_mock)
    monkeypatch.setattr(web_routes, "IntervalsClient", MagicMock())

    response = await web_routes.publish_workout(
        build_request(
            context.app,
            method="POST",
            path="/publish-workout",
            body=b"week_start=2026-05-18",
        ),
        context.route_user,
        context.settings,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/?week_start=2026-05-18&publish=success"
    publish_mock.assert_called_once()


@pytest.mark.asyncio
async def test_planner_stream_reports_backend_milestones_without_llm() -> None:
    """In-place generation sends actual backend events, not timer-based copy."""
    context = _build_weekly_planner_route_context()
    request = build_request(context.app, method="POST", path="/update/stream", body=b"feedback=Reduce+load")

    async def fake_action(request: Request, _user: User, _settings: Settings) -> HTMLResponse:
        request.state.planner_progress("Checking the current training week")
        await asyncio.sleep(0)
        request.state.planner_progress("Saving the plan")
        return HTMLResponse("<main id='planner-plan-body'>Saved</main>")

    response = web_routes._stream_planner_action(
        request,
        context.route_user,
        context.settings,
        fake_action,
    )
    chunks = [chunk async for chunk in response.body_iterator]
    messages = [
        json.loads((chunk if isinstance(chunk, str) else bytes(chunk).decode("utf-8")).removeprefix("data: ").strip())
        for chunk in chunks
    ]

    assert response.media_type == "text/event-stream"
    assert [message["kind"] for message in messages] == ["stage", "stage", "complete"]
    assert [message["message"] for message in messages[:2]] == [
        "Checking the current training week",
        "Saving the plan",
    ]
    assert "planner-plan-body" in messages[2]["html"]


@pytest.mark.asyncio
async def test_planner_stream_failure_returns_sanitized_traceback() -> None:
    """A failed model call exposes useful frames but never configured API credentials."""
    context = _build_weekly_planner_route_context()
    context.settings.INTERVALS_API_KEY = "sensitive-api-secret-98765"
    context.settings.GROQ_API_KEY = "groq-very-private-123"
    request = build_request(context.app, method="POST", path="/generate/stream")

    async def failing_action(request: Request, _user: User, _settings: Settings) -> HTMLResponse:
        request.state.planner_progress("Waiting for the selected model")
        await asyncio.sleep(0)
        message = (
            "Model failed: api_key=sensitive-api-secret-98765 Bearer hidden-access-token-abc Groq groq-very-private-123"
        )
        raise RuntimeError(message)

    response = web_routes._stream_planner_action(request, context.route_user, context.settings, failing_action)
    events = [
        json.loads((chunk if isinstance(chunk, str) else bytes(chunk).decode()).removeprefix("data: ").strip())
        async for chunk in response.body_iterator
    ]

    assert [event["kind"] for event in events] == ["stage", "error"]
    assert events[1]["message"] == ("Plan generation failed. Your existing plan is still available; please try again.")
    traceback_text = events[1]["traceback"]
    assert "Traceback (most recent call last)" in traceback_text
    assert "failing_action" in traceback_text
    assert "RuntimeError: Model failed" in traceback_text
    assert "[REDACTED]" in traceback_text
    assert "sensitive-api-secret-98765" not in traceback_text
    assert "groq-very-private-123" not in traceback_text
    assert "hidden-access-token-abc" not in traceback_text


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_planner_saves_model_and_weekday_preferences(
    mock_generate_plan: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A generated week's model and cycling availability survive another request."""
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Improve FTP",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch,
        test_engine=context.engine,
        generate_plan_mock=mock_generate_plan,
    )

    def apply_model(update: dict[str, object]) -> Settings:
        context.settings.LANGUAGE_MODEL = LanguageModel(str(update["LANGUAGE_MODEL"]))
        return context.settings

    monkeypatch.setattr(context.settings, "model_copy", MagicMock(side_effect=apply_model))
    response = await web_routes.generate(
        build_request(
            context.app,
            method="POST",
            path="/generate",
            body=(
                b"max_hours=6&max_sessions=2&week_start=2026-06-01"
                b"&language_model=openai%2Fgpt-oss-120b"
                b"&available_days_present=1&available_days=Tuesday&available_days=Saturday"
            ),
        ),
        context.route_user,
        context.settings,
    )
    assert response.status_code == 200
    with Session(context.engine) as session:
        persisted = session.get(User, context.user_id)
        assert persisted is not None
        assert persisted.preferred_language_model == LanguageModel.GROQ_GPT_OSS_120B.value
        assert persisted.available_cycling_days == ["Tuesday", "Saturday"]
        assert persisted.weekly_sessions == 2
        assert persisted.weekly_hours == 6

        prompt = mock_generate_plan.call_args.kwargs["messages"][1]["content"]
        assert "Available cycling days: Tuesday, Saturday" in prompt
        assert "Max Cycling Sessions: 2" in prompt

        # Reopening the Planner preserves the choice in the model dropdown.
        context.app.state.settings["models"] = LanguageModel
        home = web_routes.home(build_request(context.app, method="GET", path="/"), persisted)
        html = bytes(home.body).decode()
        assert 'value="openai/gpt-oss-120b" selected' in html
        assert 'value="Tuesday" form="generate-plan-form" checked' in html
        assert 'value="Monday" form="generate-plan-form" checked' not in html


@pytest.mark.asyncio
@patch("app.services.planner.orchestrator.generate_plan")
async def test_planner_rejects_no_selected_cycling_days_without_calling_model(
    mock_generate_plan: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing every weekday reports a form error without generating."""
    context = _build_weekly_planner_route_context()
    _seed_long_term_phase(
        context.engine,
        user_id=context.user_id,
        primary_goal="Improve FTP",
        start_date=date(2026, 5, 16),
        target_date=date(2026, 9, 20),
    )
    _configure_isolated_planner_dependencies(
        monkeypatch,
        test_engine=context.engine,
        generate_plan_mock=mock_generate_plan,
    )
    response = await web_routes.generate(
        build_request(
            context.app,
            method="POST",
            path="/generate",
            body=b"max_hours=6&max_sessions=2&week_start=2026-06-01&available_days_present=1",
        ),
        context.route_user,
        context.settings,
    )
    assert response.status_code == 200
    assert "Select at least one valid cycling day" in bytes(response.body).decode()
    mock_generate_plan.assert_not_called()
