"""Tests for coach context building and prompt formatting."""

import uuid
from datetime import date, timedelta

import pytest

from app.models.plan import LongTermPlanArtifact, TrainingPhase
from app.planning.coach_prompt import user_prompt
from app.services import coach_context


@pytest.fixture
def coach_phase() -> TrainingPhase:
    """Provide a synthetic active phase for coach-context tests.

    Returns:
        A synthetic active phase.
    """
    return TrainingPhase(
        user_id=uuid.uuid4(),
        primary_goal="Peak for gravel race",
        start_date=date(2026, 4, 1),
        end_date=date(2026, 6, 30),
        target_date=date(2026, 6, 30),
        status="active",
    )


@pytest.fixture
def coach_artifact(coach_phase: TrainingPhase) -> LongTermPlanArtifact:
    """Provide a deterministic long-term plan artifact.

    Returns:
        A deterministic long-term plan artifact.
    """
    return LongTermPlanArtifact(
        phase_id=coach_phase.id,
        structured_data={
            "goal": "Peak for gravel race",
            "start_date": "2026-04-01",
            "target_date": "2026-06-30",
            "duration_weeks": 12,
            "blocks": [{"name": "Build", "focus": "Goal-specific workload", "weeks": 4}],
        },
        summary_markdown="# Long-term plan",
        prompt_history=[],
    )


@pytest.fixture
def coach_daily_records() -> list[dict[str, object]]:
    """Provide 42 days of mixed training and recovery records.

    Returns:
        42 days of mixed training and recovery records.
    """
    records: list[dict[str, object]] = []
    for offset in range(42):
        record_date = date(2026, 4, 1) + timedelta(days=offset)
        is_hard_day = offset % 7 in {1, 3}
        records.append({
            "date": record_date.isoformat(),
            "training_stress": 80.0 if is_hard_day else 35.0,
            "duration_h": 1.5 if is_hard_day else 0.75,
            "distance_km": 42.0 if is_hard_day else 20.0,
            "types": ["Ride"],
            "activity_durations": [1.5 if is_hard_day else 0.75],
            "activity_tss": [80.0 if is_hard_day else 35.0],
            "hrv": 56.0 if offset < 28 else 46.0,
            "resting_hr": 48 if offset < 28 else 53,
            "sleep_score": 84 if offset < 28 else 61,
            "fatigue": 2 if offset < 28 else 4,
            "soreness": 2 if offset < 28 else 4,
            "stress": 2 if offset < 28 else 4,
            "readiness": 4 if offset < 28 else 2,
            "comments": None,
        })
    return records


def test_build_coach_context_produces_weekly_and_daily_sections(
    coach_phase: TrainingPhase,
    coach_artifact: LongTermPlanArtifact,
    coach_daily_records: list[dict[str, object]],
) -> None:
    """Coach context should include weekly summaries and a dated daily ledger."""
    # GIVEN a synthetic long-term phase, artifact, and 42 days of training records
    # WHEN building the coach context for the selected planning week
    context = coach_context.build_coach_context(
        daily_records=coach_daily_records,
        phase=coach_phase,
        artifact=coach_artifact,
        week_start=date(2026, 5, 11),
    )

    # THEN the coach context should expose weekly summaries, a daily ledger, and a compact brief
    assert len(context.weekly_summaries) == 6
    assert len(context.daily_ledger) == 14
    assert context.daily_ledger[0].date == "2026-04-29"
    assert context.daily_ledger[0].weekday in {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
    assert "recovery" in context.brief_context.lower() or "load" in context.brief_context.lower()
    assert "FTP Trajectory" not in context.render()
    assert "Optional wellness check-ins" in context.brief_context
    assert "sleep_quality=" not in context.brief_context
    assert "2026-05-12:" in context.brief_context
    assert "2026-05-05:" not in context.brief_context
    assert "fatigue=4" in context.brief_context
    assert "Recent Training" not in context.render()


@pytest.mark.parametrize("with_history", [True, False])
def test_missing_plan_is_not_a_reason_to_reduce_load(
    coach_phase: TrainingPhase, coach_daily_records: list[dict[str, object]], *, with_history: bool
) -> None:
    """Report gaps without assuming low capacity or readiness to progress."""
    # GIVEN a goal without a saved long-term plan
    records = coach_daily_records if with_history else []
    # WHEN assembling the coach's brief
    brief = coach_context.build_coach_context(
        daily_records=records, phase=coach_phase, artifact=None, week_start=date(2026, 5, 11)
    ).brief_context
    # THEN distinguish a missing plan from a missing training baseline
    assert "conservatively" not in brief
    if with_history:
        assert "recorded cycling" in brief
        assert "No long-term block" in brief
    else:
        assert "Recent training data unavailable" in brief
        assert "athlete-reported" in brief


def test_user_prompt_uses_deduplicated_sections() -> None:
    """The prompt helper should keep the coach text in explicit sections."""
    # GIVEN structured prompt sections
    prompt = user_prompt(
        constraints="Training Constraints:\n- Max Hours: 10\n- Max Sessions: 5",
        weekly_brief="Weekly Brief:\n- Goal: Peak for gravel race",
        coach_context="Coach Context:\n- 42-day weekly summaries\n- 14-day daily ledger",
        specialist_context="Specialist Context:\n- FTP Trajectory: +8W over the last 6 weeks",
    )

    # WHEN rendering the prompt
    # THEN it should contain the new sections and exclude the old duplicated provider narratives
    assert "Training Constraints:" in prompt
    assert "Weekly Brief:" in prompt
    assert "Coach Context:" in prompt
    assert "Specialist Context:" in prompt
    assert "Recent Training:" not in prompt
    assert "Wellness Metrics:" not in prompt
    assert "Recent Activities:" not in prompt


def test_personal_recovery_baseline_detects_relative_changes_not_absolute_values() -> None:
    """Recovery comparisons use personal observations, not an absolute HRV/RHR threshold."""
    baseline = [
        coach_context.CoachDailyRecord(
            date=date(2026, 4, 1) + timedelta(days=index),
            training_stress=30,
            duration_h=1,
            activity_type="Ride",
            sleep_score=88,
            hrv=38,
            resting_hr=61,
        )
        for index in range(28)
    ]
    recent = [
        coach_context.CoachDailyRecord(
            date=date(2026, 4, 29) + timedelta(days=index),
            training_stress=40,
            duration_h=1,
            activity_type="Ride",
            sleep_score=66,
            hrv=30,
            resting_hr=69,
        )
        for index in range(7)
    ]
    summary = coach_context._recovery_comparison(baseline, recent)
    assert "hrv 30.0 vs baseline 38.0" in summary
    assert "resting_hr 69.0 vs baseline 61.0" in summary
    assert "sleep_score 66.0 vs baseline 88.0" in summary
    assert "multiple trends warrant attention" in summary
    assert coach_context._signal_for_day(recent[-1], baseline + recent) == "recovery_watch"


def test_recovery_baseline_respects_missing_data() -> None:
    """No baseline should produce no numerical inference or false warning."""
    incomplete = [
        coach_context.CoachDailyRecord(
            date=date(2026, 5, 1) + timedelta(days=index),
            training_stress=20,
            duration_h=0.5,
            activity_type="Ride",
            sleep_score=None,
            hrv=None,
            resting_hr=None,
        )
        for index in range(7)
    ]
    text = coach_context._recovery_comparison([], incomplete)
    assert "insufficient baseline" in text
    assert "multiple trends warrant attention" not in text
    assert coach_context._signal_for_day(incomplete[-1], incomplete) == "training_logged"


def test_cross_sport_context_counts_multiple_sports_on_same_day(
    coach_phase: TrainingPhase,
    coach_artifact: LongTermPlanArtifact,
) -> None:
    """The coach sees both cycling and non-cycling work, not only the first sport."""
    records: list[dict[str, object]] = []
    for index in range(42):
        kinds = ["Ride", "Soccer"] if index in {37, 40} else ["Ride"]
        records.append({
            "date": (date(2026, 4, 1) + timedelta(days=index)).isoformat(),
            "duration_h": 1.5 if len(kinds) > 1 else 0.75,
            "training_stress": 90 if len(kinds) > 1 else 35,
            "types": kinds,
            "hrv": 55,
            "resting_hr": 49,
            "sleep_score": 80,
        })
    context = coach_context.build_coach_context(
        daily_records=records,
        phase=coach_phase,
        artifact=coach_artifact,
        week_start=date(2026, 5, 11),
    )
    assert "Soccer (2d)" in context.brief_context
    assert any("Ride + Soccer" in day.activity_type for day in context.daily_ledger)
    assert "400 TSS" not in context.render()


def test_observations_use_analysis_date_not_target_week(
    coach_phase: TrainingPhase,
    coach_artifact: LongTermPlanArtifact,
    coach_daily_records: list[dict[str, object]],
) -> None:
    """Exclude future observations and keep valid in-week check-ins during revisions."""
    # GIVEN an observation cutoff one day into a selected week
    context = coach_context.build_coach_context(
        daily_records=coach_daily_records,
        phase=coach_phase,
        artifact=coach_artifact,
        week_start=date(2026, 5, 4),
        as_of=date(2026, 5, 5),
    )

    # THEN May 5 is usable, but subsequent data is not
    assert "2026-05-05:" in context.brief_context
    assert "2026-05-06:" not in context.brief_context
    assert "2026-04-28:" not in context.brief_context
    assert context.daily_ledger[-1].date == "2026-05-05"
    assert "analysis as of 2026-05-05" in context.brief_context


def test_stale_checkins_not_treated_as_current(
    coach_phase: TrainingPhase,
    coach_daily_records: list[dict[str, object]],
) -> None:
    """A gap in records is unknown, rather than recovered or rested."""
    # GIVEN observation history ending weeks before the planning date
    context = coach_context.build_coach_context(
        daily_records=coach_daily_records,
        phase=coach_phase,
        artifact=None,
        week_start=date(2026, 6, 1),
        as_of=date(2026, 6, 1),
    )

    # THEN no stale subjective score or false zero recent volume appears
    assert "Optional wellness check-ins" not in context.brief_context
    assert "no dated observations; training unknown" in context.brief_context
    assert "Observations through 2026-05-12" in context.brief_context


def test_coach_reports_load_gaps_and_calendar_coverage(coach_phase: TrainingPhase) -> None:
    """A missing load or unlogged day is not a rest day or a zero-load session."""
    # GIVEN mixed recorded load, a gap, an all-null load ride and a true zero-load session
    records = [
        {
            "date": "2026-05-01",
            "types": ["Ride", "WeightTraining"],
            "duration_h": 2.0,
            "training_stress": 60.0,
            "activity_durations": [1.0, 1.0],
            "activity_tss": [60.0, None],
        },
        {"date": "2026-05-02", "training_stress": 0.0},
        {
            "date": "2026-05-04",
            "types": ["Ride"],
            "duration_h": 1.0,
            "activity_tss": [None],
        },
        {
            "date": "2026-05-05",
            "types": ["Ride"],
            "duration_h": 0.5,
            "activity_tss": [0.0],
        },
    ]

    # WHEN building the coach packet using the observation date
    context = coach_context.build_coach_context(
        daily_records=records, phase=coach_phase, artifact=None, week_start=date(2026, 5, 11), as_of=date(2026, 5, 6)
    )

    # THEN gaps and unknown stress are distinguished from real recorded zeros
    rendered = context.render()
    assert "60 recorded TSS (+1 unknown)" in rendered
    assert "no activity recorded; actual training unknown" in rendered
    assert "TSS unavailable (1 without TSS)" in rendered
    assert "0.5h, 0 TSS" in rendered
    assert "4/14 dated context rows" in context.brief_context
    assert "Last recorded activity: 2026-05-05" in context.brief_context
    assert "3 sessions, 1 without TSS" in context.brief_context
    assert context.weekly_summaries[-1].missing_load_count == 1
    assert context.weekly_summaries[-1].sessions == 3


def test_coach_uses_sleep_duration_but_not_uninterpreted_quality(coach_phase: TrainingPhase) -> None:
    """Keep valid sleep duration and omit the ambiguous sleepQuality category."""
    # GIVEN dated sleep data with both explicit duration and the inverted quality category
    records = [
        {
            "date": (date(2026, 5, 1) + timedelta(days=index)).isoformat(),
            "types": ["Ride"],
            "activity_durations": [1.0],
            "activity_tss": [40],
            "training_stress": 40,
            "duration_h": 1.0,
            "sleep_score": 80,
            "sleep_quality": 4,
            "sleep_duration_h": 8.0 if index < 16 else 6.0,
            "hrv": 55,
            "resting_hr": 50,
        }
        for index in range(21)
    ]

    # WHEN building coach evidence
    context = coach_context.build_coach_context(
        daily_records=records,
        phase=coach_phase,
        artifact=None,
        week_start=date(2026, 5, 25),
        as_of=date(2026, 5, 21),
    )
    rendered = context.render() + context.brief_context

    # THEN duration is visible, quality category absent, and one sleep domain is not multiple signals
    assert "sleep duration 6.0h" in rendered
    assert "sleep_duration_h 6.6 vs baseline 8.0" in rendered
    assert "sleep_quality=" not in rendered
    assert "multiple trends warrant attention" not in rendered
