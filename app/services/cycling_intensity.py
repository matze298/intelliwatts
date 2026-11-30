"""Bounded, cycling-only intensity evidence from aligned daily activity observations.

Zone indices are source-defined; no physiological boundaries or hard-session
classification is inferred without the athlete's zone definitions.
"""

from __future__ import annotations

from datetime import date
from math import isfinite
from typing import TYPE_CHECKING

from app.intervals.models import CYCLING_TYPES

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

SHORT_WINDOW_DAYS = 7
LONG_WINDOW_DAYS = 28
HARD_RIDE_ZONE_4_SECONDS = 10 * 60
MIN_POWER_ZONE_BOUNDARIES_FOR_ZONE_4 = 3
FIRST_ZONE_4_INDEX = 3


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(value) or value < 0:
        return None
    return float(value)


def _zone_seconds(value: object, *, power: bool) -> list[float] | None:
    if not isinstance(value, list) or not value:
        return None
    seconds: list[float] = []
    for zone in value:
        raw = zone.get("secs") if isinstance(zone, dict) and power else zone
        number = _number(raw)
        if number is None:
            return None
        seconds.append(number)
    return seconds if sum(seconds) > 0 else None


def _configured_power_zones(value: object) -> bool:
    if not isinstance(value, list) or len(value) < MIN_POWER_ZONE_BOUNDARIES_FOR_ZONE_4:
        return False
    previous: float | None = None
    for item in value:
        boundary = _number(item)
        if boundary is None or boundary <= 0 or (previous is not None and boundary <= previous):
            return False
        previous = boundary
    return True


def _distribution(samples: list[list[float]]) -> str:
    if not samples:
        return "unavailable"
    size = max(map(len, samples))
    totals = [sum(row[index] if index < len(row) else 0 for row in samples) for index in range(size)]
    total = sum(totals)
    if total <= 0:
        return "unavailable"
    return ", ".join(f"Z{index + 1} {100 * seconds / total:.0f}%" for index, seconds in enumerate(totals))


def _observation_age(record: Mapping[str, object], *, as_of: date) -> int | None:
    raw_date = record.get("date")
    if not isinstance(raw_date, str):
        return None
    try:
        observed = date.fromisoformat(raw_date)
    except ValueError:
        return None
    age = (as_of - observed).days
    return age if 0 <= age < LONG_WINDOW_DAYS else None


def _activity_observations(
    record: Mapping[str, object],
) -> list[tuple[float, list[float] | None, list[float] | None, bool]]:
    types = record.get("types")
    durations = record.get("activity_durations")
    power_zones = record.get("power_zone_times")
    hr_zones = record.get("hr_zone_times")
    configured_zones = record.get("activity_power_zones")
    if configured_zones is None:
        configured_zones = record.get("power_zones")
    if not isinstance(types, list) or not isinstance(durations, list) or len(types) != len(durations):
        return []

    observations = []
    for index, kind in enumerate(types):
        if not isinstance(kind, str) or kind.casefold() not in CYCLING_TYPES:
            continue
        duration = _number(durations[index])
        if duration is None:
            continue
        power = (
            _zone_seconds(power_zones[index], power=True)
            if isinstance(power_zones, list) and len(power_zones) == len(types)
            else None
        )
        hr = (
            _zone_seconds(hr_zones[index], power=False)
            if isinstance(hr_zones, list) and len(hr_zones) == len(types)
            else None
        )
        has_zone_definition = (
            isinstance(configured_zones, list)
            and len(configured_zones) == len(types)
            and _configured_power_zones(configured_zones[index])
        )
        observations.append((duration, power, hr, has_zone_definition))
    return observations


def cycling_intensity_evidence(daily_records: Sequence[Mapping[str, object]], *, as_of: date) -> str:
    """Summarize cycling zone distributions and recording coverage.

    Activity-level lists must be index-aligned with `types`. Unaligned or
    malformed observations are excluded rather than attributed to another sport.

    Returns:
        A concise text summary for the coaching prompt.
    """
    windows: dict[int, list[tuple[float, list[float] | None, list[float] | None, bool]]] = {
        SHORT_WINDOW_DAYS: [],
        LONG_WINDOW_DAYS: [],
    }
    for record in daily_records:
        age = _observation_age(record, as_of=as_of)
        if age is None:
            continue
        observations = _activity_observations(record)
        windows[LONG_WINDOW_DAYS].extend(observations)
        if age < SHORT_WINDOW_DAYS:
            windows[SHORT_WINDOW_DAYS].extend(observations)

    lines = [
        (
            "Cycling intensity evidence (recorded sessions only; source zone indices, boundaries unverified against "
            "the athlete profile; per-activity power zone config is source-reported):"
        )
    ]
    for days in (SHORT_WINDOW_DAYS, LONG_WINDOW_DAYS):
        samples = windows[days]
        power_samples = [zones for _, zones, _, _ in samples if zones is not None]
        hr_samples = [zones for _, _, zones, _ in samples if zones is not None]
        longest = max((duration for duration, _, _, _ in samples), default=0.0)
        definition_count = sum(has_definition for _, _, _, has_definition in samples)
        hard_eligible = [
            zones
            for _, zones, _, has_definition in samples
            if has_definition and zones is not None and len(zones) > FIRST_ZONE_4_INDEX
        ]
        hard_rides = sum(sum(zones[FIRST_ZONE_4_INDEX:]) >= HARD_RIDE_ZONE_4_SECONDS for zones in hard_eligible)
        lines.append(
            f"- {days}d: {len(samples)} rides; longest recorded ride {longest:.1f}h; "
            f"power zones {len(power_samples)}/{len(samples)} rides: {_distribution(power_samples)}; "
            f"HR zones {len(hr_samples)}/{len(samples)} rides: {_distribution(hr_samples)}; "
            f"configured power zones {definition_count}/{len(samples)} rides; "
            f"hard rides {hard_rides}/{len(hard_eligible)} eligible rides "
            f"(at least 10 min in configured Z4+)."
        )
    lines.append(
        "Zone percentages describe only rides with zone recordings, not all cycling time. "
        "Hard-ride counts use only rides with configured power zones and aligned power-zone recordings; "
        "rides without them are unclassified, so do not infer hard-session frequency for those rides. "
        "These counts are not physiological thresholds or validated "
        "maximal-effort claims; absent rides/recordings are unknown."
    )
    return "\n".join(lines)
