from datetime import date, datetime
from typing import Annotated, Any
from ninja import Schema
from pydantic import Field, field_validator

from shared.schema_types import NameStr200, NonEmptyStr, SlugStr
from .models import Program, Target, PromptingTemplate, ProgramDataField, Lesson, SubTargetMeasurementType
from .services import validate_auto_open_config


# ---------------------------------------------------------------------------
# Workflow templates
# ---------------------------------------------------------------------------

class WorkflowPhaseSchema(Schema):
    phase: str
    criteria: dict[str, Any] = {}
    on_success: str | None = None
    on_regression: str | None = None


class WorkflowTemplateSchema(Schema):
    id: int
    name: str
    description: str
    phases: list[dict[str, Any]]
    is_org_default: bool
    is_active: bool
    created_at: datetime


def _require_phase_keys(phases: list[dict] | None) -> list[dict] | None:
    if phases is None:
        return None
    for p in phases:
        if not isinstance(p, dict) or not str(p.get('phase') or '').strip():
            raise ValueError('each phase must be an object with a non-empty "phase" key')
        validate_auto_open_config(p)
    return phases


class WorkflowTemplateCreateRequest(Schema):
    name: NonEmptyStr
    description: str = ''
    phases: list[dict[str, Any]] = Field(min_length=1)
    is_org_default: bool = False
    is_active: bool = True

    @field_validator('phases')
    @classmethod
    def _check_phases(cls, v):
        return _require_phase_keys(v)


class WorkflowTemplateUpdateRequest(Schema):
    name: NonEmptyStr | None = None
    description: str | None = None
    phases: list[dict[str, Any]] | None = Field(default=None, min_length=1)
    is_org_default: bool | None = None
    is_active: bool | None = None

    @field_validator('phases')
    @classmethod
    def _check_phases(cls, v):
        return _require_phase_keys(v)


# ---------------------------------------------------------------------------
# Prompting templates
# ---------------------------------------------------------------------------

class PromptingLevelSchema(Schema):
    label: NonEmptyStr
    # Stored on TrialEvent.response_score. Defaults to 1/0 for old clients, but
    # can now be configured as a prompt-level weight.
    score: int = 0
    weight: int | None = Field(default=None, ge=0)
    color: str
    abbreviation: str
    is_success: bool = False
    exclude_from_fading: bool = False


class PromptingTemplateSchema(Schema):
    id: int
    name: str
    description: str
    levels: list[dict[str, Any]]
    outcome_measurement: str = 'binary'
    fading_hint_mode: str = 'none'
    fading_hint_settings: dict[str, Any] = {}
    is_org_default: bool
    is_locked: bool = False
    created_at: datetime


def _normalize_levels(levels: list[PromptingLevelSchema] | None) -> list[PromptingLevelSchema] | None:
    """Exactly one level must be marked is_success (there's no separate score
    field anymore for admins to fall back on to signal "this one is correct").
    Normalizes score to the configured weight. Old clients that do not send a
    weight keep the previous 1/0 behavior."""
    if levels is None:
        return None
    success_count = sum(1 for lvl in levels if lvl.is_success)
    if success_count > 1:
        raise ValueError('Only one prompt level can be marked as the successful outcome')
    for lvl in levels:
        if lvl.weight is None:
            lvl.weight = 1 if lvl.is_success else 0
        lvl.score = lvl.weight
    return levels


class PromptingTemplateCreateRequest(Schema):
    name: NonEmptyStr
    description: str = ''
    levels: list[PromptingLevelSchema] = Field(min_length=1)
    outcome_measurement: PromptingTemplate.OutcomeMeasurement = PromptingTemplate.OutcomeMeasurement.BINARY
    fading_hint_mode: PromptingTemplate.FadingHintMode = PromptingTemplate.FadingHintMode.NONE
    fading_hint_settings: dict[str, Any] = {}
    is_org_default: bool = False
    is_locked: bool = False

    @field_validator('levels')
    @classmethod
    def _check_levels(cls, v):
        return _normalize_levels(v)


class PromptingTemplateUpdateRequest(Schema):
    name: NonEmptyStr | None = None
    description: str | None = None
    levels: list[PromptingLevelSchema] | None = Field(default=None, min_length=1)
    outcome_measurement: PromptingTemplate.OutcomeMeasurement | None = None
    fading_hint_mode: PromptingTemplate.FadingHintMode | None = None
    fading_hint_settings: dict[str, Any] | None = None
    is_org_default: bool | None = None
    is_locked: bool | None = None

    @field_validator('levels')
    @classmethod
    def _check_levels(cls, v):
        return _normalize_levels(v)


# ---------------------------------------------------------------------------
# Fading templates
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Programs
# ---------------------------------------------------------------------------

class ProgramCodeSchema(Schema):
    """Read-only code derived from the database-assigned identity."""
    code: str

    @staticmethod
    def resolve_code(obj):
        record_id = obj['id'] if isinstance(obj, dict) else obj.id
        return f'PRG-{record_id:04d}'


class TargetCodeSchema(Schema):
    code: str

    @staticmethod
    def resolve_code(obj):
        record_id = obj['id'] if isinstance(obj, dict) else obj.id
        return f'TAR-{record_id:04d}'


class TargetSummarySchema(TargetCodeSchema):
    setting_ids: list[int] = []
    id: int
    name: str
    status: str
    measurement_type: str = ''
    measurement: str = ''
    timer_type: str = ''
    timer_duration_seconds: int | None = None
    display_order: int
    is_visible_to_staff: bool
    # Central Library targets only — whether this target is already copied
    # into the caller's linked org program.
    already_copied: bool = False


class ProgramMaterialSchema(Schema):
    id: int
    program_id: int
    title: str
    material_type: str
    file_url: str
    content_type: str
    file_size: int
    uploaded_by: str | None = None
    created_at: datetime


class ProgramSchema(ProgramCodeSchema):
    id: int
    client_id: int | None = None
    is_locked: bool = False
    name: str
    category: str
    status: str
    phase: str = 'active'
    treatment_area: str = ''
    tags: list[str] = []
    baseline_notes: str = ''
    objective: str = ''
    instructions: str = ''
    instructions_html: str = ''
    professional_instructions_html: str = ''
    custom_field_values: dict[str, Any] = {}
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    workflow_template_id: int | None = None
    image_url: str | None = None
    display_order: int
    last_run_at: datetime | None = None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    targets: list[TargetSummarySchema] = []
    materials: list[ProgramMaterialSchema] = []


class ProgramListSchema(ProgramCodeSchema):
    id: int
    client_id: int
    name: str
    category: str
    status: str
    phase: str = 'active'
    treatment_area: str = ''
    tags: list[str] = []
    baseline_notes: str = ''
    objective: str = ''
    instructions: str = ''
    instructions_html: str = ''
    professional_instructions_html: str = ''
    custom_field_values: dict[str, Any] = {}
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    workflow_template_id: int | None = None
    image_url: str | None = None
    display_order: int
    last_run_at: datetime | None = None
    target_count: int = 0
    target_status_counts: dict[str, int] = {}
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ProgramCreateRequest(Schema):
    client_id: int
    name: NameStr200
    category: Program.Category = Program.Category.SKILL_ACQUISITION
    phase: Program.Phase = Program.Phase.ACTIVE
    treatment_area: str = Field(default='', max_length=200)
    tags: list[Annotated[str, Field(max_length=100)]] = Field(default=[], max_length=50)
    baseline_notes: str = Field(default='', max_length=50000)
    objective: str = Field(default='', max_length=50000)
    instructions: str = Field(default='', max_length=50000)
    instructions_html: str = Field(default='', max_length=50000)
    professional_instructions_html: str = Field(default='', max_length=50000)
    custom_field_values: dict[str, Any] = {}
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    workflow_template_id: int | None = None
    display_order: int = Field(default=0, ge=0)
    # Required for every category except Instructions Only; created together with the program.
    targets: list['TargetCreateRequest'] = []


class ProgramUpdateRequest(Schema):
    name: NameStr200 | None = None
    category: Program.Category | None = None
    status: Program.Status | None = None
    phase: Program.Phase | None = None
    treatment_area: str | None = Field(default=None, max_length=200)
    tags: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=50)
    baseline_notes: str | None = Field(default=None, max_length=50000)
    objective: str | None = Field(default=None, max_length=50000)
    instructions: str | None = Field(default=None, max_length=50000)
    instructions_html: str | None = Field(default=None, max_length=50000)
    professional_instructions_html: str | None = Field(default=None, max_length=50000)
    custom_field_values: dict[str, Any] | None = None
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] | None = None
    workflow_template_id: int | None = None
    display_order: int | None = Field(default=None, ge=0)


# ---------------------------------------------------------------------------
# Modules / Submodules
# ---------------------------------------------------------------------------

class ProgramSubmoduleSchema(Schema):
    id: int
    module_id: int
    name: str
    display_order: int
    target_count: int = 0
    created_at: datetime
    updated_at: datetime


class ProgramModuleSchema(Schema):
    id: int
    program_id: int
    name: str
    display_order: int
    target_count: int = 0
    submodules: list[ProgramSubmoduleSchema] = []
    created_at: datetime
    updated_at: datetime


class ProgramModuleRequest(Schema):
    name: NonEmptyStr
    display_order: int = Field(default=0, ge=0)


class ProgramSubmoduleRequest(Schema):
    name: NonEmptyStr
    display_order: int = Field(default=0, ge=0)


class TargetSchema(TargetCodeSchema):
    data_definition_locked: bool = False
    id: int
    program_id: int
    name: str
    measurement_type: str
    measurement: str = ''
    timer_type: str = ''
    timer_duration_seconds: int | None = None
    # Each sub_item (step) may carry: measurement_type ('discrete_trial' |
    # 'duration'), measurement, prompting_template_id, workflow_template_id,
    # in addition to key/label/status.
    sub_items: list[dict] = []
    sub_item_progression: str = 'forward'
    default_sub_measurement_type: str = 'discrete_trial'
    default_sub_measurement: str = ''
    default_sub_prompting_template_id: int | None = None
    default_sub_workflow_template_id: int | None = None
    prompting_template_id: int | None
    workflow_template_id: int | None
    maintenance_episodes_completed: int
    sd_text: str
    teaching_instructions: str
    instructions_html: str = ''
    interval_seconds: int = 60
    interval_sync_with_session: bool = False
    interval_warn_before_end: bool = False
    interval_pause_on_warning: bool = False
    interval_warn_seconds_before: int = 10
    interval_warning_sound: str = ''
    status: str
    mastery_mode: str
    current_prompt_level_index: int
    display_order: int
    is_visible_to_staff: bool
    module_id: int | None = None
    submodule_id: int | None = None
    last_run_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------
class TargetCreateRequest(Schema):
    name: NameStr200
    # Plain str (not the enum) so legacy values on existing rows don't 422 an
    # otherwise-unrelated edit; the API validates it (see _validate_measurement_type).
    measurement_type: str = Target.MeasurementType.DISCRETE_TRIAL.value
    # Blank = resolve server-side to the default for measurement_type. A value
    # that is invalid for the chosen measurement_type is a 400 (see api.py).
    measurement: str = ''
    timer_type: str = ''
    timer_duration_seconds: int | None = None
    sub_items: list[dict] = []
    sub_item_progression: Target.SubItemProgression = Target.SubItemProgression.FORWARD
    default_sub_measurement_type: str = 'discrete_trial'
    default_sub_measurement: str = ''
    default_sub_prompting_template_id: int | None = None
    default_sub_workflow_template_id: int | None = None
    prompting_template_id: int | None = None
    workflow_template_id: int | None = None
    sd_text: str = ''
    teaching_instructions: str = ''
    instructions_html: str = Field(default='', max_length=50000)
    interval_seconds: int = Field(default=60, ge=1)
    interval_sync_with_session: bool = False
    interval_warn_before_end: bool = False
    interval_pause_on_warning: bool = False
    interval_warn_seconds_before: int = Field(default=10, ge=0)
    interval_warning_sound: str = ''
    status: str = ''  # empty = resolve server-side to the org's default TargetStatus
    mastery_mode: Target.MasteryMode = Target.MasteryMode.MANUAL
    display_order: int = Field(default=0, ge=0)
    is_visible_to_staff: bool = True
    module_id: int | None = None
    submodule_id: int | None = None


class TargetUpdateRequest(Schema):
    name: NameStr200 | None = None
    measurement_type: str | None = None
    measurement: str | None = None
    timer_type: str | None = None
    timer_duration_seconds: int | None = None
    sub_items: list[dict] | None = None
    sub_item_progression: Target.SubItemProgression | None = None
    default_sub_measurement_type: str | None = None
    default_sub_measurement: str | None = None
    default_sub_prompting_template_id: int | None = None
    default_sub_workflow_template_id: int | None = None
    prompting_template_id: int | None = None
    workflow_template_id: int | None = None
    sd_text: str | None = None
    teaching_instructions: str | None = None
    instructions_html: str | None = Field(default=None, max_length=50000)
    interval_seconds: int | None = Field(default=None, ge=1)
    interval_sync_with_session: bool | None = None
    interval_warn_before_end: bool | None = None
    interval_pause_on_warning: bool | None = None
    interval_warn_seconds_before: int | None = Field(default=None, ge=0)
    interval_warning_sound: str | None = None
    status: str | None = None
    mastery_mode: Target.MasteryMode | None = None
    current_prompt_level_index: int | None = Field(default=None, ge=0)
    display_order: int | None = Field(default=None, ge=0)
    is_visible_to_staff: bool | None = None
    module_id: int | None = None
    submodule_id: int | None = None


class BulkUpdateTargetsRequest(Schema):
    """Update a specific subset of fields across multiple targets at once."""
    target_ids: list[int]
    # Only fields present (non-null) will be written — preserves other fields
    name: NonEmptyStr | None = None
    mastery_mode: Target.MasteryMode | None = None
    status: str | None = None
    measurement_type: str | None = None
    measurement: str | None = None
    timer_type: str | None = None
    timer_duration_seconds: int | None = None
    sd_text: str | None = None
    teaching_instructions: str | None = None
    prompting_template_id: int | None = None
    workflow_template_id: int | None = None
    is_visible_to_staff: bool | None = None


class BulkUpdateResult(Schema):
    updated_count: int
    target_ids: list[int]


class ReorderTargetsRequest(Schema):
    ordered_ids: list[int]


class ReorderModulesRequest(Schema):
    ordered_ids: list[int]


class ReorderSubmodulesRequest(Schema):
    ordered_ids: list[int]


# ---------------------------------------------------------------------------
# Lessons
# ---------------------------------------------------------------------------

class LessonProgramSchema(Schema):
    id: int
    program_id: int
    program_name: str
    display_order: int
    is_pinned: bool = False


class LessonSchema(Schema):
    id: int
    client_id: int
    name: str
    therapist_message: str = ''
    lesson_type: str
    is_active: bool
    is_reusable: bool
    is_default: bool
    programs: list[LessonProgramSchema] = []
    created_at: datetime
    updated_at: datetime


class LessonCreateRequest(Schema):
    client_id: int
    name: NonEmptyStr
    therapist_message: str = ''
    lesson_type: Lesson.LessonType = Lesson.LessonType.OPEN
    program_ids: list[int] = []
    pinned_program_ids: list[int] = []
    is_default: bool = False


class LessonUpdateRequest(Schema):
    name: NonEmptyStr | None = None
    therapist_message: str | None = None
    lesson_type: Lesson.LessonType | None = None
    is_active: bool | None = None
    is_default: bool | None = None
    program_ids: list[int] | None = None
    pinned_program_ids: list[int] | None = None


class AddProgramToLessonRequest(Schema):
    program_id: int
    display_order: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# Org-level program templates (facility-wide library)
# ---------------------------------------------------------------------------

class OrgProgramSchema(ProgramCodeSchema):
    setting_ids: list[int] = []
    configuration: dict[str, Any] = {}
    id: int
    is_template: bool
    is_locked: bool = False
    name: str
    category: str
    status: str
    phase: str
    treatment_area: str
    tags: list[str]
    objective: str
    instructions: str
    instructions_html: str = ''
    professional_instructions_html: str = ''
    custom_field_values: dict[str, Any] = {}
    prompting_template_id: int | None = None
    workflow_template_id: int | None = None
    folder_id: int | None = None
    image_url: str | None = None
    already_imported: bool = False
    # Central Library programs only — how many of target_count are already
    # copied into the caller's linked org program (0 for org's own programs).
    imported_target_count: int = 0
    display_order: int
    target_count: int = 0
    targets: list[TargetSummarySchema] = []
    created_at: datetime
    updated_at: datetime


class OrgProgramCreateRequest(Schema):
    name: NameStr200
    category: Program.Category = Program.Category.SKILL_ACQUISITION
    phase: Program.Phase = Program.Phase.ACTIVE
    treatment_area: str = Field(default='', max_length=200)
    tags: list[Annotated[str, Field(max_length=100)]] = Field(default=[], max_length=50)
    objective: str = Field(default='', max_length=50000)
    instructions: str = Field(default='', max_length=50000)
    instructions_html: str = Field(default='', max_length=50000)
    professional_instructions_html: str = Field(default='', max_length=50000)
    custom_field_values: dict[str, Any] = {}
    prompting_template_id: int | None = None
    workflow_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    baseline_notes: str = Field(default='', max_length=50000)
    display_order: int = Field(default=0, ge=0)
    # Required for every category except Instructions Only; created together with the program.
    targets: list['TargetCreateRequest'] = []


class AssignOrgProgramRequest(Schema):
    client_id: int


class AssignOrgProgramBulkRequest(Schema):
    client_ids: list[int] = Field(min_length=1, max_length=200)


class DuplicateOrgProgramRequest(Schema):
    name: str | None = Field(default=None, max_length=200)


class SetOrgProgramLockRequest(Schema):
    locked: bool


# ---------------------------------------------------------------------------
# Org program folders (Program Management → Organization tab)
# ---------------------------------------------------------------------------

class ProgramFolderSchema(Schema):
    id: int
    name: str
    display_order: int
    program_count: int = 0
    created_at: datetime
    updated_at: datetime


class ProgramFolderRequest(Schema):
    name: NonEmptyStr
    display_order: int = Field(default=0, ge=0)


class SetProgramFolderRequest(Schema):
    folder_id: int | None = None


# ---------------------------------------------------------------------------
# Saved table views (Programs table — filters/group-by/columns)
# ---------------------------------------------------------------------------

class SavedTableViewSchema(Schema):
    id: int
    table_key: str
    name: str
    config: dict
    visibility: str
    roles: list[str]
    display_order: int
    created_by_id: int | None = None
    is_mine: bool = False
    created_at: datetime
    updated_at: datetime


class SavedTableViewCreateRequest(Schema):
    table_key: NonEmptyStr
    name: NonEmptyStr
    config: dict = {}
    visibility: str = 'private'
    roles: list[str] = []
    display_order: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# Central Library folders (platform-owned, read-only for orgs)
# ---------------------------------------------------------------------------

class CentralProgramFolderSchema(Schema):
    id: int
    name: str
    display_order: int
    program_count: int = 0


class ImportCentralFolderResult(Schema):
    folder_id: int
    folder_name: str
    imported_count: int
    skipped_count: int


class CentralProgramFolderRequest(Schema):
    name: NonEmptyStr
    display_order: int = Field(default=0, ge=0)


class CentralProgramConfiguration(Schema):
    model_config = {'extra': 'forbid'}
    baseline_notes: str = Field(default='', max_length=50000)
    instructions_html: str = Field(default='', max_length=50000)
    professional_instructions_html: str = Field(default='', max_length=50000)
    hidden_prompt_level_labels: list[str] = []
    custom_field_values: dict[str, str | bool] = {}


class CentralTargetConfiguration(Schema):
    model_config = {'extra': 'forbid'}
    mastery_mode: Target.MasteryMode = Target.MasteryMode.MANUAL
    instructions_html: str = Field(default='', max_length=50000)
    sub_item_progression: Target.SubItemProgression = Target.SubItemProgression.FORWARD
    default_sub_measurement_type: SubTargetMeasurementType = SubTargetMeasurementType.DISCRETE_TRIAL
    default_sub_measurement: str = ''
    interval_seconds: int = Field(default=60, ge=1)
    interval_sync_with_session: bool = False
    interval_warn_before_end: bool = False
    interval_pause_on_warning: bool = False
    interval_warn_seconds_before: int = Field(default=10, ge=0)
    interval_warning_sound: str = ''


class CentralProgramRequest(Schema):
    targets: list['CentralTargetRequest'] = Field(default_factory=list, max_length=500)
    setting_ids: list[int] = []
    configuration: CentralProgramConfiguration = Field(default_factory=CentralProgramConfiguration)
    name: NonEmptyStr
    category: str = 'skill_acquisition'
    phase: str = 'teaching'
    status: str = 'active'
    treatment_area: str = ''
    tags: list[str] = []
    objective: str = ''
    instructions: str = ''
    folder_id: int | None = None
    display_order: int = Field(default=0, ge=0)


class CentralProgramUpdateRequest(Schema):
    setting_ids: list[int] | None = None
    configuration: CentralProgramConfiguration | None = None
    name: NonEmptyStr | None = None
    category: str | None = None
    phase: str | None = None
    status: str | None = None
    treatment_area: str | None = None
    tags: list[str] | None = None
    objective: str | None = None
    instructions: str | None = None
    folder_id: int | None = None
    display_order: int | None = Field(default=None, ge=0)


class CentralTargetSchema(TargetCodeSchema):
    setting_ids: list[int] = []
    configuration: dict[str, Any] = {}
    id: int
    program_id: int
    name: str
    measurement_type: str
    measurement: str
    timer_type: str
    timer_duration_seconds: int | None = None
    sub_items: list[dict]
    sd_text: str
    teaching_instructions: str
    prompting_levels: list[dict]
    display_order: int
    is_visible_to_staff: bool


class CentralTargetRequest(Schema):
    setting_ids: list[int] = []
    configuration: CentralTargetConfiguration = Field(default_factory=CentralTargetConfiguration)
    name: NonEmptyStr
    measurement_type: str = 'discrete_trial'
    measurement: str = ''
    timer_type: str = ''
    timer_duration_seconds: int | None = None
    sub_items: list[dict] = []
    sd_text: str = ''
    teaching_instructions: str = ''
    prompting_levels: list[dict] = []
    display_order: int = Field(default=0, ge=0)
    is_visible_to_staff: bool = True


class CentralTargetUpdateRequest(Schema):
    setting_ids: list[int] | None = None
    configuration: CentralTargetConfiguration | None = None
    name: NonEmptyStr | None = None
    measurement_type: str | None = None
    measurement: str | None = None
    timer_type: str | None = None
    timer_duration_seconds: int | None = None
    sub_items: list[dict] | None = None
    sd_text: str | None = None
    teaching_instructions: str | None = None
    prompting_levels: list[dict] | None = None
    display_order: int | None = Field(default=None, ge=0)
    is_visible_to_staff: bool | None = None


class KnowledgeBaseTopicSchema(Schema):
    id: int
    title: str
    summary: str
    items: list[str]
    video_url: str | None = None
    video_content_type: str = ''
    video_size: int = 0
    display_order: int


class KnowledgeBaseModuleSchema(Schema):
    id: int
    slug: str
    title: str
    path: str
    icon: str
    overview: str
    video_url: str | None = None
    video_content_type: str = ''
    video_size: int = 0
    audience: list[str]
    display_order: int
    is_active: bool = True
    updated_at: datetime
    topics: list[KnowledgeBaseTopicSchema]


class KnowledgeBaseMediaSchema(Schema):
    url: str
    kind: str
    content_type: str


class KnowledgeBaseModuleRequest(Schema):
    slug: SlugStr
    title: NonEmptyStr
    path: str = ''
    icon: str = 'book'
    overview: NonEmptyStr
    audience: list[str] = []
    display_order: int = Field(default=0, ge=0)
    is_active: bool = True


class KnowledgeBaseModuleUpdateRequest(Schema):
    slug: SlugStr | None = None
    title: NonEmptyStr | None = None
    path: str | None = None
    icon: str | None = None
    overview: NonEmptyStr | None = None
    audience: list[str] | None = None
    display_order: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


class KnowledgeBaseTopicRequest(Schema):
    title: NonEmptyStr
    summary: str = ''
    items: list[str] = []
    display_order: int = Field(default=0, ge=0)
    is_active: bool = True


class KnowledgeBaseTopicUpdateRequest(Schema):
    title: NonEmptyStr | None = None
    summary: str | None = None
    items: list[str] | None = None
    display_order: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# Treatment Areas
# ---------------------------------------------------------------------------

class TreatmentAreaSchema(Schema):
    id: int
    name: str
    description: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class TreatmentAreaRequest(Schema):
    name: NonEmptyStr
    description: str = ''
    is_active: bool = True


# ---------------------------------------------------------------------------
# Program Tags
# ---------------------------------------------------------------------------

class ProgramTagSchema(Schema):
    id: int
    name: str
    color: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ProgramTagRequest(Schema):
    name: NonEmptyStr
    color: str = '#6366f1'
    is_active: bool = True


# ---------------------------------------------------------------------------
# Target Statuses
# ---------------------------------------------------------------------------

class TargetStatusSchema(Schema):
    id: int
    key: str
    label: str
    color: str
    icon: str
    is_staff_visible: bool
    is_default: bool
    is_active: bool
    display_order: int
    created_at: datetime
    updated_at: datetime


class TargetStatusRequest(Schema):
    key: SlugStr
    label: NonEmptyStr
    color: str = '#6366f1'
    icon: str = 'circle'
    is_staff_visible: bool = False
    is_default: bool = False
    is_active: bool = True
    display_order: int = Field(default=0, ge=0)


class TargetStatusUpdateRequest(Schema):
    label: NonEmptyStr | None = None
    color: str | None = None
    icon: str | None = None
    is_staff_visible: bool | None = None
    is_default: bool | None = None
    is_active: bool | None = None
    display_order: int | None = Field(default=None, ge=0)


# ---------------------------------------------------------------------------
# Program Data Fields
# ---------------------------------------------------------------------------

class ProgramDataFieldSchema(Schema):
    id: int
    name: str
    field_type: str
    field_location: str
    enable_on_all_programs: bool = True
    enable_on_program_templates: bool = False
    program_template_ids: list[int] = []
    show_in_client_sessions: bool = False
    display_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ProgramDataFieldRequest(Schema):
    name: NonEmptyStr
    field_type: ProgramDataField.FieldType = ProgramDataField.FieldType.TEXT
    field_location: ProgramDataField.FieldLocation = ProgramDataField.FieldLocation.TREATMENT_TAB
    enable_on_all_programs: bool = True
    enable_on_program_templates: bool = False
    program_template_ids: list[int] = []
    show_in_client_sessions: bool = False
    display_order: int = Field(default=0, ge=0)
    is_active: bool = True


# ---------------------------------------------------------------------------
# Target audit history
# ---------------------------------------------------------------------------

class TargetStatusChangeSchema(Schema):
    id: int
    from_status: str
    to_status: str
    trigger: str
    session_run_id: int | None
    changed_by: str | None
    created_at: datetime


class ClientTargetStatusChangeSchema(TargetStatusChangeSchema):
    target_id: int
    target_name: str
    program_id: int
    program_name: str


class TargetPromptLevelChangeSchema(Schema):
    id: int
    from_level_index: int
    to_level_index: int
    from_level_label: str
    to_level_label: str
    trigger: str
    session_run_id: int | None
    changed_by: str | None
    created_at: datetime


class ClientProgramAuditSchema(Schema):
    id: int
    model: str
    object_id: str
    object_repr: str
    action: str
    actor_email: str
    changes: dict
    timestamp: datetime


class ChangelogEntrySchema(Schema):
    id: int
    version: str
    title: str
    release_date: date
    body: str
    is_published: bool = True


class ChangelogEntryRequest(Schema):
    version: str = ''
    title: NonEmptyStr
    release_date: date
    body: str = ''
    is_published: bool = True


class ChangelogEntryUpdateRequest(Schema):
    version: str | None = None
    title: NonEmptyStr | None = None
    release_date: date | None = None
    body: str | None = None
    is_published: bool | None = None


# ---------------------------------------------------------------------------
# Program prototypes
# ---------------------------------------------------------------------------

class ProgramPrototypeSchema(Schema):
    id: int
    name: str
    description: str = ''
    category: str
    treatment_area: str = ''
    tags: list[str] = []
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    workflow_template_id: int | None = None
    baseline_notes: str = ''
    objective: str = ''
    instructions_html: str = ''
    professional_instructions_html: str = ''
    display_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ProgramPrototypeRequest(Schema):
    name: NonEmptyStr
    description: str = ''
    category: Program.Category = Program.Category.SKILL_ACQUISITION
    treatment_area: str = ''
    tags: list[str] = []
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] = []
    workflow_template_id: int | None = None
    baseline_notes: str = ''
    objective: str = ''
    instructions_html: str = ''
    professional_instructions_html: str = ''
    display_order: int = Field(default=0, ge=0)
    is_active: bool = True


class ProgramPrototypeUpdateRequest(Schema):
    name: NonEmptyStr | None = None
    description: str | None = None
    category: Program.Category | None = None
    treatment_area: str | None = None
    tags: list[str] | None = None
    prompting_template_id: int | None = None
    hidden_prompt_level_labels: list[str] | None = None
    workflow_template_id: int | None = None
    baseline_notes: str | None = None
    objective: str | None = None
    instructions_html: str | None = None
    professional_instructions_html: str | None = None
    display_order: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# AI-drafted assessments
# ---------------------------------------------------------------------------

class AssessmentDraftRequest(Schema):
    description: str


class AssessmentDraftAreaSchema(Schema):
    name: str
    skills: list[str]


class AssessmentDraftSchema(Schema):
    name: str
    objective: str = ''
    areas: list[AssessmentDraftAreaSchema]


# ---------------------------------------------------------------------------
# AI-drafted programs
# ---------------------------------------------------------------------------

class ProgramDraftRequest(Schema):
    description: str


class ProgramDraftTargetSchema(Schema):
    name: str
    measurement_type: str


class ProgramDraftSchema(Schema):
    name: str
    category: str
    treatment_area: str = ''
    tags: list[str] = []
    objective: str = ''
    instructions_html: str = ''
    targets: list[ProgramDraftTargetSchema] = []


# The create requests above embed TargetCreateRequest, which is defined further down.
ProgramCreateRequest.model_rebuild()
OrgProgramCreateRequest.model_rebuild()

CentralProgramRequest.model_rebuild()


# ---------------------------------------------------------------------------
# Rule simulator
# ---------------------------------------------------------------------------

class SimulatedTrialSchema(Schema):
    trial_number: int
    response_score: int = 0
    sub_item_key: str | None = None
    value_seconds: float | None = None
    prompt_level_label: str | None = None


class SimulatedBehaviorMetricSchema(Schema):
    sample_count: int
    value: float | None = None


class SimulatedSessionSchema(Schema):
    trials: list[SimulatedTrialSchema] = []
    behavior_metric: SimulatedBehaviorMetricSchema | None = None


class ProgramSimulateRequest(Schema):
    measurement_type: str
    measurement: str | None = None
    workflow_template_id: int | None = None
    prompting_template_id: int | None = None
    workflow_phases: list[dict[str, Any]] | None = None
    prompting_levels: list[dict[str, Any]] | None = None
    initial_status: str | None = None
    initial_prompt_level_index: int = 0
    mastery_mode: str = 'automatic'
    sub_items: list[dict[str, Any]] = []
    sub_item_progression: str = 'total_task'
    only_probe_first: int | None = None
    sessions: list[SimulatedSessionSchema] = Field(min_length=1)

    @field_validator('sessions')
    @classmethod
    def _check_sessions(cls, v):
        if len(v) > 200:
            raise ValueError('at most 200 synthetic sessions may be simulated at once')
        return v


class SessionMetricSchema(Schema):
    total: int
    correct: int | None = None
    value: float | None = None


class MasteryTraceEntrySchema(Schema):
    session_index: int
    status_before: str
    status_after: str
    total: int
    value: float | None = None
    minimum_trials_met: bool | None = None
    streak_result: bool | None = None
    streak_progress: str | None = None
    explanation: str
    sub_items_after: list[dict[str, Any]] = []


class FadingTraceEntrySchema(Schema):
    session_index: int
    prompt_level_before: int
    prompt_level_after: int
    prompt_level_label: str | None = None
    total: int | None = None
    explanation: str


class ChartSeriesPointSchema(Schema):
    session_index: int
    value: float | None = None
    status: str
    prompt_level_index: int


class ProgramSimulateResponse(Schema):
    session_metrics: list[SessionMetricSchema]
    mastery_trace: list[MasteryTraceEntrySchema]
    fading_trace: list[FadingTraceEntrySchema]
    chart_series: list[ChartSeriesPointSchema]
    final_status: str
    final_prompt_level_index: int
