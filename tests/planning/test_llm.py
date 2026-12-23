"""Tests for language model configuration."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import LanguageModel
from app.planning import llm


def test_model_uses_configured_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model calls use the installation's configured key without a user secret row."""
    monkeypatch.setattr(llm, "get_settings", lambda: SimpleNamespace(OPENAI_API_KEY="configured-key"))
    call_gpt = MagicMock(return_value=llm.LLMResponse(plan="plan", prompt=[]))
    monkeypatch.setattr(llm, "call_gpt", call_gpt)
    result = llm.generate_plan(LanguageModel.GPT_5_MINI, [{"role": "user", "content": "plan"}])
    assert result.plan == "plan"
    assert call_gpt.call_args.kwargs["api_key"] == "configured-key"


def test_clarification_marker_requires_empty_workouts() -> None:
    """A marked coaching question is separated from normal plan output."""
    # GIVEN: A coach response that explicitly requests athlete input.
    response = llm.LLMResponse(plan="[CLARIFY] Was the final interval shortened by fatigue?", prompt=[])

    # WHEN: Parsing the clarification state.
    question = llm.clarification_question(response)

    # THEN: The marker is removed and the question is retained.
    assert question == "Was the final interval shortened by fatigue?"


def test_clarification_marker_rejects_mixed_plan() -> None:
    """A clarification response cannot also stage structured workouts."""
    response = llm.LLMResponse(plan="[CLARIFY] Why did you stop?", prompt=[], workouts=[{"day": "Monday"}])
    with pytest.raises(ValueError, match="no workouts"):
        llm.clarification_question(response)
