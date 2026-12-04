"""Optional DocuSeal snapshot review and signing, independent of native note status."""
import hashlib
import json

from django.core.files.base import ContentFile
from django.db import transaction
from django.http import FileResponse
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.auth import caregiver_auth, jwt_auth
from apps.accounts.permissions import require_permission
from apps.clients.api import _get_accessible_clients
from apps.clients.id_aliases import client_identifier_aliases
from apps.caregiver_portal.api import _scope
from apps.caregiver_portal.notifications import deliver
from apps.caregiver_portal.practice_api import _caregivers
from shared.audit import log_event
from .api import _require_notes_read, _assert_note_access
from .form_download import download_completed_form
from .form_signature_schemas import FormApprovalInput, FormSignInput
from .models import LessonNote, NoteFormSnapshot, NoteSignature

staff_router = Router(auth=jwt_auth)
portal_router = Router(auth=caregiver_auth)
CONSENT = 'I have reviewed this document and agree to apply my electronic signature to this exact version.'


def _client(request, note):
    # Session notes carry either a local or an external client identifier.
    from django.db.models import Q
    matches = list(_get_accessible_clients(request).filter(
        Q(pk=note.external_client_id) | Q(external_id=str(note.external_client_id)))[:2])
    if len(matches) != 1:
        raise HttpError(404, 'Client not found or client identifier is ambiguous')
    return matches[0]


def _staff_note(request, note_id, lock=False):
    _require_notes_read(request)
    qs = LessonNote.objects.select_for_update() if lock else LessonNote.objects
    note = qs.filter(pk=note_id).first()
    if not note:
        raise HttpError(404, 'Note not found')
    _assert_note_access(note, request)
    _client(request, note)
    return note


def _output(row):
    signature = row.signatures.first()
    return dict(id=row.pk, note_id=row.note_id, version=row.version, sha256=row.sha256,
        size_bytes=row.size_bytes, created_at=row.created_at, approved_at=row.approved_at,
        status='signed' if signature else 'awaiting_signature' if row.approved_at else 'pending_approval',
        signer_name=signature.signer_name if signature else None,
        signed_at=signature.signed_at if signature else None,
        consent_text=CONSENT,
        note_date=row.note.note_date,
        title=row.note.old_form_name or 'Session form (DocuSeal)')


def _snapshot(note, snapshot_id):
    row = NoteFormSnapshot.objects.filter(note=note, pk=snapshot_id).first()
    if not row:
        raise HttpError(404, 'Form version not found')
    return row


def _download(row):
    try:
        handle = row.file.open('rb')
        # Verify stored bytes still match the approved evidence before serving.
        if hashlib.sha256(handle.read()).hexdigest() != row.sha256:
            handle.close()
            raise HttpError(409, 'The saved document failed its integrity check')
        handle.seek(0)
    except OSError:
        raise HttpError(503, 'The saved document is temporarily unavailable') from None
    response = FileResponse(handle, as_attachment=True, filename=f'session-form-v{row.version}.pdf', content_type='application/pdf')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _record_review(request, row):
    from apps.audit.models import AuditLog
    AuditLog.objects.create(actor_id=request.user.pk, actor_email=request.user.email,
        actor_role=request.user.role, action='update', model='NoteFormSnapshot', object_id=str(row.pk),
        object_repr=f'Form version {row.version}', changes={'reviewed_sha256': row.sha256})


def _has_reviewed(user_id, row):
    from apps.audit.models import AuditLog
    return AuditLog.objects.filter(actor_id=user_id, model='NoteFormSnapshot',
        object_id=str(row.pk), changes__reviewed_sha256=row.sha256).exists()


@staff_router.get('/notes/{note_id}/form-snapshots')
def snapshots(request, note_id: int):
    note = _staff_note(request, note_id)
    return [_output(row) for row in note.form_snapshots.select_related('note').prefetch_related('signatures')]


@staff_router.post('/notes/{note_id}/form-snapshots')
def prepare(request, note_id: int):
    require_permission(request, 'notes_edit')
    require_permission(request, 'templates_view')
    note = _staff_note(request, note_id)
    if note.template_id or note.body or not note.docuseal_submitter_id or not note.docuseal_slug:
        raise HttpError(409, 'This action requires a New Form Builder session note')
    from apps.integrations.docuseal import fetch_submitter_completed_at
    from apps.integrations.form_builders import require_form_builder
    require_form_builder(request, 'new')
    if not fetch_submitter_completed_at(request.user, note.docuseal_submitter_id):
        raise HttpError(409, 'Complete the DocuSeal form before preparing a caregiver signature')
    slug, submitter = note.docuseal_slug, note.docuseal_submitter_id
    pdf = download_completed_form(slug)
    digest = hashlib.sha256(pdf).hexdigest()
    saved_name = None
    row = None
    try:
        with transaction.atomic():
            note = _staff_note(request, note_id, lock=True)
            if note.docuseal_slug != slug or note.docuseal_submitter_id != submitter:
                raise HttpError(409, 'The form changed. Please retry.')
            latest = note.form_snapshots.first()
            if latest and latest.sha256 == digest:
                return _output(latest)
            row = NoteFormSnapshot(note=note, version=latest.version + 1 if latest else 1,
                sha256=digest, size_bytes=len(pdf), source_submitter_id=submitter, created_by=request.user)
            row.file.save('form.pdf', ContentFile(pdf), save=False)
            saved_name = row.file.name
            row.save()
            log_event('form_snapshot_prepared', request.user.pk, 'note_form_snapshot', row.pk,
                      {'note_id': note.pk, 'version': row.version, 'sha256': digest})
            return _output(row)
    except Exception:
        if saved_name and row:
            row.file.storage.delete(saved_name)
        raise


@staff_router.get('/notes/{note_id}/form-snapshots/{snapshot_id}/download')
def download_staff(request, note_id: int, snapshot_id: int):
    row = _snapshot(_staff_note(request, note_id), snapshot_id)
    response = _download(row)
    _record_review(request, row)
    return response


@staff_router.post('/notes/{note_id}/form-snapshots/{snapshot_id}/approve')
@transaction.atomic
def approve_snapshot(request, note_id: int, snapshot_id: int, data: FormApprovalInput):
    require_permission(request, 'note_approve')
    note = _staff_note(request, note_id, lock=True)
    row = _snapshot(note, snapshot_id)
    if note.form_snapshots.first().pk != row.pk or data.sha256 != row.sha256:
        raise HttpError(409, 'The document version changed. Review the latest PDF.')
    if row.approved_at:
        return _output(row)
    if not _has_reviewed(request.user.pk, row):
        raise HttpError(409, 'Open and review the saved PDF before approval')
    response = _download(row)
    response.close()
    client = _client(request, note)
    caregivers = list(_caregivers(client))
    if not caregivers:
        raise HttpError(409, 'Link an active caregiver account before requesting a signature')
    row.approved_by_id, row.approved_at = request.user.pk, timezone.now()
    row.save(update_fields=['approved_by_id', 'approved_at', 'updated_at'])
    for caregiver in caregivers:
        transaction.on_commit(lambda caregiver_id=caregiver.pk: deliver(
            client, caregiver_id, 'form_signature_requested', f'form-signature:{row.pk}',
            'Signature requested', 'An approved session form is ready for your review and signature.'))
    log_event('form_signature_requested', request.user.pk, 'note_form_snapshot', row.pk,
              {'version': row.version, 'sha256': row.sha256})
    return _output(row)


def _portal_rows(request):
    _, client = _scope(request)
    return NoteFormSnapshot.objects.filter(approved_at__isnull=False,
        note__external_client_id__in=client_identifier_aliases(client.pk)).select_related('note').prefetch_related('signatures')


def _portal_snapshot(request, snapshot_id):
    row = _portal_rows(request).filter(pk=snapshot_id).first()
    if row is None:
        raise HttpError(404, 'Form not found')
    return row


@portal_router.get('')
def portal_list(request):
    return [_output(row) | {'is_current': row.note.form_snapshots.first().pk == row.pk}
            for row in _portal_rows(request).order_by('-created_at')]


@portal_router.get('/{snapshot_id}')
def portal_detail(request, snapshot_id: int):
    row = _portal_snapshot(request, snapshot_id)
    result = _output(row)
    result['is_current'] = row.note.form_snapshots.first().pk == row.pk
    return result


@portal_router.get('/{snapshot_id}/download')
def portal_download(request, snapshot_id: int):
    row = _portal_snapshot(request, snapshot_id)
    response = _download(row)
    _record_review(request, row)
    return response


@portal_router.post('/{snapshot_id}/sign')
@transaction.atomic
def portal_sign(request, snapshot_id: int, data: FormSignInput):
    # Lock account first to serialize with caregiver relinking/deactivation.
    from apps.accounts.models import User
    request.user = User.objects.select_for_update().get(pk=request.user.pk)
    if not request.user.is_active:
        raise HttpError(403, 'Access denied')
    row = _portal_snapshot(request, snapshot_id)
    note = LessonNote.objects.select_for_update().get(pk=row.note_id)
    if data.sha256 != row.sha256:
        raise HttpError(409, 'The document version changed. Review it again.')
    # Another caregiver may have signed while this request waited for the note lock.
    row._prefetched_objects_cache.pop('signatures', None)
    existing = row.signatures.first()
    if existing:
        if existing.signer_id == request.user.pk:
            return _output(row)
        raise HttpError(409, 'This form has already been signed by a caregiver')
    if note.form_snapshots.first().pk != row.pk:
        raise HttpError(409, 'A newer form version exists. Please review the latest version.')
    if not _has_reviewed(request.user.pk, row):
        raise HttpError(409, 'Open and review the saved PDF before signing')
    if not data.signer_name.strip():
        raise HttpError(400, 'Enter your full name')
    # Recheck integrity at signing as well as download time.
    response = _download(row)
    response.close()
    NoteSignature.objects.create(note=note, form_snapshot=row, signer_id=request.user.pk,
        signer_name=data.signer_name.strip(), signer_role=request.user.role, signature_type='caregiver',
        signature_data=json.dumps({'method': 'typed_name', 'consent': CONSENT,
                                  'sha256': row.sha256, 'version': row.version}),
        ip_address_hash=hashlib.sha256(getattr(request, 'META', {}).get('REMOTE_ADDR', '').encode()).hexdigest())
    row._prefetched_objects_cache.pop('signatures', None)
    log_event('caregiver_form_signed', request.user.pk, 'note_form_snapshot', row.pk,
              {'version': row.version, 'sha256': row.sha256})
    return _output(row)
