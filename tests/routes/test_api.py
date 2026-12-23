"""Tests for the planning API request controls."""

import pytest
from pydantic import ValidationError

from app.routes.api import GeneratePlanRequest, UpdatePlanRequest
from app.services.planner.history import ContextDepth


def test_planning_api_context_depth_defaults_and_accepts_profiles() -> None:
    """The API uses standard by default and accepts each supported profile."""
    assert GeneratePlanRequest().context_depth is ContextDepth.STANDARD
    assert UpdatePlanRequest(feedback="adjust", context_depth="extended").context_depth is ContextDepth.EXTENDED


def test_planning_api_rejects_unknown_context_depth() -> None:
    """Unknown context profiles fail request validation."""
    with pytest.raises(ValidationError):
        GeneratePlanRequest(context_depth="huge")
