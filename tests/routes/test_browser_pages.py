"""Browser-level page loading tests for core web flows."""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple, cast
from urllib.parse import parse_qs

import pytest
import uvicorn
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app import db
from app import profile as profile_module
from app.config import LanguageModel, get_settings
from app.intervals.models import AnalysisResult
from app.main import app
from app.models.plan import TrainingPhase, TrainingPlan
from app.models.user import User
from app.routes import api as api_routes
from app.routes import settings as settings_routes
from app.routes import web as web_routes
from app.services import long_term_planner, plan_loader
from app.services.planner import orchestrator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Route

_FIXTURE_DIR = Path(__file__).resolve().parents[1] / "data" / "intervals"


class BrowserServer(NamedTuple):
    """Running browser-test server details."""

    base_url: str
    server: uvicorn.Server
    thread: threading.Thread


def _load_json_fixture(name: str) -> object:
    with (_FIXTURE_DIR / name).open(encoding="utf-8") as fixture_file:
        return json.load(fixture_file)


class FixtureIntervalsClient:
    """Intervals client backed by anonymized checked-in fixtures."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        """Load anonymized fixture payloads."""
        self._activities = cast("list[dict[str, object]]", _load_json_fixture("activities.json"))
        self._wellness = cast("list[dict[str, object]]", _load_json_fixture("wellness.json"))
        self._power_curves = cast("dict[str, object]", _load_json_fixture("power_curves.json"))

    def activities(self, *_args: object, **_kwargs: object) -> list[dict[str, object]]:
        """Return anonymized activity fixtures."""
        return self._activities

    def wellness(self, *_args: object, **_kwargs: object) -> list[dict[str, object]]:
        """Return anonymized wellness fixtures."""
        return self._wellness

    def power_curves(self, *_args: object, **_kwargs: object) -> dict[str, object]:
        """Return anonymized power-curve fixtures."""
        return self._power_curves


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clear_login_failures() -> None:
    profile = profile_module.get_profile()
    with Session(db.engine) as session:
        user = session.get(User, profile.id)
        assert user is not None
        user.login_failure_timestamps = []
        session.add(user)
        session.commit()


@pytest.fixture
def browser_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[BrowserServer]:
    """Run the real FastAPI app with isolated DB and fixture-backed external APIs.

    Yields:
        The running browser-test server details.

    Raises:
        RuntimeError: If the in-process Uvicorn server does not start.
    """
    database_url = f"sqlite:///{tmp_path / 'browser-flow.db'}"
    test_engine = create_engine(
        database_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(test_engine)

    settings = SimpleNamespace(
        INTERVALS_API_KEY="test_api_key",
        INTERVALS_ATHLETE_ID="test_athlete_id",
        OPENAI_API_KEY=None,
        GEMINI_API_KEY="test_gemini_api_key",
        CACHE_INTERVALS_HOURS=0,
        DASHBOARD_CACHE_MINUTES=0,
        ANALYSIS_DAYS=30,
        DASHBOARD_DAYS=42,
        LANGUAGE_MODEL="test-model",
        SYSTEM_PROMPT="system prompt",
        USER_PROMPT="user prompt",
    )

    for module in (
        db,
        profile_module,
        api_routes,
        settings_routes,
        web_routes,
        long_term_planner,
        plan_loader,
        orchestrator,
    ):
        monkeypatch.setattr(module, "engine", test_engine, raising=False)
    monkeypatch.setattr("app.services.dashboard_data.IntervalsClient", FixtureIntervalsClient)
    monkeypatch.setattr("app.routes.dashboard._today", lambda: date(2026, 4, 1))
    monkeypatch.setattr(web_routes, "_today", lambda: date(2026, 4, 1))
    app.dependency_overrides[get_settings] = lambda: settings
    app.state.settings = {"settings": settings, "models": ["test-model", LanguageModel.MANUAL]}
    _clear_login_failures()

    port = _free_port()
    monkeypatch.setattr(get_settings(), "APP_ORIGIN", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(get_settings(), "SESSION_COOKIE_SECURE", False)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        msg = "Browser test server did not start."
        raise RuntimeError(msg)

    try:
        yield BrowserServer(
            base_url=f"http://127.0.0.1:{port}",
            server=server,
            thread=thread,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        app.dependency_overrides.clear()
        _clear_login_failures()


def test_core_pages_load_through_browser_transitions(browser_server: BrowserServer) -> None:
    """Core pages should load in a browser across navigation and JS transitions."""
    # GIVEN a running app with isolated storage and fixture-backed external API responses.

    # WHEN a browser moves through planner, dashboard, and settings transitions.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route(
            "https://cdn.jsdelivr.net/**",
            lambda route: route.fulfill(status=200, body="", content_type="application/javascript"),
        )

        page.goto(f"{browser_server.base_url}/", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        expect(page.get_by_role("heading", name="Goal & planning horizon")).to_be_visible()
        _save_long_term_goal(page, browser_server.base_url)
        _load_dashboard_and_change_range(page, browser_server.base_url)
        _load_settings_and_save_preferences(page, browser_server.base_url)

        # THEN each page should reach its expected stable state without browser-level failures.
        browser.close()


def test_planning_week_selector_tracks_selected_week(browser_server: BrowserServer) -> None:
    """Selecting another week must change the URL and planning target."""
    # GIVEN an authenticated athlete with a long-term goal spanning several weeks.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        _save_long_term_goal(page, browser_server.base_url)
        expect(page.get_by_label("Planning week")).to_have_value("2026-03-30")

        # WHEN the athlete selects a later planning week.
        page.get_by_label("Planning week").select_option("2026-04-13")
        page.wait_for_url(f"{browser_server.base_url}/?week_start=2026-04-13")

        # THEN the chosen week remains selected and is used for generation.
        expect(page.get_by_label("Planning week")).to_have_value("2026-04-13")
        expect(page.locator('#generate-plan-form input[name="week_start"]')).to_have_value("2026-04-13")
        browser.close()


def test_manual_model_uses_prompt_workspace_for_generate_and_update(browser_server: BrowserServer) -> None:
    """Both Planner actions submit the selected manual mode without model streaming."""
    # GIVEN an authenticated athlete with an active training horizon.
    submitted: list[dict[str, list[str]]] = []

    def capture_manual(route: Route) -> None:
        """Capture POSTed controls without calling the LLM."""
        submitted.append(parse_qs(route.request.post_data or ""))
        route.fulfill(status=200, content_type="text/html", body="<html><body>Manual workspace</body></html>")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        _save_long_term_goal(page, browser_server.base_url)
        page.route("**/manual-plan/prepare", capture_manual)

        # WHEN Manual / External LLM is selected and Generate Plan is submitted.
        model = page.get_by_label("Large Language model")
        model.select_option("manual")
        expect(model.locator('option[value="manual"]')).to_have_text("Manual / External LLM")
        page.get_by_role("button", name="Generate Plan", exact=True).click()
        page.wait_for_url(f"{browser_server.base_url}/manual-plan/prepare")

        # THEN the native manual POST includes the selected week, model, and limits.
        assert submitted[0]["mode"] == ["generate"]
        assert submitted[0]["language_model"] == ["manual"]
        assert submitted[0]["week_start"] == ["2026-03-30"]
        assert submitted[0]["max_sessions"] == ["4"]

        # GIVEN an existing plan for the same week.
        with Session(db.engine) as session:
            phase = session.exec(select(TrainingPhase).where(TrainingPhase.status == "active")).one()
            session.add(
                TrainingPlan(
                    phase_id=phase.id,
                    week_start=date(2026, 3, 30),
                    raw_content="# Saved workout plan",
                    prompt_history=[{"role": "user", "content": "Initial training context"}],
                )
            )
            session.commit()
        page.goto(f"{browser_server.base_url}/", wait_until="domcontentloaded")

        # WHEN manual mode is chosen for Update Plan with feedback.
        page.get_by_label("Large Language model").select_option("manual")
        page.get_by_label("What would you like to change?").fill("Move the intervals to Thursday")
        page.get_by_role("button", name="Update Plan", exact=True).click()
        page.wait_for_url(f"{browser_server.base_url}/manual-plan/prepare")

        # THEN the exact revision feedback is carried through with the selected week.
        assert submitted[1]["mode"] == ["update"]
        assert submitted[1]["language_model"] == ["manual"]
        assert submitted[1]["feedback"] == ["Move the intervals to Thursday"]
        assert submitted[1]["week_start"] == ["2026-03-30"]
        browser.close()


def test_manual_json_file_populates_response_field(
    browser_server: BrowserServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A downloaded JSON file is loaded into the existing manual-import field."""
    # GIVEN an authenticated athlete using a manual plan for a future week.
    # The browser fixture mocks dashboard data, but manual prompt preparation
    # also loads Intervals.icu analysis and commitments.
    monkeypatch.setattr(
        orchestrator,
        "_get_analysis",
        lambda *_args, **_kwargs: AnalysisResult(),
    )
    monkeypatch.setattr(orchestrator, "load_week_commitments", lambda *_args, **_kwargs: "No upcoming events")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        _save_long_term_goal(page, browser_server.base_url)
        page.goto(f"{browser_server.base_url}/manual-plan?week_start=2026-04-13", wait_until="domcontentloaded")

        # WHEN a model-generated JSON file is selected.
        document = '{"plan_markdown":"# Weekly Plan","workouts":[]}'
        page.locator("#manual-json-file").set_input_files({
            "name": "intelliwatts-plan.json",
            "mimeType": "application/json",
            "buffer": document.encode(),
        })

        # THEN the contents are ready for the same existing manual validation.
        expect(page.locator("#manual-response")).to_have_value(document)
        expect(page.locator("#manual-file-status")).to_contain_text("intelliwatts-plan.json loaded")
        browser.close()


def test_failed_generation_displays_clickable_traceback(browser_server: BrowserServer) -> None:
    """Failed streamed generations reveal details only after clicking the message."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        _save_long_term_goal(page, browser_server.base_url)

        failure_message = "Plan generation failed. Your existing plan is still available; please try again."
        traceback_text = "Traceback (most recent call last):\nValueError: model timeout <b>not markup</b>"
        events = [
            {"kind": "stage", "message": "Waiting for the selected model"},
            {"kind": "error", "message": failure_message, "traceback": traceback_text},
        ]
        stream = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
        page.route(
            "**/generate/stream",
            lambda route: route.fulfill(
                status=200,
                content_type="text/event-stream",
                body=stream,
            ),
        )

        page.get_by_role("button", name="Generate Plan").click()
        details = page.locator("#planner-error-details")
        expect(details).to_be_visible()
        expect(page.locator("#planner-error-message")).to_have_text(failure_message)
        expect(page.locator("#planner-error-traceback")).not_to_be_visible()

        # Expanding the exact failure message reveals text, not injected HTML.
        page.locator("#planner-error-message").click()
        expect(page.locator("#planner-error-traceback")).to_be_visible()
        expect(page.locator("#planner-error-traceback")).to_contain_text("ValueError: model timeout")
        assert page.locator("#planner-error-traceback b").count() == 0
        expect(page.locator("#planner-plan-body")).to_be_visible()
        browser.close()


def _save_long_term_goal(page: Page, base_url: str) -> None:
    # GIVEN an authenticated user on the planner page.
    page.get_by_label("Primary goal:").fill("Peak for anonymized gran fondo")
    page.get_by_label("Target date:").fill("2026-09-20")

    # WHEN the user saves a long-term planning goal.
    page.get_by_role("button", name="Save Long-term Goal").click()

    # THEN the planner should reload with the long-term plan surface available.
    page.wait_for_url(f"{base_url}/")
    expect(page.locator("summary", has_text="Long-term plan")).to_be_visible()
    expect(page.get_by_text("Weekly Training Plan")).to_be_visible()


def _load_dashboard_and_change_range(page: Page, base_url: str) -> None:
    # GIVEN fixture-backed activity, wellness, and power-curve data.
    page.goto(f"{base_url}/dashboard", wait_until="domcontentloaded")
    expect(page.get_by_role("heading", name="Build your next strong season.")).to_be_visible()
    expect(page.get_by_text("Analysis window", exact=True)).to_be_visible()

    # WHEN the browser changes the dashboard analysis range slider.
    page.locator("#daysSlider").evaluate(
        """slider => {
            slider.value = "14";
            slider.dispatchEvent(new Event("input", { bubbles: true }));
            slider.dispatchEvent(new Event("change", { bubbles: true }));
        }"""
    )

    # THEN the dashboard should transition to the selected range URL and update its label.
    page.wait_for_url(f"{base_url}/dashboard?days=14")
    expect(page.locator("#daysValue")).to_have_text("14 days")

    # A full-year selection updates the same Dashboard without touching the Planner.
    expect(page.locator("#daysSlider")).to_have_attribute("max", "365")
    page.locator("#daysSlider").evaluate(
        """slider => {
            slider.value = "365";
            slider.dispatchEvent(new Event("input", { bubbles: true }));
            slider.dispatchEvent(new Event("change", { bubbles: true }));
        }"""
    )
    page.wait_for_url(f"{base_url}/dashboard?days=365")
    expect(page.locator("#daysValue")).to_have_text("365 days")


def _load_settings_and_save_preferences(page: Page, base_url: str) -> None:
    page.goto(f"{base_url}/settings", wait_until="domcontentloaded")
    expect(page.get_by_role("heading", name="Settings")).to_be_visible()
    page.get_by_label("Enable developer mode").check()
    page.get_by_role("button", name="Save Preferences").click()
    expect(page.get_by_text("LLM prompt")).to_be_visible()


def test_theme_preference_persists_across_pages(browser_server: BrowserServer) -> None:
    """The theme switch persists its explicit choice across navigation."""
    # GIVEN a light-system-preference browser session authenticated to the app.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(color_scheme="light")
        page = context.new_page()
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        expect(page.get_by_role("heading", name="Goal & planning horizon")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")

        # WHEN the athlete enables dark mode and navigates around the app.
        page.locator("#theme-toggle").click()
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator("#theme-toggle")).to_have_attribute("aria-pressed", "true")
        page.goto(f"{browser_server.base_url}/dashboard?days=42", wait_until="domcontentloaded")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        page.goto(f"{browser_server.base_url}/settings", wait_until="domcontentloaded")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        assert page.evaluate("localStorage.getItem('intelliwatts-theme')") == "dark"

        # THEN toggling back restores light mode and the accessible state.
        page.locator("#theme-toggle").click()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        expect(page.locator("#theme-toggle")).to_have_attribute("aria-pressed", "false")
        browser.close()


def test_recovery_charts_have_readable_height_at_desktop_and_mobile(browser_server: BrowserServer) -> None:
    """Recovery charts receive more space without changing Training Load height."""
    # Use CSS probes so missing external Chart.js does not turn frames into fallbacks.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route(
            "https://cdn.jsdelivr.net/**",
            lambda route: route.fulfill(status=200, body="", content_type="application/javascript"),
        )
        page.goto(f"{browser_server.base_url}/login", wait_until="domcontentloaded")
        page.get_by_label("Master password").fill(get_settings().APP_PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        page.goto(f"{browser_server.base_url}/dashboard", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Recovery signals")).to_be_visible()

        for width, minimum_height in ((1440, 195), (390, 210)):
            page.set_viewport_size({"width": width, "height": 900})
            measurements = page.evaluate(
                """() => {
                    const measure = (selector) => {
                        const container = document.querySelector(selector);
                        const probe = document.createElement('div');
                        probe.className = 'chart-frame';
                        container.append(probe);
                        const height = probe.getBoundingClientRect().height;
                        probe.remove();
                        return height;
                    };
                    return {
                        recovery: measure('.dashboard-recovery'),
                        trainingLoad: measure('.dashboard-load-chart')
                    };
                }"""
            )
            assert measurements["recovery"] >= minimum_height
            assert measurements["recovery"] > measurements["trainingLoad"]
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

        browser.close()
