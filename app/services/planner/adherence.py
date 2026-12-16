"""Deterministic read-only evidence linking published workouts to activities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from app.intervals.models import CYCLING_TYPES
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
    workout_number: int = 0
    coverage_complete: bool | None = None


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
            "CYCLING EXECUTION EVIDENCE — Intervals.icu (stable provider links are resolved internally):",
            coverage,
            "Not observed means no linked activity appeared in the covered response; it does not mean missed or cancelled.",
        ]
        for record in self.records[:MAX_RENDERED_WORKOUTS]:
            line = f"- Workout {record.workout_number}: planned {record.planned_date}: {record.status}"
            if record.status in {"matched", "shifted"}:
                actual_dates = ", ".join(day.isoformat() for day in record.activity_dates) or "date unavailable"
                line += f"; activity {actual_dates}"
                duration = _format_metric(record.actual_duration_h, "h")
                load = _format_metric(record.actual_training_stress, "")
                line += f"; duration {duration}; training load {load}"
                line += "; interval execution unavailable from existing activity data"
                if record.coverage_complete is False:
                    line += "; activity request coverage partial"
                elif record.coverage_complete is None:
                    line += "; activity request coverage unavailable"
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
    events_by_id: dict[str, list[str | None]]
    activities: _ActivityIndex
    requested_from: date | None
    requested_through: date | None
    as_of: date


@dataclass(frozen=True)
class _DeliveryIndexes:
    staged_by_external: dict[str, list[Mapping[str, object]]]
    receipts_by_external: dict[str, list[str | None]]
    events_by_id: dict[str, list[str | None]]


@dataclass(frozen=True)
class _ActivityIndex:
    by_event: dict[str, list[ParsedActivity]]
    ambiguous_events: set[str]


@dataclass(frozen=True)
class _PlannedWorkout:
    external_id: str
    workout_number: int
    planned_date: date
    staging_status: AdherenceStatus | None


@dataclass(frozen=True)
class _PlannedWorkoutInput:
    workout: dict[str, object]
    week_start: date
    external_id: str
    workout_number: int
    staged: Sequence[Mapping[str, object]]
    published: bool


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

    delivery_indexes = _delivery_indexes(delivery)
    activity_index = _activity_index(activities)
    context = _AdherenceContext(
        delivery,
        delivery_indexes.receipts_by_external,
        delivery_indexes.events_by_id,
        activity_index,
        requested_from,
        requested_through,
        as_of,
    )
    records: list[WorkoutAdherence] = []
    for index, workout in enumerate(plan.workout_data):
        if not isinstance(workout, dict):
            continue
        external_id = f"{plan.id}-{index}"
        planned = _planned_workout(
            _PlannedWorkoutInput(
                workout=workout,
                week_start=plan.week_start,
                external_id=external_id,
                workout_number=index + 1,
                staged=delivery_indexes.staged_by_external.get(external_id, []),
                published=delivery is not None and delivery.status == WorkoutDeliveryStatus.PUBLISHED,
            )
        )
        if planned is None:
            continue
        records.append(_resolve_workout(planned, context))

    return AdherenceSummary(requested_from, requested_through, records)


def _delivery_indexes(delivery: WorkoutDelivery | None) -> _DeliveryIndexes:
    staged: dict[str, list[Mapping[str, object]]] = {}
    receipts: dict[str, list[str | None]] = {}
    events: dict[str, list[str | None]] = {}
    if delivery is None:
        return _DeliveryIndexes(staged, receipts, events)
    for payload in delivery.staged_payload:
        external_id = _stable_id(payload.get("external_id"))
        if external_id is not None:
            staged.setdefault(external_id, []).append(payload)
    if delivery.status == WorkoutDeliveryStatus.PUBLISHED:
        for receipt in delivery.published_payload:
            external_id = _stable_id(receipt.get("external_id"))
            event_id = _stable_id(receipt.get("id"))
            if event_id is not None:
                events.setdefault(event_id, []).append(external_id)
            if external_id is not None:
                receipts.setdefault(external_id, []).append(event_id)
    return _DeliveryIndexes(staged, receipts, events)


def _activity_index(activities: Sequence[ParsedActivity]) -> _ActivityIndex:
    indexed: dict[str, list[ParsedActivity]] = {}
    events_by_activity: dict[str, set[str]] = {}
    for activity in activities:
        event_id = _stable_id(activity.paired_event_id)
        if event_id is None or activity.type.strip().lower() not in CYCLING_TYPES:
            continue
        indexed.setdefault(event_id, []).append(activity)
        activity_id = _stable_id(activity.activity_id)
        if activity_id is not None:
            events_by_activity.setdefault(activity_id, set()).add(event_id)
    ambiguous_events = set().union(*(events for events in events_by_activity.values() if len(events) > 1))
    return _ActivityIndex(indexed, ambiguous_events)


def _planned_workout(workout_input: _PlannedWorkoutInput) -> _PlannedWorkout | None:
    staging_status: AdherenceStatus | None = None
    if len(workout_input.staged) > 1:
        staging_status = "ambiguous" if workout_input.published else None
    planned_date = (
        _local_date(workout_input.staged[0].get("start_date_local")) if len(workout_input.staged) == 1 else None
    )
    if planned_date is None:
        if workout_input.published and staging_status is None:
            staging_status = "unavailable"
        try:
            planned_date = _workout_calendar_date(workout_input.workout, workout_input.week_start)
        except ValueError:
            return None
    return _PlannedWorkout(
        workout_input.external_id,
        workout_input.workout_number,
        planned_date,
        staging_status,
    )


def _resolve_workout(planned: _PlannedWorkout, context: _AdherenceContext) -> WorkoutAdherence:
    if planned.planned_date > context.as_of:
        return _record(planned, None, "future")
    delivery = context.delivery
    if delivery is None or delivery.status != WorkoutDeliveryStatus.PUBLISHED:
        return _record(planned, None, "not_published")
    if planned.staging_status is not None:
        return _record(planned, None, planned.staging_status)
    return _resolve_published_workout(planned, context)


def _resolve_published_workout(planned: _PlannedWorkout, context: _AdherenceContext) -> WorkoutAdherence:
    receipts = context.receipts_by_external.get(planned.external_id, [])
    if len(receipts) != 1:
        status: AdherenceStatus = "unavailable" if not receipts else "ambiguous"
        return _record(planned, None, status)
    event_id = receipts[0]
    if event_id is None or len(context.events_by_id.get(event_id, [])) != 1:
        status = "unavailable" if event_id is None else "ambiguous"
        return _record(planned, event_id, status)
    linked_activities = context.activities.by_event.get(event_id, [])
    if event_id in context.activities.ambiguous_events or len(linked_activities) > 1:
        return _activity_record(planned, event_id, "ambiguous", linked_activities, context)
    if linked_activities:
        actual_date = _activity_date(linked_activities[0])
        if actual_date is None:
            return _record(planned, event_id, "unavailable")
        status = "matched" if actual_date == planned.planned_date else "shifted"
        return _activity_record(planned, event_id, status, linked_activities, context)
    covered = (
        context.requested_from is not None
        and context.requested_through is not None
        and context.requested_from <= planned.planned_date <= context.requested_through
    )
    return _record(planned, event_id, "not_observed" if covered else "unavailable")


def _activity_record(
    planned: _PlannedWorkout,
    event_id: str,
    status: AdherenceStatus,
    activities: Sequence[ParsedActivity],
    context: _AdherenceContext,
) -> WorkoutAdherence:
    activity_dates = [day for activity in activities if (day := _activity_date(activity)) is not None]
    coverage_complete = None
    if context.requested_from is not None and context.requested_through is not None:
        coverage_complete = context.requested_from <= planned.planned_date <= context.requested_through and all(
            context.requested_from <= day <= context.requested_through for day in activity_dates
        )
    single_activity = activities[0] if len(activities) == 1 else None
    return WorkoutAdherence(
        external_id=planned.external_id,
        event_id=event_id,
        planned_date=planned.planned_date,
        status=status,
        activity_ids=sorted(
            activity_id for activity in activities if (activity_id := _stable_id(activity.activity_id))
        ),
        activity_dates=sorted(activity_dates),
        actual_duration_h=single_activity.duration_h if single_activity is not None else None,
        actual_training_stress=single_activity.training_stress if single_activity is not None else None,
        workout_number=planned.workout_number,
        coverage_complete=coverage_complete,
    )


def _record(planned: _PlannedWorkout, event_id: str | None, status: AdherenceStatus) -> WorkoutAdherence:
    return WorkoutAdherence(
        external_id=planned.external_id,
        event_id=event_id,
        planned_date=planned.planned_date,
        status=status,
        activity_ids=[],
        activity_dates=[],
        workout_number=planned.workout_number,
    )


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
