"""JWT-only staff learning and supervisor competency workflows."""
import csv
import io
from datetime import timedelta

from django.http import HttpResponse
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.auth import jwt_auth
from apps.accounts.models import User
from apps.accounts.permissions import require_permission
from apps.audit.models import AuditLog
from apps.notifications.models import Notification
from apps.notifications.service import _channel_enabled
from shared.tenancy import current_org_id
from .dates import learner_today
from .models import TrainingCourse, TrainingAssignment, TrainingAttempt, CompetencyAssessment
from .schemas import (CourseInput, AssignInput, ProgressInput, AttemptInput,
                      AssessmentInput, ReasonInput, StatusInput)

router = Router(auth=jwt_auth)
ROLES = ('admin', 'supervisor', 'staff')


def _authorize(request, manage=False):
    if request.user.role not in ROLES:
        raise HttpError(403, 'Staff training access required')
    require_permission(request, 'training_view')
    if manage:
        if request.user.role not in ('admin', 'supervisor'):
            raise HttpError(403, 'Training management requires a supervisor or administrator')
        require_permission(request, 'training_manage')


def _can_manage(request):
    from apps.accounts.permissions import get_user_permissions, resolve_permission_organization
    return request.user.role in ('admin', 'supervisor') and get_user_permissions(
        request.user, resolve_permission_organization(request)).get('training_manage', False)


def _people(request):
    # Shared users need both organization and exact facility, including native users.
    return User.objects.filter(organization_id=current_org_id(),
                               external_admin_id=request.user.external_admin_id,
                               role__in=ROLES)


def _courses(request):
    return TrainingCourse.objects.filter(external_admin_id=request.user.external_admin_id)


def _assignments(request, manage):
    qs = TrainingAssignment.objects.filter(
        course__external_admin_id=request.user.external_admin_id,
        learner_id__in=_people(request).values('pk'))
    if not manage:
        qs = qs.filter(learner_id=request.user.pk)
    return qs.select_related('course', 'learner').prefetch_related(
        Prefetch('attempts', queryset=TrainingAttempt.objects.order_by('created_at', 'id')),
        Prefetch('assessments', queryset=CompetencyAssessment.objects.select_related('assessor').order_by('created_at', 'id')))


def _get(qs, pk, label):
    row = qs.filter(pk=pk).first()
    if row is None:
        raise HttpError(404, f'{label} not found')
    return row


def _audit(request, row, event):
    AuditLog.objects.create(actor_id=request.user.pk, actor_email=request.user.email,
                            actor_role=request.user.role, action='create' if event == 'created' else 'update',
                            model=type(row).__name__, object_id=str(row.pk),
                            object_repr=f'{type(row).__name__} #{row.pk}', changes={'event': event})


def _course_output(row, manage):
    questions = row.questions if manage else [
        {'prompt': q['prompt'], 'options': q['options']} for q in row.questions]
    return dict(id=row.pk, title=row.title, description=row.description, lessons=row.lessons,
                questions=questions, criteria=row.criteria, pass_percent=row.pass_percent,
                validity_days=row.validity_days, status=row.status, created_at=row.created_at)


def _assignment_output(row):
    today = learner_today(row.learner)
    if row.cancellation_reason:
        status = 'cancelled'
    elif row.completed_at:
        status = 'expired' if row.expires_on and row.expires_on < today else 'completed'
    elif row.due_date < today:
        status = 'overdue'
    elif row.completed_lessons:
        status = 'in_progress'
    else:
        status = 'assigned'
    return dict(id=row.pk, course_id=row.course_id, course_title=row.course.title,
                learner_id=row.learner_id, learner_name=row.learner.full_name or row.learner.email,
                due_date=row.due_date, status=status, completed_lessons=row.completed_lessons,
                completed_at=row.completed_at, expires_on=row.expires_on,
                renewal_due=bool(row.completed_at and row.expires_on and row.expires_on <= today + timedelta(days=30)),
                cancellation_reason=row.cancellation_reason,
                attempts=[dict(id=a.pk, score=a.score, passed=a.passed, created_at=a.created_at) for a in row.attempts.all()],
                assessments=[dict(id=a.pk, assessor_name=a.assessor.full_name or a.assessor.email, results=a.results,
                                  passed=a.passed, notes=a.notes, created_at=a.created_at) for a in row.assessments.all()])


def _open_assignment(request, pk):
    row = _get(_assignments(request, _can_manage(request)).select_for_update(of=('self',)), pk, 'Assignment')
    if row.cancellation_reason or row.completed_at:
        raise HttpError(409, 'This assignment is closed')
    return row


def _complete(request, row):
    # Called with an assignment lock. No client-supplied score or completion flag.
    row._prefetched_objects_cache = {}
    if len(row.completed_lessons) != len(row.course.lessons):
        return
    if row.course.questions and not row.attempts.filter(passed=True).exists():
        return
    if row.course.criteria:
        latest = row.assessments.order_by('-created_at', '-id').first()
        if latest is None or not latest.passed:
            return
    row.completed_at = timezone.now()
    if row.course.validity_days:
        row.expires_on = learner_today(row.learner) + timedelta(days=row.course.validity_days)
    row.save(update_fields=['completed_at', 'expires_on', 'updated_at'])
    _audit(request, row, 'completed')


@router.get('/people')
def people(request):
    _authorize(request, True)
    return [dict(id=u.pk, name=u.full_name or u.email, role=u.role) for u in _people(request).filter(is_active=True).order_by('last_name', 'first_name')]


@router.get('/courses')
def courses(request):
    _authorize(request)
    manage = _can_manage(request)
    qs = _courses(request)
    if not manage:
        qs = qs.filter(pk__in=_assignments(request, False).values('course_id'))
    return [_course_output(row, manage) for row in qs]


@router.post('/courses', response={201: dict})
@transaction.atomic
def create_course(request, data: CourseInput):
    _authorize(request, True)
    row = TrainingCourse.objects.create(**data.model_dump(), external_admin_id=request.user.external_admin_id,
                                        created_by=request.user)
    _audit(request, row, 'created')
    return 201, _course_output(row, True)


@router.put('/courses/{course_id}')
@transaction.atomic
def edit_course(request, course_id: int, data: CourseInput):
    _authorize(request, True)
    row = _get(_courses(request).select_for_update(), course_id, 'Course')
    if row.status != 'draft':
        raise HttpError(409, 'Published content is fixed. Create a new version to change it.')
    for key, value in data.model_dump().items():
        setattr(row, key, value)
    row.save()
    _audit(request, row, 'course_updated')
    return _course_output(row, True)


@router.post('/courses/{course_id}/copy', response={201: dict})
@transaction.atomic
def copy_course(request, course_id: int):
    _authorize(request, True)
    original = _get(_courses(request), course_id, 'Course')
    data = {key: getattr(original, key) for key in CourseInput.model_fields}
    data['title'] = (original.title[:185] + ' (new version)')
    row = TrainingCourse.objects.create(**data, external_admin_id=request.user.external_admin_id, created_by=request.user)
    _audit(request, row, 'created')
    return 201, _course_output(row, True)


@router.post('/courses/{course_id}/status')
@transaction.atomic
def course_status(request, course_id: int, data: StatusInput):
    _authorize(request, True)
    row = _get(_courses(request).select_for_update(), course_id, 'Course')
    if (row.status, data.status) not in [('draft', 'published'), ('published', 'archived')]:
        raise HttpError(409, 'Only draft → published → archived transitions are allowed')
    CourseInput(**{key: getattr(row, key) for key in CourseInput.model_fields})
    row.status = data.status
    row.save(update_fields=['status', 'updated_at'])
    _audit(request, row, data.status)
    return _course_output(row, True)


@router.get('/assignments')
def assignments(request):
    _authorize(request)
    return [_assignment_output(row) for row in _assignments(request, _can_manage(request))]


@router.post('/assignments', response={201: dict})
@transaction.atomic
def assign(request, data: AssignInput):
    _authorize(request, True)
    course = _get(_courses(request).select_for_update(), data.course_id, 'Course')
    learner = _get(_people(request).filter(is_active=True), data.learner_id, 'Staff member')
    if course.status != 'published':
        raise HttpError(409, 'Only published courses can be assigned')
    if data.due_date < learner_today(learner):
        raise HttpError(400, 'Choose today or a future due date')
    if TrainingAssignment.objects.filter(course=course, learner=learner, completed_at__isnull=True, cancellation_reason='').exists():
        raise HttpError(409, 'This person already has an open assignment for this course')
    row = TrainingAssignment.objects.create(course=course, learner=learner, due_date=data.due_date, created_by=request.user)
    if _channel_enabled(learner, 'training_assigned', 'web'):
        Notification.objects.create(recipient=learner, event_type='training_assigned', title='New training assigned',
                                    body=f'Complete your assigned training by {data.due_date.isoformat()}.', data={'url': '/training'})
    _audit(request, row, 'created')
    return 201, _assignment_output(row)


@router.post('/assignments/{assignment_id}/lessons')
@transaction.atomic
def complete_lesson(request, assignment_id: int, data: ProgressInput):
    _authorize(request)
    row = _open_assignment(request, assignment_id)
    if row.learner_id != request.user.pk:
        raise HttpError(403, 'Only the assigned learner can acknowledge lessons')
    if data.lesson_index >= len(row.course.lessons):
        raise HttpError(400, 'Lesson not found')
    if data.lesson_index not in row.completed_lessons:
        row.completed_lessons = sorted([*row.completed_lessons, data.lesson_index])
        row.save(update_fields=['completed_lessons', 'updated_at'])
        _complete(request, row)
        _audit(request, row, 'lesson_acknowledged')
    return _assignment_output(row)


@router.post('/assignments/{assignment_id}/attempts', response={201: dict})
@transaction.atomic
def submit_attempt(request, assignment_id: int, data: AttemptInput):
    _authorize(request)
    row = _open_assignment(request, assignment_id)
    if row.learner_id != request.user.pk:
        raise HttpError(403, 'Only the assigned learner can submit answers')
    questions = row.course.questions
    if len(row.completed_lessons) != len(row.course.lessons):
        raise HttpError(409, 'Complete the lessons before taking the quiz')
    if not questions or len(data.answers) != len(questions):
        raise HttpError(400, 'Answer every question in this course')
    if any(answer < 0 or answer >= len(q['options']) for q, answer in zip(questions, data.answers)):
        raise HttpError(400, 'An answer references an invalid option')
    correct = sum(q['correct_option'] == answer for q, answer in zip(questions, data.answers))
    # Compare the unrounded ratio: displayed rounding must never grant a pass.
    attempt = TrainingAttempt.objects.create(assignment=row, answers=data.answers, score=correct * 100 // len(questions),
                                             passed=correct * 100 >= row.course.pass_percent * len(questions), created_by=request.user)
    _complete(request, row)
    _audit(request, attempt, 'created')
    return 201, _assignment_output(row)


@router.post('/assignments/{assignment_id}/assessments', response={201: dict})
@transaction.atomic
def assess(request, assignment_id: int, data: AssessmentInput):
    _authorize(request, True)
    row = _open_assignment(request, assignment_id)
    if row.learner_id == request.user.pk:
        raise HttpError(403, 'Self-assessment cannot establish competency')
    if not row.course.criteria or len(data.results) != len(row.course.criteria):
        raise HttpError(400, 'Evaluate every competency criterion')
    if len(row.completed_lessons) != len(row.course.lessons) or (row.course.questions and not row.attempts.filter(passed=True).exists()):
        raise HttpError(409, 'The learner must finish the lessons and pass the quiz first')
    evidence = CompetencyAssessment.objects.create(assignment=row, assessor=request.user, results=data.results,
                                                   notes=data.notes, passed=all(data.results), created_by=request.user)
    _complete(request, row)
    _audit(request, evidence, 'created')
    return 201, _assignment_output(row)


@router.post('/assignments/{assignment_id}/cancel')
@transaction.atomic
def cancel(request, assignment_id: int, data: ReasonInput):
    _authorize(request, True)
    row = _get(_assignments(request, True).select_for_update(of=('self',)), assignment_id, 'Assignment')
    if row.cancellation_reason:
        raise HttpError(409, 'Assignment already cancelled')
    if not data.reason.strip():
        raise HttpError(400, 'A correction or cancellation reason is required')
    row.cancellation_reason = data.reason.strip()
    row.save(update_fields=['cancellation_reason', 'updated_at'])
    _audit(request, row, 'cancelled')
    return _assignment_output(row)


@router.get('/report.csv')
def report_csv(request):
    _authorize(request)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Assignment ID', 'Course', 'Staff member', 'Status', 'Due date',
                     'Completed at', 'Valid through', 'Best quiz score', 'Cancellation reason'])
    def safe(value):
        text = str(value or '')
        return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text
    for row in _assignments(request, _can_manage(request)):
        result = _assignment_output(row)
        writer.writerow([row.pk, safe(row.course.title), safe(row.learner.full_name or row.learner.email), result['status'],
                         row.due_date, row.completed_at or '', row.expires_on or '',
                         max((a.score for a in row.attempts.all()), default=''), safe(row.cancellation_reason)])
    response = HttpResponse(output.getvalue(), content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="staff-training.csv"'
    response['Cache-Control'] = 'private, no-store'
    return response
