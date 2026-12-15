"""Calculate the sports science analysis."""

from datetime import UTC, date, datetime
from logging import getLogger
from math import isfinite
from typing import TYPE_CHECKING

import polars as pl

from app.intervals.models import (
    AnalysisFetchWindow,
    AnalysisResult,
    DailyRecordField,
    PMCResult,
    SourceCoverage,
    TrainingLoad,
)
from app.intervals.validation import (
    is_iso_date,
    is_number_list,
    is_optional_number,
    is_power_zone_times,
    numeric_dataclass_field_names,
    safe_record_date,
)
from app.planning.providers.registry import registry

if TYPE_CHECKING:
    from app.intervals.client import IntervalsClient
    from app.intervals.parser.activity import ParsedActivity
    from app.intervals.parser.wellness import ParsedWellness

_LOGGER = getLogger(__name__)


def compute_analysis(
    activities: list[ParsedActivity],
    display_days: int | None = None,
    wellness_data: list[ParsedWellness] | None = None,
    client: IntervalsClient | None = None,
    fetch_window: AnalysisFetchWindow | None = None,
) -> AnalysisResult:
    """Compute a complete sports science analysis using registered providers.

    Args:
        activities: The activities to analyze.
        display_days: The number of days to include in the dashboard widgets.
        wellness_data: Optional wellness data to analyze trends.
        client: Optional Intervals.icu client for provider-specific data fetching.
        fetch_window: The exact source window and raw response counts used by this analysis.

    Returns:
        The analysis result including provider results and widgets.
    """
    activities = _filter_valid_activities(activities)
    wellness_data = _filter_valid_wellness(wellness_data or [])
    activities, wellness_data = _clip_to_fetch_window(activities, wellness_data, fetch_window)
    source_coverage = _source_coverage(fetch_window, activities=activities, wellness_data=wellness_data)

    if not activities and not wellness_data:
        return AnalysisResult(source_coverage=source_coverage, activity_records=activities)

    # 1. Initialize DataFrame and daily aggregation
    _, daily = _init_activities_df(activities)

    # 2. Determine full date range and join all dates
    min_date, max_date = _get_analysis_range(daily, wellness_data)

    if min_date is None or max_date is None:
        return AnalysisResult(source_coverage=source_coverage, activity_records=activities)

    all_dates = pl.DataFrame({"date": pl.date_range(start=min_date, end=max_date, interval="1d", eager=True)})
    daily = (
        all_dates
        .join(daily, on="date", how="left")
        .with_columns([
            pl.col("activity_count").fill_null(0),
            pl.col("missing_load_count").fill_null(0),
            pl.col("training_stress").fill_null(0),
            pl
            .when(pl.col("activity_count") > 0)
            .then(pl.col("missing_load_count") == 0)
            .otherwise(None)
            .alias("load_complete"),
        ])
        .sort("date")
    )

    # 3. Join wellness data if provided
    if wellness_data:
        df_wellness = pl.from_dicts([w.__dict__ for w in wellness_data]).with_columns(
            pl.col("date").str.to_date("%Y-%m-%d")
        )
        daily = daily.join(df_wellness, on="date", how="left")

    record_columns = [field.value for field in DailyRecordField]
    record_exprs: list[pl.Expr] = [pl.col("date").dt.to_string("%Y-%m-%d").alias("date")]
    for column in record_columns:
        if column in daily.columns:
            record_exprs.append(pl.col(column))
        else:
            record_exprs.append(pl.lit(None).alias(column))

    daily_records = daily.select(record_exprs).to_dicts()

    # 4. Trigger Provider Analysis (New Dynamic Architecture)
    provider_results, provider_widgets = registry.process_analysis(
        daily,
        client=client,
        display_days=display_days,
    )

    return AnalysisResult(
        provider_results=provider_results,
        widgets=provider_widgets,
        daily_records=daily_records,
        source_coverage=source_coverage,
        activity_records=activities,
    )


def _clip_to_fetch_window(
    activities: list[ParsedActivity],
    wellness_data: list[ParsedWellness],
    fetch_window: AnalysisFetchWindow | None,
) -> tuple[list[ParsedActivity], list[ParsedWellness]]:
    """Keep retained records within the exact request dates.

    Returns:
        The activities and wellness rows inside the requested date range.
    """
    if fetch_window is None:
        return activities, wellness_data
    requested_from = fetch_window.requested_from.isoformat()
    requested_through = fetch_window.requested_through.isoformat()
    return (
        [activity for activity in activities if requested_from <= activity.date <= requested_through],
        [record for record in wellness_data if requested_from <= record.date <= requested_through],
    )


def _source_coverage(
    fetch_window: AnalysisFetchWindow | None,
    *,
    activities: list[ParsedActivity],
    wellness_data: list[ParsedWellness],
) -> list[SourceCoverage]:
    """Describe fetched windows and records retained after parsing and validation.

    Returns:
        Per-source request windows, response counts and retained date spans.
    """
    if fetch_window is None:
        return []
    return [
        _source_coverage_row(
            source="Activities",
            requested_from=fetch_window.requested_from,
            requested_through=fetch_window.requested_through,
            returned_count=fetch_window.activities_returned,
            dates=[activity.date for activity in activities],
        ),
        _source_coverage_row(
            source="Wellness",
            requested_from=fetch_window.requested_from,
            requested_through=fetch_window.requested_through,
            returned_count=fetch_window.wellness_returned,
            dates=[record.date for record in wellness_data],
        ),
    ]


def _source_coverage_row(
    *,
    source: str,
    requested_from: date,
    requested_through: date,
    returned_count: int,
    dates: list[str],
) -> SourceCoverage:
    """Create one source coverage row.

    Returns:
        The requested window and retained-record summary.
    """
    retained_count = len(dates)
    return SourceCoverage(
        source=source,
        requested_from=requested_from.isoformat(),
        requested_through=requested_through.isoformat(),
        returned_count=returned_count,
        retained_count=retained_count,
        rejected_count=max(returned_count - retained_count, 0),
        observed_from=min(dates) if dates else None,
        observed_through=max(dates) if dates else None,
    )


def _init_activities_df(activities: list[ParsedActivity]) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Initialize the activities DataFrame and aggregate daily stress.

    Args:
        activities: The list of parsed activities.

    Returns:
        A tuple of (full_activities_df, daily_aggregated_df).
    """
    # Normalize zone data during creation
    # Power zones come as list of dicts [{"secs": 10}, ...], convert to list of ints
    data = []
    for a in activities:
        d = {
            "date": a.date,
            "training_stress": (
                a.training_stress
                if a.training_stress is not None and isfinite(a.training_stress) and a.training_stress >= 0
                else None
            ),
            "activity_id": a.activity_id,
            "duration_h": a.duration_h,
            "distance_km": a.distance_km,
            "avg_power": a.avg_power,
            "avg_hr": a.avg_hr,
            "max_hr": a.max_hr,
            "elevation_gain": a.elevation_gain,
            "ftp": a.ftp,
            "power_zones": a.power_zones,
            "hr_zone_times": a.hr_zone_times,
            "type": a.type,
        }
        if a.power_zone_times:
            d["power_zone_times"] = [z.get("secs", 0) for z in a.power_zone_times]
        else:
            d["power_zone_times"] = []
        data.append(d)

    schema = {
        "date": pl.String,
        "training_stress": pl.Float64,
        "activity_id": pl.String,
        "duration_h": pl.Float64,
        "distance_km": pl.Float64,
        "avg_power": pl.Float64,
        "avg_hr": pl.Float64,
        "max_hr": pl.Float64,
        "elevation_gain": pl.Float64,
        "ftp": pl.Float64,
        "power_zones": pl.List(pl.Float64),
        "hr_zone_times": pl.List(pl.Float64),
        "type": pl.String,
        "power_zone_times": pl.List(pl.Float64),
    }
    df = pl.from_dicts(data, schema=schema).with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
    daily = df.group_by("date").agg([
        # Known-load subtotal only; the aligned nulls and count retain missingness.
        pl.sum("training_stress"),
        pl.len().alias("activity_count"),
        pl.col("training_stress").null_count().alias("missing_load_count"),
        pl.col("activity_id").alias("activity_ids"),
        pl.sum("duration_h"),
        pl.sum("distance_km"),
        pl.col("hr_zone_times"),
        pl.col("power_zone_times"),
        pl.col("type").alias("types"),
        pl.col("duration_h").alias("activity_durations"),
        pl.col("training_stress").alias("activity_tss"),
        pl.col("distance_km").alias("activity_distances"),
        pl.col("avg_power").alias("activity_avg_power"),
        pl.col("avg_hr").alias("activity_avg_hr"),
        pl.col("max_hr").alias("activity_max_hr"),
        pl.col("elevation_gain").alias("activity_elevation_gain"),
        pl.col("ftp").alias("activity_ftp"),
        pl.col("power_zones").alias("activity_power_zones"),
    ])
    return df, daily


def _filter_valid_activities(activities: list[ParsedActivity]) -> list[ParsedActivity]:
    """Return activities that can safely enter DataFrame analysis."""
    valid_activities: list[ParsedActivity] = []
    for index, activity in enumerate(activities):
        reason = _get_activity_validation_error(activity)
        if reason is not None:
            _LOGGER.warning(
                "Skipping malformed activity record: index=%s date=%s reason=%s",
                index,
                safe_record_date(activity),
                reason,
            )
            continue
        valid_activities.append(activity)
    return valid_activities


def _filter_valid_wellness(wellness_data: list[ParsedWellness]) -> list[ParsedWellness]:
    """Return wellness records that can safely enter date-window analysis."""
    valid_wellness: list[ParsedWellness] = []
    for index, record in enumerate(wellness_data):
        reason = _get_wellness_validation_error(record)
        if reason is not None:
            _LOGGER.warning(
                "Skipping malformed wellness record: index=%s date=%s reason=%s",
                index,
                safe_record_date(record),
                reason,
            )
            continue
        valid_wellness.append(record)
    return valid_wellness


def _get_activity_validation_error(activity: ParsedActivity) -> str | None:
    if not is_iso_date(activity.date):
        return "invalid_date"
    if not isinstance(activity.type, str) or not activity.type.strip():
        return "invalid_type"
    for field_name in numeric_dataclass_field_names(type(activity)):
        value = getattr(activity, field_name)
        if field_name == "training_stress":
            # Invalid optional load must not invalidate an otherwise usable activity.
            continue
        if not is_optional_number(value) or (
            field_name == "duration_h" and (value is None or not isfinite(value) or value < 0)
        ):
            return f"invalid_{field_name}"
    if activity.hr_zone_times is not None and not is_number_list(activity.hr_zone_times):
        return "invalid_hr_zone_times"
    if activity.power_zone_times is not None and not is_power_zone_times(activity.power_zone_times):
        return "invalid_power_zone_times"
    return None


def _get_wellness_validation_error(record: ParsedWellness) -> str | None:
    if not is_iso_date(record.date):
        return "invalid_date"
    for field_name in numeric_dataclass_field_names(type(record)):
        if not is_optional_number(getattr(record, field_name)):
            return f"invalid_{field_name}"
    if record.comments is not None and not isinstance(record.comments, str):
        return "invalid_comments"
    return None


def _get_analysis_range(
    daily: pl.DataFrame, wellness_data: list[ParsedWellness] | None
) -> tuple[date | None, date | None]:
    """Determine the date range for analysis.

    Args:
        daily: The daily aggregated activities.
        wellness_data: Optional wellness data.

    Returns:
        A tuple of (min_date, max_date).
    """
    dates = daily["date"].to_list()
    if wellness_data:
        dates.extend([datetime.strptime(w.date, "%Y-%m-%d").replace(tzinfo=UTC).date() for w in wellness_data])

    if not dates:
        return None, None

    return min(dates), max(dates)


def compute_load(activities: list[ParsedActivity], client: IntervalsClient | None = None) -> TrainingLoad:
    """Compute the training load.

    Args:
        activities: The activities to analyze.
        client: Optional Intervals.icu client.

    Returns:
        The training load (CTL, ATL & TSB).
    """
    analysis = compute_analysis(activities, client=client)
    pmc_res = analysis.provider_results.get("pmc")
    if not pmc_res:
        return TrainingLoad(chronic=0.0, acute=0.0)

    # Normalized result as a PMCResult instance
    if isinstance(pmc_res, dict):
        pmc_res = PMCResult.from_dict(pmc_res)

    try:
        chronic = pmc_res.ctl[-1] if pmc_res.ctl else 0.0
        acute = pmc_res.atl[-1] if pmc_res.atl else 0.0
    except AttributeError, KeyError, IndexError, TypeError:
        chronic = 0.0
        acute = 0.0

    return TrainingLoad(chronic=chronic, acute=acute)


def calculate_watts_per_kg(weight_kg: float, power_watts: float) -> float:
    """Calculate the watts per kilogram.

    Args:
        weight_kg: The weight of the athlete in kilograms.
        power_watts: The power of the athlete in watts.

    Returns:
        The watts per kilogram.
    """
    if weight_kg <= 0:
        return 0.0
    return power_watts / weight_kg
