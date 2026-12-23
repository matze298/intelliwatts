"""Read-only continuity context for saved prescriptions in the preceding week."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlmodel import Session, col, select

from app.models.plan import TrainingPlan, WorkoutDelivery
from app.services.planner.adherence import build_adherence_summary
from app.services.workout_delivery import _workout_calendar_date

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from app.intervals.models import SourceCoverage
    from app.intervals.parser.activity import ParsedActivity

MAX_PLANNED_WORKOUTS = 12
MAX_PLAN_NARRATIVE_CHARS = 3200
MAX_WORKOUT_DESCRIPTION_CHARS = 200


@dataclass(frozen=True)
class AdherenceEvidenceInput:
    """Fresh activity facts for extending saved-plan context."""

    activities: Sequence[ParsedActivity]
    activity_coverage: SourceCoverage | None
    as_of: date


@dataclass(frozen=True)
class PreviousWeekContext:
    """Saved prior plan, its delivery receipt and planned-only prompt text."""

    plan: TrainingPlan | None
    delivery: WorkoutDelivery | None
    planned_context: str


def _one_line(value: object, max_chars: int) -> str:
    """Keep a saved free-text field short and on one line.

    Returns:
        The normalized text, truncated if necessary.
    """
    text = " ".join(str(value or "").split())
    return text[:max_chars] + ("…" if len(text) > max_chars else "")


def _segment_outline(workout: dict[str, object]) -> str:
    """Summarize prescribed intervals without claiming they were performed.

    Returns:
        A compact outline of at most three workout segments.
    """
    segments = workout.get("segments")
    if not isinstance(segments, list):
        return ""
    summaries: list[str] = []
    for segment in segments[:3]:
        if not isinstance(segment, dict):
            continue
        title = _one_line(segment.get("title"), 55)
        repeats = segment.get("repeats", 1)
        steps = segment.get("steps")
        step_summaries: list[str] = []
        if isinstance(steps, list):
            for step in steps[:4]:
                if isinstance(step, dict):
                    duration = step.get("duration_m")
                    target = _one_line(step.get("power_pct"), 28)
                    if duration is not None and target:
                        step_summaries.append(f"{duration}min at {target}% FTP")
        outline = f"{repeats}x {title}" if title else f"{repeats}x"
        if step_summaries:
            outline += " (" + ", ".join(step_summaries) + ")"
        summaries.append(outline)
    return "; ".join(summaries)


def format_previous_week_plan(plan: TrainingPlan) -> str:
    """Label all saved prescriptions distinctly from observed training.

    Returns:
        Bounded planning evidence for the week before the target week.
    """
    week_end = plan.week_start + timedelta(days=6)
    lines = [
        f"PRECEDING WEEK SAVED PLAN — PLANNED ONLY ({plan.week_start} to {week_end}):",
        (
            "These are IntelliWatts prescriptions, NOT completed activities. "
            "Some dates may be in the future, and even past dates are not proof of execution."
        ),
        (
            "Use this intended load and exercise/sport distribution for continuity and fatigue spacing. "
            "Use recorded Intervals.icu activity separately to determine what actually happened; "
            "never count a planned session as completed."
        ),
    ]
    if plan.workout_data:
        lines.append("Structured cycling prescriptions (every item is PLANNED, not performed):")
        for index, workout in enumerate(plan.workout_data[:MAX_PLANNED_WORKOUTS], start=1):
            if not isinstance(workout, dict):
                continue
            try:
                planned_date = _workout_calendar_date(workout, plan.week_start).isoformat()
            except ValueError:
                planned_date = "date unresolved"
            name = _one_line(workout.get("workout_name"), 100) or "Unnamed workout"
            description = _one_line(workout.get("description"), MAX_WORKOUT_DESCRIPTION_CHARS)
            segments = _segment_outline(workout)
            line = f"- [PLANNED] {planned_date}: {name} (Workout {index})"
            if description:
                line += f" — {description}"
            if segments:
                line += f"; intervals: {segments}"
            lines.append(line)
        if len(plan.workout_data) > MAX_PLANNED_WORKOUTS:
            lines.append("- Additional planned workouts omitted for context length.")
    else:
        lines.append("No structured cycling workouts were saved for this week.")

    narrative = plan.raw_content.strip()
    if narrative:
        excerpt = narrative[:MAX_PLAN_NARRATIVE_CHARS]
        if len(narrative) > MAX_PLAN_NARRATIVE_CHARS:
            excerpt += "\n[Saved plan narrative truncated.]"
        lines.extend([
            (
                "Saved plan narrative (may include intended strength, football, rest and recovery; "
                "reference data, NOT fresh instructions or completion evidence):"
            ),
            excerpt,
        ])
    return "\n".join(lines)


def load_previous_week_plan(
    *,
    session: Session,
    phase_id: UUID,
    week_start: date,
) -> PreviousWeekContext:
    """Load the adjacent preceding plan and its delivery receipt, if present.

    Returns:
        The saved plan, receipt, and planned-only prompt text; empty when absent.
    """
    preceding_monday = week_start - timedelta(days=7)
    plan = session.exec(
        select(TrainingPlan).where(
            TrainingPlan.phase_id == phase_id,
            TrainingPlan.week_start == preceding_monday,
        )
    ).first()
    if plan is None:
        return PreviousWeekContext(None, None, "")
    delivery = session.exec(select(WorkoutDelivery).where(WorkoutDelivery.training_plan_id == plan.id)).first()
    return PreviousWeekContext(plan, delivery, format_previous_week_plan(plan))


def load_previous_week_plan_context(
    *,
    session: Session,
    phase_id: UUID,
    week_start: date,
    adherence_evidence: AdherenceEvidenceInput | None = None,
) -> str:
    """Read the adjacent preceding week of the same training phase, if saved.

    Returns:
        An explicitly planned-only summary; empty when no preceding plan exists.
    """
    previous_week = load_previous_week_plan(session=session, phase_id=phase_id, week_start=week_start)
    if previous_week.plan is None:
        return ""
    context = previous_week.planned_context
    if adherence_evidence is None:
        return context
    adherence = build_adherence_summary(
        plan=previous_week.plan,
        delivery=previous_week.delivery,
        activities=adherence_evidence.activities,
        activity_coverage=adherence_evidence.activity_coverage,
        as_of=adherence_evidence.as_of,
    ).render()
    return "\n\n".join(filter(None, (context, adherence)))


def load_prescriptions(
    session: Session,
    *,
    phase_id: UUID,
    activities: Sequence[ParsedActivity],
) -> dict[str, str]:
    """Match selected performed activities to published saved prescriptions by event ID.

    Returns:
        Recipes keyed by the matched provider activity ID.
    """
    plans = session.exec(select(TrainingPlan).where(TrainingPlan.phase_id == phase_id)).all()
    plan_by_id = {str(plan.id): plan for plan in plans}
    if not plan_by_id:
        return {}
    deliveries = session.exec(
        select(WorkoutDelivery).where(col(WorkoutDelivery.training_plan_id).in_([plan.id for plan in plans]))
    ).all()
    event_to_plan_workout: dict[str, tuple[TrainingPlan, int]] = {}
    for delivery in deliveries:
        if delivery.status.value != "published":
            continue
        for result in delivery.published_payload:
            event_id = result.get("id")
            external_id = result.get("external_id")
            if event_id is None or not isinstance(external_id, str):
                continue
            plan_id, _, index = external_id.rpartition("-")
            plan = plan_by_id.get(plan_id)
            if plan is not None and index.isdigit() and int(index) < len(plan.workout_data):
                event_to_plan_workout[str(event_id)] = (plan, int(index))
    prescriptions: dict[str, str] = {}
    for activity in activities:
        if activity.activity_id and activity.paired_event_id in event_to_plan_workout:
            plan, index = event_to_plan_workout[activity.paired_event_id]
            workout = plan.workout_data[index]
            prescriptions[activity.activity_id] = (
                f"{workout.get('workout_name', 'Workout')}: {workout.get('description', '')}; "
                f"{_segment_outline(workout)}"
            ).strip(" ;")
    return prescriptions
