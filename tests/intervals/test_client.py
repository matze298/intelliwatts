"""Tests for the intervals client."""

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import requests
from requests_cache import CachedSession

if TYPE_CHECKING:
    from requests_mock import Mocker

    from app.models.plan import WorkoutDeliveryPayload

from app.intervals.client import BASE_URL, IntervalsClient


def test_intervals_client_caching(requests_mock: Mocker) -> None:
    """Test that the client uses the cache on the second call."""
    # GIVEN a CachedSession with a memory backend
    session = CachedSession(backend="memory", expire_after=3600)
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=session)
    # AND a mocked API endpoint
    as_of = datetime.now(tz=UTC).date()
    params = {
        "oldest": (as_of - timedelta(days=7)).isoformat(),
        "newest": as_of.isoformat(),
    }
    matcher = requests_mock.get(f"{BASE_URL}/athlete/test_id/wellness", json=[{"id": "2026-04-20", "hrv": 70}])

    # WHEN fetching wellness data twice
    response1 = client.wellness(days=7, as_of=as_of)
    response2 = client.wellness(days=7, as_of=as_of)

    # THEN the API was only called once
    assert matcher.call_count == 1
    # AND the results are the same
    assert response1 == [{"id": "2026-04-20", "hrv": 70}]
    assert response2 == response1
    # AND the second response was from the cache
    cached_response = session.get(
        f"{BASE_URL}/athlete/test_id/wellness",
        auth=("API_KEY", "test_key"),
        params=params,
    )
    assert cached_response.from_cache


def test_intervals_client_no_session(requests_mock: Mocker) -> None:
    """Test that the client makes two requests when no session is provided."""
    # GIVEN a client without a session
    client = IntervalsClient(api_key="test_key", athlete_id="test_id")
    # AND a mocked API endpoint
    matcher = requests_mock.get(f"{BASE_URL}/athlete/test_id/wellness", json=[{"id": "2026-04-20", "hrv": 70}])

    # WHEN fetching wellness data twice
    response1 = client.wellness(days=7)
    response2 = client.wellness(days=7)

    # THEN the API was called twice
    assert matcher.call_count == 2
    # AND the results are the same
    assert response1 == [{"id": "2026-04-20", "hrv": 70}]
    assert response2 == response1


def test_intervals_client_api_error(requests_mock: Mocker) -> None:
    """Test that API errors are propagated."""
    # GIVEN a client
    session = CachedSession(backend="memory")
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=session)
    # AND a mocked API endpoint that returns an error
    requests_mock.get(f"{BASE_URL}/athlete/test_id/wellness", status_code=500)

    # WHEN fetching data
    # THEN the HTTPError is raised
    with pytest.raises(requests.exceptions.HTTPError):
        client.wellness(days=7)


def test_intervals_client_rejects_non_list_activity_response(requests_mock: Mocker) -> None:
    """Reject a successful HTTP response with the wrong activities payload shape."""
    # GIVEN a client and a successful endpoint returning an error object instead of a list
    client = IntervalsClient(api_key="test_key", athlete_id="test_id")
    requests_mock.get(f"{BASE_URL}/athlete/test_id/activities", json={"message": "not an activity list"})

    # WHEN activities are fetched
    # THEN a contract error is raised instead of passing the object into analysis
    with pytest.raises(ValueError, match=r"activities.*list"):
        client.activities(days=7)


def test_intervals_client_publish_workout_events(requests_mock: Mocker) -> None:
    """Test that planned workouts are upserted through the bulk events endpoint."""
    # GIVEN a client and one workout event payload
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=requests.Session())
    payload: list[WorkoutDeliveryPayload] = [
        {
            "category": "WORKOUT",
            "start_date_local": "2026-05-18T00:00:00",
            "type": "Ride",
            "name": "Tuesday Intervals",
            "description": "Title: Tuesday Intervals",
            "external_id": "plan-1-0",
        }
    ]
    matcher = requests_mock.post(
        f"{BASE_URL}/athlete/test_id/events/bulk",
        json=[{"id": 123, "external_id": "plan-1-0"}],
    )

    # WHEN the workouts are published
    response = client.publish_workout_events(payload)

    # THEN the bulk endpoint is called with upsert enabled
    assert matcher.call_count == 1
    request = requests_mock.request_history[0]
    assert request.qs["upsert"] == ["true"]
    assert response == [{"id": 123, "external_id": "plan-1-0"}]


def test_publish_rejects_partial_success_response(requests_mock: Mocker) -> None:
    """A truncated bulk response must not be treated as a successful full publish."""
    # GIVEN a client submitting two workout events and the API returning only one result
    client = IntervalsClient(api_key="test_key", athlete_id="test_id")
    payload: list[WorkoutDeliveryPayload] = [
        {
            "category": "WORKOUT",
            "start_date_local": f"2026-05-{day:02d}T00:00:00",
            "type": "Ride",
            "name": f"Workout {day}",
            "description": "Workout text",
            "external_id": f"plan-1-{day}",
        }
        for day in (18, 19)
    ]
    requests_mock.post(
        f"{BASE_URL}/athlete/test_id/events/bulk",
        json=[{"id": 123, "external_id": "plan-1-18"}],
    )

    # WHEN publishing the workouts
    # THEN reject the partial response so delivery is not marked fully published
    with pytest.raises(ValueError, match=r"events.*count"):
        client.publish_workout_events(payload)


def test_calendar_events_fetches_selected_week_read_only(requests_mock: Mocker) -> None:
    """The client reads only the selected date window and validates its shape."""
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=requests.Session())
    matcher = requests_mock.get(
        f"{BASE_URL}/athlete/test_id/events",
        json=[{"category": "WORKOUT", "type": "Soccer", "start_date_local": "2026-11-10T18:00:00"}],
    )

    events = client.calendar_events(oldest=date(2026, 11, 9), newest=date(2026, 11, 15))

    assert len(events) == 1
    assert matcher.call_count == 1
    request = requests_mock.request_history[-1]
    assert request.method == "GET"
    assert request.qs == {"oldest": ["2026-11-09"], "newest": ["2026-11-15"]}


def test_workout_publish_checks_returned_local_calendar_date(requests_mock: Mocker) -> None:
    """A response on another local calendar day is not reported as successful."""
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=requests.Session())
    payload: list[WorkoutDeliveryPayload] = [
        {
            "category": "WORKOUT",
            "start_date_local": "2026-11-10T00:00:00",
            "type": "Ride",
            "name": "Tuesday Intervals",
            "description": "Structured workout",
            "external_id": "plan-1-0",
        }
    ]
    requests_mock.post(
        f"{BASE_URL}/athlete/test_id/events/bulk",
        json=[
            {
                "id": 321,
                "external_id": "plan-1-0",
                "start_date_local": "2026-11-09T00:00:00",
            }
        ],
    )
    with pytest.raises(ValueError, match="expected 2026-11-10"):
        client.publish_workout_events(payload)


def test_workout_publish_accepts_matching_returned_local_date(requests_mock: Mocker) -> None:
    """A matching Intervals local calendar date is accepted as a receipt."""
    client = IntervalsClient(api_key="test_key", athlete_id="test_id", session=requests.Session())
    payload: list[WorkoutDeliveryPayload] = [
        {
            "category": "WORKOUT",
            "start_date_local": "2026-11-10T00:00:00",
            "type": "Ride",
            "name": "Tuesday Intervals",
            "description": "Structured workout",
            "external_id": "plan-1-0",
        }
    ]
    requests_mock.post(
        f"{BASE_URL}/athlete/test_id/events/bulk",
        json=[
            {
                "id": 321,
                "external_id": "plan-1-0",
                "start_date_local": "2026-11-10T00:00:00",
            }
        ],
    )
    assert client.publish_workout_events(payload)[0]["start_date_local"] == "2026-11-10T00:00:00"


def test_activity_detail_requests_provider_intervals(requests_mock: Mocker) -> None:
    """Activity details request provider interval summaries for an identified activity."""
    client = IntervalsClient(api_key="test_key", athlete_id="test_id")
    matcher = requests_mock.get(
        f"{BASE_URL}/activity/a-1",
        json={"id": "a-1", "icu_intervals": [{"type": "WORK", "average_watts": 231}]},
    )

    detail = client.activity_detail("a-1")

    assert detail["icu_intervals"][0]["average_watts"] == 231
    assert matcher.last_request is not None
    assert matcher.last_request.qs["intervals"] == ["true"]
