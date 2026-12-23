"""Tests for planner analysis loading helpers."""

from datetime import date
from unittest.mock import MagicMock, patch

import requests

from app.intervals.models import AnalysisFetchWindow
from app.services.planner.analysis import get_analysis, load_history


@patch("app.services.planner.analysis.compute_analysis")
@patch("app.services.planner.analysis.parse_activities")
@patch("app.services.planner.analysis.parse_wellness_list")
def test_get_analysis_calls_interval_parsers(
    mock_parse_wellness_list: MagicMock,
    mock_parse_activities: MagicMock,
    mock_compute_analysis: MagicMock,
) -> None:
    """The analysis wrapper should load and forward all interval data."""
    # GIVEN: An intervals client and mocked parser / analysis functions.
    client = MagicMock()
    raw_activities = [{"id": "activity-1"}]
    raw_wellness = [{"id": "wellness-1"}]
    client.activities.return_value = raw_activities
    client.wellness.return_value = raw_wellness
    parsed_activities = ["parsed activities"]
    parsed_wellness = ["parsed wellness"]
    mock_parse_activities.return_value = parsed_activities
    mock_parse_wellness_list.return_value = parsed_wellness
    analysis_result = MagicMock()
    mock_compute_analysis.return_value = analysis_result

    # WHEN: Loading analysis with a shorter requested window.
    result = get_analysis(client, 30)

    # THEN: The wrapper should enforce the minimum lookback and delegate parsing.
    assert result is analysis_result
    window = mock_compute_analysis.call_args.kwargs["fetch_window"]
    assert isinstance(window, AnalysisFetchWindow)
    assert (window.requested_through - window.requested_from).days == 42
    assert window.activities_returned == 1
    assert window.wellness_returned == 1
    client.activities.assert_called_once_with(days=42, as_of=window.requested_through)
    client.wellness.assert_called_once_with(days=42, as_of=window.requested_through)
    mock_parse_activities.assert_called_once_with(raw_activities)
    mock_parse_wellness_list.assert_called_once_with(raw_wellness)
    mock_compute_analysis.assert_called_once_with(
        parsed_activities,
        wellness_data=parsed_wellness,
        client=client,
        fetch_window=window,
    )


@patch("app.services.planner.analysis.compute_analysis")
@patch("app.services.planner.analysis.parse_activities")
@patch("app.services.planner.analysis.parse_wellness_list")
def test_get_analysis_honors_custom_minimum_lookback(
    mock_parse_wellness_list: MagicMock,
    mock_parse_activities: MagicMock,
    mock_compute_analysis: MagicMock,
) -> None:
    """The analysis wrapper should allow a larger configurable minimum lookback."""
    # GIVEN: An intervals client and a custom lookback floor.
    client = MagicMock()
    raw_activities = [{"id": "activity-1"}]
    raw_wellness = [{"id": "wellness-1"}]
    client.activities.return_value = raw_activities
    client.wellness.return_value = raw_wellness
    mock_parse_activities.return_value = ["parsed activities"]
    mock_parse_wellness_list.return_value = ["parsed wellness"]
    analysis_result = MagicMock()
    mock_compute_analysis.return_value = analysis_result

    # WHEN: Loading analysis with a custom minimum lookback larger than the request.
    result = get_analysis(client, 30, minimum_lookback_days=60)

    # THEN: The custom lookback should be used for both interval fetches.
    assert result is analysis_result
    window = mock_compute_analysis.call_args.kwargs["fetch_window"]
    assert (window.requested_through - window.requested_from).days == 60
    client.activities.assert_called_once_with(days=60, as_of=window.requested_through)
    client.wellness.assert_called_once_with(days=60, as_of=window.requested_through)


def test_load_history_preserves_activities_across_empty_years() -> None:
    """Historical activity loading keeps records on either side of an empty year."""
    # GIVEN: Valid activity summaries in 2023 and 2025, with no 2024 activities.
    client = MagicMock()
    client.activities.return_value = [
        {"id": "old", "start_date_local": "2023-06-01T10:00:00", "moving_time": 3600, "type": "Ride"},
        {"id": "new", "start_date_local": "2025-06-01T10:00:00", "moving_time": 3600, "type": "Ride"},
    ]

    # WHEN: Loading the available history through 2025.
    history = load_history(client, as_of=date(2025, 12, 31))

    # THEN: Both years remain represented and coverage records the request.
    assert [activity.date[:4] for activity in history.activities] == ["2023", "2025"]
    assert history.requested_from == date(1970, 1, 1)
    assert history.requested_through == date(2025, 12, 31)


def test_load_history_marks_failed_provider_range_incomplete() -> None:
    """A failed wide history request is represented as unavailable coverage."""
    client = MagicMock()
    client.activities.side_effect = requests.Timeout("history timed out")

    history = load_history(client, as_of=date(2025, 12, 31))

    assert history.activities == []
    assert history.incomplete_ranges == ((date(1970, 1, 1), date(2025, 12, 31), "history timed out"),)
