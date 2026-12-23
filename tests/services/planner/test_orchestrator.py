"""Tests for the planner orchestration service."""

import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session, select

from app.intervals.models import AnalysisResult, SourceCoverage
from app.intervals.parser.activity import ParsedActivity
from app.models.plan import (
    LongTermPlanArtifact,
    LongTermPlanBlock,
    LongTermPlanStructuredData,
    TrainingPhase,
    TrainingPlan,
    WorkoutDelivery,
    WorkoutDeliveryStatus,
)
from app.models.user import User
from app.planning.llm import LLMResponse
from app.services.planner import (
    PlanData,
    generate_weekly_plan,
    get_or_create_active_phase,
    orchestrator,
    save_and_stage_weekly_plan,
    save_training_plan,
    update_training_plan,
)


def _assert_weekly_guidance(prompt: str) -> None:
    """Check that new plans and revisions receive the same progression and recovery guidance."""
    assert "a recent FTP test is not required" in prompt
    assert "Sleep evidence" in prompt
    assert "Cycling volume objective" in prompt
    assert "recent performance, recovery and the training phase support progression" in prompt
    assert "prescribe a specific increase in duration or intensity" in prompt
    assert "hold or reduce load and explain why" in prompt


def test_get_or_create_active_phase(session: Session) -> None:
    """Test get_or_create_active_phase creates default if none exists."""
    # GIVEN: A user ID and a fresh session.
    user_id = uuid.uuid4()

    # WHEN: Getting or creating an active phase.
    phase = get_or_create_active_phase(session, user_id)

    # THEN: It should create a default active phase.
    assert phase.user_id == user_id
    assert phase.status == "active"
    assert phase.primary_goal == "Build FTP (Default)"

    # WHEN: Getting it again.
    phase2 = get_or_create_active_phase(session, user_id)

    # THEN: It should return the same phase.
    assert phase2.id == phase.id


@patch("app.services.planner.orchestrator.IntervalsClient")
@patch("app.services.planner.persistence.stage_workout_delivery")
@patch("app.services.planner.orchestrator.registry")
@patch("app.services.planner.orchestrator.build_coach_context")
@patch("app.services.planner.orchestrator.generate_plan")
@patch("app.services.planner.orchestrator.derive_weekly_brief")
@patch("app.services.planner.orchestrator.get_current_long_term_plan_artifact")
@patch("app.services.planner.orchestrator.get_or_create_active_phase")
@patch("app.services.planner.prompt.user_prompt")
@pytest.mark.asyncio
async def test_generate_weekly_plan(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
    mock_user_prompt: MagicMock,
    mock_get_active_phase: MagicMock,
    mock_get_current_artifact: MagicMock,
    mock_derive_weekly_brief: MagicMock,
    mock_generate_plan: MagicMock,
    mock_build_coach_context: MagicMock,
    mock_registry: MagicMock,
    mock_stage_workout_delivery: MagicMock,
    mock_intervals_client: MagicMock,
) -> None:
    """Test the generate_weekly_plan function."""
    # GIVEN: A mock user and mocked settings.
    mock_user = User(
        id=uuid.uuid4(),
        weekly_hours=10.0,
        weekly_sessions=5,
    )

    mock_settings = MagicMock()
    mock_settings.INTERVALS_API_KEY = "test_api_key"
    mock_settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    mock_settings.CACHE_INTERVALS_HOURS = 1
    mock_settings.ANALYSIS_DAYS = 120
    mock_settings.weekly_sessions = 5
    mock_settings.weekly_hours = 10
    mock_settings.LANGUAGE_MODEL = "test_model"
    mock_settings.SYSTEM_PROMPT = "custom system prompt"
    mock_settings.USER_PROMPT = "custom user prompt"

    mock_coach_context = MagicMock()
    mock_coach_context.render.return_value = "Coach Context:\n- 42-day weekly summaries"
    mock_coach_context.brief_context = "Recent training is steady."
    mock_build_coach_context.return_value = mock_coach_context
    mock_registry.get_specialist_context = AsyncMock(return_value="FTP Trajectory:\n- Starting FTP: 250.0W")
    mock_user_prompt.return_value = "Formatted prompt"
    mock_generate_plan.return_value = LLMResponse(plan="test plan", prompt=[{"role": "user", "content": "test prompt"}])
    mock_derive_weekly_brief.return_value = "Weekly Brief:\n- Goal: Peak for hill climb\n- Current Block: Build"
    mock_phase = TrainingPhase(
        user_id=mock_user.id,
        primary_goal="Peak for hill climb",
        start_date=date(2026, 5, 5),
        end_date=date(2026, 8, 1),
        target_date=date(2026, 8, 1),
        status="active",
    )
    mock_get_active_phase.return_value = mock_phase
    blocks: list[LongTermPlanBlock] = [{"name": "Build", "focus": "Goal-specific workload", "weeks": 4}]
    structured_data: LongTermPlanStructuredData = {
        "goal": "Peak for hill climb",
        "start_date": "2026-05-05",
        "target_date": "2026-08-01",
        "duration_weeks": 4,
        "blocks": blocks,
    }
    mock_get_current_artifact.return_value = LongTermPlanArtifact(
        phase_id=mock_phase.id,
        structured_data=structured_data,
        summary_markdown="# Long-term plan",
        prompt_history=[],
    )

    # WHEN: Generating the weekly plan for a selected future week.
    target_week_start = date(2026, 6, 1)
    mock_analysis = MagicMock()
    mock_analysis.provider_results = {"activity": {}}
    mock_analysis.daily_records = []
    with (
        patch("app.services.planner.orchestrator.Session"),
        patch("app.services.planner.orchestrator._historical_prompt_evidence", return_value="Historical evidence"),
        patch("app.services.planner.orchestrator.load_previous_week_plan_context", return_value=""),
        patch("app.services.planner.orchestrator._get_analysis", return_value=mock_analysis),
    ):
        result = await generate_weekly_plan(mock_user, mock_settings, week_start=target_week_start)

    # THEN: The coach context and prompt helper should be called with the expected data.
    mock_intervals_client.assert_called_once_with("test_api_key", "test_athlete_id", session=ANY)
    mock_build_coach_context.assert_called_once_with(
        daily_records=mock_analysis.daily_records,
        phase=mock_phase,
        artifact=mock_get_current_artifact.return_value,
        week_start=target_week_start,
        as_of=ANY,
    )
    mock_registry.get_specialist_context.assert_awaited_once_with(mock_analysis.provider_results)
    mock_derive_weekly_brief.assert_called_once()
    assert mock_derive_weekly_brief.call_args.kwargs["week_start"] == target_week_start
    assert not mock_derive_weekly_brief.call_args.kwargs["analysis_context"]
    mock_user_prompt.assert_called_once_with(
        constraints="- Max Cycling Hours: 10.0\n- Max Cycling Sessions: 5\n- Non-cycling sports do not consume this cycling budget; use them only for recovery and scheduling.\n- Available cycling days: Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday (only schedule NEW workouts on these days).\n- Primary Goal: Peak for hill climb",
        weekly_brief="Weekly Brief:\n- Goal: Peak for hill climb\n- Current Block: Build",
        coach_context="Coach Context:\n- 42-day weekly summaries\n\nHistorical evidence",
        specialist_context=(
            "FTP Trajectory:\n- Starting FTP: 250.0W\n\n"
            "Cycling intensity evidence (recorded sessions only; source zone indices, boundaries unverified against "
            "the athlete profile; per-activity power zone config is source-reported):\n"
            "- 7d: 0 rides; longest recorded ride 0.0h; power zones 0/0 rides: unavailable; "
            "HR zones 0/0 rides: unavailable; configured power zones 0/0 rides; hard rides 0/0 eligible rides "
            "(at least 10 min in configured Z4+).\n"
            "- 28d: 0 rides; longest recorded ride 0.0h; power zones 0/0 rides: unavailable; "
            "HR zones 0/0 rides: unavailable; configured power zones 0/0 rides; hard rides 0/0 eligible rides "
            "(at least 10 min in configured Z4+).\n"
            "Zone percentages describe only rides with zone recordings, not all cycling time. "
            "Hard-ride counts use only rides with configured power zones and aligned power-zone recordings; "
            "rides without them are unclassified. Do not infer hard-session frequency for unclassified rides. "
            "Counts are not physiological thresholds or validated maximal-effort claims; "
            "absent rides/recordings are unknown."
        ),
        task_prompt="custom user prompt",
    )
    messages = mock_generate_plan.call_args.kwargs["messages"]
    assert messages[0]["content"] == "custom system prompt"
    assert messages[1]["content"] == result["summary"]
    assert "2026-06-01 to 2026-06-07" in messages[1]["content"]
    _assert_weekly_guidance(messages[1]["content"])
    assert "Do not create, move, or schedule any NEW workout" in messages[1]["content"]
    assert "long-term training phase starts on 2026-05-05" in messages[1]["content"]
    assert result["plan"] == "test plan"
    assert result["summary"].startswith("Formatted prompt\n\nWorkout date rules")
    mock_stage_workout_delivery.assert_called_once()


@patch("app.services.planner.orchestrator.IntervalsClient")
@patch("app.services.planner.persistence.stage_workout_delivery")
@patch("app.services.planner.orchestrator.registry")
@patch("app.services.planner.orchestrator.build_coach_context")
@patch("app.services.planner.orchestrator.generate_plan")
@patch("app.services.planner.orchestrator.derive_weekly_brief")
@patch("app.services.planner.orchestrator.get_current_long_term_plan_artifact")
@patch("app.services.planner.orchestrator.get_or_create_active_phase")
@patch("app.services.planner.prompt.user_prompt")
@pytest.mark.asyncio
async def test_generate_weekly_plan_uses_loaded_settings(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
    mock_user_prompt: MagicMock,
    mock_get_active_phase: MagicMock,
    mock_get_current_artifact: MagicMock,
    mock_derive_weekly_brief: MagicMock,
    mock_generate_plan: MagicMock,
    mock_build_coach_context: MagicMock,
    mock_registry: MagicMock,
    mock_stage_workout_delivery: MagicMock,
    mock_intervals_client: MagicMock,
) -> None:
    """The orchestrator should load settings when none are passed in."""
    # GIVEN: A user and the default settings loader.
    mock_user = User(
        id=uuid.uuid4(),
        weekly_hours=10.0,
        weekly_sessions=5,
    )

    mock_settings = MagicMock()
    mock_settings.INTERVALS_API_KEY = "test_api_key"
    mock_settings.INTERVALS_ATHLETE_ID = "test_athlete_id"
    mock_settings.CACHE_INTERVALS_HOURS = 0
    mock_settings.ANALYSIS_DAYS = 120
    mock_settings.weekly_sessions = 5
    mock_settings.weekly_hours = 10
    mock_settings.LANGUAGE_MODEL = "test_model"
    mock_settings.SYSTEM_PROMPT = "custom system prompt"
    mock_settings.USER_PROMPT = "custom user prompt"

    mock_coach_context = MagicMock()
    mock_coach_context.render.return_value = "Coach Context:\n- 42-day weekly summaries"
    mock_coach_context.brief_context = "Recent training is steady."
    mock_build_coach_context.return_value = mock_coach_context
    mock_registry.get_specialist_context = AsyncMock(return_value="FTP Trajectory:\n- Starting FTP: 250.0W")
    mock_user_prompt.return_value = "Formatted prompt"
    mock_generate_plan.return_value = LLMResponse(plan="test plan", prompt=[{"role": "user", "content": "test prompt"}])
    mock_derive_weekly_brief.return_value = "Weekly Brief:\n- Goal: Peak for hill climb\n- Current Block: Build"
    mock_phase = TrainingPhase(
        user_id=mock_user.id,
        primary_goal="Peak for hill climb",
        start_date=date(2026, 5, 5),
        end_date=date(2026, 8, 1),
        target_date=date(2026, 8, 1),
        status="active",
    )
    mock_get_active_phase.return_value = mock_phase
    blocks: list[LongTermPlanBlock] = [{"name": "Build", "focus": "Goal-specific workload", "weeks": 4}]
    structured_data: LongTermPlanStructuredData = {
        "goal": "Peak for hill climb",
        "start_date": "2026-05-05",
        "target_date": "2026-08-01",
        "duration_weeks": 4,
        "blocks": blocks,
    }
    mock_get_current_artifact.return_value = LongTermPlanArtifact(
        phase_id=mock_phase.id,
        structured_data=structured_data,
        summary_markdown="# Long-term plan",
        prompt_history=[],
    )

    # WHEN: Generating the weekly plan without passing settings explicitly.
    target_week_start = date(2026, 6, 1)
    mock_analysis = MagicMock()
    mock_analysis.provider_results = {"activity": {}}
    mock_analysis.daily_records = []
    with (
        patch("app.services.planner.orchestrator.get_settings", return_value=mock_settings),
        patch("app.services.planner.orchestrator.Session"),
        patch("app.services.planner.orchestrator.load_previous_week_plan_context", return_value=""),
        patch("app.services.planner.orchestrator._get_analysis", return_value=mock_analysis),
    ):
        result = await generate_weekly_plan(mock_user, None, week_start=target_week_start)

    # THEN: The loaded settings should flow through the planner pipeline.
    mock_intervals_client.assert_called_once_with("test_api_key", "test_athlete_id", session=ANY)
    assert result["plan"] == "test plan"
    assert result["summary"].startswith("Formatted prompt\n\nWorkout date rules")
    mock_stage_workout_delivery.assert_called_once()


@patch("app.services.planner.orchestrator.generate_plan")
@patch("app.services.planner.persistence.stage_workout_delivery")
@pytest.mark.asyncio
async def test_update_training_plan_uses_history(
    mock_stage_workout_delivery: MagicMock,
    mock_generate_plan: MagicMock,
    session: Session,
) -> None:
    """Test update_training_plan retrieves history and calls LLM with it."""
    # GIVEN: A user and an existing training plan with prompt history.
    user = User(id=uuid.uuid4())
    phase = TrainingPhase(
        user_id=user.id,
        primary_goal="Test",
        start_date=date(2026, 4, 20),
        end_date=date(2026, 5, 17),
    )
    session.add(phase)
    session.commit()
    phase_id = phase.id

    monday = date(2026, 4, 20)
    initial_history = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    data = PlanData(raw_content="Initial Plan", workout_data=[], prompt_history=initial_history)
    save_training_plan(session, phase_id, monday, data)
    blocks: list[LongTermPlanBlock] = [{"name": "Build", "focus": "Goal-specific workload", "weeks": 4}]
    structured_data: LongTermPlanStructuredData = {
        "goal": "Test",
        "start_date": "2026-04-20",
        "target_date": "2026-05-17",
        "duration_weeks": 4,
        "blocks": blocks,
    }
    artifact = LongTermPlanArtifact(
        phase_id=phase_id,
        structured_data=structured_data,
        summary_markdown="# Long-term plan",
        prompt_history=[],
    )
    session.add(artifact)
    session.commit()
    artifact_id = artifact.id

    # GIVEN: A mocked LLM response for the update.
    mock_llm_response = MagicMock()
    mock_llm_response.plan = "Updated Plan"
    mock_llm_response.workouts = []
    mock_llm_response.prompt = [
        *initial_history,
        {"role": "user", "content": "make it harder"},
        {"role": "assistant", "content": "ok"},
    ]
    mock_generate_plan.return_value = mock_llm_response

    # WHEN: Updating the training plan with feedback.
    with (
        patch("app.services.planner.orchestrator.Session", return_value=session),
        patch("app.services.planner.orchestrator.get_monday", return_value=monday),
        patch("app.services.planner.orchestrator.datetime") as mock_datetime,
        patch(
            "app.services.planner.orchestrator._fresh_revision_context",
            new_callable=AsyncMock,
            return_value="Fresh: Soccer yesterday; HRV below personal baseline",
        ) as mock_fresh_context,
    ):
        mock_datetime.now.return_value = datetime(2026, 4, 21, tzinfo=UTC)
        await update_training_plan(user, "make it harder")
    mock_fresh_context.assert_awaited_once()

    # THEN: Generate_plan should be called with the extended message history.
    mock_generate_plan.assert_called_once()
    passed_messages = mock_generate_plan.call_args.kwargs["messages"]
    assert len(passed_messages) == 4
    assert passed_messages[2]["role"] == "assistant"
    assert "Initial Plan" in passed_messages[2]["content"]
    assert passed_messages[3]["content"].startswith("make it harder\n\nLatest recorded context")
    assert "Soccer yesterday; HRV below personal baseline" in passed_messages[3]["content"]
    _assert_weekly_guidance(passed_messages[3]["content"])
    assert "Today's date is 2026-04-21" in passed_messages[3]["content"]
    assert "2026-04-20 to 2026-04-26" in passed_messages[3]["content"]
    assert "existing workouts already assigned to past dates may be retained unchanged" in passed_messages[3]["content"]
    assert "long-term training phase starts on 2026-04-20" in passed_messages[3]["content"]

    # THEN: The plan and its history should be updated in the database.
    plan = session.exec(select(TrainingPlan)).one()
    assert "Updated Plan" in plan.raw_content
    assert len(plan.prompt_history) == 4
    # AND the current long-term artifact should remain unchanged
    artifacts = session.exec(select(LongTermPlanArtifact).where(LongTermPlanArtifact.phase_id == phase_id)).all()
    assert len(artifacts) == 1
    assert artifacts[0].id == artifact_id
    mock_stage_workout_delivery.assert_called_once()


@patch("app.services.planner.persistence.stage_workout_delivery")
def test_save_and_stage_weekly_plan_persists_empty_workouts(
    mock_stage_workout_delivery: MagicMock,
    session: Session,
) -> None:
    """A response with no structured workouts should persist an empty workout payload."""
    # GIVEN: A training phase and a valid narrative response with no workouts.
    user = User(id=uuid.uuid4())
    phase = get_or_create_active_phase(session, user.id)
    mock_llm_response = LLMResponse(plan="invalid json", prompt=[{"role": "user", "content": "prompt"}])

    # WHEN: Persisting and staging the plan.
    saved_plan_id = save_and_stage_weekly_plan(
        session=session,
        phase_id=phase.id,
        week_start=date(2026, 6, 1),
        llm_response=mock_llm_response,
    )

    # THEN: The plan should be saved with an empty workout list.
    plan = session.exec(select(TrainingPlan)).one()
    assert plan.id == saved_plan_id
    assert plan.workout_data == []
    mock_stage_workout_delivery.assert_called_once()


@pytest.mark.asyncio
async def test_update_training_plan_fallback_uses_selected_week(session: Session) -> None:
    """Updating a missing selected week should generate that same week."""
    # GIVEN a user, active phase, and selected week without a saved plan
    user = User(id=uuid.uuid4())
    session.add(user)
    phase = get_or_create_active_phase(session, user.id)
    selected_week = date(2026, 6, 1)

    # WHEN updating the selected week without an existing plan
    with (
        patch("app.services.planner.orchestrator.Session", return_value=session),
        patch(
            "app.services.planner.orchestrator.generate_weekly_plan", new_callable=AsyncMock
        ) as mock_generate_weekly_plan,
    ):
        mock_generate_weekly_plan.return_value = {"plan": "generated", "week_start": selected_week}
        result = await update_training_plan(user, "make it easier", week_start=selected_week)

    # THEN the fallback generation preserves the selected week
    mock_generate_weekly_plan.assert_awaited_once_with(
        user,
        ANY,
        week_start=selected_week,
        progress=None,
        context_depth=orchestrator.ContextDepth.STANDARD,
        clarification="",
    )
    assert result["week_start"] == selected_week
    assert phase.user_id == user.id


@pytest.mark.asyncio
async def test_fresh_revision_context_uses_latest_completed_activity_and_calendar() -> None:
    """Only a concise recent snapshot is appended on revision, not full raw history."""
    phase = TrainingPhase(
        user_id=uuid.uuid4(),
        primary_goal="Build FTP",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 12, 20),
        target_date=date(2026, 12, 20),
    )
    analysis = MagicMock()
    analysis.daily_records = [
        {
            "date": (date(2026, 9, 1) + timedelta(days=index)).isoformat(),
            "training_stress": 70 if index % 7 == 2 else 30,
            "duration_h": 1.5 if index % 7 == 2 else 0.5,
            "types": ["Soccer"] if index % 7 == 2 else ["Ride"],
            "activity_tss": [None] if index == 64 else [70.0 if index % 7 == 2 else 30.0],
            "sleep_score": 81,
            "hrv": 59.0,
            "resting_hr": 49.0,
        }
        for index in range(65)
    ]
    analysis.daily_records[-1]["training_stress"] = 0.0
    analysis.daily_records[-2] = {"date": analysis.daily_records[-2]["date"], "training_stress": 0.0}
    client = MagicMock()
    with (
        patch("app.services.planner.orchestrator._make_intervals_client", return_value=client),
        patch("app.services.planner.orchestrator._get_analysis", return_value=analysis),
        patch("app.services.planner.orchestrator._historical_prompt_evidence", return_value=""),
        patch("app.services.planner.orchestrator.datetime") as mock_datetime,
        patch(
            "app.services.planner.orchestrator.load_week_commitments",
            return_value="Scheduled calendar commitments: 2026-11-10 Planned Soccer",
        ),
    ):
        mock_datetime.now.return_value = datetime(2026, 11, 5, tzinfo=UTC)
        context = await orchestrator._fresh_revision_context(
            settings=MagicMock(ANALYSIS_DAYS=120),
            phase=phase,
            artifact=None,
            week_start=date(2026, 11, 9),
            options=orchestrator.RevisionContextOptions(
                previous_week=orchestrator.PreviousWeekContext(plan=None, delivery=None, planned_context="")
            ),
        )

    assert "Recent 14d recorded cycling" in context
    assert "Other completed sports in last 14d: Soccer" in context
    assert "Last recorded 7 days" in context
    assert "2026-11-04: Ride, 0.5h, TSS unavailable" in context
    assert "2026-11-03: No activity recorded, no activity recorded; actual training unknown" in context
    assert "Scheduled calendar commitments" in context
    assert "prior 56d" in context
    assert len(context) < 2300


@pytest.mark.asyncio
async def test_revision_prompt_uses_fresh_activity_pairing() -> None:
    """Revision context uses its fresh parsed activity result for event pairing."""
    # GIVEN a prior published plan and a fresh analysis linked to its event
    phase = TrainingPhase(
        user_id=uuid.uuid4(),
        primary_goal="Build FTP",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 12, 20),
        target_date=date(2026, 12, 20),
    )
    previous_plan = TrainingPlan(
        id=uuid.UUID("00000000-0000-0000-0000-000000000321"),
        phase_id=phase.id,
        week_start=date(2026, 11, 9),
        raw_content="",
        workout_data=[{"day": "Wednesday", "workout_name": "Threshold", "segments": []}],
    )
    previous_delivery = WorkoutDelivery(
        training_plan_id=previous_plan.id,
        status=WorkoutDeliveryStatus.PUBLISHED,
        staged_payload=[
            {
                "category": "WORKOUT",
                "start_date_local": "2026-11-11T00:00:00",
                "type": "Ride",
                "name": "Threshold",
                "description": "",
                "external_id": f"{previous_plan.id}-0",
            }
        ],
        published_payload=[{"id": 987, "external_id": f"{previous_plan.id}-0"}],
    )
    activity = ParsedActivity(
        date="2026-11-11",
        duration_h=1.0,
        training_stress=70.0,
        avg_power=200.0,
        type="Ride",
        calories=600,
        avg_hr=145.0,
        max_hr=175.0,
        distance_km=40.0,
        elevation_gain=400.0,
        hr_zone_times=None,
        power_zone_times=None,
        activity_id="ride-987",
        paired_event_id="987",
    )
    analysis = AnalysisResult(
        activity_records=[activity],
        source_coverage=[
            SourceCoverage(
                source="Activities",
                requested_from="2026-11-09",
                requested_through="2026-11-15",
                returned_count=1,
                retained_count=1,
                rejected_count=0,
                observed_from="2026-11-11",
                observed_through="2026-11-11",
            )
        ],
    )
    with (
        patch("app.services.planner.orchestrator._make_intervals_client", return_value=MagicMock()),
        patch("app.services.planner.orchestrator._get_analysis", return_value=analysis),
        patch("app.services.planner.orchestrator.datetime") as mock_datetime,
        patch("app.services.planner.orchestrator.build_coach_context") as coach_builder,
        patch(
            "app.services.planner.orchestrator.registry.get_specialist_context",
            new_callable=AsyncMock,
            return_value="",
        ),
        patch("app.services.planner.orchestrator.load_week_commitments", return_value=""),
    ):
        mock_datetime.now.return_value = datetime(2026, 11, 20, tzinfo=UTC)
        coach = MagicMock(brief_context="Recent training")
        coach.daily_ledger = []
        coach_builder.return_value = coach

        # WHEN revision context is refreshed for the next week
        context = await orchestrator._fresh_revision_context(
            settings=MagicMock(ANALYSIS_DAYS=120),
            phase=phase,
            artifact=None,
            week_start=date(2026, 11, 16),
            options=orchestrator.RevisionContextOptions(
                previous_week=orchestrator.PreviousWeekContext(
                    plan=previous_plan,
                    delivery=previous_delivery,
                    planned_context="",
                )
            ),
        )

    # THEN the fresh event pairing appears as matched evidence
    assert "CYCLING EXECUTION EVIDENCE" in context
    assert "Workout 1: planned 2026-11-11: matched" in context
    assert "activity 2026-11-11" in context
    assert "ride-987" not in context
    assert "987" not in context
