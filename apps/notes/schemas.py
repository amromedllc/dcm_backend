from datetime import date, datetime
from typing import Any, Literal
from ninja import Schema
from pydantic import Field

from shared.schema_types import NonEmptyStr


# ---------------------------------------------------------------------------
# Note templates
# ---------------------------------------------------------------------------

class NoteTemplateFieldSchema(Schema):
    key: NonEmptyStr
    label: NonEmptyStr
    type: Literal['text', 'textarea', 'number', 'boolean', 'select', 'multiselect', 'date']
    required: bool = False
    placeholder: str = ''
    options: list[str] = []           # for select / multiselect
    # Fill this field automatically from the session's recorded program data when the note is created.
    auto_fill: Literal['', 'program.names', 'program.targets_results', 'program.targets_advanced', 'program.prompt_changes', 'program.modifications', 'program.graph_annotations'] = ''


class NoteTemplateSchema(Schema):
    id: int
    name: str
    description: str
    fields: list[dict[str, Any]]
    is_org_default: bool
    is_active: bool
    created_at: datetime
    template_type: str
    body_template: str
    activity_types: list[str]
    require_completer_signature: bool
    require_additional_signatures: bool
    include_signatory_credentials: bool
    lock_content: bool
    enable_time_change_requests: bool
    show_only_user_collected_data: bool


class NoteTemplateCreateRequest(Schema):
    name: NonEmptyStr
    description: str = ''
    fields: list[NoteTemplateFieldSchema] = []
    is_org_default: bool = False
    template_type: Literal['notes', 'forms'] = 'notes'
    body_template: str = ''
    activity_types: list[str] = []
    require_completer_signature: bool = False
    require_additional_signatures: bool = False
    include_signatory_credentials: bool = False
    lock_content: bool = False
    enable_time_change_requests: bool = False
    show_only_user_collected_data: bool = False


class NoteTemplateUpdateRequest(Schema):
    name: NonEmptyStr | None = None
    description: str | None = None
    fields: list[NoteTemplateFieldSchema] | None = None
    is_org_default: bool | None = None
    is_active: bool | None = None
    template_type: Literal['notes', 'forms'] | None = None
    body_template: str | None = None
    activity_types: list[str] | None = None
    require_completer_signature: bool | None = None
    require_additional_signatures: bool | None = None
    include_signatory_credentials: bool | None = None
    lock_content: bool | None = None
    enable_time_change_requests: bool | None = None
    show_only_user_collected_data: bool | None = None


# ---------------------------------------------------------------------------
# Note/form layout settings (PDF export header & footer)
# ---------------------------------------------------------------------------

class NoteLayoutSettingsSchema(Schema):
    template_type: str
    header_enabled: bool
    header_html: str
    footer_enabled: bool
    footer_html: str


class NoteLayoutSettingsUpdateRequest(Schema):
    header_enabled: bool = False
    header_html: str = ''
    footer_enabled: bool = False
    footer_html: str = ''


# ---------------------------------------------------------------------------
# Note signatures
# ---------------------------------------------------------------------------

class NoteSignatureSchema(Schema):
    id: int
    note_id: int
    signer_id: int
    signer_name: str
    signer_role: str
    signature_type: str
    signature_data: str = ''
    signed_at: datetime


class SignNoteRequest(Schema):
    signature_type: str                 # staff | supervisor | caregiver
    signature_data: str = Field(default='', max_length=400_000)  # base64 image or text acknowledgement
    ip_address_hash: str = ''


# ---------------------------------------------------------------------------
# Lesson notes
# ---------------------------------------------------------------------------

class LessonNoteSchema(Schema):
    id: int
    client_id: int
    session_run_id: int | None
    staff_id: int | None
    template_id: int | None
    note_date: date
    body: dict[str, Any]
    status: str
    submitted_at: datetime | None
    approved_by_id: int | None
    approved_at: datetime | None
    rejected_by_id: int | None
    rejected_at: datetime | None
    rejection_reason: str
    requires_caregiver_signature: bool
    signatures: list[NoteSignatureSchema] = []
    # Resolved [data-dynamic-field] tokens for a 'forms' template's body_template
    # (keyed like the web DYNAMIC_FIELDS_GROUPS). Empty for non-forms notes and
    # for tokens that can't be resolved.
    dynamic_fields: dict[str, str] = {}
    created_at: datetime
    updated_at: datetime


class LessonNoteListSchema(Schema):
    id: int
    client_id: int
    session_run_id: int | None
    staff_id: int | None
    staff_name: str | None = None
    template_id: int | None
    template_name: str | None = None
    source: str = 'native'
    form_url: str | None = None
    caregiver_form_status: str | None = None
    note_date: date
    status: str
    submitted_at: datetime | None
    requires_caregiver_signature: bool
    signature_count: int = 0
    created_at: datetime
    updated_at: datetime


class NoteCreateRequest(Schema):
    client_id: int
    session_run_id: int | None = None
    template_id: int | None = None
    assignment_id: int | None = None      # if filling an assigned form
    note_date: date
    body: dict[str, Any] = {}
    requires_caregiver_signature: bool = False


# ---------------------------------------------------------------------------
# Note assignments
# ---------------------------------------------------------------------------

class NoteAssignmentSchema(Schema):
    id: int
    external_appointment_id: int
    external_client_id: int | None
    template_id: int
    template_name: str
    is_filled: bool
    note_id: int | None
    assigned_by_name: str | None
    created_at: datetime


class NoteAssignmentCreateRequest(Schema):
    external_appointment_id: int
    template_id: int
    external_client_id: int | None = None


class NoteUpdateRequest(Schema):
    note_date: date | None = None
    body: dict[str, Any] | None = None
    requires_caregiver_signature: bool | None = None


class NoteRejectRequest(Schema):
    reason: str


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

class ReviewQueueItem(Schema):
    id: int
    client_id: int
    client_name: str | None
    staff_id: int | None
    staff_name: str | None
    note_date: date
    submitted_at: datetime | None
    template_name: str | None
    session_run_id: int | None


class NoteTemplateDraftRequest(Schema):
    client_id: int
    program_id: int
    instruction: str = ''


class NoteTemplateDraftSchema(Schema):
    name: str
    description: str
    fields: list[NoteTemplateFieldSchema]
