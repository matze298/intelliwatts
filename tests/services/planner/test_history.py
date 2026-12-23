"""Tests for deterministic historical context selection."""

from datetime import date

from app.intervals.parser.activity import ParsedActivity
from app.services.planner.analysis import TrainingHistory
from app.services.planner.history import ContextDepth, render_history, render_session, select_sessions


def _activity(day: str, activity_id: str, sport: str = "Ride", distance: float = 0.0) -> ParsedActivity:
    return ParsedActivity(
        day, 1.0, None, None, sport, None, None, None, distance, None, None, None, activity_id=activity_id
    )


def test_depth_limits_recent_sessions_and_keeps_annual_history() -> None:
    """Compact detail is bounded while older annual totals remain available."""
    # GIVEN: Activity history spanning the compact detail cutoff and earlier years.
    history = TrainingHistory(
        activities=[
            _activity("2026-12-22", "recent"),
            _activity("2026-12-01", "older"),
            _activity("2024-01-03", "historic"),
        ],
        requested_from=date(2024, 1, 1),
        requested_through=date(2026, 12, 22),
    )

    # WHEN: Selecting compact detail and rendering the report.
    selected = select_sessions(history, ContextDepth.COMPACT)
    report = render_history(history, as_of=date(2026, 12, 22), depth=ContextDepth.COMPACT)

    # THEN: Compact chooses recent sessions while lifetime annual totals remain visible.
    assert [activity.activity_id for activity in selected] == ["recent"]
    assert "2024 Ride" in report
    assert "2024 Ride" in report


def test_report_preserves_unknown_load_and_multisport_distance() -> None:
    """The report retains distance and labels unavailable load explicitly."""
    # GIVEN: A run with known distance and unavailable training load.
    history = TrainingHistory([_activity("2026-12-20", "run", "Run", 5.0)], date(2026, 1, 1), date(2026, 12, 22))

    # WHEN: Rendering standard history.
    report = render_history(history, as_of=date(2026, 12, 22), depth=ContextDepth.STANDARD)

    # THEN: Missing load remains unavailable and distance is factual.
    assert "5.0 km" in report
    assert "unavailable" in report
    assert "0 TSS" not in report


def test_render_session_keeps_prescription_and_actual_interval_facts() -> None:
    """The coach receives paired prescription and recorded facts without a score."""
    activity = _activity("2026-12-20", "ride")
    activity.intervals = [{"moving_time": 372, "average_watts": 231, "average_heartrate": 171, "average_cadence": 79}]
    activity.power_zone_times = [{"secs": 60}, {"secs": 120}]
    activity.hr_zone_times = [30, 90]
    activity.pace_zone_times = [60, 120]
    activity.rpe = 9
    activity.athlete_comment = "Heavy legs"

    report = render_session(activity, prescription="4 x 8 min @ 100% FTP")

    assert "Prescription: 4 x 8 min @ 100% FTP" in report
    assert "duration 372 s" in report
    assert "power 231 W" in report
    assert "HR 171 bpm" in report
    assert "cadence 79 rpm" in report
    assert "power zones Z1 1m, Z2 2m" in report
    assert "HR zones Z1 0m, Z2 2m" in report
    assert "pace zones Z1 1m, Z2 2m" in report
    assert "Athlete RPE: 9" in report
    assert "Heavy legs" in report
    assert "adherence" not in report.lower()


def test_history_totals_deduplicate_ids_and_keep_unknown_load() -> None:
    """Duplicate provider rows do not inflate totals and absent load stays unknown."""
    ride = _activity("2026-12-20", "ride", "Ride", 20.0)
    run = _activity("2026-12-20", "run", "Run", 5.0)
    history = TrainingHistory([ride, ride, run], date(2026, 1, 1), date(2026, 12, 22))

    report = render_history(history, as_of=date(2026, 12, 22), depth=ContextDepth.STANDARD)

    assert "2026 Ride: 1 activities, 1.0 h, 20.0 km" in report
    assert "2026 Run: 1 activities, 1.0 h, 5.0 km" in report
    assert "load unavailable" in report
