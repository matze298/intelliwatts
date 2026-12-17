"""Models for intervals analysis."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from datetime import date

    import polars as pl

    from app.intervals.parser.activity import ParsedActivity
    from app.planning.providers.interfaces import DashboardWidget


CYCLING_TYPES = {"ride", "virtualride", "ebikeride", "gravelride", "mountainbikeride", "handcycle"}


@dataclass(frozen=True)
class TrainingLoad:
    """Training load."""

    chronic: float
    acute: float

    @property
    def training_stress_balance(self) -> float:
        """Calculate the training stress balance (TSB).

        Returns:
            The training stress balance.
        """
        return self.chronic - self.acute

    def to_dict(self) -> dict[str, Any]:
        """Convert the training load to a dictionary.

        Returns:
            The training load as a serializable dictionary.
        """
        return asdict(self)


class DailyRecordField(StrEnum):
    """Columns preserved in the joined daily analysis records."""

    TRAINING_STRESS = "training_stress"
    DURATION_H = "duration_h"
    DISTANCE_KM = "distance_km"
    TYPES = "types"
    ACTIVITY_DURATIONS = "activity_durations"
    HR_ZONE_TIMES = "hr_zone_times"
    POWER_ZONE_TIMES = "power_zone_times"
    ACTIVITY_TSS = "activity_tss"
    ACTIVITY_IDS = "activity_ids"
    ACTIVITY_COUNT = "activity_count"
    MISSING_LOAD_COUNT = "missing_load_count"
    LOAD_COMPLETE = "load_complete"
    ACTIVITY_DISTANCES = "activity_distances"
    ACTIVITY_AVG_POWER = "activity_avg_power"
    ACTIVITY_AVG_HR = "activity_avg_hr"
    ACTIVITY_MAX_HR = "activity_max_hr"
    ACTIVITY_ELEVATION_GAIN = "activity_elevation_gain"
    ACTIVITY_FTP = "activity_ftp"
    ACTIVITY_POWER_ZONES = "activity_power_zones"
    HRV = "hrv"
    RESTING_HR = "resting_hr"
    SLEEP_SCORE = "sleep_score"
    SLEEP_DURATION_H = "sleep_duration_h"
    FATIGUE = "fatigue"
    SORENESS = "soreness"
    STRESS = "stress"
    READINESS = "readiness"
    COMMENTS = "comments"


@dataclass(frozen=True)
class AnalysisFetchWindow:
    """Verified request window and provider response sizes for activity analysis."""

    requested_from: date
    requested_through: date
    activities_returned: int
    wellness_returned: int


@dataclass(frozen=True)
class SourceCoverage:
    """Requested, returned and retained records for one source."""

    source: str
    requested_from: str
    requested_through: str
    returned_count: int
    retained_count: int
    rejected_count: int
    observed_from: str | None
    observed_through: str | None

    def render(self) -> str:
        """Render concise source coverage for coaching context.

        Returns:
            One line with the requested interval, row counts and retained date range.
        """
        observed = (
            f"{self.observed_from} through {self.observed_through}"
            if self.observed_from is not None and self.observed_through is not None
            else "none"
        )
        return (
            f"- {self.source}: requested {self.requested_from} through {self.requested_through}; "
            f"{self.returned_count} returned, {self.retained_count} retained, {self.rejected_count} rejected; "
            f"retained records span {observed}."
        )


@dataclass(frozen=True)
class AnalysisResult:
    """Result of the sports science analysis."""

    provider_results: dict[str, Any] = field(default_factory=dict)
    widgets: list[DashboardWidget] = field(default_factory=list)
    daily_records: list[dict[str, Any]] = field(default_factory=list)
    source_coverage: list[SourceCoverage] = field(default_factory=list)
    activity_records: list[ParsedActivity] = field(default_factory=list, repr=False)

    def source_coverage_context(self) -> str:
        """Return source fetch-window and rejection counts for prompts."""
        if not self.source_coverage:
            return ""
        return "Fetched source coverage (UTC request windows; retained date span is observed data):\n" + "\n".join(
            coverage.render() for coverage in self.source_coverage
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert the analysis result to a dictionary.

        Returns:
            The analysis result as a serializable dictionary.
        """
        serialized = asdict(replace(self, activity_records=[]))
        del serialized["activity_records"]
        return serialized


@dataclass(frozen=True)
class PMCResult:
    """Performance Management Chart results."""

    ctl: pl.Series
    atl: pl.Series
    tsb: pl.Series

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Create a PMCResult from a dictionary.

        Args:
            data: The dictionary containing PMC data.

        Returns:
            A PMCResult instance.
        """
        return cls(
            ctl=data["ctl"],
            atl=data["atl"],
            tsb=data["tsb"],
        )
