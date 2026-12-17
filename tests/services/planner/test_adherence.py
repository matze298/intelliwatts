"""Tests for explicit plan-to-activity ID matching."""

import uuid
from datetime import date

import pytest

from app.intervals.models import SourceCoverage
from app.intervals.parser.activity import ParsedActivity
from app.models.plan import TrainingPlan, WorkoutDelivery, WorkoutDeliveryStatus
from app.services.planner.adherence import build_adherence_summary


def _plan(*, week_start: date = date(2026, 11, 9)) -> TrainingPlan:
    return TrainingPlan(
        id=uuid.UUID("00000000-0000-0000-0000-000000000123"),
        phase_id=uuid.uuid4(),
        week_start=week_start,
        raw_content="",
        workout_data=[
            {"day": "Wednesday", "workout_name": "Threshold", "segments": []},
            {"day": "Friday", "workout_name": "Endurance", "segments": []},
        ],
    )


def _delivery(plan: TrainingPlan) -> WorkoutDelivery:
    staged = [
        {
            "category": "WORKOUT",
            "start_date_local": f"{plan.week_start.replace(day=plan.week_start.day + offset).isoformat()}T00:00:00",
            "type": "Ride",
            "name": name,
            "description": "",
            "external_id": f"{plan.id}-{index}",
        }
        for index, (offset, name) in enumerate(((2, "Threshold"), (4, "Endurance")))
    ]
    return WorkoutDelivery(
        training_plan_id=plan.id,
        status=WorkoutDeliveryStatus.PUBLISHED,
        staged_payload=staged,
        published_payload=[
            {"id": 101, "external_id": f"{plan.id}-0"},
            {"id": 102, "external_id": f"{plan.id}-1"},
        ],
    )


def _coverage(*, requested_from: date = date(2026, 11, 9)) -> SourceCoverage:
    return SourceCoverage(
        source="Activities",
        requested_from=requested_from.isoformat(),
        requested_through="2026-11-15",
        returned_count=0,
        retained_count=0,
        rejected_count=0,
        observed_from=None,
        observed_through=None,
    )


def _activity(
    event_id: str | None, *, activity_date: str = "2026-11-11", activity_type: str = "Ride"
) -> ParsedActivity:
    return ParsedActivity(
        date=activity_date,
        duration_h=1.25,
        training_stress=83.0,
        avg_power=205.0,
        type=activity_type,
        calories=700,
        avg_hr=145.0,
        max_hr=175.0,
        distance_km=40.0,
        elevation_gain=500.0,
        hr_zone_times=None,
        power_zone_times=None,
        paired_event_id=event_id,
    )


def test_summary_matches_only_the_paired_event_id() -> None:
    """An exact event link wins; date and workout-name similarity do not."""
    # GIVEN an unrelated same-day activity and the activity linked to the published event
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity("999"), _activity("101")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN summarizing the two planned workouts
    threshold, endurance = summary.records

    # THEN only the explicit link is credited, with factual activity data
    assert threshold.status == "matched"
    assert threshold.activity_date == date(2026, 11, 11)
    assert threshold.actual_duration_h == 1.25
    assert threshold.actual_training_stress == 83.0
    assert endurance.status == "not_observed"


def test_summary_does_not_match_unlinked_or_noncycling_activities() -> None:
    """An absent link or a noncycling activity cannot satisfy a cycling workout."""
    # GIVEN a same-date unlinked ride and a run linked to the planned event
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(None), _activity("101", activity_type="Run")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN evaluating the published cycling workouts
    statuses = [record.status for record in summary.records]

    # THEN neither date nor a cross-sport link creates a match
    assert statuses == ["not_observed", "not_observed"]


def test_summary_reports_a_shifted_link() -> None:
    """An exact link on a different local date is reported as shifted."""
    # GIVEN a published workout linked to an activity two days later
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity("101", activity_date="2026-11-13")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN rendering the evidence
    rendered = summary.render()

    # THEN both dates and actual duration/load are explicit
    assert summary.records[0].status == "shifted"
    assert "planned 2026-11-11" in rendered
    assert "activity 2026-11-13" in rendered
    assert "duration 1.25 h" in rendered
    assert "training load 83" in rendered


@pytest.mark.parametrize("event_id", [None, "", "  "])
def test_summary_treats_missing_activity_links_as_not_observed(event_id: str | None) -> None:
    """Missing provider links stay unknown instead of being guessed from dates."""
    # GIVEN an activity without a usable paired event ID
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id)],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # THEN the activity is not assigned to a workout
    assert summary.records[0].status == "not_observed"


def test_summary_uses_unavailable_when_a_match_is_not_unique() -> None:
    """Duplicate event or activity links are never resolved by input order."""
    # GIVEN either a duplicate event receipt or multiple activities paired to one event
    plan = _plan()
    duplicate_delivery = _delivery(plan)
    duplicate_delivery.published_payload[1]["id"] = 101
    duplicate_activity = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity("101"), _activity("101", activity_date="2026-11-12")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN resolving either non-unique link
    duplicate_event = build_adherence_summary(
        plan=plan,
        delivery=duplicate_delivery,
        activities=[_activity("101")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # THEN neither is credited as a confirmed execution
    assert duplicate_event.records[0].status == "unavailable"
    assert duplicate_activity.records[0].status == "unavailable"


def test_summary_keeps_future_and_unpublished_sessions_unconfirmed() -> None:
    """Planning ahead and unsent workouts are not described as missing activity."""
    # GIVEN future workouts and a past workout whose delivery is only a draft
    future_plan = _plan(week_start=date(2026, 12, 7))
    draft = _delivery(_plan())
    draft.status = WorkoutDeliveryStatus.DRAFT

    # WHEN building both summaries
    future = build_adherence_summary(
        plan=future_plan,
        delivery=_delivery(future_plan),
        activities=[],
        activity_coverage=_coverage(requested_from=date(2026, 12, 7)),
        as_of=date(2026, 12, 1),
    )
    unpublished = build_adherence_summary(
        plan=_plan(),
        delivery=draft,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # THEN neither condition is called not observed
    assert [record.status for record in future.records] == ["future", "future"]
    assert [record.status for record in unpublished.records] == ["not_published", "not_published"]


def test_summary_reports_no_activity_as_unavailable_outside_request_window() -> None:
    """Absence is only informative when the request covered the planned date."""
    # GIVEN an activity request that begins after the workout
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[],
        activity_coverage=_coverage(requested_from=date(2026, 11, 12)),
        as_of=date(2026, 11, 20),
    )

    # THEN no-link evidence outside the request window is unavailable
    assert summary.records[0].status == "unavailable"
