"""Synthetic coverage for saved prior-week prescriptions in planner context."""

import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

from app.intervals.models import SourceCoverage
from app.intervals.parser.activity import ParsedActivity
from app.models.plan import TrainingPhase, TrainingPlan, WorkoutDelivery, WorkoutDeliveryStatus
from app.models.user import User
from app.services.planner.continuity import (
    MAX_PLAN_NARRATIVE_CHARS,
    AdherenceEvidenceInput,
    format_previous_week_plan,
    load_prescriptions,
    load_previous_week_plan_context,
)
from app.services.planner.orchestrator import generate_weekly_plan, update_training_plan

if TYPE_CHECKING:
    from sqlmodel import Session


def _previous_week_plan(phase_id: uuid.UUID, *, week_start: date = date(2026, 11, 9)) -> TrainingPlan:
    """Create a synthetic saved week with endurance and other-sport intentions.

    Returns:
        A plan with one structured prescription and a full-week narrative.
    """
    return TrainingPlan(
        phase_id=phase_id,
        week_start=week_start,
        raw_content="Wednesday cycling intervals; Thursday strength; Friday football; Sunday rest.",
        workout_data=[
            {
                "day": "Wednesday",
                "workout_name": "Threshold build",
                "description": "Controlled interval session",
                "segments": [
                    {
                        "title": "Work",
                        "repeats": 4,
                        "steps": [{"duration_m": 3, "power_pct": "105-110"}],
                    }
                ],
            }
        ],
    )


def _published_delivery(plan: TrainingPlan) -> WorkoutDelivery:
    return WorkoutDelivery(
        training_plan_id=plan.id,
        status=WorkoutDeliveryStatus.PUBLISHED,
        staged_payload=[
            {
                "category": "WORKOUT",
                "start_date_local": "2026-11-11T00:00:00",
                "type": "Ride",
                "name": "Threshold build",
                "description": "",
                "external_id": f"{plan.id}-0",
            }
        ],
        published_payload=[{"id": 123, "external_id": f"{plan.id}-0"}],
    )


def _linked_activity(event_id: str | None) -> ParsedActivity:
    return ParsedActivity(
        date="2026-11-12",
        duration_h=1.0,
        training_stress=60.0,
        avg_power=180.0,
        type="Ride",
        calories=500,
        avg_hr=140.0,
        max_hr=170.0,
        distance_km=35.0,
        elevation_gain=350.0,
        hr_zone_times=None,
        power_zone_times=None,
        activity_id="ride-123",
        paired_event_id=event_id,
    )


def _activity_coverage() -> SourceCoverage:
    return SourceCoverage(
        source="Activities",
        requested_from="2026-11-09",
        requested_through="2026-11-15",
        returned_count=1,
        retained_count=1,
        rejected_count=0,
        observed_from="2026-11-12",
        observed_through="2026-11-12",
    )


def test_prior_week_plan_is_explicitly_planned_even_when_not_finished(session: Session) -> None:
    """Saved prescriptions must never be represented as performed training."""
    # GIVEN week one saved before selecting week two, and an unrelated athlete/phase
    phase_id = uuid.uuid4()
    session.add(_previous_week_plan(phase_id))
    session.add(_previous_week_plan(uuid.uuid4()))
    session.commit()

    # WHEN constructing week two's continuity context
    context = load_previous_week_plan_context(session=session, phase_id=phase_id, week_start=date(2026, 11, 16))

    # THEN both structure and narrative are included, with unambiguous planned-only labels
    assert "PLANNED ONLY (2026-11-09 to 2026-11-15)" in context
    assert "[PLANNED] 2026-11-11: Threshold build" in context
    assert "4x Work (3min at 105-110% FTP)" in context
    assert "Thursday strength; Friday football" in context
    assert "NOT completed activities" in context
    assert "never count a planned session as completed" in context


def test_no_adjacent_plan_does_not_invent_history(session: Session) -> None:
    """An absent week-one prescription is not the same as a rest week."""
    # GIVEN a saved older week, but no plan for the immediately preceding week
    phase_id = uuid.uuid4()
    session.add(_previous_week_plan(phase_id, week_start=date(2026, 11, 2)))
    session.commit()

    # WHEN requesting week three (2026-11-23), whose immediate predecessor is missing
    result = load_previous_week_plan_context(session=session, phase_id=phase_id, week_start=date(2026, 11, 23))

    # THEN no historic planned work is invented
    assert not result


def test_previous_week_context_includes_linked_activity_evidence(session: Session) -> None:
    """The saved prior-week plan can be joined to a linked activity for prompts."""
    # GIVEN a saved plan, published event, linked activity and verified coverage
    phase_id = uuid.uuid4()
    plan = _previous_week_plan(phase_id)
    session.add(plan)
    session.add(_published_delivery(plan))
    session.commit()

    # WHEN assembling context with fresh activity evidence
    context = load_previous_week_plan_context(
        session=session,
        phase_id=phase_id,
        week_start=date(2026, 11, 16),
        adherence_evidence=AdherenceEvidenceInput(
            activities=[_linked_activity("123")],
            activity_coverage=_activity_coverage(),
            as_of=date(2026, 11, 20),
        ),
    )

    # THEN planned and shifted execution evidence remain distinct
    assert "PRECEDING WEEK SAVED PLAN — PLANNED ONLY" in context
    assert "CYCLING EXECUTION EVIDENCE" in context
    assert "Workout 1: planned 2026-11-11: shifted" in context
    assert "activity 2026-11-12" in context


def test_previous_week_context_keeps_unmatched_workout_not_observed(session: Session) -> None:
    """Covered unmatched workouts are not described as missed or cancelled."""
    # GIVEN a saved published prescription and no linked activity in covered dates
    phase_id = uuid.uuid4()
    plan = _previous_week_plan(phase_id)
    session.add(plan)
    session.add(_published_delivery(plan))
    session.commit()

    # WHEN assembling context with an empty but covered activities response
    context = load_previous_week_plan_context(
        session=session,
        phase_id=phase_id,
        week_start=date(2026, 11, 16),
        adherence_evidence=AdherenceEvidenceInput(
            activities=[],
            activity_coverage=_activity_coverage(),
            as_of=date(2026, 11, 20),
        ),
    )

    # THEN the uncertainty is explicit
    assert "Workout 1: planned 2026-11-11: not_observed" in context
    assert "does not mean missed or cancelled" in context
    assert "missed workout" not in context


def test_plan_context_is_bounded_and_keeps_invalid_dates_uncertain() -> None:
    """Malformed dates and long narrative should not overrun the coach context."""
    # GIVEN a large saved narrative and a workout with an invalid weekday
    plan = _previous_week_plan(uuid.uuid4())
    plan.raw_content = "Example training narrative. " * 1000
    plan.workout_data[0]["day"] = "Unknown day"

    # WHEN preparing the context
    result = format_previous_week_plan(plan)

    # THEN the date is not fabricated and the full narrative is not copied
    assert "[PLANNED] date unresolved" in result
    assert "[Saved plan narrative truncated.]" in result
    assert len(result) < MAX_PLAN_NARRATIVE_CHARS + 1000


@pytest.mark.asyncio
async def test_future_generation_prompt_includes_saved_previous_week(session: Session) -> None:
    """The same planned-only evidence reaches Manual and provider-backed generation."""
    # GIVEN a real saved Week 1 and selected Week 2 before Week 1 finishes
    user = User()
    session.add(user)
    session.flush()
    phase = TrainingPhase(
        user_id=user.id,
        primary_goal="Bike fitness",
        start_date=date(2026, 11, 9),
        end_date=date(2026, 12, 20),
        target_date=date(2026, 12, 20),
    )
    session.add(phase)
    session.flush()
    session.add(_previous_week_plan(phase.id))
    session.commit()
    analysis = MagicMock(daily_records=[], provider_results={})
    coach = MagicMock(brief_context="No recorded sessions")
    coach.render.return_value = "No completed activities"
    settings = MagicMock()
    settings.CACHE_INTERVALS_HOURS = 0
    settings.SYSTEM_PROMPT = "System prompt"
    settings.USER_PROMPT = "Generate a plan"
    settings.ANALYSIS_DAYS = 120

    # WHEN a prompt is generated ahead of the week-one finish
    with (
        patch("app.services.planner.orchestrator.Session", return_value=session),
        patch("app.services.planner.orchestrator.get_or_create_active_phase", return_value=phase),
        patch("app.services.planner.orchestrator.get_current_long_term_plan_artifact", return_value=None),
        patch("app.services.planner.orchestrator._make_intervals_client", return_value=MagicMock()),
        patch("app.services.planner.orchestrator._get_analysis", return_value=analysis),
        patch("app.services.planner.orchestrator.build_coach_context", return_value=coach),
        patch("app.services.planner.orchestrator.derive_weekly_brief", return_value="Brief"),
        patch(
            "app.services.planner.orchestrator.registry.get_specialist_context", new_callable=AsyncMock
        ) as specialists,
        patch("app.services.planner.orchestrator.load_week_commitments", return_value="No scheduled events"),
    ):
        specialists.return_value = ""
        result = await generate_weekly_plan(user, settings, week_start=date(2026, 11, 16), prompt_only=True)

    # THEN the assembled model message has distinct planned and recorded sections
    prompt = result["prompt"][1]["content"]
    assert "PRECEDING WEEK SAVED PLAN — PLANNED ONLY" in prompt
    assert "Threshold build" in prompt
    assert "Thursday strength; Friday football" in prompt
    assert "No completed activities" in prompt
    assert "even if FTP is unknown, stale or unchanged" in prompt
    assert "a recent FTP test is not required" in prompt
    assert "never count a planned session as completed" in prompt


@pytest.mark.asyncio
async def test_revision_prompt_refreshes_previous_week_plan(session: Session) -> None:
    """Revisions must not rely on old generation context when Week 1 changes."""
    # GIVEN Week 1 and an already saved Week 2
    user = User()
    session.add(user)
    session.flush()
    phase = TrainingPhase(
        user_id=user.id,
        primary_goal="Bike fitness",
        start_date=date(2026, 11, 9),
        end_date=date(2026, 12, 20),
        target_date=date(2026, 12, 20),
    )
    session.add(phase)
    session.flush()
    previous_plan = _previous_week_plan(phase.id)
    session.add(previous_plan)
    session.add(_published_delivery(previous_plan))
    session.add(TrainingPlan(phase_id=phase.id, week_start=date(2026, 11, 16), raw_content="Week two draft"))
    session.commit()
    settings = MagicMock()

    # WHEN Week 2 is revised while the prior week is still underway
    with (
        patch("app.services.planner.orchestrator.Session", return_value=session),
        patch("app.services.planner.orchestrator.get_or_create_active_phase", return_value=phase),
        patch("app.services.planner.orchestrator.get_current_long_term_plan_artifact", return_value=None),
        patch("app.services.planner.orchestrator._fresh_revision_context", new_callable=AsyncMock) as fresh,
    ):
        fresh.return_value = "Latest observed activity"
        result = await update_training_plan(
            user,
            "Adjust following week",
            settings,
            week_start=date(2026, 11, 16),
            prompt_only=True,
        )

    # THEN the revision contains an up-to-date, explicitly planned earlier week
    fresh.assert_awaited_once()
    fresh_call = fresh.await_args_list[0]
    assert fresh_call.kwargs["options"].previous_week.plan.id == previous_plan.id
    assert fresh_call.kwargs["options"].previous_week.delivery.status == WorkoutDeliveryStatus.PUBLISHED
    latest = result["prompt"][-1]["content"]
    assert "Latest observed activity" in latest
    assert "PRECEDING WEEK SAVED PLAN — PLANNED ONLY" in latest
    assert "[PLANNED] 2026-11-11: Threshold build" in latest
    assert "Adjust following week" in latest


@pytest.mark.asyncio
async def test_revision_prompt_reports_adherence_unavailable_on_provider_error(session: Session) -> None:
    """A provider failure retains the existing fresh-context fallback."""
    # GIVEN a saved current-week plan when fresh Intervals.icu requests will fail
    user = User()
    session.add(user)
    session.flush()
    phase = TrainingPhase(
        user_id=user.id,
        primary_goal="Bike fitness",
        start_date=date(2026, 11, 9),
        end_date=date(2026, 12, 20),
        target_date=date(2026, 12, 20),
    )
    session.add(phase)
    session.flush()
    current_plan = TrainingPlan(phase_id=phase.id, week_start=date(2026, 11, 16), raw_content="Current plan")
    session.add(current_plan)
    session.commit()

    # WHEN building a revision after the fresh analysis provider errors
    with (
        patch("app.services.planner.orchestrator.Session", return_value=session),
        patch("app.services.planner.orchestrator.get_or_create_active_phase", return_value=phase),
        patch("app.services.planner.orchestrator.datetime") as mock_datetime,
        patch("app.services.planner.orchestrator._make_intervals_client", return_value=MagicMock()),
        patch(
            "app.services.planner.orchestrator._get_analysis",
            side_effect=requests.ConnectionError("provider unavailable"),
        ),
    ):
        mock_datetime.now.return_value = datetime(2026, 11, 20, tzinfo=UTC)
        result = await update_training_plan(
            user,
            "Keep the next week easy",
            MagicMock(ANALYSIS_DAYS=120, LANGUAGE_MODEL="manual"),
            week_start=date(2026, 11, 16),
            prompt_only=True,
        )

    # THEN the revision explicitly states that fresh evidence is unavailable
    latest = result["prompt"][-1]["content"]
    assert "Fresh Intervals.icu context unavailable" in latest


def test_load_prescriptions_matches_only_stable_published_event_ids() -> None:
    """Two same-day activities do not share recipes without matching event IDs."""
    phase_id = uuid.uuid4()
    plan = _previous_week_plan(phase_id)
    delivery = _published_delivery(plan)
    delivery.published_payload = [{"id": 88, "external_id": f"{plan.id}-0"}]
    delivery.status = WorkoutDeliveryStatus.PUBLISHED
    session = MagicMock()
    session.exec.side_effect = [
        MagicMock(all=MagicMock(return_value=[plan])),
        MagicMock(all=MagicMock(return_value=[delivery])),
    ]
    matched = ParsedActivity(
        "2026-11-11",
        1,
        None,
        None,
        "Ride",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        activity_id="matched",
        paired_event_id="88",
    )
    same_day = ParsedActivity(
        "2026-11-11",
        1,
        None,
        None,
        "Ride",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        activity_id="unmatched",
        paired_event_id="89",
    )

    prescriptions = load_prescriptions(session, phase_id=phase_id, activities=[matched, same_day])

    assert set(prescriptions) == {"matched"}
    assert "Threshold build" in prescriptions["matched"]
