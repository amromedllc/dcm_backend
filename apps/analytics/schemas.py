from datetime import date as Date, datetime
from typing import Any, Literal
from ninja import Schema
from pydantic import Field


class ObservationWindowSchema(Schema):
    session_id: int
    daily: float | None
    weekly: float | None
    monthly: float | None
    session: float | None


class ReplaySessionSchema(Schema):
    id: int
    label: str
    started_at: datetime
    status: str


class ReplayTargetSchema(Schema):
    id: int
    name: str
    sub_item_key: str


class ReplayFrameSchema(Schema):
    target_type: str = ''
    is_step: bool = False
    hinted_prompt_level_label: str | None = None
    prompt_success: bool | None = None
    session_id: int | None = None
    session_label: str = ''
    session_status: str = ''
    id: str
    occurred_at: datetime
    label: str
    trial_number: int | None
    response_score: int | None
    success: bool | None
    value: float | None
    numerator: float
    denominator: float | None
    total_trials: int
    duration_seconds: float | None


class ReplayMeasurementSchema(Schema):
    value: str
    label: str


class AnalyticsReplaySchema(Schema):
    graph_metrics: list[ReplayMeasurementSchema] = Field(default_factory=list)
    y_metric: str = 'configured'
    recorded_measurement: str = ''
    all_sessions: bool = False
    measurement_options: list[ReplayMeasurementSchema] = Field(default_factory=list)
    excluded_measurement_sessions: int = 0
    sessions: list[ReplaySessionSchema]
    session_id: int | None
    session_status: str | None
    sessions_limited: bool
    targets: list[ReplayTargetSchema]
    target_id: int | None
    sub_item_key: str
    measurement: str
    measurement_label: str
    measurement_unit: str
    frames: list[ReplayFrameSchema]


class TrialDataPointSchema(Schema):
    hinted_prompt_level_label: str | None = None
    rating_sum: float = 0
    rating_count: int = 0
    prompt_success_count: int = 0
    prompt_scored_count: int = 0
    response_score: int | None = None
    prompt_level_label: str | None = None
    trial_id: int | None = None
    trial_number: int | None = None
    recorded_at: datetime | None = None
    date: Date
    session_id: int | None = None
    session_label: str | None = None
    target_id: int | str
    target_name: str
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    total_trials: int
    correct_count: int
    pct_correct: float
    measurement: str = 'percent_correct'
    duration_count: int = 0
    total_duration_seconds: float = 0
    min_duration_seconds: float | None = None
    max_duration_seconds: float | None = None
    duration_seconds: float
    observation_seconds: float | None = None
    observation_windows: list[ObservationWindowSchema] = Field(default_factory=list)
    prompt_level_sum: float = 0.0
    prompt_level_count: int = 0


class BehaviorDataPointSchema(Schema):
    session_id: int | None = None
    session_label: str | None = None
    date: Date
    target_id: int
    target_name: str
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    frequency: int
    total_duration_seconds: int
    min_duration_seconds: float = 0.0
    max_duration_seconds: float = 0.0
    avg_duration_seconds: float = 0.0
    measurement: str = ''
    duration_count: int = 0
    observation_seconds: float | None = None
    observation_windows: list[ObservationWindowSchema] = Field(default_factory=list)
    measurement_value: float | None = None
    measurement_label: str = 'Frequency'
    measurement_unit: str = 'count'


class ABCDataPointSchema(Schema):
    date: Date
    series_id: str
    series_name: str
    count: int
    total_duration_seconds: int


class AssessmentRecordSchema(Schema):
    id: int
    external_client_id: int
    assessment_name: str
    domain: str
    metric: str
    assessed_on: Date
    score: float
    max_score: float | None
    notes: str
    created_at: datetime
    updated_at: datetime


class AssessmentRecordCreateRequest(Schema):
    assessment_name: str
    domain: str = ''
    metric: str = ''
    assessed_on: Date
    score: float
    max_score: float | None = None
    notes: str = ''


class AssessmentDataPointSchema(Schema):
    date: Date
    series_id: str
    series_name: str
    score: float
    max_score: float | None
    pct_score: float | None


class TargetSummarySchema(Schema):
    target_id: int
    target_name: str
    status: str
    phase: str | None
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    total_trials: int
    total_sessions: int
    avg_pct_correct: float
    last_session_date: Date | None
    trend: str


class ProgramSummarySchema(Schema):
    program_id: int
    date_from: Date
    date_to: Date
    targets: list[TargetSummarySchema]
    mastery_criteria_pct: int | None = None
    mastery_criteria_value: float | None = None
    mastery_criteria_metric: str | None = None
    mastery_criteria_varies: bool = False


class ModuleSummarySchema(Schema):
    module_id: int
    module_name: str
    date_from: Date
    date_to: Date
    targets: list[TargetSummarySchema]


# ---------------------------------------------------------------------------
# Graph annotations
# ---------------------------------------------------------------------------

class GraphAnnotationSchema(Schema):
    id: int
    program_id: int
    target_id: int | None
    annotation_type: str
    date: Date
    end_date: Date | None
    label: str
    color: str
    style: str
    notes: str
    created_at: datetime


class GraphAnnotationCreateRequest(Schema):
    target_id: int | None = None
    annotation_type: str
    date: Date
    end_date: Date | None = None
    label: str
    color: str = '#666666'
    style: str = 'solid'
    notes: str = ''


class GraphAnnotationUpdateRequest(Schema):
    date: Date | None = None
    end_date: Date | None = None
    label: str | None = None
    color: str | None = None
    style: str | None = None
    notes: str | None = None


# ---------------------------------------------------------------------------
# Client-level annotations (Progress screen mastery chart)
# ---------------------------------------------------------------------------

class ClientAnnotationSchema(Schema):
    id: int
    external_client_id: int
    date: Date
    label: str
    color: str
    style: str
    notes: str
    created_at: datetime


class ClientAnnotationCreateRequest(Schema):
    date: Date
    label: str
    color: str = '#666666'
    style: str = 'solid'
    notes: str = ''


class ClientAnnotationUpdateRequest(Schema):
    date: Date | None = None
    label: str | None = None
    color: str | None = None
    style: str | None = None
    notes: str | None = None


# ---------------------------------------------------------------------------
# Saved insights graphs
# ---------------------------------------------------------------------------

class SavedInsightGraphSchema(Schema):
    id: int
    external_client_id: int | None
    program_id: int | None
    name: str
    config: dict[str, Any]
    visibility: str
    roles: list[str]
    is_default: bool
    display_order: int
    created_by_id: int | None
    is_mine: bool
    created_at: datetime
    updated_at: datetime


class SavedInsightGraphCreateRequest(Schema):
    external_client_id: int | None = None
    program_id: int | None = None
    name: str
    config: dict[str, Any]
    visibility: str = 'private'
    roles: list[str] = []
    is_default: bool = False
    display_order: int = 0


class SavedInsightGraphUpdateRequest(Schema):
    name: str | None = None
    config: dict[str, Any] | None = None
    visibility: str | None = None
    roles: list[str] | None = None
    is_default: bool | None = None
    display_order: int | None = None


class TargetBaselineSchema(Schema):
    target_id: int
    target_name: str
    sessions_used: int
    total_trials: int
    correct_trials: int
    percent_correct: float
    first_date: Date
    last_date: Date


class ClientReportDraftSchema(Schema):
    data: dict[str, Any] | None = None
    status: str = 'draft'
    updated_at: datetime | None = None
    updated_by_name: str | None = None


class ClientReportDraftSaveRequest(Schema):
    data: dict[str, Any]


class DurationOccurrenceSchema(Schema):
    session_id: int
    session_label: str = ''
    started_at: datetime
    target_id: int
    target_name: str
    index: int
    duration_seconds: int
    meets_criteria: bool | None = None


class AssessmentSkillSummarySchema(Schema):
    target_id: int
    target_name: str
    latest_pct: float | None = None
    previous_pct: float | None = None
    change: float | None = None
    last_date: Date | None = None
    sessions_scored: int = 0


class AssessmentAreaSummarySchema(Schema):
    module_id: int | None = None
    module_name: str
    total_skills: int
    scored_skills: int
    latest_avg_pct: float | None = None
    change: float | None = None
    last_date: Date | None = None
    skills: list[AssessmentSkillSummarySchema]


class AssessmentProgramSummarySchema(Schema):
    program_id: int
    areas: list[AssessmentAreaSummarySchema]


class ScatterplotCellSchema(Schema):
    weekday: int  # Monday=0, Sunday=6
    minute_of_day: int
    count: int | None
    observation_state: Literal['unobserved', 'partial', 'observed']
    observed_seconds: float
    expected_seconds: float


class ScatterplotSchema(Schema):
    date_from: Date
    date_to: Date
    timezone: str
    bin_minutes: int
    total_occurrences: int
    total_observed_seconds: float
    cells: list[ScatterplotCellSchema]
