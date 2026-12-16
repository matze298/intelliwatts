"""Synthetic evidence cases for deterministic cycling plan adherence."""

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


def _delivery(plan: TrainingPlan, *, published: list[dict[str, object]] | None = None) -> WorkoutDelivery:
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
        published_payload=published
        or [
            {"id": 101, "external_id": f"{plan.id}-0"},
            {"id": 102, "external_id": f"{plan.id}-1"},
        ],
    )


def _coverage(
    *, requested_from: date = date(2026, 11, 9), requested_through: date = date(2026, 11, 15)
) -> SourceCoverage:
    return SourceCoverage(
        source="Activities",
        requested_from=requested_from.isoformat(),
        requested_through=requested_through.isoformat(),
        returned_count=0,
        retained_count=0,
        rejected_count=0,
        observed_from=None,
        observed_through=None,
    )


def _activity(
    *, event_id: str | None, activity_id: str = "ride-1", activity_date: str = "2026-11-11"
) -> ParsedActivity:
    return ParsedActivity(
        date=activity_date,
        duration_h=1.25,
        training_stress=83.0,
        avg_power=205.0,
        type="Ride",
        calories=700,
        avg_hr=145.0,
        max_hr=175.0,
        distance_km=40.0,
        elevation_gain=500.0,
        hr_zone_times=None,
        power_zone_times=None,
        activity_id=activity_id,
        paired_event_id=event_id,
    )


def test_summary_matches_exact_event_link_amid_same_day_activities() -> None:
    """Use event IDs to pair activities, never same-day proximity."""
    # GIVEN two activities on the planned date linked to different events
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id="999", activity_id="other"), _activity(event_id="101")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN summarizing adherence
    threshold = summary.records[0]

    # THEN only the exact published event link is matched
    assert threshold.status == "matched"
    assert threshold.event_id == "101"
    assert threshold.activity_ids == ["ride-1"]
    assert threshold.activity_dates == [date(2026, 11, 11)]
    assert threshold.actual_duration_h == 1.25
    assert threshold.actual_training_stress == 83.0
    assert summary.records[1].status == "not_observed"


def test_summary_does_not_match_by_date_or_workout_name() -> None:
    """An unlinked same-date ride is not evidence that a prescription happened."""
    # GIVEN an activity on the planned date with no paired event ID
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id=None)],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN the planned workouts are matched
    statuses = [record.status for record in summary.records]

    # THEN neither date nor similar name creates a link
    assert statuses == ["not_observed", "not_observed"]


def test_summary_does_not_count_noncycling_activity_for_cycling_event() -> None:
    """A stable link does not turn a noncycling activity into cycling adherence."""
    # GIVEN a Run linked to a published cycling workout
    plan = _plan()
    run = _activity(event_id="101")
    run.type = "Run"
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[run],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN classifying the cycling prescription
    status = summary.records[0].status

    # THEN the noncycling record is excluded from evidence
    assert status == "not_observed"


def test_summary_marks_shifted_link_and_renders_actual_date_and_metrics() -> None:
    """A stable link preserves the actual local date and available activity facts."""
    # GIVEN the Threshold event is linked to an activity two days later
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id="101", activity_date="2026-11-13")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN rendering its evidence
    rendered = summary.render()

    # THEN both dates and factual metrics remain explicit
    assert summary.records[0].status == "shifted"
    assert "shifted" in rendered
    assert "planned 2026-11-11" in rendered
    assert "activity 2026-11-13" in rendered
    assert "duration 1.25 h" in rendered
    assert "training load 83" in rendered


@pytest.mark.parametrize("event_id", [None, "", "  "])
def test_summary_treats_absent_or_invalid_event_ids_as_unobserved(event_id: str | None) -> None:
    """Missing and malformed activity links do not become guessed matches."""
    # GIVEN an activity whose event link is absent or invalid
    plan = _plan()
    activity = _activity(event_id=event_id)
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[activity],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN matching it against published receipts
    status = summary.records[0].status

    # THEN it remains unmatched
    assert status == "not_observed"


def test_summary_marks_missing_or_unpublished_delivery_not_published() -> None:
    """Only successfully published workouts can be reconciled to event IDs."""
    # GIVEN a saved plan with no delivery receipt
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=None,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN evaluating planned sessions
    missing_receipt = [record.status for record in summary.records]

    # THEN each remains explicitly unpublished
    assert missing_receipt == ["not_published", "not_published"]
    draft = _delivery(plan)
    draft.status = WorkoutDeliveryStatus.DRAFT
    draft_summary = build_adherence_summary(
        plan=plan,
        delivery=draft,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )
    assert [record.status for record in draft_summary.records] == ["not_published", "not_published"]


@pytest.mark.parametrize("event_id", [True, 1.5, "  "])
def test_summary_marks_malformed_published_event_ids_unavailable(event_id: object) -> None:
    """Malformed provider event IDs cannot establish a stable match."""
    # GIVEN a published receipt with an invalid event ID
    plan = _plan()
    delivery = _delivery(plan, published=[{"id": event_id, "external_id": f"{plan.id}-0"}])
    summary = build_adherence_summary(
        plan=plan,
        delivery=delivery,
        activities=[_activity(event_id="1")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN resolving the published workout
    status = summary.records[0].status

    # THEN no malformed receipt ID is treated as an event identity
    assert status == "unavailable"


def test_summary_marks_future_sessions_planned_only() -> None:
    """Future sessions remain planned-only even if the request covers their dates."""
    # GIVEN a target date before the selected plan's workouts
    plan = _plan(week_start=date(2026, 12, 7))
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[],
        activity_coverage=_coverage(requested_from=date(2026, 12, 7), requested_through=date(2026, 12, 13)),
        as_of=date(2026, 12, 1),
    )

    # WHEN classifying each workout
    statuses = [record.status for record in summary.records]

    # THEN future takes precedence over missing activity observations
    assert statuses == ["future", "future"]


def test_summary_marks_activity_outside_request_coverage_unavailable() -> None:
    """An absent activity only becomes not observed inside the fetched dates."""
    # GIVEN a request window that begins after the planned workout
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[],
        activity_coverage=_coverage(requested_from=date(2026, 11, 12)),
        as_of=date(2026, 11, 20),
    )

    # WHEN evaluating the first workout
    status = summary.records[0].status

    # THEN the incomplete coverage is reported as unavailable
    assert status == "unavailable"


def test_summary_marks_duplicate_event_ids_and_multiple_activity_links_ambiguous() -> None:
    """Ambiguous provider identities are surfaced without choosing by order."""
    # GIVEN either duplicate published event IDs or multiple activities linked to one event
    plan = _plan()
    duplicate_receipt = _delivery(
        plan,
        published=[{"id": 101, "external_id": f"{plan.id}-0"}, {"id": 101, "external_id": f"{plan.id}-1"}],
    )
    duplicate_summary = build_adherence_summary(
        plan=plan,
        delivery=duplicate_receipt,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )
    multiple_summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id="101", activity_id="ride-a"), _activity(event_id="101", activity_id="ride-b")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN each event is resolved
    statuses = [duplicate_summary.records[0].status, multiple_summary.records[0].status]

    # THEN neither event is arbitrarily resolved
    assert statuses == ["ambiguous", "ambiguous"]
    assert multiple_summary.records[0].activity_ids == ["ride-a", "ride-b"]
    assert multiple_summary.records[0].actual_duration_h is None
    assert multiple_summary.records[0].actual_training_stress is None


def test_summary_detects_event_receipt_without_external_id_as_duplicate() -> None:
    """A duplicate event ID remains ambiguous even if one receipt lacks its external ID."""
    # GIVEN two published receipts sharing an event ID, only one with a plan reference
    plan = _plan()
    delivery = _delivery(
        plan,
        published=[{"id": 101, "external_id": f"{plan.id}-0"}, {"id": 101}],
    )
    summary = build_adherence_summary(
        plan=plan,
        delivery=delivery,
        activities=[_activity(event_id="101")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN resolving the published receipt
    status = summary.records[0].status

    # THEN the duplicated provider ID is not awarded to either workout
    assert status == "ambiguous"


def test_summary_marks_activity_id_reused_across_events_ambiguous() -> None:
    """The same provider activity ID cannot be credited to two event IDs."""
    # GIVEN distinct event links that claim the same provider activity ID
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[
            _activity(event_id="101", activity_id="ride-duplicate"),
            _activity(event_id="102", activity_id="ride-duplicate"),
        ],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN resolving both events
    statuses = [record.status for record in summary.records]

    # THEN neither event is treated as an unambiguous activity
    assert statuses == ["ambiguous", "ambiguous"]


def test_summary_surfaces_duplicate_and_invalid_staged_rows() -> None:
    """Broken published staging evidence is not silently dropped or date-guessed."""
    # GIVEN duplicate staged identity or a malformed staged date for a published event
    plan = _plan()
    duplicate_delivery = _delivery(plan)
    duplicate_delivery.staged_payload.append(duplicate_delivery.staged_payload[0])
    invalid_delivery = _delivery(plan)
    invalid_delivery.staged_payload[0]["start_date_local"] = "not-a-date"

    # WHEN resolving each delivery
    duplicate = build_adherence_summary(
        plan=plan,
        delivery=duplicate_delivery,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )
    invalid = build_adherence_summary(
        plan=plan,
        delivery=invalid_delivery,
        activities=[],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # THEN both records remain present with explicit ambiguity or unavailable status
    assert duplicate.records[0].status == "ambiguous"
    assert invalid.records[0].status == "unavailable"


def test_summary_flags_partial_coverage_for_linked_shift_and_hides_provider_ids() -> None:
    """Positive links retain dates but make incomplete window coverage visible."""
    # GIVEN a shifted linked activity when the request starts after the planned date
    plan = _plan()
    summary = build_adherence_summary(
        plan=plan,
        delivery=_delivery(plan),
        activities=[_activity(event_id="101", activity_id="private-activity-id", activity_date="2026-11-12")],
        activity_coverage=_coverage(requested_from=date(2026, 11, 12)),
        as_of=date(2026, 11, 20),
    )

    # WHEN rendering bounded evidence
    rendered = summary.render()

    # THEN the shift is qualified and opaque provider identifiers stay internal
    assert summary.records[0].coverage_complete is False
    assert "coverage partial" in rendered
    assert "private-activity-id" not in rendered
    assert "(event 101)" not in rendered


def test_summary_uses_shared_short_workout_numbers_for_same_day_sessions() -> None:
    """Same-day prescriptions remain distinguishable without exposing raw IDs."""
    # GIVEN two published prescriptions staged on the same local date
    plan = _plan()
    delivery = _delivery(plan)
    delivery.staged_payload[1]["start_date_local"] = "2026-11-11T00:00:00"
    summary = build_adherence_summary(
        plan=plan,
        delivery=delivery,
        activities=[_activity(event_id="101"), _activity(event_id="102", activity_id="ride-2")],
        activity_coverage=_coverage(),
        as_of=date(2026, 11, 20),
    )

    # WHEN rendering the matched sessions
    rendered = summary.render()

    # THEN each uses the matching shared ordinal and neither provider ID is shown
    assert "Workout 1" in rendered
    assert "Workout 2" in rendered
    assert "101" not in rendered
    assert "102" not in rendered
