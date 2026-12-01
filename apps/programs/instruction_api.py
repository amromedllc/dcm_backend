"""JWT-only instruction review, independent of the partner program API."""
from django.db import transaction
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field, field_validator
from apps.accounts.auth import jwt_auth
from apps.accounts.permissions import require_permission, user_has_permission, resolve_permission_organization
from apps.audit.models import AuditLog
from apps.clients.api import _get_accessible_clients
from apps.clients.models import ClientStaffAssignment
from shared.tenancy import current_org_id
from .models import (Program, ProgramInstructionRevision, ProgramInstructionAcknowledgment,
                     ProgramInstructionQuestion)
from .instruction_versions import ensure_instruction_revision, readable_sections

router = Router(auth=jwt_auth)


class MessageInput(Schema):
    message: str = Field(min_length=1, max_length=5000)

    @field_validator('message')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Enter a message')
        return value.strip()


def _authorize(request):
    from .api import _require_program_read
    if request.user.role not in ('admin', 'supervisor', 'staff'):
        raise HttpError(403, 'Clinical staff access required')
    _require_program_read(request)


def _program(request, program_id):
    from .api import _get_program_or_404
    _authorize(request)
    program = _get_program_or_404(request, program_id)
    if program.is_template:
        raise HttpError(404, 'Client program not found')
    return program


def _revision(request, revision_id):
    _authorize(request)
    row = ProgramInstructionRevision.objects.filter(pk=revision_id).first()
    if row is None:
        raise HttpError(404, 'Instruction version not found')
    _program(request, row.program_id)
    return row


def _manage(request):
    return request.user.role in ('admin', 'supervisor') and user_has_permission(
        request.user, resolve_permission_organization(request), 'client_programs_edit')


def _audit(request, row, event):
    AuditLog.objects.create(actor_id=request.user.pk, actor_email=request.user.email,
                            actor_role=request.user.role, action='create' if event != 'answered' else 'update',
                            model=type(row).__name__, object_id=str(row.pk),
                            object_repr=f'{type(row).__name__} #{row.pk}', changes={'event': event})


def _summary(row, request):
    questions = row.questions.filter(answered_at__isnull=True)
    if not _manage(request):
        questions = questions.filter(asker=request.user)
    return dict(id=row.pk, number=row.number, unanswered_questions=questions.count(), created_at=row.created_at, author_name=row.author_name,
                reviewed_at=ProgramInstructionAcknowledgment.objects.filter(revision=row, reviewer=request.user)
                .values_list('created_at', flat=True).first())


def _roster(request, revision):
    client_id = revision.program.external_client_id
    clients = _get_accessible_clients(request)
    client = clients.filter(pk=client_id).first() or clients.filter(external_id=str(client_id)).first()
    if client is None:
        return []
    assigned = ClientStaffAssignment.objects.filter(
        client=client, is_active=True, user__is_active=True,
        user__organization_id=current_org_id(), user__external_admin_id=client.external_admin_id,
        user__role__in=['admin', 'supervisor', 'staff']).select_related('user').order_by('user__last_name', 'user_id')
    acknowledgments = dict(ProgramInstructionAcknowledgment.objects.filter(revision=revision)
                           .values_list('reviewer_id', 'created_at'))
    return [dict(user_id=a.user_id, name=a.user.full_name or a.user.email,
                 reviewed_at=acknowledgments.get(a.user_id)) for a in assigned]


@router.get('/programs/{program_id}')
def versions(request, program_id: int):
    program = _program(request, program_id)
    latest = ensure_instruction_revision(program.pk)
    return dict(latest_id=latest.pk, can_manage=_manage(request),
                versions=[_summary(row, request) for row in ProgramInstructionRevision.objects.filter(program=program)])


@router.get('/revisions/{revision_id}')
def revision_detail(request, revision_id: int):
    row = _revision(request, revision_id)
    manage = _manage(request)
    previous = ProgramInstructionRevision.objects.filter(program_id=row.program_id, number__lt=row.number).first()
    questions = row.questions.select_related('asker', 'answered_by').order_by('created_at', 'id')
    if not manage:
        questions = questions.filter(asker=request.user)
    return dict(**_summary(row, request), program_id=row.program_id,
                sections=readable_sections(row.content),
                previous_sections=readable_sections(previous.content) if previous else [],
                can_manage=manage, staff=_roster(request, row) if manage else [],
                questions=[dict(id=q.pk, question=q.question, asker_name=q.asker.full_name or q.asker.email,
                                created_at=q.created_at, answer=q.answer, answered_at=q.answered_at,
                                answered_by=(q.answered_by.full_name or q.answered_by.email) if q.answered_by else None)
                           for q in questions])


@router.get('/clients/{client_id}/pending')
def pending(request, client_id: int):
    from .api import _assert_client_accessible
    from apps.clients.id_aliases import client_identifier_aliases
    _authorize(request)
    _assert_client_accessible(request, client_id)
    programs = Program.objects.filter(external_client_id__in=client_identifier_aliases(client_id),
                                       is_template=False, status='active', archived_at__isnull=True)
    result = []
    for program in programs:
        row = ensure_instruction_revision(program.pk)
        if row.number > 1 and not ProgramInstructionAcknowledgment.objects.filter(revision=row, reviewer=request.user).exists():
            result.append(dict(program_id=program.pk, program_name=program.name, revision_id=row.pk,
                               version=row.number, created_at=row.created_at))
    return result


@router.post('/revisions/{revision_id}/acknowledge')
@transaction.atomic
def acknowledge(request, revision_id: int):
    row = _revision(request, revision_id)
    acknowledgment, created = ProgramInstructionAcknowledgment.objects.get_or_create(
        revision=row, reviewer=request.user, defaults={'created_by': request.user})
    if created:
        _audit(request, acknowledgment, 'reviewed')
    return dict(revision_id=row.pk, reviewed_at=acknowledgment.created_at)


@router.post('/revisions/{revision_id}/questions', response={201: dict})
@transaction.atomic
def ask(request, revision_id: int, data: MessageInput):
    row = _revision(request, revision_id)
    question = ProgramInstructionQuestion.objects.create(revision=row, asker=request.user,
                                                         question=data.message, created_by=request.user)
    _audit(request, question, 'asked')
    return 201, dict(id=question.pk)


@router.post('/questions/{question_id}/answer')
@transaction.atomic
def answer(request, question_id: int, data: MessageInput):
    _authorize(request)
    if not _manage(request):
        raise HttpError(403, 'Supervisor program-edit permission required')
    question = ProgramInstructionQuestion.objects.select_for_update().filter(pk=question_id).first()
    if question is None:
        raise HttpError(404, 'Question not found')
    _program(request, question.revision.program_id)
    if question.answered_at:
        raise HttpError(409, 'This question already has a recorded answer')
    question.answer = data.message
    question.answered_at = timezone.now()
    question.answered_by = request.user
    question.save(update_fields=['answer', 'answered_at', 'answered_by', 'updated_at'])
    _audit(request, question, 'answered')
    return dict(id=question.pk)
