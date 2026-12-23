"""Parse an activity from intervals.icu."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Sequence

_LOGGER = logging.getLogger(__name__)
MIN_POWER_ZONE_BOUNDARIES_FOR_ZONE_4 = 3


@dataclass
class ParsedActivity:
    """Dataclass for parsed activities."""

    date: str
    duration_h: float
    training_stress: float | None
    avg_power: float | None
    type: str
    calories: int | float | None
    avg_hr: float | None
    max_hr: float | None
    distance_km: float | None
    elevation_gain: float | None
    hr_zone_times: list[int] | None
    power_zone_times: list[dict[str, int]] | None
    ftp: float | None = None
    activity_id: str | None = None
    paired_event_id: str | None = None
    power_zones: list[float] | None = None
    rpe: float | None = None
    athlete_comment: str | None = None
    intervals: list[dict[str, Any]] | None = None
    interval_detail_available: bool | None = None
    pace_zone_times: list[int] | None = None


def parse_activity(a: dict[str, Any]) -> ParsedActivity | None:
    """Parse an activity from intervals.icu.

    Returns:
        The activity data as dict.
    """
    date_value = a.get("start_date_local")
    duration = _number(a.get("moving_time"))
    training_stress = _number(a.get("icu_training_load"))
    activity_type = a.get("type")
    if not isinstance(date_value, str) or not isinstance(activity_type, str) or not activity_type.strip():
        _LOGGER.warning("Skipping incomplete activity record: missing or invalid analysis fields")
        return None
    if duration is None or duration <= 0:
        _LOGGER.warning("Skipping incomplete activity record: missing or invalid analysis fields")
        return None

    try:
        datetime.fromisoformat(date_value)
    except ValueError:
        _LOGGER.warning("Skipping malformed activity record: invalid start date")
        return None

    hr_zone_times = a.get("icu_hr_zone_times")
    if not _valid_number_list(hr_zone_times):
        hr_zone_times = None
    power_zone_times = a.get("icu_zone_times")
    if not _valid_power_zone_times(power_zone_times):
        power_zone_times = None
    power_zones = a.get("icu_power_zones")
    if not _valid_power_zones(power_zones):
        power_zones = None

    return ParsedActivity(
        date=date_value[:10],
        duration_h=duration / 3600,
        training_stress=training_stress if training_stress is not None and training_stress >= 0 else None,
        avg_power=_number(a.get("icu_average_watts")),
        type=activity_type,
        calories=_number(a.get("calories")),
        avg_hr=_number(a.get("average_heartrate")),
        max_hr=_number(a.get("max_heartrate")),
        distance_km=(distance / 1000 if (distance := _number(a.get("icu_distance"))) is not None else None),
        elevation_gain=_number(a.get("total_elevation_gain")),
        hr_zone_times=cast("list[int] | None", hr_zone_times),
        power_zone_times=cast("list[dict[str, int]] | None", power_zone_times),
        ftp=_number(a.get("icu_ftp")),
        activity_id=_activity_id(a.get("id")),
        paired_event_id=_paired_event_id(a.get("paired_event_id")),
        power_zones=cast("list[float] | None", power_zones),
        rpe=_number(a.get("icu_rpe")) or _number(a.get("rpe")),
        athlete_comment=_optional_text(a.get("athlete_comments")) or _optional_text(a.get("description")),
        intervals=_intervals(a.get("icu_intervals")),
        interval_detail_available=isinstance(a.get("icu_intervals"), list),
        pace_zone_times=cast(
            "list[int] | None",
            a.get("icu_pace_zone_times") if _valid_number_list(a.get("icu_pace_zone_times")) else None,
        ),
    )


def parse_activities(activities: Sequence[object]) -> list[ParsedActivity]:
    """Parse a list of activities from intervals.icu.

    Returns:
        The list of parsed activities.
    """
    parsed_activities = []
    for index, activity in enumerate(activities):
        if not isinstance(activity, dict):
            _LOGGER.warning("Skipping malformed activity record: index=%s expected=object", index)
            continue
        parsed_activities.append(parse_activity(activity))
    return [a for a in parsed_activities if a is not None]


def _activity_id(value: object) -> str | None:
    """Preserve a provider ID without inventing one.

    Returns:
        A nonblank source identifier, or None.
    """
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _optional_text(value: object) -> str | None:
    """Return trimmed source text when available."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _intervals(value: object) -> list[dict[str, Any]] | None:
    """Preserve provider interval summaries without interpreting them.

    Returns:
        Valid source interval dictionaries, or None when missing.
    """
    if not isinstance(value, list):
        return None
    return [dict(item) for item in value if isinstance(item, dict)]


def _paired_event_id(value: object) -> str | None:
    """Normalize an Intervals.icu event ID linked to an activity.

    Returns:
        A nonblank string identifier, or None for malformed values.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _number(value: object) -> int | float | None:
    """Keep a finite numeric metric and treat other optional values as absent.

    Returns:
        The finite number, or None for malformed values.
    """
    if isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(value):
        return None
    return value


def _valid_number_list(value: object) -> bool:
    return isinstance(value, list) and all((number := _number(item)) is not None and number >= 0 for item in value)


def _valid_power_zone_times(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, dict) and (secs := _number(item.get("secs"))) is not None and secs >= 0 for item in value
    )


def _valid_power_zones(value: object) -> bool:
    if not isinstance(value, list) or len(value) < MIN_POWER_ZONE_BOUNDARIES_FOR_ZONE_4:
        return False
    previous: float | None = None
    for item in value:
        zone = _number(item)
        if zone is None or zone <= 0 or (previous is not None and zone <= previous):
            return False
        previous = zone
    return True
