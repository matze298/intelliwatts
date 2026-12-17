"""Match published cycling workouts to activities through Intervals event IDs."""

from __future__ import annotations

from collections import Counter, defaultdict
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

AdherenceStatus = Literal["future", "not_published", "matched", "shifted", "not_observed", "unavailable"]
MAX_RENDERED_WORKOUTS = 12


@dataclass(frozen=True)
class WorkoutAdherence:
    """Evidence for one saved cycling workout."""

    planned_date: date
    status: AdherenceStatus
    workout_number: int
    activity_date: date | None = None
    actual_duration_h: float | None = None
    actual_training_stress: float | None = None


@dataclass(frozen=True)
class AdherenceSummary:
    """Bounded adherence evidence and the activity request window used."""

    requested_from: date | None
    requested_through: date | None
    records: list[WorkoutAdherence]

    def render(self) -> str:
        """Render dates and facts without inferring completion.

        Returns:
            A short prompt section containing only resolved facts.
        """
        if not self.records:
            return ""
        coverage = (
            f"Activities requested {self.requested_from} through {self.requested_through}."
            if self.requested_from is not None and self.requested_through is not None
            else "Activities request coverage unavailable."
        )
        lines = [
            "CYCLING EXECUTION EVIDENCE — Intervals.icu:",
            coverage,
            "Not observed means no linked activity appeared in the covered response; it does not mean missed or cancelled.",
        ]
        for record in self.records[:MAX_RENDERED_WORKOUTS]:
            line = f"- Workout {record.workout_number}: planned {record.planned_date}: {record.status}"
            if record.activity_date is not None:
                line += f"; activity {record.activity_date}"
                line += (
                    f"; duration {_format_metric(record.actual_duration_h, 'h')};"
                    f" training load {_format_metric(record.actual_training_stress)}"
                )
            lines.append(line)
        if len(self.records) > MAX_RENDERED_WORKOUTS:
            lines.append(f"- {len(self.records) - MAX_RENDERED_WORKOUTS} additional workouts omitted.")
        return "\n".join(lines)


@dataclass(frozen=True)
class _AdherenceContext:
    published: bool
    staged_by_external_id: dict[str, list[Mapping[str, object]]]
    receipts_by_external_id: dict[str, list[str | None]]
    duplicate_event_ids: set[str]
    activities_by_event_id: dict[str, list[ParsedActivity]]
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
    """Match activities only through their explicit paired event IDs.

    Returns:
        Workout statuses and the parsed activity request window.
    """
    context = _build_context(delivery, activities, activity_coverage, as_of)
    if plan is None:
        return AdherenceSummary(context.requested_from, context.requested_through, [])

    records: list[WorkoutAdherence] = []
    for index, workout in enumerate(plan.workout_data):
        if not isinstance(workout, dict):
            continue
        external_id = f"{plan.id}-{index}"
        staged = context.staged_by_external_id.get(external_id, [])
        planned_date = _local_date(staged[0].get("start_date_local")) if len(staged) == 1 else None
        staging_valid = len(staged) == 1 and planned_date is not None
        if planned_date is None:
            try:
                planned_date = _workout_calendar_date(workout, plan.week_start)
            except ValueError:
                continue
        records.append(
            _resolve_workout(
                planned_date=planned_date,
                workout_number=index + 1,
                external_id=external_id,
                staging_valid=staging_valid,
                context=context,
            )
        )
    return AdherenceSummary(context.requested_from, context.requested_through, records)


def _build_context(
    delivery: WorkoutDelivery | None,
    activities: Sequence[ParsedActivity],
    activity_coverage: SourceCoverage | None,
    as_of: date,
) -> _AdherenceContext:
    published = delivery is not None and delivery.status == WorkoutDeliveryStatus.PUBLISHED
    staged_by_external_id: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    receipts_by_external_id: dict[str, list[str | None]] = defaultdict(list)
    event_id_counts: Counter[str] = Counter()
    if delivery is not None:
        for staged in delivery.staged_payload:
            external_id = _stable_id(staged.get("external_id"))
            if external_id is not None:
                staged_by_external_id[external_id].append(staged)
        if published:
            for receipt in delivery.published_payload:
                external_id = _stable_id(receipt.get("external_id"))
                event_id = _stable_id(receipt.get("id"))
                if event_id is not None:
                    event_id_counts[event_id] += 1
                if external_id is not None:
                    receipts_by_external_id[external_id].append(event_id)

    activities_by_event_id: dict[str, list[ParsedActivity]] = defaultdict(list)
    for activity in activities:
        event_id = _stable_id(activity.paired_event_id)
        if event_id is not None and activity.type.strip().lower() in CYCLING_TYPES:
            activities_by_event_id[event_id].append(activity)

    return _AdherenceContext(
        published,
        dict(staged_by_external_id),
        dict(receipts_by_external_id),
        {event_id for event_id, count in event_id_counts.items() if count > 1},
        dict(activities_by_event_id),
        _coverage_date(activity_coverage.requested_from) if activity_coverage else None,
        _coverage_date(activity_coverage.requested_through) if activity_coverage else None,
        as_of,
    )


def _resolve_workout(
    *,
    planned_date: date,
    workout_number: int,
    external_id: str,
    staging_valid: bool,
    context: _AdherenceContext,
) -> WorkoutAdherence:
    if planned_date > context.as_of:
        return WorkoutAdherence(planned_date, "future", workout_number)
    if not context.published:
        return WorkoutAdherence(planned_date, "not_published", workout_number)
    if not staging_valid:
        return WorkoutAdherence(planned_date, "unavailable", workout_number)

    return _resolve_published_workout(planned_date, workout_number, external_id, context)


def _resolve_published_workout(
    planned_date: date,
    workout_number: int,
    external_id: str,
    context: _AdherenceContext,
) -> WorkoutAdherence:
    receipts = context.receipts_by_external_id.get(external_id, [])
    if len(receipts) != 1 or receipts[0] is None:
        return WorkoutAdherence(planned_date, "unavailable", workout_number)
    event_id = receipts[0]
    if event_id in context.duplicate_event_ids:
        return WorkoutAdherence(planned_date, "unavailable", workout_number)

    linked = context.activities_by_event_id.get(event_id, [])
    if len(linked) > 1:
        return WorkoutAdherence(planned_date, "unavailable", workout_number)
    if not linked:
        return _unobserved_workout(planned_date, workout_number, context)

    activity = linked[0]
    activity_date = _coverage_date(activity.date)
    if activity_date is None:
        return WorkoutAdherence(planned_date, "unavailable", workout_number)
    status = "matched" if activity_date == planned_date else "shifted"
    return WorkoutAdherence(
        planned_date,
        status,
        workout_number,
        activity_date,
        activity.duration_h,
        activity.training_stress,
    )


def _unobserved_workout(
    planned_date: date,
    workout_number: int,
    context: _AdherenceContext,
) -> WorkoutAdherence:
    covered = (
        context.requested_from is not None
        and context.requested_through is not None
        and context.requested_from <= planned_date <= context.requested_through
    )
    status: AdherenceStatus = "not_observed" if covered else "unavailable"
    return WorkoutAdherence(planned_date, status, workout_number)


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


def _format_metric(value: float | None, unit: str = "") -> str:
    if value is None:
        return "unavailable"
    return f"{value:g}{f' {unit}' if unit else ''}"
