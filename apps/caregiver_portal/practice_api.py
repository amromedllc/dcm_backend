"""JWT-only staff management and independently scoped caregiver evidence."""
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.auth import caregiver_auth, jwt_auth
from apps.accounts.models import User
from apps.accounts.permissions import require_permission, user_has_permission, resolve_permission_organization
from apps.audit.models import AuditLog
from apps.clients.api import _get_client_or_404
from apps.programs.models import Program, Target
from shared.tenancy import current_org_id
from .api import _scope
from .models import PracticeAssignment, PracticeSubmission, PracticeReview
from .practice_schemas import AssignmentInput, ArchiveInput, SubmissionInput, ReviewInput, CaregiverCreateInput

staff_router = Router(auth=jwt_auth)
portal_router = Router(auth=caregiver_auth)


def _user_zone(user):
    try:
        return ZoneInfo(user.timezone or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo('UTC')


def _today(user):
    return timezone.localdate(timezone=_user_zone(user))


def _authorize(request, manage=False):
    if request.user.role not in ('admin', 'supervisor', 'staff') or request.user.organization_id != current_org_id():
        raise HttpError(403, 'Clinical staff access required')
    require_permission(request, 'client_programs')
    if manage:
        if request.user.role not in ('admin', 'supervisor'):
            raise HttpError(403, 'Supervisor or administrator required')
        require_permission(request, 'client_programs_edit')


def _can_manage(request):
    return request.user.role in ('admin', 'supervisor') and user_has_permission(
        request.user, resolve_permission_organization(request), 'client_programs_edit')


def _client(request, client_id, manage=False):
    _authorize(request, manage)
    return _get_client_or_404(request, client_id)


def _caregivers(client):
    links = Q(caregiver_client_id=client.pk)
    if client.external_id and client.external_id.isdigit():
        links |= Q(caregiver_client_id__isnull=True, external_client_id=int(client.external_id))
    return User.objects.filter(links, organization_id=current_org_id(),
        external_admin_id=client.external_admin_id, role='caregiver', is_active=True)


@staff_router.post('/clients/{client_id}/caregivers')
def create_caregiver(request, client_id: int, data: CaregiverCreateInput):
    from datetime import timedelta
    from django.conf import settings
    from django.db import IntegrityError
    from apps.accounts import step_up
    from apps.accounts.models import PasswordSetLink
    from apps.notifications.service import send_password_set_invite

    if request.user.role != User.Role.ADMIN:
        raise HttpError(403, 'Administrator required')
    require_permission(request, 'admin_users_edit')
    step_up.require_step_up(request)
    client = _client(request, client_id)
    if request.user.organization_id != client.organization_id:
        raise HttpError(403, 'Access denied')
    if request.user.external_admin_id is not None and request.user.external_admin_id != client.external_admin_id:
        raise HttpError(403, 'Access denied')
    if client.external_admin_id is not None and not request.tenant.tpms_admin_ids.filter(
            admin_id=client.external_admin_id, is_active=True).exists():
        raise HttpError(403, 'Access denied')
    if User.objects.filter(email__iexact=data.email).exists():
        raise HttpError(409, 'An account with this email already exists')
    try:
        with transaction.atomic():
            user = User.objects.create_user(email=data.email.lower(), password=None,
                first_name=data.first_name, last_name=data.last_name, role=User.Role.CAREGIVER,
                organization_id=client.organization_id, caregiver_client_id=client.pk,
                external_admin_id=client.external_admin_id,
                external_client_id=int(client.external_id) if client.external_id and client.external_id.isdigit() else None)
            link, token = PasswordSetLink.generate(user, created_by=request.user,
                expires_at=timezone.now() + timedelta(days=2))
            url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/set-password?token={token}"
            _audit(request, user, 'caregiver_created')
    except IntegrityError:
        raise HttpError(409, 'An account with this email already exists')
    send_password_set_invite(user.email, user.first_name, url, link.expires_at)
    return dict(id=user.pk, name=user.full_name, url=url)


def _portal_client(request):
    if request.user.role != 'caregiver' or request.user.organization_id != current_org_id():
        raise HttpError(403, 'Caregiver access required')
    _, client = _scope(request)
    if client.external_admin_id != request.user.external_admin_id:
        raise HttpError(403, 'Access denied')
    return client


def _assignments(client):
    return PracticeAssignment.objects.filter(client=client).select_related('caregiver').annotate(
        submission_count=Count('submissions'),
        pending_count=Count('submissions', filter=Q(submissions__review__isnull=True)))


def _get(qs, pk, label):
    row = qs.filter(pk=pk).first()
    if row is None:
        raise HttpError(404, f'{label} not found')
    return row


def _assignment_output(row, user):
    return dict(id=row.pk, title=row.title, instructions=row.instructions, due_date=row.due_date,
                caregiver_id=row.caregiver_id, caregiver_name=row.caregiver.full_name or 'Caregiver',
                program_id=row.program_id, target_id=row.target_id, program_name=row.program_name,
                target_name=row.target_name, version=row.version, previous_id=row.previous_id,
                created_at=row.created_at, assigned_date=timezone.localdate(row.created_at, timezone=_user_zone(user)),
                archived_at=row.archived_at, archive_reason=row.archive_reason,
                submission_count=row.submission_count, pending_count=row.pending_count)


def _submission_output(row):
    review = getattr(row, 'review', None)
    return dict(id=row.pk, assignment_id=row.assignment_id, practice_date=row.practice_date,
                unable_to_practice=row.unable_to_practice, attempts=row.attempts, successes=row.successes,
                reason=row.reason, notes=row.notes, created_at=row.created_at,
                review=dict(feedback=review.feedback, reviewed_at=review.created_at) if review else None)


def _page(qs, serialize, offset):
    return dict(count=qs.count(), items=[serialize(row) for row in qs[offset:offset + 20]])


def _audit(request, row, event):
    AuditLog.objects.create(actor_id=request.user.pk, actor_email=request.user.email,
                            actor_role=request.user.role, action='update' if event == 'archived' else 'create',
                            model=type(row).__name__, object_id=str(row.pk),
                            object_repr=f'{type(row).__name__} #{row.pk}', changes={'event': event})


@staff_router.get('/clients/{client_id}/options')
def options(request, client_id: int):
    client = _client(request, client_id, manage=True)
    # Prefer an exact external reference; never union unrelated local/external numeric identifiers.
    owner_id = int(client.external_id) if client.external_id and client.external_id.isdigit() else client.pk
    programs = Program.objects.filter(external_client_id=owner_id, is_template=False,
                                       archived_at__isnull=True, status='active').order_by('name', 'id')
    return dict(caregivers=[dict(id=u.pk, name=u.full_name or 'Caregiver') for u in _caregivers(client).order_by('id')],
                programs=[dict(id=p.pk, name=p.name, targets=[dict(id=t.pk, name=t.name)
                            for t in Target.objects.filter(program=p).order_by('name', 'id')]) for p in programs])


@staff_router.get('/clients/{client_id}/assignments')
def staff_assignments(request, client_id: int, offset: int = 0, pending_only: bool = False):
    client = _client(request, client_id)
    if offset < 0:
        raise HttpError(400, 'Invalid offset')
    qs = _assignments(client)
    if pending_only:
        qs = qs.filter(pending_count__gt=0)
    return dict(**_page(qs, lambda row: _assignment_output(row, request.user), offset),
                today=_today(request.user), can_manage=_can_manage(request))


def _publish(request, client, data, previous=None):
    if data.due_date < _today(request.user):
        raise HttpError(400, 'Due date cannot be in the past')
    if client.status != 'active':
        raise HttpError(409, 'Home practice can only be assigned to active clients')
    caregiver = _get(_caregivers(client), data.caregiver_id, 'Caregiver')
    program = target = None
    if data.program_id is not None:
        owner_id = int(client.external_id) if client.external_id and client.external_id.isdigit() else client.pk
        program = _get(Program.objects.filter(external_client_id=owner_id, is_template=False,
                       status='active', archived_at__isnull=True), data.program_id, 'Program')
    if data.target_id is not None:
        if program is None:
            raise HttpError(400, 'Select a program before selecting a target')
        target = _get(Target.objects.filter(program=program), data.target_id, 'Target')
    row = PracticeAssignment.objects.create(client=client, caregiver=caregiver, program=program, target=target,
        program_name=program.name if program else '', target_name=target.name if target else '',
        title=data.title, instructions=data.instructions, due_date=data.due_date,
        previous=previous, version=previous.version + 1 if previous else 1, created_by=request.user)
    _audit(request, row, 'published')
    return _assignment_output(_assignments(client).get(pk=row.pk), request.user)


@staff_router.post('/clients/{client_id}/assignments', response={201: dict})
@transaction.atomic
def publish(request, client_id: int, data: AssignmentInput):
    return 201, _publish(request, _client(request, client_id, manage=True), data)


def _staff_assignment(request, assignment_id, manage=False, lock=False):
    _authorize(request, manage)
    qs = PracticeAssignment.objects.all()
    if lock:
        qs = qs.select_for_update()
    row = _get(qs, assignment_id, 'Activity')
    _get_client_or_404(request, row.client_id)
    return row


@staff_router.post('/assignments/{assignment_id}/revise', response={201: dict})
@transaction.atomic
def revise(request, assignment_id: int, data: AssignmentInput):
    previous = _staff_assignment(request, assignment_id, manage=True, lock=True)
    if previous.archived_at:
        raise HttpError(409, 'This activity is already archived or superseded')
    result = _publish(request, previous.client, data, previous)
    previous.archived_at = timezone.now()
    previous.archive_reason = 'Replaced by a new version'
    previous.save(update_fields=['archived_at', 'archive_reason', 'updated_at'])
    _audit(request, previous, 'archived')
    return 201, result


@staff_router.post('/assignments/{assignment_id}/archive')
@transaction.atomic
def archive(request, assignment_id: int, data: ArchiveInput):
    row = _staff_assignment(request, assignment_id, manage=True, lock=True)
    if row.archived_at:
        raise HttpError(409, 'Activity is already archived')
    row.archived_at = timezone.now()
    row.archive_reason = data.reason
    row.save(update_fields=['archived_at', 'archive_reason', 'updated_at'])
    _audit(request, row, 'archived')
    return dict(id=row.pk)


def _submissions(row, offset, pending_only=False):
    if offset < 0:
        raise HttpError(400, 'Invalid offset')
    qs = PracticeSubmission.objects.filter(assignment=row).select_related('review')
    if pending_only:
        qs = qs.filter(review__isnull=True)
    return _page(qs, _submission_output, offset)


@staff_router.get('/assignments/{assignment_id}/submissions')
def staff_submissions(request, assignment_id: int, offset: int = 0, pending_only: bool = False):
    return _submissions(_staff_assignment(request, assignment_id), offset, pending_only)


@staff_router.post('/submissions/{submission_id}/review')
@transaction.atomic
def review(request, submission_id: int, data: ReviewInput):
    _authorize(request, manage=True)
    row = _get(PracticeSubmission.objects.select_for_update(), submission_id, 'Practice report')
    _staff_assignment(request, row.assignment_id, manage=True)
    existing = PracticeReview.objects.filter(submission=row).first()
    if existing:
        if existing.created_by_id == request.user.pk and existing.feedback == data.feedback.strip():
            return dict(id=existing.pk)
        raise HttpError(409, 'This report has already been reviewed; refresh to see the feedback')
    result = PracticeReview.objects.create(submission=row, feedback=data.feedback.strip(), created_by=request.user)
    _audit(request, result, 'reviewed')
    return dict(id=result.pk)


@portal_router.get('/assignments')
def portal_assignments(request, offset: int = 0):
    client = _portal_client(request)
    if offset < 0:
        raise HttpError(400, 'Invalid offset')
    return dict(**_page(_assignments(client).filter(caregiver=request.user),
                       lambda row: _assignment_output(row, request.user), offset), today=_today(request.user))


def _portal_assignment(request, assignment_id, lock=False):
    client = _portal_client(request)
    qs = PracticeAssignment.objects.filter(client=client, caregiver=request.user)
    if lock:
        qs = qs.select_for_update()
    return _get(qs, assignment_id, 'Activity')


@portal_router.get('/assignments/{assignment_id}/submissions')
def portal_submissions(request, assignment_id: int, offset: int = 0):
    return _submissions(_portal_assignment(request, assignment_id), offset)


@portal_router.post('/assignments/{assignment_id}/submissions', response={201: dict, 200: dict})
@transaction.atomic
def submit(request, assignment_id: int, data: SubmissionInput):
    row = _portal_assignment(request, assignment_id, lock=True)
    payload = data.model_dump()
    existing = PracticeSubmission.objects.filter(assignment=row, request_id=data.request_id).first()
    if existing:
        if any(getattr(existing, key) != value for key, value in payload.items()):
            raise HttpError(409, 'This request ID was already used for a different report')
        return 200, _submission_output(existing)
    if row.archived_at:
        raise HttpError(409, 'This activity is archived. Ask your clinician for the current activity.')
    assigned_date = timezone.localdate(row.created_at, timezone=_user_zone(request.user))
    if data.practice_date > _today(request.user) or data.practice_date < assigned_date:
        raise HttpError(400, 'Practice date must be between assignment and today')
    result = PracticeSubmission.objects.create(assignment=row, created_by=request.user, **payload)
    _audit(request, result, 'submitted')
    return 201, _submission_output(result)
