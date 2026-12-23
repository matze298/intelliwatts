"""Analysis loading helpers for weekly planning."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import requests

from app.intervals.analysis import compute_analysis
from app.intervals.models import AnalysisFetchWindow
from app.intervals.parser.activity import parse_activities
from app.intervals.parser.wellness import parse_wellness_list

if TYPE_CHECKING:
    from app.intervals.client import IntervalsClient
    from app.intervals.models import AnalysisResult
    from app.intervals.parser.activity import ParsedActivity


def get_analysis(
    client: IntervalsClient,
    analysis_days: int,
    minimum_lookback_days: int = 42,
) -> AnalysisResult:
    """Perform the full sports science analysis for the athlete.

    Args:
        client: The Intervals client used to fetch raw athlete data.
        analysis_days: The requested analysis lookback window.
        minimum_lookback_days: The minimum data window to enforce for wellness analysis.

    Returns:
        The computed analysis bundle for the athlete.
    """
    # Use max required days (e.g. 120d for PMC, 30d for FTP trajectory, 42d for wellness)
    lookback_days = max(analysis_days, minimum_lookback_days)
    requested_through = datetime.now(UTC).date()
    requested_from = requested_through - timedelta(days=lookback_days)
    raw_activities = client.activities(days=lookback_days, as_of=requested_through)
    raw_wellness = client.wellness(days=lookback_days, as_of=requested_through)

    return compute_analysis(
        parse_activities(raw_activities),
        wellness_data=parse_wellness_list(raw_wellness),
        client=client,
        fetch_window=AnalysisFetchWindow(
            requested_from=requested_from,
            requested_through=requested_through,
            activities_returned=len(raw_activities),
            wellness_returned=len(raw_wellness),
        ),
    )


@dataclass(frozen=True)
class TrainingHistory:
    """Historical activity summaries and the date range requested."""

    activities: list[ParsedActivity]
    requested_from: date
    requested_through: date
    incomplete_ranges: tuple[tuple[date, date, str], ...] = ()


def load_history(client: IntervalsClient, *, as_of: date) -> TrainingHistory:
    """Load available activity summaries across the supported history window.

    Returns:
        Parsed activities and the inclusive range requested from Intervals.icu.

    """
    requested_from = date(1970, 1, 1)
    days = (as_of - requested_from).days
    try:
        raw_activities = client.activities(days=days, as_of=as_of)
    except requests.RequestException as exc:
        return TrainingHistory(
            activities=[],
            requested_from=requested_from,
            requested_through=as_of,
            incomplete_ranges=((requested_from, as_of, str(exc)[:160] or "provider request failed"),),
        )
    return TrainingHistory(
        activities=parse_activities(raw_activities),
        requested_from=requested_from,
        requested_through=as_of,
    )
