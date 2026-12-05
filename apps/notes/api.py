import hashlib
from datetime import date
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.auth import partner_auth
from apps.accounts.permissions import require_permission
from apps.clients.models import Client
from apps.clients.id_aliases import client_identifier_aliases
from .models import LessonNote, NoteTemplate, NoteLayoutSettings, NoteSignature, NoteAssignment
from .schemas import (
    LessonNoteSchema, LessonNoteListSchema, NoteCreateRequest, NoteUpdateRequest,
    NoteRejectRequest, NoteSignatureSchema, SignNoteRequest,
    NoteTemplateSchema, NoteTemplateCreateRequest, NoteTemplateUpdateRequest,
    NoteTemplateDraftRequest, NoteTemplateDraftSchema,
    NoteLayoutSettingsSchema, NoteLayoutSettingsUpdateRequest,
    ReviewQueueItem,
    NoteAssignmentSchema, NoteAssignmentCreateRequest,
)
from shared import ai_client
from shared.ai_client import AIError
from .template_draft import generate_template_draft
from .services import submit_note, approve_note, reject_note, resolve_template_tokens, apply_session_autofill

router = Router(auth=partner_auth)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_supervisor(request):
    if request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Supervisor or admin access required')


def _require_template_manager(request, action: str = 'view'):
    require_permission(request, f'templates_{action}')


def _require_any_permission(request, permissions: tuple[str, ...]) -> None:
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    organization = resolve_permission_organization(request)
    if not any(user_has_permission(request.user, organization, p) for p in permissions):
        raise HttpError(403, 'Insufficient permissions')


def _require_notes_read(request) -> None:
    """Viewing notes: the client Notes tab, the notes list permission, or the review queue."""
    _require_any_permission(request, ('client_notes', 'notes_view', 'review_queue_view'))


def _require_template_read(request) -> None:
    """Reading note templates: the Templates menu, or anyone who fills in notes."""
    _require_any_permission(request, ('templates_view', 'notes_view', 'client_notes', 'notes_create', 'notes_edit'))


def _get_note_or_404(note_id: int, *, lock: bool = False) -> LessonNote:
    try:
        qs = LessonNote.objects.select_related('template').prefetch_related('signatures')
        if lock:
            qs = qs.select_for_update(of=('self',))
        return qs.get(id=note_id)
    except LessonNote.DoesNotExist:
        raise HttpError(404, 'Note not found')


def _assert_note_access(note: LessonNote, request) -> None:
    """Staff can only access their own notes; supervisors/admins can access all."""
    if request.user.role == 'staff' and note.staff_id != request.user.id:
        raise HttpError(403, 'Access denied')


def _serialize_note(note: LessonNote) -> dict:
    return {
        'id': note.id,
        'client_id': note.external_client_id,
        'session_run_id': note.session_run_id,
        'staff_id': note.staff_id,
        'template_id': note.template_id,
        'note_date': note.note_date,
        'body': note.body,
        'status': note.status,
        'submitted_at': note.submitted_at,
        'approved_by_id': note.approved_by_id,
        'approved_at': note.approved_at,
        'rejected_by_id': note.rejected_by_id,
        'rejected_at': note.rejected_at,
        'rejection_reason': note.rejection_reason,
        'requires_caregiver_signature': note.requires_caregiver_signature,
        'signatures': [
            {
                'id': sig.id,
                'note_id': sig.note_id,
                'signer_id': sig.signer_id,
                'signer_name': sig.signer_name,
                'signer_role': sig.signer_role,
                'signature_type': sig.signature_type,
                'signature_data': sig.signature_data,
                'signed_at': sig.signed_at,
            }
            for sig in note.signatures.all()
        ],
        'dynamic_fields': resolve_template_tokens(note),
        'created_at': note.created_at,
        'updated_at': note.updated_at,
    }


# ---------------------------------------------------------------------------
# Note templates
# ---------------------------------------------------------------------------

@router.get('/templates/notes', response=list[NoteTemplateSchema])
def list_note_templates(request):
    _require_template_read(request)
    return list(NoteTemplate.objects.filter(is_active=True))


@router.post('/templates/notes', response={201: NoteTemplateSchema})
def create_note_template(request, data: NoteTemplateCreateRequest):
    _require_template_manager(request, 'create')
    template = NoteTemplate.objects.create(created_by=request.user, **data.dict())
    return 201, template


@router.post('/templates/notes/ai-draft', response=NoteTemplateDraftSchema)
def draft_note_template_with_ai(request, data: NoteTemplateDraftRequest):
    """Draft a note template from one of a client's actual assigned programs
    (not a generic library program), so the drafted fields match what's really
    being tracked for that client. Nothing is saved: the template form fills
    in and the person reviews it before saving.

    Note: unlike a library program, a client-assigned program's name/objective/
    target names can be customized per client, so that text does reach the AI
    model here — a deliberate tradeoff for drafts that actually match the
    client's program, not a generic one.
    """
    _require_template_manager(request, 'create')
    from apps.programs.api import _accessible_external_client_ids
    from apps.programs.models import Program
    if data.client_id not in _accessible_external_client_ids(request):
        raise HttpError(403, 'Client not accessible')
    try:
        program = (
            Program.objects
            .filter(external_client_id__in=client_identifier_aliases(data.client_id))
            .prefetch_related('targets')
            .get(id=data.program_id)
        )
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    try:
        ai_client.ensure_enabled_for_user(request.user)
        return generate_template_draft(program, data.instruction)
    except AIError as exc:
        raise HttpError(exc.status, str(exc)) from exc


@router.get('/templates/notes/{template_id}', response=NoteTemplateSchema)
def get_note_template(request, template_id: int):
    _require_template_read(request)
    try:
        return NoteTemplate.objects.get(id=template_id)
    except NoteTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')


@router.patch('/templates/notes/{template_id}', response=NoteTemplateSchema)
def update_note_template(request, template_id: int, data: NoteTemplateUpdateRequest):
    _require_template_manager(request, 'edit')
    try:
        template = NoteTemplate.objects.get(id=template_id)
    except NoteTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')
    for field, value in data.dict(exclude_none=True).items():
        setattr(template, field, value)
    template.save()
    return template


@router.delete('/templates/notes/{template_id}', response={204: None})
def delete_note_template(request, template_id: int):
    _require_template_manager(request, 'delete')
    try:
        NoteTemplate.objects.get(id=template_id).delete()
    except NoteTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')
    return 204, None

@router.get('/templates/custom', response=list[NoteTemplateSchema])
def list_custom_templates(request):
    """New-form-builder custom templates created by superadmin. Old-form-builder
    templates are a separate source (TherapyPMS, via
    /integrations/old-form-builder/assigned-notes) — they carry their own ready
    URL and are not NoteTemplate rows, so they are not mixed in here."""
    _require_template_read(request)
    return list(NoteTemplate.objects.filter(is_active=True, template_type='custom'))


# ---------------------------------------------------------------------------
# Layout settings — optional PDF export header/footer, one per template type
# ---------------------------------------------------------------------------

def _layout_settings_schema(template_type: str) -> NoteLayoutSettingsSchema:
    row = NoteLayoutSettings.objects.filter(template_type=template_type).first()
    if row is None:
        return NoteLayoutSettingsSchema(
            template_type=template_type, header_enabled=False, header_html='',
            footer_enabled=False, footer_html='',
        )
    return NoteLayoutSettingsSchema(
        template_type=row.template_type, header_enabled=row.header_enabled, header_html=row.header_html,
        footer_enabled=row.footer_enabled, footer_html=row.footer_html,
    )


@router.get('/templates/layout-settings/{template_type}', response=NoteLayoutSettingsSchema)
def get_layout_settings(request, template_type: str):
    _require_template_read(request)
    if template_type not in ('notes', 'forms'):
        raise HttpError(404, 'Not found')
    return _layout_settings_schema(template_type)


@router.put('/templates/layout-settings/{template_type}', response=NoteLayoutSettingsSchema)
def update_layout_settings(request, template_type: str, data: NoteLayoutSettingsUpdateRequest):
    _require_template_manager(request, 'edit')
    if template_type not in ('notes', 'forms'):
        raise HttpError(404, 'Not found')
    NoteLayoutSettings.objects.update_or_create(
        template_type=template_type,
        defaults=data.dict(),
    )
    return _layout_settings_schema(template_type)


# ---------------------------------------------------------------------------
# Notes — CRUD
# ---------------------------------------------------------------------------

@router.get('/notes', response=list[LessonNoteListSchema])
def list_notes(
    request,
    client_id: int | None = None,
    status: str | None = None,
    staff_id: int | None = None,
    session_run_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
):
    _require_notes_read(request)
    # Keep external session forms visible once opened, while hiding genuinely
    # empty tracking rows. Opening a form does not establish completion.
    qs = LessonNote.objects.exclude(
        template_id__isnull=True, docuseal_template_id__isnull=True,
        body={}, old_form_opened_at__isnull=True,
    )

    if request.user.role == 'staff':
        qs = qs.filter(staff_id=request.user.id)
    elif staff_id:
        qs = qs.filter(staff_id=staff_id)

    if client_id:
        qs = qs.filter(external_client_id__in=client_identifier_aliases(client_id))
    if status:
        qs = qs.filter(status=status)
    if session_run_id:
        qs = qs.filter(session_run_id=session_run_id)
    if date_from:
        qs = qs.filter(note_date__gte=date_from)
    if date_to:
        qs = qs.filter(note_date__lte=date_to)

    from apps.integrations.docuseal import build_submission_url

    result = []
    for note in qs.select_related('staff', 'template').prefetch_related('signatures', 'form_snapshots__signatures'):
        staff = note.staff
        staff_name = f'{staff.first_name} {staff.last_name}'.strip() if staff else None
        # Each completed Old Builder form has its own latest saved version.
        current_forms = {}
        for snapshot in note.form_snapshots.all():
            current_forms.setdefault(snapshot.source_created_note_id, snapshot)
        statuses = {'signed' if row.signatures.all() else 'awaiting_signature' if row.approved_at else 'pending_approval'
                    for row in current_forms.values()}
        form_status = next((status for status in ('pending_approval', 'awaiting_signature', 'signed') if status in statuses), None)
        result.append({
            'caregiver_form_status': form_status,
            'id': note.id,
            'client_id': note.client_id,
            'session_run_id': note.session_run_id,
            'staff_id': note.staff_id,
            'staff_name': staff_name or (staff.email if staff else None),
            'template_id': note.template_id,
            'template_name': note.template.name if note.template else (note.old_form_name or ('Session note (DocuSeal)' if note.docuseal_template_id else None)),
            'form_url': (build_submission_url(note.docuseal_slug) if note.docuseal_slug else note.old_form_url or None),
            'source': ('native' if note.template_id or note.body else 'docuseal' if note.docuseal_template_id else 'old_form_builder' if note.old_form_opened_at else 'native'),
            'note_date': note.note_date,
            'status': note.status,
            'submitted_at': note.submitted_at,
            'requires_caregiver_signature': note.requires_caregiver_signature,
            'signature_count': note.signatures.count(),
            'created_at': note.created_at,
            'updated_at': note.updated_at,
        })
    return result


@router.get('/notes/preview-tokens')
def preview_note_tokens(request, template_id: int, client_id: int, note_date: date, session_run_id: int | None = None, appointment_id: int | None = None):
    """Resolve a template's dynamic details (client, session, programs, user...) for a note that
    hasn't been created yet, so the New Note form can show real values instead of [Label] badges."""
    require_permission(request, 'notes_create')
    from apps.sessions.models import SessionRun
    try:
        template = NoteTemplate.objects.get(id=template_id)
    except NoteTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')
    session = SessionRun.objects.filter(id=session_run_id).first() if session_run_id else None
    draft = LessonNote(
        template=template, external_client_id=client_id, staff=request.user,
        note_date=note_date, session_run=session,
    )
    return {'dynamic_fields': resolve_template_tokens(draft, appointment_id)}


@router.post('/notes', response={201: LessonNoteSchema})
@transaction.atomic
def create_note(request, data: NoteCreateRequest):
    require_permission(request, 'notes_create')
    payload = data.dict()
    external_client_id = payload.pop('client_id', None)
    assignment_id = payload.pop('assignment_id', None)
    note = LessonNote.objects.create(
        staff=request.user,
        created_by=request.user,
        external_client_id=external_client_id,
        **payload,
    )
    if assignment_id:
        NoteAssignment.objects.filter(id=assignment_id).update(note=note)
    apply_session_autofill(note, overwrite=False)
    note = LessonNote.objects.prefetch_related('signatures').get(id=note.id)
    return 201, _serialize_note(note)


@router.post('/notes/{note_id}/refill-from-session', response=LessonNoteSchema)
def refill_note_from_session(request, note_id: int):
    """Re-fill the note's auto-fill fields from the session's current data (for example after the
    session's data was corrected). Replaces whatever is in those fields."""
    require_permission(request, 'notes_edit')
    note = _get_note_or_404(note_id)
    _assert_note_access(note, request)
    if not note.is_editable:
        raise HttpError(409, f'Note is {note.status} and cannot be edited')
    apply_session_autofill(note, overwrite=True)
    note = LessonNote.objects.prefetch_related('signatures').get(id=note.id)
    return _serialize_note(note)


@router.get('/notes/{note_id}', response=LessonNoteSchema)
def get_note(request, note_id: int):
    _require_notes_read(request)
    note = _get_note_or_404(note_id)
    _assert_note_access(note, request)
    return _serialize_note(note)


@router.patch('/notes/{note_id}', response=LessonNoteSchema)
@transaction.atomic
def update_note(request, note_id: int, data: NoteUpdateRequest):
    require_permission(request, 'notes_edit')
    note = _get_note_or_404(note_id, lock=True)
    _assert_note_access(note, request)
    if note.form_snapshots.exists():
        raise HttpError(409, 'This note has preserved form versions. Prepare an updated form version instead.')
    if not note.is_editable:
        raise HttpError(409, f'Note is {note.status} and cannot be edited')
    for field, value in data.dict(exclude_none=True).items():
        setattr(note, field, value)
    note.save()
    note.refresh_from_db()
    return _serialize_note(note)


@router.delete('/notes/{note_id}', response={204: None})
@transaction.atomic
def delete_note(request, note_id: int):
    require_permission(request, 'notes_delete')
    note = _get_note_or_404(note_id, lock=True)
    _assert_note_access(note, request)
    if note.form_snapshots.exists():
        raise HttpError(409, 'Notes with preserved form versions cannot be deleted')
    if note.status not in (LessonNote.Status.DRAFT, LessonNote.Status.REJECTED):
        raise HttpError(409, 'Only draft or rejected notes can be deleted')
    note.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Note workflow — submit / approve / reject
# ---------------------------------------------------------------------------

@router.post('/notes/{note_id}/submit', response=LessonNoteSchema)
def submit(request, note_id: int):
    require_permission(request, 'note_submit')
    note = _get_note_or_404(note_id)
    _assert_note_access(note, request)
    submit_note(note, request.user)
    note.refresh_from_db()
    return _serialize_note(note)


@router.post('/notes/{note_id}/approve', response=LessonNoteSchema)
def approve(request, note_id: int):
    require_permission(request, 'note_approve')
    note = _get_note_or_404(note_id)
    approve_note(note, request.user)
    note.refresh_from_db()
    if note.requires_caregiver_signature:
        from apps.notifications.service import notify_signature_request
        notify_signature_request(note)
    return _serialize_note(note)


@router.post('/notes/{note_id}/reject', response=LessonNoteSchema)
def reject(request, note_id: int, data: NoteRejectRequest):
    require_permission(request, 'note_approve')
    note = _get_note_or_404(note_id)
    reject_note(note, request.user, data.reason)
    note.refresh_from_db()
    return _serialize_note(note)


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------

@router.get('/notes/{note_id}/signatures', response=list[NoteSignatureSchema])
def list_signatures(request, note_id: int):
    _require_notes_read(request)
    note = _get_note_or_404(note_id)
    _assert_note_access(note, request)
    return list(note.signatures.all())


_ALLOWED_SELF_SIGNATURE = {'staff': 'staff', 'supervisor': 'supervisor', 'admin': 'supervisor'}


@router.post('/notes/{note_id}/sign', response={201: NoteSignatureSchema})
def sign_note(request, note_id: int, data: SignNoteRequest):
    note = _get_note_or_404(note_id)
    _assert_note_access(note, request)

    if data.signature_type == 'caregiver':
        raise HttpError(403, 'Caregiver signatures must be submitted through the caregiver portal')

    expected = _ALLOWED_SELF_SIGNATURE.get(request.user.role)
    if data.signature_type != expected:
        raise HttpError(403, "You can only sign with your own role's signature type")

    if note.status != LessonNote.Status.APPROVED:
        raise HttpError(409, 'Staff and supervisor signatures require an approved note')

    if NoteSignature.objects.filter(note_id=note_id, signer_id=request.user.id, signature_type=data.signature_type).exists():
        raise HttpError(409, 'You have already signed this note with this signature type')

    # Hash IP for privacy — request.META may not always have it in proxied setups
    raw_ip = request.META.get('REMOTE_ADDR', '')
    ip_hash = hashlib.sha256(raw_ip.encode()).hexdigest() if raw_ip else ''

    sig = NoteSignature.objects.create(
        note=note,
        signer_id=request.user.id,
        signer_name=request.user.full_name,
        signer_role=request.user.role,
        signature_type=data.signature_type,
        signature_data=data.signature_data,
        ip_address_hash=ip_hash,
    )
    return 201, sig


# ---------------------------------------------------------------------------
# Supervisor review queue
# ---------------------------------------------------------------------------

@router.get('/notes/review-queue', response=list[ReviewQueueItem])
def review_queue(
    request,
    client_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Returns all submitted notes awaiting supervisory review, oldest first."""
    require_permission(request, 'review_queue_view')
    qs = (
        LessonNote.objects
        .filter(status=LessonNote.Status.SUBMITTED)
        .select_related('template', 'staff')
        .order_by('submitted_at')
    )
    if client_id:
        qs = qs.filter(external_client_id__in=client_identifier_aliases(client_id))
    if date_from:
        qs = qs.filter(note_date__gte=date_from)
    if date_to:
        qs = qs.filter(note_date__lte=date_to)

    notes = list(qs)
    client_names = {
        c.id: c.full_name
        for c in Client.objects.filter(id__in=[n.client_id for n in notes if n.client_id is not None])
    }

    return [
        {
            'id': note.id,
            'client_id': note.client_id,
            'client_name': client_names.get(note.client_id),
            'staff_id': note.staff_id,
            'staff_name': note.staff.full_name if note.staff_id else None,
            'note_date': note.note_date,
            'submitted_at': note.submitted_at,
            'template_name': note.template.name if note.template else None,
            'session_run_id': note.session_run_id,
        }
        for note in notes
    ]


# ---------------------------------------------------------------------------
# Note assignments — admin/supervisor assigns templates to appointments
# ---------------------------------------------------------------------------

def _serialize_assignment(a: NoteAssignment) -> dict:
    assigned_by = a.assigned_by
    return {
        'id': a.id,
        'external_appointment_id': a.external_appointment_id,
        'external_client_id': a.external_client_id,
        'template_id': a.template_id,
        'template_name': a.template.name,
        'is_filled': a.is_filled,
        'note_id': a.note_id,
        'assigned_by_name': (
            f'{assigned_by.first_name} {assigned_by.last_name}'.strip() or assigned_by.email
            if assigned_by else None
        ),
        'created_at': a.created_at,
    }


@router.get('/notes/assignments', response=list[NoteAssignmentSchema])
def list_assignments(request, appointment_id: int):
    _require_notes_read(request)
    qs = (
        NoteAssignment.objects
        .filter(external_appointment_id=appointment_id)
        .select_related('template', 'assigned_by')
    )
    return [_serialize_assignment(a) for a in qs]


@router.post('/notes/assignments', response={201: NoteAssignmentSchema})
def create_assignment(request, data: NoteAssignmentCreateRequest):
    require_permission(request, 'notes_create')
    try:
        template = NoteTemplate.objects.get(id=data.template_id)
    except NoteTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')

    assignment, created = NoteAssignment.objects.get_or_create(
        external_appointment_id=data.external_appointment_id,
        template=template,
        defaults={
            'external_client_id': data.external_client_id,
            'assigned_by': request.user,
            'created_by': request.user,
        },
    )
    if not created:
        raise HttpError(409, 'This template is already assigned to this appointment')
    assignment = NoteAssignment.objects.select_related('template', 'assigned_by').get(id=assignment.id)
    return 201, _serialize_assignment(assignment)


@router.delete('/notes/assignments/{assignment_id}', response={204: None})
def delete_assignment(request, assignment_id: int):
    require_permission(request, 'notes_delete')
    try:
        a = NoteAssignment.objects.get(id=assignment_id)
    except NoteAssignment.DoesNotExist:
        raise HttpError(404, 'Assignment not found')
    if a.is_filled:
        raise HttpError(409, 'Cannot remove an assignment that has already been filled')
    a.delete()
    return 204, None
