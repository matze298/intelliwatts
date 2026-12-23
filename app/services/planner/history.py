"""Compact factual summaries for historical multisport activity."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

import requests

from app.intervals.parser.activity import parse_activity

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.intervals.client import IntervalsClient
    from app.intervals.parser.activity import ParsedActivity
    from app.services.planner.analysis import TrainingHistory


class ContextDepth(StrEnum):
    """User-selected amount of detailed history included in planning context."""

    COMPACT = "compact"
    STANDARD = "standard"
    EXTENDED = "extended"


_PROFILE = {
    ContextDepth.COMPACT: (14, 5, 12, 12),
    ContextDepth.STANDARD: (28, 15, 26, 36),
    ContextDepth.EXTENDED: (42, 30, 52, None),
}


def select_sessions(history: TrainingHistory, depth: ContextDepth) -> list[ParsedActivity]:
    """Select recent activity details for the chosen context depth.

    Returns:
        Recent activities, newest first.
    """
    days, session_limit, _, _ = _PROFILE[depth]
    cutoff = history.requested_through - timedelta(days=days - 1)
    activities = [
        activity
        for activity in _deduplicate(history.activities)
        if cutoff <= date.fromisoformat(activity.date) <= history.requested_through
    ]
    activities.sort(
        key=lambda activity: (
            activity.activity_id is not None or bool(activity.intervals),
            activity.date,
            activity.activity_id or "",
        ),
        reverse=True,
    )
    return activities[:session_limit]


def render_history(
    history: TrainingHistory,
    *,
    as_of: date,
    depth: ContextDepth,
    prescriptions: Mapping[str, str] | None = None,
) -> str:
    """Render factual annual, weekly, monthly and session summaries.

    Returns:
        A report containing available activity aggregates.
    """
    _, _, week_count, month_count = _PROFILE[depth]
    activities = _deduplicate(history.activities)
    request_range = f"Provider request: {history.requested_from} through {history.requested_through}."
    if not activities:
        sections = [
            f"TRAINING HISTORY ({depth.value}; through {as_of.isoformat()})",
            request_range,
            "No activity records were returned; inactivity is unknown.",
        ]
        if history.incomplete_ranges:
            sections.append(
                "Incomplete provider ranges: "
                + "; ".join(f"{start} to {end}: {reason}" for start, end, reason in history.incomplete_ranges)
            )
        return "\n\n".join(sections)
    sections = [
        f"TRAINING HISTORY ({depth.value}; through {as_of.isoformat()})",
        f"{request_range} Earlier coverage and unreturned activities are unknown.",
        _annual_summary(activities, as_of),
        _weekly_summary(activities, as_of, week_count),
        "[P1] Recent individual sessions:\n"
        + "\n".join(
            render_session(activity, prescription=(prescriptions or {}).get(activity.activity_id or ""))
            for activity in select_sessions(history, depth)
        ),
        _monthly_summary(activities, as_of, month_count),
    ]
    if history.incomplete_ranges:
        sections.append(
            "Incomplete provider ranges: "
            + "; ".join(f"{start} to {end}: {reason}" for start, end, reason in history.incomplete_ranges)
        )
    return "\n\n".join(section for section in sections if section)


def _annual_summary(activities: list[ParsedActivity], as_of: date) -> str:
    lines = ["[P3] Annual totals (available activity records):"]
    groups: dict[tuple[str, str], list[ParsedActivity]] = {}
    for activity in activities:
        if activity.date <= as_of.isoformat():
            groups.setdefault((activity.date[:4], activity.type), []).append(activity)
    for (year, sport), rows in sorted(groups.items()):
        hours = sum(row.duration_h for row in rows)
        metrics = _activity_totals(rows)
        lines.append(f"- {year} {sport}: {len(rows)} activities, {hours:.1f} h, {metrics}")
    return "\n".join(lines)


def _weekly_summary(activities: list[ParsedActivity], as_of: date, week_count: int) -> str:
    first_week = as_of - timedelta(days=as_of.weekday(), weeks=week_count - 1)
    groups: dict[tuple[date, str], list[ParsedActivity]] = {}
    for activity in activities:
        activity_date = date.fromisoformat(activity.date)
        if first_week <= activity_date <= as_of:
            week = activity_date - timedelta(days=activity_date.weekday())
            groups.setdefault((week, activity.type), []).append(activity)
    lines = [
        f"Weekly activity totals from {first_week.isoformat()} (records returned; coverage not independently verified):"
    ]
    for (week, sport), rows in sorted(groups.items(), reverse=True):
        hours = sum(row.duration_h for row in rows)
        metrics = _activity_totals(rows)
        lines.append(f"- Week of {week} {sport}: {len(rows)} sessions, {hours:.1f} h, {metrics}")
    return "\n".join(lines)


def _activity_totals(rows: list[ParsedActivity]) -> str:
    """Sum available distance, ascent and load while showing metric coverage.

    Returns:
        A compact summary of each total and its known-record count.
    """
    totals = []
    for label, values, unit in (
        ("distance", [row.distance_km for row in rows], "km"),
        ("ascent", [row.elevation_gain for row in rows], "m"),
        ("load", [row.training_stress for row in rows], ""),
    ):
        known = [value for value in values if value is not None]
        if known:
            total = sum(known)
            value = f"{total:.1f}" if unit == "km" else f"{total:.0f}"
            suffix = f" {unit}" if unit else ""
            totals.append(f"{label} {value}{suffix} ({len(known)}/{len(rows)} known)")
        else:
            totals.append(f"{label} unavailable (0/{len(rows)} known)")
    return ", ".join(totals)


def _monthly_summary(activities: list[ParsedActivity], as_of: date, month_count: int | None) -> str:
    if month_count is None:
        cutoff = min((date.fromisoformat(row.date) for row in activities), default=as_of)
    else:
        absolute_month = as_of.year * 12 + as_of.month - month_count + 1
        year, month = divmod(absolute_month, 12)
        cutoff = date(year, month + 1, 1)
    groups: dict[tuple[str, str], list[ParsedActivity]] = {}
    for activity in activities:
        activity_date = date.fromisoformat(activity.date)
        if cutoff <= activity_date <= as_of:
            groups.setdefault((activity.date[:7], activity.type), []).append(activity)
    lines = ["[P3] Monthly totals (available activity records):"]
    for (month, sport), rows in sorted(groups.items(), reverse=True):
        metrics = _activity_totals(rows)
        lines.append(f"- {month} {sport}: {len(rows)} sessions, {sum(row.duration_h for row in rows):.1f} h, {metrics}")
    return "\n".join(lines)


def render_session(activity: ParsedActivity, *, prescription: str | None = None) -> str:
    """Render factual activity and interval evidence beside a matched prescription.

    Returns:
        A concise activity record with source interval values when available.
    """
    lines = [f"- {activity.date} {activity.type}, {activity.duration_h:.2f} h"]
    if prescription:
        lines.append(f"  Prescription: {prescription}")
    lines.extend(_session_summary(activity))
    lines.extend(_interval_summary(activity))
    if activity.rpe is not None:
        lines.append(f"  Athlete RPE: {activity.rpe:g}")
    if activity.athlete_comment:
        lines.append(f"  Athlete comment: {activity.athlete_comment}")
    return "\n".join(lines)


def _session_summary(activity: ParsedActivity) -> list[str]:
    metrics = [
        f"{label} {value:g} {unit}"
        for label, value, unit in (
            ("power", activity.avg_power, "W"),
            ("HR", activity.avg_hr, "bpm"),
            ("distance", activity.distance_km, "km"),
            ("FTP reference", activity.ftp, "W"),
        )
        if value is not None
    ]
    for label, values in (
        ("power zones", activity.power_zone_times),
        ("HR zones", activity.hr_zone_times),
        ("pace zones", activity.pace_zone_times),
    ):
        if values:
            distribution = _zone_distribution(values)
            if distribution:
                metrics.append(f"{label} {distribution}")
    return ["  Actual summary: " + ", ".join(metrics)] if metrics else []


def _interval_summary(activity: ParsedActivity) -> list[str]:
    if not activity.intervals:
        return ["  Interval detail unavailable from provider."] if activity.interval_detail_available is False else []
    lines = ["  Recorded intervals:"]
    for index, interval in enumerate(activity.intervals, start=1):
        facts = []
        for key, label, unit in (
            ("moving_time", "duration", "s"),
            ("average_watts", "power", "W"),
            ("average_heartrate", "HR", "bpm"),
            ("average_cadence", "cadence", "rpm"),
        ):
            value = interval.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool):
                facts.append(f"{label} {value:g} {unit}")
        if facts:
            lines.append(f"    {index}. " + ", ".join(facts))
    return lines


def enrich_selected_sessions(client: IntervalsClient, history: TrainingHistory, depth: ContextDepth) -> TrainingHistory:
    """Fetch interval details only for the user-selected session count.

    Returns:
        History with available provider intervals merged into selected activities.
    """
    selected_ids = {activity.activity_id for activity in select_sessions(history, depth) if activity.activity_id}
    if not selected_ids:
        return history
    enriched = []
    for activity in history.activities:
        if activity.activity_id not in selected_ids or activity.intervals:
            enriched.append(activity)
            continue
        try:
            raw_detail = client.activity_detail(activity.activity_id)
        except requests.RequestException, ValueError:
            enriched.append(replace(activity, interval_detail_available=False))
            continue
        parsed = parse_activity(raw_detail)
        if parsed is None:
            enriched.append(replace(activity, interval_detail_available=False))
            continue
        enriched.append(
            replace(
                activity,
                intervals=parsed.intervals,
                rpe=parsed.rpe if parsed.rpe is not None else activity.rpe,
                athlete_comment=parsed.athlete_comment or activity.athlete_comment,
                interval_detail_available=parsed.interval_detail_available,
            )
        )
    return replace(history, activities=enriched)


def _deduplicate(activities: list[ParsedActivity]) -> list[ParsedActivity]:
    """Deduplicate stable provider IDs while keeping unlinked rows distinct.

    Returns:
        Activities with duplicate nonempty IDs removed.
    """
    found: set[str] = set()
    result = []
    for activity in activities:
        if activity.activity_id and activity.activity_id in found:
            continue
        if activity.activity_id:
            found.add(activity.activity_id)
        result.append(activity)
    return result


def _zone_distribution(values: Sequence[object]) -> str:
    """Format provider zone seconds without changing its zone definitions.

    Returns:
        A comma-separated list of non-empty source zones.
    """
    seconds_by_zone = []
    for index, value in enumerate(values, start=1):
        seconds = value.get("secs") if isinstance(value, dict) else value
        if isinstance(seconds, int | float) and not isinstance(seconds, bool) and seconds > 0:
            seconds_by_zone.append(f"Z{index} {seconds / 60:.0f}m")
    return ", ".join(seconds_by_zone)
