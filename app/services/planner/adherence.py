"""Deterministic read-only evidence linking published workouts to activities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from app.models.plan import TrainingPlan, WorkoutDelivery, WorkoutDeliveryStatus
from app.services.workout_delivery import _workout_calendar_date

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.intervals.models import SourceCoverage
    from app.intervals.parser.activity import ParsedActivity

AdherenceStatus = Literal[
    "future",
    "not_published",
    "matched",
    "shifted",
    "not_observed",
    "unavailable",
    "ambiguous",
]
MAX_RENDERED_WORKOUTS = 12


@dataclass(frozen=True)
class WorkoutAdherence:
    """Evidence for one saved cycling prescription."""

    external_id: str
    event_id: str | None
    planned_date: date
    status: AdherenceStatus
    activity_ids: list[str]
    activity_dates: list[date]
    actual_duration_h: float | None = None
    actual_training_stress: float | None = None


@dataclass(frozen=True)
class AdherenceSummary:
    """Bounded adherence evidence and the activity request window used."""

    requested_from: date | None
    requested_through: date | None
    records: list[WorkoutAdherence]

    def render(self) -> str:
        """Render compact, dated evidence without inferring completion.

        Returns:
            A short prompt section containing only the resolved facts.
        """
        if not self.records:
            return ""
        coverage = (
            f"Activities requested {self.requested_from} through {self.requested_through}."
            if self.requested_from is not None and self.requested_through is not None
            else "Activities request coverage unavailable."
        )
        lines = [
            "CYCLING EXECUTION EVIDENCE — Intervals.icu (linked by published event ID only):",
            coverage,
            "Not observed means no linked activity appeared in the covered response; it does not mean missed or cancelled.",
        ]
        for record in self.records[:MAX_RENDERED_WORKOUTS]:
            line = f"- planned {record.planned_date}: {record.status}"
            if record.event_id is not None:
                line += f" (event {record.event_id})"
            if record.status in {"matched", "shifted"}:
                actual_dates = ", ".join(day.isoformat() for day in record.activity_dates) or "date unavailable"
                line += f"; activity {actual_dates}"
                if record.activity_ids:
                    line += f" (activity IDs {', '.join(record.activity_ids)})"
                duration = _format_metric(record.actual_duration_h, "h")
                load = _format_metric(record.actual_training_stress, "")
                line += f"; duration {duration}; training load {load}"
                line += "; interval execution unavailable from existing activity data"
            elif record.status == "unavailable":
                line += "; activity evidence unavailable or outside request coverage"
            elif record.status == "ambiguous":
                line += "; provider links are ambiguous"
            elif record.status == "not_published":
                line += "; no successful published event receipt"
            lines.append(line)
        if len(self.records) > MAX_RENDERED_WORKOUTS:
            lines.append(f"- {len(self.records) - MAX_RENDERED_WORKOUTS} additional workouts omitted.")
        return "\n".join(lines)


@dataclass(frozen=True)
class _AdherenceContext:
    delivery: WorkoutDelivery | None
    receipts_by_external: dict[str, list[str | None]]
    events_by_id: dict[str, list[str]]
    activities_by_event: dict[str, list[ParsedActivity]]
    requested_from: date | None
    requested_through: date | None
    as_of: date


def build_adherence_summary(
    *,
    plan: TrainingPlan | None,
    delivery: WorkoutDelivery | None,
    activities: Sequence[ParsedActivity],
    activity_coverage: SourceCoverage | None,
    as_of: date,
) -> AdherenceSummary:
    """Join saved prescriptions to activities only through stable event IDs.

    Returns:
        Per-workout statuses and the parsed activity request window.
    """
    requested_from = _coverage_date(activity_coverage.requested_from) if activity_coverage is not None else None
    requested_through = _coverage_date(activity_coverage.requested_through) if activity_coverage is not None else None
    if plan is None:
        return AdherenceSummary(requested_from, requested_through, [])

    staged_by_external, receipts_by_external, events_by_id = _delivery_indexes(delivery)
    activities_by_event = _activity_index(activities)
    context = _AdherenceContext(
        delivery,
        receipts_by_external,
        events_by_id,
        activities_by_event,
        requested_from,
        requested_through,
        as_of,
    )
    records: list[WorkoutAdherence] = []
    for index, workout in enumerate(plan.workout_data):
        if not isinstance(workout, dict):
            continue
        external_id = f"{plan.id}-{index}"
        planned_date = _planned_date(workout, plan.week_start, staged_by_external.get(external_id, []))
        if planned_date is None:
            continue
        records.append(
            _resolve_workout(
                external_id=external_id,
                planned_date=planned_date,
                context=context,
            )
        )

    return AdherenceSummary(requested_from, requested_through, records)


def _delivery_indexes(
    delivery: WorkoutDelivery | None,
) -> tuple[dict[str, list[Mapping[str, object]]], dict[str, list[str | None]], dict[str, list[str]]]:
    staged: dict[str, list[Mapping[str, object]]] = {}
    receipts: dict[str, list[str | None]] = {}
    events: dict[str, list[str]] = {}
    if delivery is None:
        return staged, receipts, events
    for payload in delivery.staged_payload:
        external_id = _stable_id(payload.get("external_id"))
        if external_id is not None:
            staged.setdefault(external_id, []).append(payload)
    if delivery.status == WorkoutDeliveryStatus.PUBLISHED:
        for receipt in delivery.published_payload:
            external_id = _stable_id(receipt.get("external_id"))
            if external_id is None:
                continue
            event_id = _stable_id(receipt.get("id"))
            receipts.setdefault(external_id, []).append(event_id)
            if event_id is not None:
                events.setdefault(event_id, []).append(external_id)
    return staged, receipts, events


def _activity_index(activities: Sequence[ParsedActivity]) -> dict[str, list[ParsedActivity]]:
    indexed: dict[str, list[ParsedActivity]] = {}
    for activity in activities:
        event_id = _stable_id(activity.paired_event_id)
        if event_id is not None:
            indexed.setdefault(event_id, []).append(activity)
    return indexed


def _planned_date(
    workout: dict[str, object],
    week_start: date,
    staged: Sequence[Mapping[str, object]],
) -> date | None:
    if len(staged) > 1:
        return None
    planned_date = _local_date(staged[0].get("start_date_local")) if staged else None
    if planned_date is not None:
        return planned_date
    try:
        return _workout_calendar_date(workout, week_start)
    except ValueError:
        return None


def _resolve_workout(
    *,
    external_id: str,
    planned_date: date,
    context: _AdherenceContext,
) -> WorkoutAdherence:
    if planned_date > context.as_of:
        return _record(external_id, None, planned_date, "future")
    delivery = context.delivery
    if delivery is None or delivery.status != WorkoutDeliveryStatus.PUBLISHED:
        return _record(external_id, None, planned_date, "not_published")
    return _resolve_published_workout(external_id, planned_date, context)


def _resolve_published_workout(
    external_id: str,
    planned_date: date,
    context: _AdherenceContext,
) -> WorkoutAdherence:
    receipts = context.receipts_by_external.get(external_id, [])
    if len(receipts) != 1:
        return _record(external_id, None, planned_date, "unavailable" if not receipts else "ambiguous")
    event_id = receipts[0]
    if event_id is None or len(context.events_by_id.get(event_id, [])) != 1:
        status: AdherenceStatus = "unavailable" if event_id is None else "ambiguous"
        return _record(external_id, event_id, planned_date, status)
    linked_activities = context.activities_by_event.get(event_id, [])
    if len(linked_activities) > 1:
        return _activity_record(external_id, event_id, planned_date, "ambiguous", linked_activities)
    if linked_activities:
        actual_date = _activity_date(linked_activities[0])
        if actual_date is None:
            return _record(external_id, event_id, planned_date, "unavailable")
        status = "matched" if actual_date == planned_date else "shifted"
        return _activity_record(external_id, event_id, planned_date, status, linked_activities)
    covered = (
        context.requested_from is not None
        and context.requested_through is not None
        and context.requested_from <= planned_date <= context.requested_through
    )
    return _record(external_id, event_id, planned_date, "not_observed" if covered else "unavailable")


def _activity_record(
    external_id: str,
    event_id: str,
    planned_date: date,
    status: AdherenceStatus,
    activities: Sequence[ParsedActivity],
) -> WorkoutAdherence:
    activity_dates = [day for activity in activities if (day := _activity_date(activity)) is not None]
    return WorkoutAdherence(
        external_id=external_id,
        event_id=event_id,
        planned_date=planned_date,
        status=status,
        activity_ids=sorted(activity.activity_id for activity in activities if activity.activity_id),
        activity_dates=sorted(activity_dates),
        actual_duration_h=activities[0].duration_h if len(activities) == 1 else None,
        actual_training_stress=(activities[0].training_stress if len(activities) == 1 else None),
    )


def _record(external_id: str, event_id: str | None, planned_date: date, status: AdherenceStatus) -> WorkoutAdherence:
    return WorkoutAdherence(external_id, event_id, planned_date, status, [], [])


def _stable_id(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _coverage_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _local_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def _activity_date(activity: ParsedActivity) -> date | None:
    return _coverage_date(activity.date)


def _format_metric(value: float | None, unit: str) -> str:
    if value is None:
        return "unavailable"
    return f"{value:g}{f' {unit}' if unit else ''}"
