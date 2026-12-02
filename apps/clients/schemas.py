from datetime import date, datetime
from ninja import Schema

from shared.schema_types import NonEmptyStr
from .models import Client


class ClientFilterOptionSchema(Schema):
    """Minimal shape for a filter dropdown — see list_client_filter_options.
    Deliberately not ClientSchema: this is DB-only, never touches TPMS, and
    a filter control has no use for status/dates/etc."""
    id: int
    external_id: str
    full_name: str
    is_favorite: bool = False


class ClientSchema(Schema):
    id: int
    external_id: str
    first_name: str
    middle_name: str
    last_name: str
    preferred_name: str
    gender: str
    email: str
    email_type: str
    phone_number: str
    full_name: str
    date_of_birth: date | None
    status: str
    intake_date: date | None
    discharge_date: date | None
    created_at: datetime
    updated_at: datetime


class ClientListSchema(Schema):
    """Client directory fields; contact details stay on the individual profile."""
    id: int
    external_id: str
    first_name: str
    middle_name: str
    last_name: str
    preferred_name: str
    full_name: str
    date_of_birth: date | None
    status: str
    intake_date: date | None
    discharge_date: date | None
    created_at: datetime
    updated_at: datetime


class ClientCreateRequest(Schema):
    first_name: NonEmptyStr
    middle_name: str = ''
    last_name: NonEmptyStr
    preferred_name: str = ''
    gender: str = ''
    email: str = ''
    email_type: str = ''
    phone_number: str = ''
    external_id: str = ''
    date_of_birth: date | None = None
    status: Client.Status = Client.Status.ACTIVE
    intake_date: date | None = None
    internal_notes: str = ''


class ClientUpdateRequest(Schema):
    first_name: NonEmptyStr | None = None
    middle_name: str | None = None
    last_name: NonEmptyStr | None = None
    preferred_name: str | None = None
    gender: str | None = None
    email: str | None = None
    email_type: str | None = None
    phone_number: str | None = None
    date_of_birth: date | None = None
    status: Client.Status | None = None
    intake_date: date | None = None
    discharge_date: date | None = None
    internal_notes: str | None = None


class BulkUpdateClientsRequest(Schema):
    client_ids: list[int]
    status: Client.Status | None = None


class BulkUpdateClientsResult(Schema):
    updated_ids: list[int]
    failed_ids: list[int]


class TelehealthConnectRequest(Schema):
    telehealth_link: NonEmptyStr


class TelehealthConnectionDetailsSchema(Schema):
    server_url: str
    participant_token: str
    room_name: str
    participant_name: str


class TelehealthAdmitRequest(Schema):
    telehealth_link: NonEmptyStr
    identity: NonEmptyStr


class StaffAssignmentSchema(Schema):
    id: int
    client_id: int
    user_id: int
    is_primary: bool
    is_active: bool
    assigned_at: datetime


class AddStaffAssignmentRequest(Schema):
    user_id: int
    is_primary: bool = False


class TreatmentPlanSignatureSchema(Schema):
    id: int
    signer_id: int
    signer_name: str
    signer_role: str
    signature_data: str
    signed_at: datetime


class SignTreatmentPlanRequest(Schema):
    signature_data: str          # the signer's typed full name
    attested: bool = False       # "I have reviewed this plan and it is accurate"


class TreatmentPlanSchema(Schema):
    id: int
    client_id: int
    title: str
    plan_date: date
    date_from: date | None = None
    date_to: date | None = None
    status: str
    sections: dict
    source_snapshot: dict
    finalized_at: datetime | None = None
    finalized_by_id: int | None = None
    is_signed: bool = False
    signatures: list[TreatmentPlanSignatureSchema] = []
    created_at: datetime
    updated_at: datetime


class TreatmentPlanListSchema(Schema):
    id: int
    client_id: int
    title: str
    plan_date: date
    date_from: date | None = None
    date_to: date | None = None
    status: str
    is_signed: bool = False
    created_at: datetime
    updated_at: datetime


class TreatmentPlanGenerateRequest(Schema):
    title: str | None = None
    date_from: date | None = None
    date_to: date | None = None


class TreatmentPlanUpdateRequest(Schema):
    title: str | None = None
    plan_date: date | None = None
    date_from: date | None = None
    date_to: date | None = None
    status: str | None = None
    sections: dict | None = None


class ClientDirectoryViewSchema(Schema):
    id: int
    name: str
    visibility: str
    visibility_role: str
    columns: list
    status_filter: str
    created_by_id: int


class ClientDirectoryViewRequest(Schema):
    name: str
    visibility: str = 'me'
    visibility_role: str = ''
    columns: list = []
    status_filter: str = ''


class ClientDirectoryViewUpdateRequest(Schema):
    name: str | None = None
    visibility: str | None = None
    visibility_role: str | None = None
    columns: list | None = None
    status_filter: str | None = None
