from datetime import date, timedelta
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.db import models
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.api import _same_practice_q
from apps.accounts.auth import partner_auth, jwt_auth
from apps.accounts.permissions import require_permission
from apps.clients.id_aliases import client_identifier_aliases
from apps.programs.models import Program, Target, ProgramModule
from .models import GraphAnnotation, ClientAnnotation, ClientReportDraft, SavedInsightGraph, AssessmentRecord
from .schemas import (
    TrialDataPointSchema, BehaviorDataPointSchema, ABCDataPointSchema, ScatterplotSchema,
    AssessmentRecordSchema, AssessmentRecordCreateRequest, AssessmentDataPointSchema,
    ProgramSummarySchema, ModuleSummarySchema, TargetSummarySchema,
    GraphAnnotationSchema, GraphAnnotationCreateRequest, GraphAnnotationUpdateRequest,
    ClientAnnotationSchema, ClientAnnotationCreateRequest, ClientAnnotationUpdateRequest,
    SavedInsightGraphSchema, SavedInsightGraphCreateRequest, SavedInsightGraphUpdateRequest,
    TargetBaselineSchema, ClientReportDraftSchema, ClientReportDraftSaveRequest,
    DurationOccurrenceSchema, AssessmentProgramSummarySchema,
)
from .services import (
    get_trial_data_by_day, get_behavior_data_by_day, get_abc_data_by_day, get_assessment_data, get_program_summary, get_module_summary,
    get_program_mastery_criteria_detail, get_client_progress_report, get_client_progress_overview,
    compute_program_baseline, get_duration_occurrences, get_assessment_summary,
)
from .schemas import AnalyticsReplaySchema

router = Router(auth=partner_auth)


@router.get('/analytics/organization', auth=jwt_auth)
def organization_analytics(request, date_from: date | None = None, date_to: date | None = None, group_by: str = 'week'):
    _require_supervisor(request)
    require_permission(request, 'dashboard')
    if getattr(request, 'api_key', None) is not None:
        raise HttpError(403, 'Interactive administrator or supervisor access required.')
    try:
        zone = ZoneInfo(request.user.timezone or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo('UTC')
    with timezone.override(zone):
        to = date_to or timezone.localdate()
        frm = date_from or (to - timedelta(days=89))
        if frm > to or (to - frm).days > 365 or to > timezone.localdate():
            raise HttpError(400, 'Choose a valid past/current date range of at most 366 days.')
        if group_by not in ('week', 'month'):
            raise HttpError(400, 'Group by week or month.')
        from .organization_reporting import get_organization_report
        return get_organization_report(request, frm, to, group_by, zone)

_DEFAULT_DAYS = 90


def _resolve_dates(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    to = date_to or timezone.localdate()
    frm = date_from or (to - timedelta(days=_DEFAULT_DAYS))
    return frm, to


def with_user_timezone(fn):
    """
    Activates the requesting user's chosen display timezone (User.timezone)
    for the duration of the view — so the `__date` ORM lookups these
    analytics endpoints rely on for day-bucketing (e.g. `recorded_at__date`)
    group events by the user's local calendar day instead of the server's
    UTC day. A user with no preference set sees unchanged (UTC) behavior.
    """
    @wraps(fn)
    def wrapper(request, *args, **kwargs):
        tz_name = getattr(request.user, 'timezone', None)
        if not tz_name:
            return fn(request, *args, **kwargs)
        try:
            zone = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            return fn(request, *args, **kwargs)
        timezone.activate(zone)
        try:
            return fn(request, *args, **kwargs)
        finally:
            timezone.deactivate()
    return wrapper


def _require_analytics_read(request):
    _require_any_permission(request, (
        'client_progress', 'client_programs', 'client_report',
        'client_treatment_plan', 'client_overview',
    ))


def _assert_analytics_resource(request, *, program_id=None, target_id=None, client_id=None):
    from apps.programs.api import _assert_client_accessible, _get_program_or_404, _get_target_or_404
    if program_id is not None:
        _get_program_or_404(request, program_id)
    if target_id is not None:
        _get_target_or_404(request, target_id)
    if client_id is not None:
        _assert_client_accessible(request, client_id)


def _require_annotation_write(request):
    _require_supervisor(request)
    require_permission(request, 'client_programs_edit')


def _require_supervisor(request):
    if request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Supervisor or admin access required')


def _visible_saved_insights_qs(request):
    from apps.programs.api import _accessible_external_client_ids, _org_qs
    client_ids = _accessible_external_client_ids(request)
    resource_scope = (
        models.Q(program__external_client_id__in=client_ids)
        | models.Q(program__isnull=True, external_client_id__in=client_ids)
        | models.Q(program_id__in=_org_qs(request).values_list('id', flat=True))
    )
    return SavedInsightGraph.objects.filter(
        _same_practice_q(request.user, 'created_by__'), resource_scope,
    ).filter(
        models.Q(created_by=request.user)
        | models.Q(visibility=SavedInsightGraph.Visibility.EVERYONE)
        | models.Q(visibility=SavedInsightGraph.Visibility.ROLES, roles__contains=[request.user.role])
    )


def _serialize_saved_insight(view: SavedInsightGraph, request) -> dict:
    return {
        'id': view.id,
        'external_client_id': view.external_client_id,
        'program_id': view.program_id,
        'name': view.name,
        'config': view.config,
        'visibility': view.visibility,
        'roles': view.roles,
        'is_default': view.is_default,
        'display_order': view.display_order,
        'created_by_id': view.created_by_id,
        'is_mine': view.created_by_id == request.user.id,
        'created_at': view.created_at,
        'updated_at': view.updated_at,
    }


def _clear_default_saved_insights(view: SavedInsightGraph, request):
    qs = SavedInsightGraph.objects.filter(_same_practice_q(request.user, 'created_by__'))
    if view.program_id:
        qs = qs.filter(program_id=view.program_id)
    else:
        qs = qs.filter(program__isnull=True, external_client_id=view.external_client_id)
    qs.exclude(id=view.id).update(is_default=False)


# ---------------------------------------------------------------------------
# Trial graph data
# ---------------------------------------------------------------------------

_VALID_GROUP_BY = {'hinted_prompt_level', 'target', 'prompt_level', 'user', 'module', 'submodule'}
_VALID_TRIAL_X_AXIS = {'daily', 'session', 'trial'}
_VALID_ABC_GROUP_BY = {'antecedent', 'behavior', 'consequence', 'setting'}
_VALID_ASSESSMENT_GROUP_BY = {'assessment', 'domain', 'metric'}


@router.get('/analytics/programs/{program_id}/replay', response=AnalyticsReplaySchema)
@with_user_timezone
def program_replay(request, program_id: int, date_from: date | None = None,
                   date_to: date | None = None, session_id: int | None = None,
                   target_id: int | None = None, sub_item_key: str = '',
                   all_sessions: bool = False, measurement: str | None = None, y_metric: str = 'configured'):
    """Recorded session events and progressive graph calculations; never writes data."""
    _require_analytics_read(request)
    from apps.programs.api import _get_program_or_404
    from .replay import get_program_replay
    program = _get_program_or_404(request, program_id)
    if program.external_client_id is None:
        raise HttpError(404, 'Client program not found')
    if all_sessions and session_id is not None:
        raise HttpError(400, 'Choose either all sessions or a single session')
    if y_metric not in {'configured', 'avg_rating', 'rating', 'prompt_success'}:
        raise HttpError(400, 'Invalid replay metric')
    frm, to = _resolve_dates(date_from, date_to)
    if frm > to or (to - frm).days > 366:
        raise HttpError(400, 'Choose a date range of at most 367 days')
    return get_program_replay(program, frm, to, session_id, target_id, sub_item_key,
                              all_sessions=all_sessions, measurement=measurement, y_metric=y_metric)


@router.get('/analytics/programs/{program_id}/trials', response=list[TrialDataPointSchema])
@with_user_timezone
def program_trial_data(
    request,
    program_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    target_ids: str | None = None,   # comma-separated IDs to filter to specific targets
    group_by: str = 'target',        # 'target' (default) | 'prompt_level' | 'user' | 'module' | 'submodule'
    x_axis: str = 'daily',           # 'daily' | 'session' | 'trial'
    min_trials: int = 1,
):
    """
    Daily trial accuracy for a program, grouped into data series by `group_by`.
    Powers the main program graph.
    """
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    if group_by not in _VALID_GROUP_BY:
        raise HttpError(400, f'Invalid group_by: {group_by}')
    if x_axis not in _VALID_TRIAL_X_AXIS:
        raise HttpError(400, f'Invalid x_axis: {x_axis}')
    if not 1 <= min_trials <= 10000:
        raise HttpError(400, 'min_trials must be between 1 and 10000')
    frm, to = _resolve_dates(date_from, date_to)

    qs = Target.objects.filter(program_id=program_id)
    if target_ids:
        ids = [int(i) for i in target_ids.split(',') if i.strip().isdigit()]
        qs = qs.filter(id__in=ids)

    ids_list = list(qs.values_list('id', flat=True))
    return get_trial_data_by_day(ids_list, frm, to, group_by=group_by, x_axis=x_axis, min_trials=min_trials)


@router.get('/analytics/targets/{target_id}/trials', response=list[TrialDataPointSchema])
@with_user_timezone
def target_trial_data(
    request,
    target_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Single-target drill-down. Powers the target detail graph."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, target_id=target_id)
    frm, to = _resolve_dates(date_from, date_to)
    return get_trial_data_by_day([target_id], frm, to)


# ---------------------------------------------------------------------------
# Behavior graph data
# ---------------------------------------------------------------------------

@router.get('/analytics/programs/{program_id}/behaviors', response=list[BehaviorDataPointSchema])
@with_user_timezone
def program_behavior_data(
    request,
    program_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    x_axis: str = 'daily',
):
    """Daily behavior frequency and duration per target. Powers behavior reduction graphs."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    if x_axis not in {'daily', 'session'}:
        raise HttpError(400, 'Invalid x_axis')
    frm, to = _resolve_dates(date_from, date_to)
    target_ids = list(
        Target.objects.filter(program_id=program_id).values_list('id', flat=True)
    )
    return get_behavior_data_by_day(target_ids, frm, to, x_axis=x_axis)


@router.get('/analytics/programs/{program_id}/assessment-summary', response=AssessmentProgramSummarySchema)
@with_user_timezone
def program_assessment_summary(request, program_id: int):
    """Per-area scores for an assessment program: latest score, change since the previous administration."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    from apps.programs.api import _get_program_or_404
    _get_program_or_404(request, program_id)
    return get_assessment_summary(program_id)


@router.get('/analytics/programs/{program_id}/duration-occurrences', response=list[DurationOccurrenceSchema])
@with_user_timezone
def program_duration_occurrences(
    request,
    program_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Each timed occurrence per session and target — the "All Trials" duration view."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    from apps.programs.api import _get_program_or_404
    _get_program_or_404(request, program_id)
    frm, to = _resolve_dates(date_from, date_to)
    target_ids = list(Target.objects.filter(program_id=program_id).values_list('id', flat=True))
    return get_duration_occurrences(target_ids, frm, to)


@router.get('/analytics/clients/{client_id}/abc', response=list[ABCDataPointSchema])
@with_user_timezone
def client_abc_data(
    request,
    client_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    group_by: str = 'behavior',
    antecedent: str | None = None,
    behavior: str | None = None,
    consequence: str | None = None,
    setting: str | None = None,
):
    """Daily ABC event counts grouped by antecedent, behavior, consequence, or setting."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, client_id=client_id)
    if group_by not in _VALID_ABC_GROUP_BY:
        raise HttpError(400, f'Invalid group_by: {group_by}')
    frm, to = _resolve_dates(date_from, date_to)
    return get_abc_data_by_day(
        client_id,
        frm,
        to,
        group_by=group_by,
        antecedent=antecedent,
        behavior=behavior,
        consequence=consequence,
        setting=setting,
    )


@router.get('/analytics/clients/{client_id}/assessment-records', response=list[AssessmentRecordSchema])
def list_assessment_records(request, client_id: int):
    _require_analytics_read(request)
    _assert_analytics_resource(request, client_id=client_id)
    return list(AssessmentRecord.objects.filter(external_client_id__in=client_identifier_aliases(client_id)))


@router.post('/analytics/clients/{client_id}/assessment-records', response={201: AssessmentRecordSchema})
def create_assessment_record(request, client_id: int, data: AssessmentRecordCreateRequest):
    _require_supervisor(request)
    require_permission(request, 'client_programs_edit')
    _assert_analytics_resource(request, client_id=client_id)
    record = AssessmentRecord.objects.create(
        external_client_id=client_id,
        created_by=request.user,
        **data.dict(),
    )
    return 201, record


@router.get('/analytics/clients/{client_id}/assessments', response=list[AssessmentDataPointSchema])
def client_assessment_data(
    request,
    client_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    group_by: str = 'domain',
    assessment_name: str | None = None,
    domain: str | None = None,
    metric: str | None = None,
):
    """Assessment score graph data grouped by assessment, domain, or metric."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, client_id=client_id)
    if group_by not in _VALID_ASSESSMENT_GROUP_BY:
        raise HttpError(400, f'Invalid group_by: {group_by}')
    frm, to = _resolve_dates(date_from, date_to)
    return get_assessment_data(
        client_id,
        frm,
        to,
        group_by=group_by,
        assessment_name=assessment_name,
        domain=domain,
        metric=metric,
    )


# ---------------------------------------------------------------------------
# Program summary — all target cards in one request
# ---------------------------------------------------------------------------

@router.get('/analytics/programs/{program_id}/baseline', response=list[TargetBaselineSchema])
@with_user_timezone
def program_baseline(request, program_id: int, sessions: int = 3):
    """Baseline % correct per target, from each target's first N sessions of data."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    from apps.programs.api import _get_program_or_404
    _get_program_or_404(request, program_id)
    return compute_program_baseline(program_id, max(1, min(sessions, 20)))


@router.get('/analytics/programs/{program_id}/summary', response=ProgramSummarySchema)
@with_user_timezone
def program_summary(
    request,
    program_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """
    Per-target summary for the program detail page.
    Returns status, total trials, avg accuracy, and trend for every target.
    """
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    frm, to = _resolve_dates(date_from, date_to)
    targets = get_program_summary(program_id, frm, to)
    mastery_value, mastery_metric, mastery_varies = get_program_mastery_criteria_detail(program_id)
    return {
        'program_id': program_id,
        'date_from': frm,
        'date_to': to,
        'targets': targets,
        'mastery_criteria_pct': int(mastery_value) if mastery_metric == 'pct_correct' and mastery_value is not None else None,
        'mastery_criteria_value': mastery_value,
        'mastery_criteria_metric': mastery_metric,
        'mastery_criteria_varies': mastery_varies,
    }


# ---------------------------------------------------------------------------
# Client progress report — full aggregated report in one call
# ---------------------------------------------------------------------------

@router.get('/analytics/clients/{client_id}/report')
@with_user_timezone
def client_progress_report(
    request,
    client_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """
    Full client progress report in a single request.
    Returns session counts, program list, per-target mastery rates and trends.
    Replaces N+1 calls from the frontend report page.
    """
    from apps.accounts.permissions import require_permission
    require_permission(request, 'client_report')
    frm, to = _resolve_dates(date_from, date_to)
    return get_client_progress_report(client_id, frm, to)


# ---------------------------------------------------------------------------
# Client progress overview — cumulative mastery timeline + per-program rollup
# across every program at once (powers the top-level Progress screen)
# ---------------------------------------------------------------------------

@router.get('/analytics/clients/{client_id}/progress-overview')
def client_progress_overview(request, client_id: int):
    """
    Consolidated client progress: raw mastery events (target/program/
    treatment-area/tags/status + timestamp) plus a per-program rollup
    (status counts, avg trials/sessions to mastery), across every program
    for the client in a single request. All-time — the frontend buckets,
    filters, and toggles cumulative vs. per-period client-side.
    """
    from apps.accounts.permissions import require_permission
    require_permission(request, 'client_progress')
    return get_client_progress_overview(client_id)


# ---------------------------------------------------------------------------
# Client-level annotations (Progress screen mastery chart)
# ---------------------------------------------------------------------------

@router.get('/analytics/clients/{client_id}/annotations', response=list[ClientAnnotationSchema])
def list_client_annotations(request, client_id: int):
    _require_analytics_read(request)
    _assert_analytics_resource(request, client_id=client_id)
    return list(ClientAnnotation.objects.filter(external_client_id__in=client_identifier_aliases(client_id)))


@router.post('/analytics/clients/{client_id}/annotations', response={201: ClientAnnotationSchema})
def create_client_annotation(request, client_id: int, data: ClientAnnotationCreateRequest):
    _require_annotation_write(request)
    _assert_analytics_resource(request, client_id=client_id)
    annotation = ClientAnnotation.objects.create(
        external_client_id=client_id,
        created_by=request.user,
        **data.dict(),
    )
    return 201, annotation


@router.patch('/analytics/client-annotations/{annotation_id}', response=ClientAnnotationSchema)
def update_client_annotation(request, annotation_id: int, data: ClientAnnotationUpdateRequest):
    _require_annotation_write(request)
    try:
        annotation = ClientAnnotation.objects.get(id=annotation_id)
    except ClientAnnotation.DoesNotExist:
        raise HttpError(404, 'Annotation not found')
    _assert_analytics_resource(request, client_id=annotation.external_client_id)
    for field, value in data.dict(exclude_none=True).items():
        setattr(annotation, field, value)
    annotation.save()
    return annotation


@router.delete('/analytics/client-annotations/{annotation_id}', response={204: None})
def delete_client_annotation(request, annotation_id: int):
    _require_annotation_write(request)
    try:
        annotation = ClientAnnotation.objects.get(id=annotation_id)
    except ClientAnnotation.DoesNotExist:
        raise HttpError(404, 'Annotation not found')
    _assert_analytics_resource(request, client_id=annotation.external_client_id)
    annotation.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Module summary
# ---------------------------------------------------------------------------

@router.get('/analytics/programs/{program_id}/modules/{module_id}/summary', response=ModuleSummarySchema)
@with_user_timezone
def module_summary(
    request,
    program_id: int,
    module_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Per-target summary scoped to a single module."""
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id)
    frm, to = _resolve_dates(date_from, date_to)
    try:
        mod = ProgramModule.objects.get(id=module_id, program_id=program_id)
    except ProgramModule.DoesNotExist:
        raise HttpError(404, 'Module not found')
    targets = get_module_summary(module_id, frm, to)
    return {
        'module_id': module_id,
        'module_name': mod.name,
        'date_from': frm,
        'date_to': to,
        'targets': targets,
    }


# ---------------------------------------------------------------------------
# Progress report drafts (server-side copy of the report editor's state)
# ---------------------------------------------------------------------------

_REPORT_VIEW_PERMISSIONS = (
    'client_report', 'reports_add_edit', 'reports_view_draft', 'reports_view_review', 'reports_view_archived',
)
_REPORT_EDIT_PERMISSIONS = ('reports_add_edit',)
_MAX_REPORT_DRAFT_BYTES = 8 * 1024 * 1024


def _require_any_permission(request, permissions) -> None:
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    organization = resolve_permission_organization(request)
    if not any(user_has_permission(request.user, organization, p) for p in permissions):
        raise HttpError(403, 'Insufficient permissions')


def _require_report_status_read(request, draft):
    if draft is None:
        return
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    organization = resolve_permission_organization(request)
    if user_has_permission(request.user, organization, 'reports_add_edit'):
        return
    permission = {
        'draft': 'reports_view_draft', 'in_review': 'reports_view_review',
        'archived': 'reports_view_archived',
    }.get(draft.status, 'client_report')
    require_permission(request, permission)


def _report_draft_payload(draft: ClientReportDraft | None) -> dict:
    if draft is None:
        return {'data': None, 'status': 'draft', 'updated_at': None, 'updated_by_name': None}
    return {
        'data': draft.data,
        'status': draft.status,
        'updated_at': draft.updated_at,
        'updated_by_name': draft.updated_by.full_name if draft.updated_by_id else None,
    }


@router.get('/analytics/clients/{client_id}/report-draft', response=ClientReportDraftSchema)
def get_client_report_draft(request, client_id: int):
    from apps.programs.api import _assert_client_accessible
    _require_any_permission(request, _REPORT_VIEW_PERMISSIONS)
    _assert_client_accessible(request, client_id)
    draft = ClientReportDraft.objects.select_related('updated_by').filter(
        external_client_id__in=client_identifier_aliases(client_id)
    ).first()
    _require_report_status_read(request, draft)
    return _report_draft_payload(draft)


@router.put('/analytics/clients/{client_id}/report-draft', response=ClientReportDraftSchema)
def save_client_report_draft(request, client_id: int, payload: ClientReportDraftSaveRequest):
    import json
    from apps.programs.api import _assert_client_accessible
    _require_any_permission(request, _REPORT_EDIT_PERMISSIONS)
    _assert_client_accessible(request, client_id)
    if len(json.dumps(payload.data)) > _MAX_REPORT_DRAFT_BYTES:
        raise HttpError(413, 'Report is too large to save')
    status = str(payload.data.get('status') or 'draft')[:20]
    if status not in {'draft', 'in_review', 'published', 'completed', 'archived'}:
        raise HttpError(400, 'Invalid report status')
    if status == 'archived':
        require_permission(request, 'reports_delete')
    draft, _created = ClientReportDraft.objects.update_or_create(
        external_client_id=client_id,
        defaults={'data': payload.data, 'status': status, 'updated_by': request.user},
    )
    draft.refresh_from_db()
    return _report_draft_payload(draft)


# ---------------------------------------------------------------------------
# Saved insight graphs
# ---------------------------------------------------------------------------

@router.get('/analytics/saved-insights', response=list[SavedInsightGraphSchema])
def list_saved_insights(
    request,
    program_id: int | None = None,
    external_client_id: int | None = None,
):
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id, client_id=external_client_id)
    qs = _visible_saved_insights_qs(request)
    if program_id is not None:
        qs = qs.filter(program_id=program_id)
    if external_client_id is not None:
        qs = qs.filter(external_client_id=external_client_id)
    return [_serialize_saved_insight(view, request) for view in qs]


@router.post('/analytics/saved-insights', response={201: SavedInsightGraphSchema})
def create_saved_insight(request, data: SavedInsightGraphCreateRequest):
    _require_analytics_read(request)
    if data.visibility not in SavedInsightGraph.Visibility.values:
        raise HttpError(400, f'Invalid visibility: {data.visibility}')
    if not data.program_id and not data.external_client_id:
        raise HttpError(400, 'program_id or external_client_id is required')

    _assert_analytics_resource(request, program_id=data.program_id, client_id=data.external_client_id)
    program = None
    if data.program_id:
        try:
            program = Program.objects.get(id=data.program_id)
        except Program.DoesNotExist:
            raise HttpError(404, 'Program not found')

    view = SavedInsightGraph.objects.create(
        external_client_id=data.external_client_id,
        program=program,
        name=data.name,
        config=data.config,
        visibility=data.visibility,
        roles=data.roles,
        is_default=data.is_default,
        display_order=data.display_order,
        created_by=request.user,
    )
    if view.is_default:
        _clear_default_saved_insights(view, request)
    return 201, _serialize_saved_insight(view, request)


@router.patch('/analytics/saved-insights/{view_id}', response=SavedInsightGraphSchema)
def update_saved_insight(request, view_id: int, data: SavedInsightGraphUpdateRequest):
    _require_analytics_read(request)
    try:
        view = _visible_saved_insights_qs(request).get(id=view_id)
    except SavedInsightGraph.DoesNotExist:
        raise HttpError(404, 'Saved insight graph not found')
    if view.created_by_id != request.user.id and request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Only the creator or a supervisor/admin can update this saved insight graph')
    if data.visibility is not None and data.visibility not in SavedInsightGraph.Visibility.values:
        raise HttpError(400, f'Invalid visibility: {data.visibility}')

    for field, value in data.dict(exclude_none=True).items():
        setattr(view, field, value)
    view.save()
    if view.is_default:
        _clear_default_saved_insights(view, request)
    return _serialize_saved_insight(view, request)


@router.delete('/analytics/saved-insights/{view_id}', response={204: None})
def delete_saved_insight(request, view_id: int):
    _require_analytics_read(request)
    try:
        view = _visible_saved_insights_qs(request).get(id=view_id)
    except SavedInsightGraph.DoesNotExist:
        raise HttpError(404, 'Saved insight graph not found')
    if view.created_by_id != request.user.id and request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Only the creator or a supervisor/admin can delete this saved insight graph')
    view.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Graph annotations
# ---------------------------------------------------------------------------

@router.get('/analytics/programs/{program_id}/annotations', response=list[GraphAnnotationSchema])
def list_annotations(request, program_id: int, target_id: int | None = None):
    _require_analytics_read(request)
    _assert_analytics_resource(request, program_id=program_id, target_id=target_id)
    qs = GraphAnnotation.objects.filter(program_id=program_id)
    if target_id is not None:
        qs = qs.filter(target_id=target_id)
    return list(qs)


@router.post('/analytics/programs/{program_id}/annotations', response={201: GraphAnnotationSchema})
def create_annotation(request, program_id: int, data: GraphAnnotationCreateRequest):
    _require_annotation_write(request)
    from apps.programs.api import _get_program_or_404
    _get_program_or_404(request, program_id)
    if data.target_id is not None and not Target.objects.filter(id=data.target_id, program_id=program_id).exists():
        raise HttpError(400, 'Target must belong to this program')

    if data.annotation_type == 'phase_range' and not data.end_date:
        raise HttpError(400, 'phase_range annotations require an end_date')
    if data.annotation_type != 'phase_range' and data.end_date:
        raise HttpError(400, 'end_date is only valid for phase_range annotations')

    annotation = GraphAnnotation.objects.create(
        program_id=program_id,
        created_by=request.user,
        **data.dict(),
    )
    return 201, annotation


@router.patch('/analytics/annotations/{annotation_id}', response=GraphAnnotationSchema)
def update_annotation(request, annotation_id: int, data: GraphAnnotationUpdateRequest):
    _require_annotation_write(request)
    try:
        annotation = GraphAnnotation.objects.get(id=annotation_id)
    except GraphAnnotation.DoesNotExist:
        raise HttpError(404, 'Annotation not found')
    _assert_analytics_resource(request, program_id=annotation.program_id)
    for field, value in data.dict(exclude_none=True).items():
        setattr(annotation, field, value)
    annotation.save()
    return annotation


@router.delete('/analytics/annotations/{annotation_id}', response={204: None})
def delete_annotation(request, annotation_id: int):
    _require_annotation_write(request)
    try:
        annotation = GraphAnnotation.objects.get(id=annotation_id)
    except GraphAnnotation.DoesNotExist:
        raise HttpError(404, 'Annotation not found')
    _assert_analytics_resource(request, program_id=annotation.program_id)
    annotation.delete()
    return 204, None


@router.get('/analytics/programs/{program_id}/scatterplot', response=ScatterplotSchema)
@with_user_timezone
def program_scatterplot(
    request,
    program_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    target_ids: str | None = None,
    bin_minutes: int = 60,
):
    """Recorded occurrences by local weekday/time, never an absence-of-behavior score."""
    from apps.accounts.permissions import require_permission
    from apps.programs.api import _get_program_or_404
    from .scatterplot import get_scatterplot_data

    require_permission(request, 'client_progress')
    program = _get_program_or_404(request, program_id)
    if program.is_template:
        raise HttpError(400, 'Scatterplots require a client program')
    frm, to = _resolve_dates(date_from, date_to)
    if frm > to or (to - frm).days > 365 or to == date.max:
        raise HttpError(400, 'Choose a date range of at most 366 days in chronological order')
    if bin_minutes not in (30, 60):
        raise HttpError(400, 'bin_minutes must be 30 or 60')
    targets = Target.objects.filter(program_id=program_id, measurement_type='scatterplot')
    if target_ids is not None:
        parts = target_ids.split(',')
        if not parts or any(not part.strip().isascii() or not part.strip().isdigit() or len(part.strip()) > 10 for part in parts) or len(parts) > 100:
            raise HttpError(400, 'target_ids must contain up to 100 comma-separated target IDs')
        requested = {int(part.strip()) for part in parts}
        available = set(targets.values_list('id', flat=True))
        if not requested.issubset(available):
            raise HttpError(404, 'Scatterplot target not found')
        targets = targets.filter(id__in=requested)
    return get_scatterplot_data(
        list(targets.values_list('id', flat=True)),
        client_identifier_aliases(program.external_client_id), frm, to, bin_minutes,
    )
