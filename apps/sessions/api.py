from datetime import date, datetime, time, timedelta
import logging

from django.db import IntegrityError, transaction
from django.db.models import Count
from django.utils import timezone
from ninja import Router, Form, File
from ninja.files import UploadedFile
from ninja.errors import HttpError

from apps.accounts.auth import partner_auth, jwt_auth
from apps.accounts.models import User
from apps.accounts.permissions import require_any_permission, require_permission
from apps.clients.id_aliases import client_identifier_aliases
from apps.programs.measurements import (
    aggregate_measurement, MEASUREMENT_LABELS,
    DURATION_MEASUREMENTS, RATE_MEASUREMENTS, BEHAVIOR_STYLE_MEASUREMENTS,
)
from shared.uploads import validate_media_upload
from .models import (
    Appointment, SessionRun, GroupSession, TrialEvent, BehaviorEvent, ABCEvent,
    ABCCategory, ABCItem, SessionMedia, SessionMediaComment, SessionSupervisionNote,
)
from .schemas import (
    SessionEditImpactSchema,
    AppointmentSchema, AppointmentCreateRequest, AppointmentUpdateRequest,
    AssignProgramsRequest, AssignedProgramSchema,
    SessionRunSchema, SessionStartRequest, SessionSubmitRequest, SessionRejectRequest,
    SessionLinkAppointmentRequest,
    GroupSessionSchema, GroupSessionStartRequest,
    SessionSubmitResponse, TargetAdvancedSchema, TargetFadedSchema,
    TrialEventSchema, TrialEventCreateRequest,
    BehaviorEventSchema, BehaviorEventCreateRequest,
    ABCEventSchema, ABCEventCreateRequest,
    ABCCategorySchema, ABCCategoryCreateRequest, ABCCategoryUpdateRequest,
    ABCItemCreateRequest, ABCItemUpdateRequest,
    SessionSyncPayload, SessionSyncResult,
    TrialSummaryItem,
    SessionMediaSchema, SessionMediaUpdateRequest,
    SessionMediaCommentSchema, SessionMediaCommentCreateRequest,
    SessionSupervisionNoteSchema, SessionSupervisionNoteCreateRequest,
)
from .services import build_program_snapshot, resolve_session_lesson, submit_session, approve_session, reject_session

router = Router(auth=partner_auth)


_SESSION_READ_CONTEXTS = (
    'sessions_view', 'client_sessions', 'client_history', 'client_notes',
    'notes_view', 'notes_create', 'notes_edit', 'review_queue_view',
    'session_start', 'sessions_manual_entry', 'session_approve',
    'sessions_edit', 'sessions_delete', 'sessions_edit_data',
)


def _require_session_read(request):
    require_any_permission(request, _SESSION_READ_CONTEXTS)


def _require_session_start(request) -> None:
    """Recording actions (start, add/remove data, submit, upload) need the
    session_start privilege, matching what the web app already hides."""
    require_permission(request, 'session_start')


def _require_recording_access(request, session_id: int) -> SessionRun:
    """Load a session and check the caller may add or change its data:
    manually entered sessions need sessions_manual_entry, live ones session_start."""
    session = _get_session_or_404(session_id, request)
    require_permission(
        request,
        'sessions_manual_entry' if session.entry_method == SessionRun.EntryMethod.MANUAL else 'session_start',
    )
    return session


def _session_for_data_change(request, session_id: int, reason: str = ''):
    """Load a session for adding or removing recorded data.

    Open sessions follow the recording privileges (session_start, or
    sessions_manual_entry for manual ones). A session that is already
    submitted or rejected can only be changed by someone with
    sessions_edit_data, who must give a reason. Approved data is locked.
    Returns (session, closed)."""
    session = _get_session_or_404(session_id, request)
    session = SessionRun.objects.select_for_update().get(pk=session.pk)
    if session.status == SessionRun.Status.APPROVED:
        raise HttpError(409, 'Approved session data is locked and cannot be edited.')
    if session.status == SessionRun.Status.OPEN:
        require_permission(
            request,
            'sessions_manual_entry' if session.entry_method == SessionRun.EntryMethod.MANUAL else 'session_start',
        )
        return session, False
    require_permission(request, 'sessions_edit_data')
    if not (reason or '').strip():
        raise HttpError(400, 'Give a reason for changing a completed session')
    return session, True


def _record_closed_session_edit(request, session: SessionRun, change: str, reason: str) -> None:
    """Audit-log a correction to a submitted or rejected session.
    Automatic target advancement and prompt fading are NOT re-run."""
    from apps.audit.models import AuditLog
    from shared.tenancy import current_org_id_or_none

    status_before = session.status
    AuditLog.objects.create(
        organization_id=current_org_id_or_none() or session.organization_id,
        actor_id=request.user.id,
        actor_email=request.user.email,
        actor_role=request.user.role,
        action=AuditLog.Action.UPDATE,
        model='SessionRun',
        object_id=str(session.id),
        object_repr=str(session)[:200],
        changes={
            'edited_after_completion': True,
            'change': change,
            'reason': reason.strip(),
            'status_before': status_before,
            'status_after': session.status,
        },
    )


MANUAL_MAX_BACKDATE = timedelta(days=365)
MANUAL_MAX_LENGTH = timedelta(hours=24)


def _validate_manual_window(started_at, ended_at):
    """Start/end for a session entered after the fact: both required, timezone
    aware, in order, not in the future, at most 24h long and within a year."""
    if started_at is None or ended_at is None:
        raise HttpError(400, 'A manual session needs a start time and an end time')
    if started_at.tzinfo is None or ended_at.tzinfo is None:
        raise HttpError(400, 'Session times must include a timezone')
    now = timezone.now()
    if ended_at > now + timedelta(minutes=5):
        raise HttpError(400, 'A manual session cannot end in the future')
    if ended_at <= started_at:
        raise HttpError(400, 'The end time must be after the start time')
    if ended_at - started_at > MANUAL_MAX_LENGTH:
        raise HttpError(400, 'A manual session cannot be longer than 24 hours')
    if started_at < now - MANUAL_MAX_BACKDATE:
        raise HttpError(400, 'A manual session cannot start more than a year ago')
    return started_at, ended_at


def _clamp_to_manual_window(session: SessionRun, value: datetime) -> datetime:
    """Events in a manual session are stamped inside the session's own window,
    whatever time the browser was when they were typed in."""
    if session.entry_method != SessionRun.EntryMethod.MANUAL or session.ended_at is None:
        return value
    return min(max(value, session.started_at), session.ended_at)


logger = logging.getLogger(__name__)

DEFAULT_ABC_CATEGORIES = [
    {'key': 'antecedent', 'label': 'Antecedent', 'is_required': True, 'display_order': 10},
    {'key': 'behavior', 'label': 'Behavior', 'is_required': True, 'display_order': 20},
    {'key': 'consequence', 'label': 'Consequence', 'is_required': True, 'display_order': 30},
    {'key': 'setting', 'label': 'Setting', 'is_required': False, 'display_order': 40},
    {'key': 'reporter', 'label': 'Reporter', 'is_required': False, 'display_order': 50},
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _accessible_external_client_ids(request) -> set[int]:
    """
    Practice/staff-assignment boundary translated into the loose
    external_client_id convention Appointment/SessionRun store (either a TPMS
    patient id, or for native appointments the local Client.id — by
    convention, see project memory on native mode). Reuses
    _get_accessible_clients so appointments/sessions are bound by the exact
    same practice/assignment rule the client list already enforces, instead
    of only checking role/staff-ownership — otherwise, in a tenant schema
    serving more than one TPMS practice, any staff/admin/supervisor from one
    practice could read or act on another practice's appointments/sessions
    purely by id.
    """
    from apps.clients.api import _get_accessible_clients

    ids: set[int] = set()
    for client_id, external_id in _get_accessible_clients(request).values_list('id', 'external_id'):
        ids.add(client_id)
        if external_id:
            try:
                ids.add(int(external_id))
            except (TypeError, ValueError):
                pass
    return ids


def _client_recording_assigned(request, client, *, lock=False):
    if request.user.role == 'admin':
        return True
    if request.user.role not in ('staff', 'supervisor'):
        return False
    from apps.clients.models import ClientStaffAssignment
    qs = ClientStaffAssignment.objects.filter(client=client, user=request.user, is_active=True)
    if lock:
        qs = qs.select_for_update()
    return qs.first() is not None


def _require_client_recording_assignment(request, client):
    if not _client_recording_assigned(request, client, lock=True):
        raise HttpError(403, 'You must be assigned to this client in Manage Users before starting a session')


@router.get('/clients/{client_id}/recording-access', auth=jwt_auth)
def client_recording_access(request, client_id: int):
    _require_session_read(request)
    from apps.clients.api import _get_client_or_404
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    client = _get_client_or_404(request, client_id)
    assigned = _client_recording_assigned(request, client)
    organization = resolve_permission_organization(request)
    can_create = user_has_permission(request.user, organization, 'sessions_create')
    return dict(
        can_start=assigned and can_create and user_has_permission(request.user, organization, 'session_start'),
        can_enter_manual=assigned and can_create and user_has_permission(request.user, organization, 'sessions_manual_entry'),
        reason=None if assigned else 'Ask an administrator to assign you to this client in Manage Users.',
    )


def _get_session_or_404(session_id: int, request) -> SessionRun:
    """
    Staff may only reach their own sessions (matches the scoping already
    applied in list_sessions below) — admin/supervisor can reach any session
    for a client in their accessible-clients scope. Without this, any staff
    user could read, edit, or delete another staff member's session (and its
    trial/behavior/ABC data) purely by guessing/incrementing a session id,
    since every caller of this helper — get/delete session, trials,
    behaviors, abc, submit, sync — otherwise had no ownership check at all.
    """
    _require_session_read(request)
    qs = SessionRun.objects.select_related('staff').filter(
        external_client_id__in=_accessible_external_client_ids(request),
    ).order_by('-started_at')
    if request.user.role == 'staff':
        qs = qs.filter(staff_id=request.user.id)
    try:
        return qs.get(id=session_id)
    except SessionRun.DoesNotExist:
        raise HttpError(404, 'Session not found')


def _assert_client_accessible(request, client_id: int) -> int:
    if client_id not in _accessible_external_client_ids(request):
        raise HttpError(404, 'Client not found')
    return _canonical_external_client_id(client_id)


def _serialize_abc(event: ABCEvent) -> dict:
    return {
        'id': event.id,
        'session_run_id': event.session_run_id,
        'client_id': event.external_client_id,
        'occurred_at': event.occurred_at,
        'ended_at': event.ended_at,
        'duration_seconds': event.duration_seconds,
        'antecedent': event.antecedent,
        'behavior_description': event.behavior_description,
        'consequence': event.consequence,
        'setting': event.setting,
        'staff_response': event.staff_response,
        'notes': event.notes,
        'structured_values': event.structured_values,
        'client_event_id': event.client_event_id,
    }


def _ensure_default_abc_categories(request) -> None:
    if ABCCategory.objects.exists():
        return
    for row in DEFAULT_ABC_CATEGORIES:
        ABCCategory.objects.create(created_by=request.user, allow_free_text=True, is_active=True, **row)


def _serialize_abc_category(category: ABCCategory) -> dict:
    return {
        'id': category.id,
        'key': category.key,
        'label': category.label,
        'is_required': category.is_required,
        'allow_free_text': category.allow_free_text,
        'display_order': category.display_order,
        'is_active': category.is_active,
        'items': [
            {
                'id': item.id,
                'label': item.label,
                'display_order': item.display_order,
                'is_active': item.is_active,
                'created_at': item.created_at,
                'updated_at': item.updated_at,
            }
            for item in category.items.all()
        ],
        'created_at': category.created_at,
        'updated_at': category.updated_at,
    }


def _build_trial_summary(session_run: SessionRun) -> list[TrialSummaryItem]:
    """
    Per-target trial summary for a single session. Scoped to one session_run,
    so 1 grouped query + one score-breakdown query — fine for single-session
    endpoints. list_sessions has its own batched version (_trial_summaries_for_sessions)
    to avoid repeating this per session in a list.
    """
    rows = (
        session_run.trial_events
        .values('target_id', 'target_name', 'response_score')
        .annotate(count=Count('id'))
    )
    by_target: dict[int, dict] = {}
    for row in rows:
        t = by_target.setdefault(row['target_id'], {'target_name': row['target_name'], 'total': 0, 'score_counts': {}})
        t['total'] += row['count']
        t['score_counts'][row['response_score']] = t['score_counts'].get(row['response_score'], 0) + row['count']

    result = []
    for target_id, t in by_target.items():
        max_score = _max_score_for_target(session_run.program_snapshot, target_id)
        correct = t['score_counts'].get(max_score, 0) if max_score is not None else 0
        total = t['total']
        result.append(TrialSummaryItem(
            target_id=target_id,
            target_name=t['target_name'],
            total_trials=total,
            correct_count=correct,
            pct_correct=round((correct / total * 100), 1) if total else 0.0,
        ))

    behavior_targets = _behavior_style_targets(session_run.program_snapshot)
    if behavior_targets:
        rows = list(
            BehaviorEvent.objects
            .filter(session_run=session_run, target_id__in=behavior_targets)
            .values('target_id', 'target_name', 'frequency_count', 'duration_seconds', 'occurred_at', 'observation_ended_at')
        )
        result += _behavior_summary_items(
            rows, behavior_targets, _session_window_seconds(session_run), session_run,
        )
    return result


def _trial_summaries_for_sessions(sessions: list[SessionRun]) -> dict[int, list[TrialSummaryItem]]:
    """
    Batched equivalent of _build_trial_summary for a list of sessions — one
    query total instead of ~(1 + 2 * distinct targets) per session. Used by
    list_sessions, which previously ran _build_trial_summary per row and
    turned "load my sessions" into hundreds of queries once a staff member
    had any meaningful session history.
    """
    session_ids = [s.id for s in sessions]
    if not session_ids:
        return {}

    rows = (
        TrialEvent.objects
        .filter(session_run_id__in=session_ids)
        .values('session_run_id', 'target_id', 'target_name', 'response_score')
        .annotate(count=Count('id'))
    )
    by_session: dict[int, dict[int, dict]] = {}
    for row in rows:
        by_target = by_session.setdefault(row['session_run_id'], {})
        t = by_target.setdefault(row['target_id'], {'target_name': row['target_name'], 'total': 0, 'score_counts': {}})
        t['total'] += row['count']
        t['score_counts'][row['response_score']] = t['score_counts'].get(row['response_score'], 0) + row['count']

    # Behavior-style targets (duration / rate / frequency) across the same
    # session set — one extra query rather than per-session.
    behavior_by_session: dict[int, dict[int, str]] = {
        s.id: _behavior_style_targets(s.program_snapshot) for s in sessions
    }
    all_behavior_target_ids = {tid for m in behavior_by_session.values() for tid in m}
    behavior_rows_by_session: dict[int, list[dict]] = {}
    if all_behavior_target_ids:
        for row in (
            BehaviorEvent.objects
            .filter(session_run_id__in=session_ids, target_id__in=all_behavior_target_ids)
            .values('session_run_id', 'target_id', 'target_name', 'frequency_count', 'duration_seconds', 'occurred_at', 'observation_ended_at')
        ):
            behavior_rows_by_session.setdefault(row['session_run_id'], []).append(row)

    result: dict[int, list[TrialSummaryItem]] = {}
    for session in sessions:
        by_target = by_session.get(session.id, {})
        items = []
        for target_id, t in by_target.items():
            max_score = _max_score_for_target(session.program_snapshot, target_id)
            correct = t['score_counts'].get(max_score, 0) if max_score is not None else 0
            total = t['total']
            items.append(TrialSummaryItem(
                target_id=target_id,
                target_name=t['target_name'],
                total_trials=total,
                correct_count=correct,
                pct_correct=round((correct / total * 100), 1) if total else 0.0,
            ))
        behavior_targets = behavior_by_session.get(session.id) or {}
        if behavior_targets:
            items += _behavior_summary_items(
                behavior_rows_by_session.get(session.id, []),
                behavior_targets,
                _session_window_seconds(session),
                session,
            )
        result[session.id] = items
    return result


def _max_score_for_target(snapshot: dict, target_id: int) -> int | None:
    """Finds the max response score from the prompting template captured in the snapshot."""
    for program in snapshot.get('programs', []):
        for target in program.get('targets', []):
            if target['id'] == target_id:
                pt = target.get('prompting_template')
                if pt and pt.get('levels'):
                    return max(level['score'] for level in pt['levels'])
    return None


_BEHAVIOR_TARGET_TYPES = {'duration', 'rate', 'frequency', 'scatterplot'}
_DEFAULT_MEASUREMENT_FOR_TYPE = {
    'duration': 'total_observed_duration',
    'rate': 'rate_per_minute',
    'frequency': 'frequency',
    'scatterplot': 'frequency',
}


def _behavior_style_targets(snapshot: dict) -> dict[int, str]:
    """{target_id: measurement} for snapshot targets whose data point is a
    duration / rate / frequency value computed from BehaviorEvents rather than
    trial accuracy."""
    out: dict[int, str] = {}
    for program in snapshot.get('programs', []):
        for t in program.get('targets', []):
            measurement = t.get('measurement') or ''
            mtype = t.get('measurement_type') or ''
            if measurement in BEHAVIOR_STYLE_MEASUREMENTS:
                out[t['id']] = measurement
            elif mtype in _BEHAVIOR_TARGET_TYPES and measurement != 'percent_correct':
                out[t['id']] = measurement or _DEFAULT_MEASUREMENT_FOR_TYPE[mtype]
    return out


def _session_window_seconds(session_run: SessionRun) -> float | None:
    start = session_run.started_at
    end = session_run.ended_at or session_run.submitted_at or session_run.reviewed_at
    if not start or not end or end <= start:
        return None
    return (end - start).total_seconds()


def _behavior_summary_items(
    rows: list[dict], target_measurement: dict[int, str], window_seconds: float | None,
    session=None,
) -> list[TrialSummaryItem]:
    """rows: BehaviorEvent .values('target_id','target_name','frequency_count','duration_seconds')
    already scoped to one session and to target_measurement's keys."""
    grouped: dict[int, dict] = {}
    for r in rows:
        if r.get('observation_ended_at') is not None and target_measurement.get(r['target_id']) not in RATE_MEASUREMENTS:
            continue
        g = grouped.setdefault(r['target_id'], {'name': r['target_name'], 'count': 0, 'durations': []})
        g['count'] += r['frequency_count']
        if r['duration_seconds'] is not None:
            g['durations'].append(r['duration_seconds'])

    items: list[TrialSummaryItem] = []
    for target_id, measurement in target_measurement.items():
        g = grouped.get(target_id)
        if not g:
            continue
        if measurement in DURATION_MEASUREMENTS:
            value = aggregate_measurement(measurement, durations=g['durations'])
        elif measurement in RATE_MEASUREMENTS:
            from apps.programs.measurements import session_rate_statistics
            count, seconds = session_rate_statistics(session, target_id, [r for r in rows if r['target_id'] == target_id]) if session else (g['count'], window_seconds)
            value = aggregate_measurement(
                measurement, event_count=count, seconds_elapsed=seconds,
            )
            g['count'] = count
        else:
            value = float(g['count'])
        items.append(TrialSummaryItem(
            target_id=target_id,
            target_name=g['name'],
            total_trials=g['count'],
            correct_count=0,
            pct_correct=0.0,
            measurement=measurement,
            measurement_value=round(value, 2),
            measurement_label=MEASUREMENT_LABELS.get(measurement, 'Frequency'),
        ))
    return items


def _get_tpms_appointment(external_appointment_id: int | None):
    if not external_appointment_id:
        return None
    return (
        Appointment.objects
        .filter(external_id=str(external_appointment_id))
        .only('start_time', 'end_time')
        .first()
    )


def _serialize_session(
    session: SessionRun,
    dcm_appt=None,
    trial_summary: list[TrialSummaryItem] | None = None,
    behavior_event_count: int | None = None,
    abc_event_count: int | None = None,
) -> dict:
    """
    trial_summary/behavior_event_count/abc_event_count can be precomputed and
    passed in (see list_sessions) to avoid per-session queries when serializing
    a batch. Single-session callers (get/create/submit/etc.) omit them and fall
    back to the per-session queries below.
    """
    staff = session.staff
    staff_name = f'{staff.first_name} {staff.last_name}'.strip() if staff else None
    if dcm_appt is None and session.external_appointment_id:
        dcm_appt = _get_tpms_appointment(session.external_appointment_id)
    return {
        'id': session.id,
        'client_id': session.external_client_id,
        'staff_id': session.staff_id,
        'staff_name': staff_name or (staff.email if staff else None),
        'appointment_id': session.external_appointment_id,
        'appointment_start_time': dcm_appt.start_time if dcm_appt else None,
        'appointment_end_time': dcm_appt.end_time if dcm_appt else None,
        'lesson_id': session.lesson_id,
        'session_name': session.session_name,
        'message_to_therapist': session.message_to_therapist,
        'status': session.status,
        'entry_method': session.entry_method,
        'service_setting': session.service_setting,
        'service_address': session.service_address,
        'started_at': session.started_at,
        'start_latitude': session.start_latitude,
        'start_longitude': session.start_longitude,
        'ended_at': session.ended_at,
        'submitted_at': session.submitted_at,
        'reviewed_at': session.reviewed_at,
        'rejection_reason': session.rejection_reason,
        'program_snapshot': session.program_snapshot,
        'trial_summary': trial_summary if trial_summary is not None else _build_trial_summary(session),
        'behavior_event_count': behavior_event_count if behavior_event_count is not None else session.behavior_events.filter(observation_ended_at__isnull=True).count(),
        'abc_event_count': abc_event_count if abc_event_count is not None else session.abc_events.count(),
        'created_at': session.created_at,
    }


# ---------------------------------------------------------------------------
# TPMS appointments via iOS API (TherapyPMS DB removed)
# ---------------------------------------------------------------------------

def _find_appointment(appt_id: int) -> Appointment | None:
    """Prefer external_id match (TPMS session id), then local PK."""
    return (
        Appointment.objects
        .filter(external_id=str(appt_id))
        .select_related('lesson')
        .first()
    ) or (
        Appointment.objects
        .filter(id=appt_id)
        .select_related('lesson')
        .first()
    )


@router.get('/provider-appointments', response=list[AppointmentSchema])
def list_provider_appointments(
    request,
    external_employee_id: int,
    status: str | None = None,
):
    """Return appointments for a provider from DCM's own synced data
    (Integrations → Pull Appointments), matched via Appointment.staff's
    external_employee_id — no live TherapyPMS call."""
    _require_session_read(request)
    qs = _appt_qs().filter(staff__external_employee_id=external_employee_id)
    if status:
        qs = qs.filter(status=status)
    return list(qs.order_by('start_time'))


@router.get('/my-schedule', response=list[AppointmentSchema])
def my_schedule(request, date: str | None = None):
    """Return appointments for the logged-in staff member on a given date
    (defaults to today), from DCM's own synced data."""
    _require_session_read(request)
    from datetime import date as dt_date

    target_date = date or dt_date.today().isoformat()
    try:
        target = dt_date.fromisoformat(target_date)
    except ValueError:
        raise HttpError(400, 'Invalid date — use YYYY-MM-DD')

    return list(
        _appt_qs()
        .filter(staff_id=request.user.id, start_time__date=target)
        .order_by('start_time')
    )


# ---------------------------------------------------------------------------
# Appointments
# ---------------------------------------------------------------------------

def _appt_qs():
    return Appointment.objects.annotate(
        assigned_program_count=Count('lesson__lesson_programs', distinct=True)
    )


def _get_appointment_or_404(request, appt_id: int) -> Appointment:
    """
    Same staff-ownership + accessible-client rule list_appointments already
    applies — staff may only reach their own appointments, and every role is
    bound to the accessible-clients practice/assignment scope. Without this,
    any staff user could read another staff member's appointment (client,
    notes, schedule) purely by guessing/incrementing an id.
    """
    _require_session_read(request)
    qs = _appt_qs().filter(external_client_id__in=_accessible_external_client_ids(request))
    if request.user.role == 'staff':
        qs = qs.filter(staff_id=request.user.id)
    try:
        return qs.get(id=appt_id)
    except Appointment.DoesNotExist:
        raise HttpError(404, 'Appointment not found')


@router.get('/appointments', response=list[AppointmentSchema])
def list_appointments(
    request,
    client_id: int | None = None,
    staff_id: int | None = None,
    date: str | None = None,
    status: str | None = None,
):
    _require_session_read(request)
    qs = _appt_qs().filter(external_client_id__in=_accessible_external_client_ids(request))
    if client_id:
        qs = qs.filter(
            external_client_id__in=(
                _accessible_external_client_ids(request)
                & client_identifier_aliases(client_id)
            )
        )
    if staff_id:
        qs = qs.filter(staff_id=staff_id)
    if date:
        qs = qs.filter(start_time__date=date)
    if status:
        qs = qs.filter(status=status)
    if request.user.role == 'staff':
        qs = qs.filter(staff_id=request.user.id)
    return list(qs.select_related())


@router.post('/appointments', response={201: AppointmentSchema})
def create_appointment(request, data: AppointmentCreateRequest):
    require_permission(request, 'appointments_create')
    if data.client_id not in _accessible_external_client_ids(request):
        raise HttpError(404, 'Client not found')
    accessible_clients = _get_accessible_clients(request)
    client = accessible_clients.filter(id=data.client_id).first()
    if client is None:
        # Appointment clients can also be addressed by their external TPMS ID.
        # Resolve that form only within the caller's already accessible client set.
        client = accessible_clients.filter(external_id=str(data.client_id)).first()
    if client is None:
        raise HttpError(404, 'Client not found')
    staff = User.objects.filter(
        id=data.staff_id,
        organization_id=request.user.organization_id,
        is_active=True,
    ).exclude(role=User.Role.CAREGIVER).first()
    if staff is None:
        raise HttpError(400, 'Choose an active staff member in this organization.')
    if staff.external_admin_id != client.external_admin_id:
        raise HttpError(400, 'The selected staff member and client must belong to the same facility.')
    payload = data.dict()
    external_client_id = payload.pop('client_id', None)
    appt = Appointment.objects.create(created_by=request.user, external_client_id=external_client_id, **payload)
    return 201, appt


@router.get('/appointments/{appt_id}', response=AppointmentSchema)
def get_appointment(request, appt_id: int):
    return _get_appointment_or_404(request, appt_id)


@router.get('/appointments/{appt_id}/programs', response=list[AssignedProgramSchema])
def get_appointment_programs(request, appt_id: int):
    """Returns programs currently assigned to this appointment."""
    appt = _find_appointment(appt_id)
    accessible_ids = _accessible_external_client_ids(request)
    if not appt or appt.external_client_id not in accessible_ids or (
        request.user.role == 'staff' and appt.staff_id != request.user.id
    ):
        return []
    if not appt.lesson_id:
        return []
    from apps.programs.models import LessonProgram
    rows = (
        LessonProgram.objects
        .filter(lesson_id=appt.lesson_id)
        .select_related('program')
        .order_by('display_order')
    )
    return [
        AssignedProgramSchema(
            id=lp.program.id,
            name=lp.program.name,
            category=lp.program.category,
            target_count=lp.program.targets.filter(status='active').count(),
        )
        for lp in rows
    ]


@router.post('/appointments/{appt_id}/programs', response=AppointmentSchema)
@transaction.atomic
def assign_appointment_programs(request, appt_id: int, data: AssignProgramsRequest):
    """
    Supervisor assigns which programs to run in this appointment.
    Creates or reuses a Lesson linked to the appointment, then replaces its program list.

    appt_id may be a DCM internal id or a TPMS external id — both are handled.
    If no DCM Appointment row exists yet, one is created from the times supplied
    by the client (from the live TherapyPMS API list) — the TPMS DB is not used.
    """
    require_permission(request, 'appointments_edit')
    if not data.program_ids and not data.clear_assignment:
        raise HttpError(400, 'Select at least one program before saving')

    accessible_ids = _accessible_external_client_ids(request)
    external_lookup = str(data.external_appointment_id or '').strip()
    appt = (
        Appointment.objects.filter(external_id=external_lookup).select_related('lesson').first()
        if external_lookup else _find_appointment(appt_id)
    )
    if appt and appt.external_client_id not in accessible_ids:
        raise HttpError(404, 'Appointment not found')

    if not appt:
        if data.clear_assignment:
            raise HttpError(404, 'Appointment not found')
        if not data.client_id:
            raise HttpError(400, 'client_id is required to assign programs to a new appointment')
        if data.client_id not in accessible_ids:
            raise HttpError(404, 'Client not found')
        if not data.start_time:
            raise HttpError(
                400,
                'start_time is required to assign programs to a TherapyPMS appointment '
                'that has not been linked in DCM yet',
            )
        end = data.end_time or data.start_time
        appt = Appointment.objects.create(
            external_id=external_lookup or str(appt_id),
            external_client_id=data.client_id,
            source=Appointment.Source.SYNCED,
            start_time=data.start_time,
            end_time=end,
            # Appointment.service_type is varchar(100) — TPMS's service_name
            # can be a joined multi-service string longer than that (e.g.
            # several billed services on one appointment), which raised a
            # DB-level DataError here instead of a clean 400. .create()
            # doesn't run full_clean(), so nothing else truncates this.
            service_type=(data.service_type or '')[:100],
            status=Appointment.Status.SCHEDULED,
            created_by=request.user,
        )

    from apps.programs.models import Lesson, LessonProgram
    from apps.programs.api import _validate_lesson_program_ids
    if data.client_id is not None and appt.external_client_id not in client_identifier_aliases(data.client_id):
        raise HttpError(404, 'Appointment not found for this client')
    if not data.clear_assignment:
        _validate_lesson_program_ids(request, appt.external_client_id, data.program_ids)
    from django.db import transaction

    with transaction.atomic():
        appt = Appointment.objects.select_for_update().get(pk=appt.pk)
        if appt.lesson_id:
            appt.lesson = Lesson.objects.select_for_update().get(pk=appt.lesson_id)
        if data.clear_assignment:
            if appt.lesson_id:
                lesson = appt.lesson
                appt.lesson = None
                appt.save(update_fields=['lesson'])
                if not lesson.is_reusable and not lesson.appointments.exists():
                    lesson.delete()
            return _appt_qs().get(id=appt.id)

        if appt.lesson_id and not appt.lesson.is_reusable and not appt.lesson.appointments.exclude(pk=appt.pk).exists():
            lesson = appt.lesson
        else:
            lesson = Lesson.objects.create(
                external_client_id=data.client_id or appt.external_client_id,
                name=appt.start_time.strftime('Session %b %d, %Y'),
                lesson_type=Lesson.LessonType.APPOINTMENT_LINKED,
                created_by=request.user,
            )
            appt.lesson_id = lesson.id
            appt.save(update_fields=['lesson_id'])

        LessonProgram.objects.filter(lesson=lesson).delete()
        for order, prog_id in enumerate(data.program_ids):
            LessonProgram.objects.create(
                lesson=lesson,
                program_id=prog_id,
                display_order=order,
            )

    return _appt_qs().get(id=appt.id)


@router.patch('/appointments/{appt_id}', response=AppointmentSchema)
def update_appointment(request, appt_id: int, data: AppointmentUpdateRequest):
    require_permission(request, 'appointments_edit')
    try:
        appt = Appointment.objects.get(
            id=appt_id,
            external_client_id__in=_accessible_external_client_ids(request),
        )
    except Appointment.DoesNotExist:
        raise HttpError(404, 'Appointment not found')
    updates = data.dict(exclude_none=True)
    changed_fields = {field for field, value in updates.items() if getattr(appt, field) != value}
    previous_staff_id = appt.staff_id
    for field, value in updates.items():
        setattr(appt, field, value)
    if 'start_time' in changed_fields and appt.start_time > timezone.now():
        appt.reminder_sent_at = None
    appt.save()
    if changed_fields & {'start_time', 'end_time', 'staff_id', 'status'}:
        from apps.notifications.service import notify_appointment_changed
        notify_appointment_changed(appt, changed_fields, previous_staff_id=previous_staff_id)
    return appt


# ---------------------------------------------------------------------------
# Sessions — start / list / detail
# ---------------------------------------------------------------------------

def _canonical_external_client_id(client_id: int) -> int:
    """SessionRun.external_client_id is meant to hold the TPMS patient id —
    the caregiver portal's JWT only ever knows that id, never a local PK —
    but every staff-side URL/hook (/clients/{clientId}/..., useClientSessions)
    passes the local DCM Client.id instead (see _get_client_or_404, which
    looks clients up by id, not external_id). Resolve to the real TPMS id
    here so storage and lookups agree regardless of which one the caller
    sent — mirrors _find_appointment's equivalent normalization for
    external_appointment_id."""
    from apps.clients.models import Client
    client = Client.objects.filter(id=client_id).first()
    if client and client.external_id and client.external_id.isdigit():
        return int(client.external_id)
    return client_id


@router.post('/sessions', response={201: SessionRunSchema})
@transaction.atomic
def start_session(request, data: SessionStartRequest):
    """
    Creates a new SessionRun and immediately captures the program snapshot.
    client_id is whatever the frontend's appointment/client row happened to
    expose — normally the local DCM Client.id (see _get_client_or_404) —
    appointment_id may be either the TPMS appointment ID or a local DCM
    Appointment PK (the frontend's appointment row id is whichever one
    _serialize_tpms_api_appointments happened to return — see
    _find_appointment). Both external_client_id and external_appointment_id
    are normalized to their TPMS ids before storage so they match what the
    caregiver portal (which only ever sees TPMS ids) looks sessions up by.
    """
    manual_started = manual_ended = None
    if data.manual:
        require_permission(request, 'sessions_manual_entry')
    else:
        _require_session_start(request)
    require_permission(request, 'sessions_create')
    if data.manual:
        manual_started, manual_ended = _validate_manual_window(data.started_at, data.ended_at)
    if data.client_id not in _accessible_external_client_ids(request):
        raise HttpError(404, 'Client not found')
    # Serialize default changes with start so one recording captures one setup version.
    from apps.clients.models import Client
    clients = Client.objects.select_for_update()
    locked_client = clients.filter(id=data.client_id).first() or clients.filter(external_id=str(data.client_id)).first()
    from apps.clients.api import _get_accessible_clients
    if locked_client is None or not _get_accessible_clients(request).filter(pk=locked_client.pk).exists():
        raise HttpError(404, 'Client not found')
    _require_client_recording_assignment(request, locked_client)
    external_lookup = str(data.external_appointment_id or '').strip()
    appt = (
        Appointment.objects.filter(external_id=external_lookup).select_related('lesson').first()
        if external_lookup else _find_appointment(data.appointment_id)
    ) if (data.appointment_id or external_lookup) else None
    if appt and appt.external_client_id not in client_identifier_aliases(data.client_id):
        raise HttpError(404, 'Appointment not found for this client')
    lesson_obj = resolve_session_lesson(
        data.client_id, explicit_lesson_id=data.lesson_id, appointment=appt, use_default=not data.manual,
    )
    if lesson_obj:
        from apps.programs.models import Lesson
        lesson_obj = Lesson.objects.select_for_update().get(pk=lesson_obj.pk)
    lesson_id = lesson_obj.id if lesson_obj else None
    external_appointment_id = data.appointment_id
    if external_lookup and external_lookup.isdigit():
        external_appointment_id = int(external_lookup)
    elif appt and appt.external_id and appt.external_id.isdigit():
        external_appointment_id = int(appt.external_id)
    snapshot = build_program_snapshot(
        client_id=data.client_id,
        lesson_id=lesson_id,
        rate_observation_mode=data.rate_observation_mode,
        restrict_to_lesson=False,
    )
    if lesson_obj and not snapshot['programs']:
        raise HttpError(400, 'This session setup has no runnable programs. Update its programs before starting.')
    session = SessionRun.objects.create(
        external_client_id=_canonical_external_client_id(data.client_id),
        service_setting=data.service_setting or ('Telehealth' if appt and appt.telehealth_link else ''),
        staff=request.user,
        external_appointment_id=external_appointment_id,
        lesson_id=lesson_id,
        **({
            'entry_method': SessionRun.EntryMethod.MANUAL,
            'started_at': manual_started,
            'ended_at': manual_ended,
        } if data.manual else {}),
        session_name=lesson_obj.name if lesson_obj else '',
        message_to_therapist=lesson_obj.therapist_message if lesson_obj else '',
        program_snapshot=snapshot,
        start_latitude=data.latitude,
        start_longitude=data.longitude,
        created_by=request.user,
    )
    return 201, _serialize_session(session)


# ---------------------------------------------------------------------------
# Group / co-treatment sessions (e.g. CPT 97154) — a thin shell over several
# ordinary per-client SessionRuns, so recording/approval/reporting/billing
# for each client works exactly as it does for a solo session. See
# GroupSession's docstring.
# ---------------------------------------------------------------------------

def _serialize_group_session(group: GroupSession, session_runs: list[SessionRun]) -> dict:
    staff = group.staff
    staff_name = f'{staff.first_name} {staff.last_name}'.strip() if staff else None
    return {
        'id': group.id,
        'staff_id': group.staff_id,
        'staff_name': staff_name or (staff.email if staff else None),
        'title': group.title,
        'started_at': group.started_at,
        'ended_at': group.ended_at,
        'session_runs': [_serialize_session(sr) for sr in session_runs],
    }


@router.post('/group-sessions', response={201: GroupSessionSchema})
def start_group_session(request, data: GroupSessionStartRequest):
    """Creates a GroupSession shell plus one normal SessionRun per client in
    data.clients — each gets its own program_snapshot, narrowed to that
    client's chosen program_ids if given, otherwise all of their assigned
    active programs (same default as a solo walk-in session)."""
    _require_session_start(request)
    require_permission(request, 'sessions_create')
    selections = data.clients
    client_ids = [c.client_id for c in selections]
    if len(client_ids) < 2:
        raise HttpError(400, 'A group session needs at least 2 clients.')
    if len(set(client_ids)) != len(client_ids):
        raise HttpError(400, 'Duplicate client in group roster.')
    accessible = _accessible_external_client_ids(request)
    for client_id in client_ids:
        if client_id not in accessible:
            raise HttpError(404, f'Client {client_id} not found')

    from django.db import transaction
    with transaction.atomic():
        from apps.clients.api import _get_accessible_clients
        clients = _get_accessible_clients(request).select_for_update()
        for client_id in sorted(client_ids):
            client = clients.filter(pk=client_id).first() or clients.filter(external_id=str(client_id)).first()
            if client is None:
                raise HttpError(404, 'Client not found')
            _require_client_recording_assignment(request, client)
        group = GroupSession.objects.create(
            staff=request.user,
            title=data.title,
            created_by=request.user,
        )
        session_runs = []
        for selection in selections:
            snapshot = build_program_snapshot(
                client_id=selection.client_id,
                lesson_id=None,
                rate_observation_mode=data.rate_observation_mode,
                restrict_to_lesson=False,
                program_ids=selection.program_ids or None,
            )
            session_runs.append(SessionRun.objects.create(
                external_client_id=_canonical_external_client_id(selection.client_id),
                service_setting=data.service_setting,
                staff=request.user,
                group_session=group,
                program_snapshot=snapshot,
                start_latitude=data.latitude,
                start_longitude=data.longitude,
                created_by=request.user,
            ))
    return 201, _serialize_group_session(group, session_runs)


@router.get('/group-sessions/{group_id}', response=GroupSessionSchema)
def get_group_session(request, group_id: int):
    group = GroupSession.objects.filter(id=group_id).first()
    if group is None:
        raise HttpError(404, 'Group session not found')
    session_runs = list(group.session_runs.select_related('staff').all())
    accessible = _accessible_external_client_ids(request)
    if any(sr.external_client_id not in accessible for sr in session_runs):
        raise HttpError(404, 'Group session not found')
    return _serialize_group_session(group, session_runs)


@router.get('/group-sessions', response=list[GroupSessionSchema])
def list_group_sessions(request, date: str | None = None):
    require_permission(request, 'sessions_view')
    qs = GroupSession.objects.filter(staff=request.user).prefetch_related('session_runs__staff')
    if date:
        day = datetime.strptime(date, '%Y-%m-%d').date()
        qs = qs.filter(started_at__date=day)
    groups = list(qs[:50])
    return [_serialize_group_session(g, list(g.session_runs.all())) for g in groups]


@router.get('/sessions', response=list[SessionRunSchema])
def list_sessions(
    request,
    client_id: int | None = None,
    status: str | None = None,
    staff_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
):
    _require_session_read(request)
    def day_bound(day: date, value: time):
        dt = datetime.combine(day, value)
        return timezone.make_aware(dt) if timezone.is_naive(dt) else dt

    qs = SessionRun.objects.select_related('staff').filter(
        external_client_id__in=_accessible_external_client_ids(request),
    )
    if client_id:
        qs = qs.filter(external_client_id=_canonical_external_client_id(client_id))
    if status:
        qs = qs.filter(status=status)
    if date_from:
        qs = qs.filter(started_at__gte=day_bound(date_from, time.min))
    if date_to:
        qs = qs.filter(started_at__lte=day_bound(date_to, time.max))
    if client_id:
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
    elif request.user.role == 'staff':
        qs = qs.filter(staff_id=request.user.id)
    elif staff_id:
        qs = qs.filter(staff_id=staff_id)
    sessions = list(qs)
    appt_ids = [s.external_appointment_id for s in sessions if s.external_appointment_id]
    dcm_appts: dict[int, Appointment] = {}
    if appt_ids:
        for a in Appointment.objects.filter(external_id__in=[str(i) for i in appt_ids]).only(
            'external_id', 'start_time', 'end_time',
        ):
            try:
                dcm_appts[int(a.external_id)] = a
            except (TypeError, ValueError):
                continue

    # Batched trial/behavior/abc counts instead of computing them per-row —
    # see _trial_summaries_for_sessions for why that mattered.
    session_ids = [s.id for s in sessions]
    trial_summaries = _trial_summaries_for_sessions(sessions)
    behavior_counts = dict(
        BehaviorEvent.objects.filter(session_run_id__in=session_ids, observation_ended_at__isnull=True)
        .values('session_run_id').annotate(c=Count('id')).values_list('session_run_id', 'c')
    )
    abc_counts = dict(
        ABCEvent.objects.filter(session_run_id__in=session_ids)
        .values('session_run_id').annotate(c=Count('id')).values_list('session_run_id', 'c')
    )

    return [
        _serialize_session(
            s,
            dcm_appts.get(s.external_appointment_id),
            trial_summary=trial_summaries.get(s.id, []),
            behavior_event_count=behavior_counts.get(s.id, 0),
            abc_event_count=abc_counts.get(s.id, 0),
        )
        for s in sessions
    ]


@router.get('/sessions/{session_id}', response=SessionRunSchema)
def get_session(request, session_id: int):
    session = _get_session_or_404(session_id, request)
    return _serialize_session(session)


@router.get('/sessions/{session_id}/supervision-notes', response=list[SessionSupervisionNoteSchema])
def list_supervision_notes(request, session_id: int):
    session = _get_session_or_404(session_id, request)
    return [
        SessionSupervisionNoteSchema(
            id=note.id,
            session_run_id=note.session_run_id,
            body=note.body,
            note_type=note.note_type,
            author=note.created_by.full_name or note.created_by.email if note.created_by_id else None,
            created_at=note.created_at,
        )
        for note in session.supervision_notes.select_related('created_by')
    ]


@router.post('/sessions/{session_id}/supervision-notes', response={201: SessionSupervisionNoteSchema})
def create_supervision_note(request, session_id: int, data: SessionSupervisionNoteCreateRequest):
    require_permission(request, 'session_approve')
    session = _get_session_or_404(session_id, request)
    if session.status != SessionRun.Status.OPEN:
        raise HttpError(409, 'Supervision notes can only be added while the session is live')
    body = data.body.strip()
    if not body:
        raise HttpError(400, 'Supervision note cannot be empty')
    note = SessionSupervisionNote.objects.create(
        session_run=session,
        body=body,
        note_type=data.note_type,
        created_by=request.user,
    )
    return 201, SessionSupervisionNoteSchema(
        id=note.id,
        session_run_id=note.session_run_id,
        body=note.body,
        note_type=note.note_type,
        author=request.user.full_name or request.user.email,
        created_at=note.created_at,
    )


@router.post('/sessions/{session_id}/link-appointment', response=SessionRunSchema)
def link_session_appointment(request, session_id: int, data: SessionLinkAppointmentRequest):
    """
    Supervisor links a walk-in recording (no appointment_id) to an appointment
    after the fact — e.g. staff started the session ad-hoc instead of from
    the schedule, or the appointment wasn't in the schedule yet when they
    recorded. Web-only; moves the session out of the client's "Walk-in
    Recordings" bucket and under that appointment's date group instead.
    """
    require_permission(request, 'appointments_edit')

    session = _get_session_or_404(session_id, request)
    external_lookup = str(data.external_appointment_id or '').strip()
    appt = (
        Appointment.objects.filter(external_id=external_lookup).select_related('lesson').first()
        if external_lookup else _find_appointment(data.appointment_id)
    )
    if not appt:
        raise HttpError(404, 'Appointment not found')
    if _canonical_external_client_id(appt.external_client_id) != session.external_client_id:
        raise HttpError(400, "That appointment belongs to a different client than this session")

    if appt.external_id and appt.external_id.isdigit():
        session.external_appointment_id = int(appt.external_id)
    elif external_lookup.isdigit():
        session.external_appointment_id = int(external_lookup)
    else:
        session.external_appointment_id = data.appointment_id
    session.save(update_fields=['external_appointment_id'])
    return _serialize_session(session)


@router.delete('/sessions/{session_id}', response={204: None})
def delete_session(request, session_id: int):
    """Discard an open session that has no recorded data yet."""
    require_permission(request, 'sessions_delete')
    session = _require_recording_access(request, session_id)
    if session.status != SessionRun.Status.OPEN:
        raise HttpError(409, 'Only open sessions can be deleted')
    group_session_id = session.group_session_id
    session.delete()
    # Discarding the last client's session out of a group leaves an empty,
    # pointless shell behind otherwise — clean it up rather than cluttering
    # the group sessions list with 0-client groups.
    if group_session_id and not SessionRun.objects.filter(group_session_id=group_session_id).exists():
        GroupSession.objects.filter(id=group_session_id).delete()
    return 204, None


# ---------------------------------------------------------------------------
# Trial events
# ---------------------------------------------------------------------------

@router.get('/sessions/{session_id}/trials', response=list[TrialEventSchema])
def list_trials(request, session_id: int):
    _get_session_or_404(session_id, request)
    return list(TrialEvent.objects.filter(session_run_id=session_id))


def _validate_trial_hint(session, payload):
    hint = payload.get('hinted_prompt_level_label')
    if hint is None:
        return
    from apps.analytics.trial_scoring import snapshot_targets, trial_configuration
    target = snapshot_targets(session.program_snapshot).get(payload['target_id'])
    if target is None:
        raise HttpError(422, 'Hinted prompt target is not in this session snapshot')
    config = trial_configuration(target, payload.get('sub_item_key', ''),
                                 measurement='percent_correct', success_score=None, prompt_ranks={})
    if config['fading_hint_mode'] not in {'across_trials', 'across_sessions'} or hint not in config['prompt_ranks']:
        raise HttpError(422, 'Hinted prompt must belong to this session’s frozen fading template')


def _get_or_create_trial(session_id, payload):
    client_id = payload.get('client_event_id')
    if not client_id:
        return TrialEvent.objects.create(session_run_id=session_id, **payload), True
    values = dict(payload)
    values.pop('client_event_id')
    try:
        with transaction.atomic():
            trial, created = TrialEvent.objects.get_or_create(
                session_run_id=session_id, client_event_id=client_id, defaults=values)
    except IntegrityError as exc:
        raise HttpError(409, 'This trial number is already recorded. Review the session before retrying this entry.') from exc
    if not created and any(getattr(trial, field) != value for field, value in values.items()):
        raise HttpError(409, 'This event ID was already used with different trial data. The original entry was preserved.')
    return trial, created


@router.post('/sessions/{session_id}/trials', response={201: TrialEventSchema})
@transaction.atomic
def add_trial(request, session_id: int, data: TrialEventCreateRequest, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    payload = data.dict()
    _validate_trial_hint(session, payload)
    payload['recorded_at'] = _clamp_to_manual_window(session, payload['recorded_at'])
    trial, created = _get_or_create_trial(session_id, payload)
    if closed and created:
        _record_closed_session_edit(request, session, f"Added trial {payload['trial_number']} for {payload['target_name']}", reason)
    return 201, trial


@router.delete('/sessions/{session_id}/trials/{trial_id}', response={204: None})
@transaction.atomic
def delete_trial(request, session_id: int, trial_id: int, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    try:
        trial = TrialEvent.objects.get(id=trial_id, session_run_id=session_id)
    except TrialEvent.DoesNotExist:
        raise HttpError(404, 'Trial not found')
    description = f'Deleted trial {trial.trial_number} for {trial.target_name} (score {trial.response_score})'
    trial.delete()
    if closed:
        _record_closed_session_edit(request, session, description, reason)
    return 204, None


# ---------------------------------------------------------------------------
# Behavior events
# ---------------------------------------------------------------------------

def _validate_scatterplot_observation(session: SessionRun, data: BehaviorEventCreateRequest) -> None:
    if data.observation_ended_at is None:
        return
    target = next((target for program in session.program_snapshot.get('programs', [])
                   for target in program.get('targets', []) if target.get('id') == data.target_id), None)
    if not target or target.get('measurement_type') not in {'scatterplot', 'rate'}:
        raise HttpError(400, 'Observed periods require a scatterplot or rate target in this session snapshot')
    if target.get('measurement_type') == 'rate' and target.get('measurement', 'rate_per_minute') not in RATE_MEASUREMENTS:
        raise HttpError(400, 'Rate observation periods require Rate / minute or Rate / hour measurement')
    end = data.observation_ended_at
    limit = session.ended_at or getattr(session, 'submitted_at', None) or getattr(session, 'reviewed_at', None) or timezone.now()
    if data.occurred_at < session.started_at or end > limit or end > timezone.now():
        raise HttpError(400, 'Observed period must be inside the session window and cannot end in the future')


def _get_or_create_behavior(session_id: int, data: BehaviorEventCreateRequest) -> tuple[BehaviorEvent, bool]:
    """Stable IDs deduplicate both occurrences and explicit observed periods."""
    if data.observation_ended_at is not None:
        _validate_scatterplot_observation(SessionRun.objects.get(pk=session_id), data)
    payload = data.dict()
    client_event_id = payload.pop('client_event_id', None)
    if client_event_id:
        event, created = BehaviorEvent.objects.get_or_create(
            session_run_id=session_id, client_event_id=client_event_id, defaults=payload,
        )
        # Never silently acknowledge a different observed interval on a reused ID.
        if not created and (data.observation_ended_at is not None or event.observation_ended_at is not None):
            if any(getattr(event, key) != value for key, value in payload.items()):
                raise HttpError(409, 'Conflicting observation for this client_event_id')
        return event, created
    return BehaviorEvent.objects.create(session_run_id=session_id, **payload), True


@router.get('/sessions/{session_id}/behaviors', response=list[BehaviorEventSchema])
def list_behaviors(request, session_id: int):
    _get_session_or_404(session_id, request)
    return list(BehaviorEvent.objects.filter(session_run_id=session_id))


@router.post('/sessions/{session_id}/behaviors', response={201: BehaviorEventSchema})
@transaction.atomic
def add_behavior(request, session_id: int, data: BehaviorEventCreateRequest, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    if data.observation_ended_at is None:
        data.occurred_at = _clamp_to_manual_window(session, data.occurred_at)
    event, created = _get_or_create_behavior(session_id, data)
    if closed and created:
        _record_closed_session_edit(request, session, f'Added {"observed period" if event.observation_ended_at else "behavior event"} for {event.target_name}', reason)
    return 201, event


@router.delete('/sessions/{session_id}/behaviors/{event_id}', response={204: None})
@transaction.atomic
def delete_behavior(request, session_id: int, event_id: int, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    try:
        event = BehaviorEvent.objects.get(id=event_id, session_run_id=session_id)
    except BehaviorEvent.DoesNotExist:
        raise HttpError(404, 'Behavior event not found')
    description = f'Deleted {"observed period" if event.observation_ended_at else "behavior event"} for {event.target_name}'
    event.delete()
    if closed:
        _record_closed_session_edit(request, session, description, reason)
    return 204, None


# ---------------------------------------------------------------------------
# ABC events
# ---------------------------------------------------------------------------

@router.get('/abc/categories', response=list[ABCCategorySchema])
def list_abc_categories(request, include_inactive: bool = False):
    _ensure_default_abc_categories(request)
    qs = ABCCategory.objects.prefetch_related('items')
    if not include_inactive:
        qs = qs.filter(is_active=True).prefetch_related('items')
    return [_serialize_abc_category(c) for c in qs]


@router.post('/abc/categories', response={201: ABCCategorySchema})
def create_abc_category(request, data: ABCCategoryCreateRequest):
    require_permission(request, 'settings_abc_categories_create')
    key = data.key.strip().lower().replace(' ', '-')
    if not key:
        raise HttpError(400, 'Category key is required')
    if ABCCategory.objects.filter(key=key).exists():
        raise HttpError(409, f'ABC category "{key}" already exists')
    category = ABCCategory.objects.create(created_by=request.user, **{**data.dict(), 'key': key})
    return 201, _serialize_abc_category(category)


@router.patch('/abc/categories/{category_id}', response=ABCCategorySchema)
def update_abc_category(request, category_id: int, data: ABCCategoryUpdateRequest):
    require_permission(request, 'settings_abc_categories_edit')
    try:
        category = ABCCategory.objects.get(id=category_id)
    except ABCCategory.DoesNotExist:
        raise HttpError(404, 'ABC category not found')
    for field, value in data.dict(exclude_none=True).items():
        setattr(category, field, value)
    category.save()
    return _serialize_abc_category(category)


@router.delete('/abc/categories/{category_id}', response={204: None})
def delete_abc_category(request, category_id: int):
    require_permission(request, 'settings_abc_categories_delete')
    try:
        ABCCategory.objects.get(id=category_id).delete()
    except ABCCategory.DoesNotExist:
        raise HttpError(404, 'ABC category not found')
    return 204, None


@router.post('/abc/categories/{category_id}/items', response={201: ABCCategorySchema})
def create_abc_item(request, category_id: int, data: ABCItemCreateRequest):
    require_permission(request, 'settings_abc_categories_edit')
    try:
        category = ABCCategory.objects.get(id=category_id)
    except ABCCategory.DoesNotExist:
        raise HttpError(404, 'ABC category not found')
    ABCItem.objects.create(category=category, created_by=request.user, **data.dict())
    category = ABCCategory.objects.prefetch_related('items').get(id=category_id)
    return 201, _serialize_abc_category(category)


@router.patch('/abc/items/{item_id}', response=ABCCategorySchema)
def update_abc_item(request, item_id: int, data: ABCItemUpdateRequest):
    require_permission(request, 'settings_abc_categories_edit')
    try:
        item = ABCItem.objects.select_related('category').get(id=item_id)
    except ABCItem.DoesNotExist:
        raise HttpError(404, 'ABC item not found')
    for field, value in data.dict(exclude_none=True).items():
        setattr(item, field, value)
    item.save()
    category = ABCCategory.objects.prefetch_related('items').get(id=item.category_id)
    return _serialize_abc_category(category)


@router.delete('/abc/items/{item_id}', response={204: None})
def delete_abc_item(request, item_id: int):
    require_permission(request, 'settings_abc_categories_edit')
    try:
        ABCItem.objects.get(id=item_id).delete()
    except ABCItem.DoesNotExist:
        raise HttpError(404, 'ABC item not found')
    return 204, None


def _get_or_create_abc(session_id: int | None, data: ABCEventCreateRequest, *, external_client_id: int | None = None) -> tuple[ABCEvent, bool]:
    """Same crash-window dedup purpose as _get_or_create_behavior — this is
    the endpoint that matters most for it, since ABC events sync through
    this individual endpoint rather than the batch /sync one."""
    payload = data.dict()
    client_event_id = payload.pop('client_event_id', None)
    if client_event_id:
        if session_id:
            return ABCEvent.objects.get_or_create(
                session_run_id=session_id,
                client_event_id=client_event_id,
                defaults={**payload, 'external_client_id': external_client_id},
            )
        return ABCEvent.objects.get_or_create(
            session_run_id=None,
            external_client_id=external_client_id,
            client_event_id=client_event_id,
            defaults=payload,
        )
    return ABCEvent.objects.create(session_run_id=session_id, external_client_id=external_client_id, **payload), True


@router.get('/clients/{client_id}/abc', response=list[ABCEventSchema])
def list_client_abc(request, client_id: int, standalone_only: bool = False):
    external_client_id = _assert_client_accessible(request, client_id)
    qs = ABCEvent.objects.filter(external_client_id=external_client_id).order_by('-occurred_at')
    if standalone_only:
        qs = qs.filter(session_run__isnull=True)
    return [_serialize_abc(e) for e in qs]


@router.post('/clients/{client_id}/abc', response={201: ABCEventSchema})
def add_client_abc(request, client_id: int, data: ABCEventCreateRequest):
    external_client_id = _assert_client_accessible(request, client_id)
    event, _ = _get_or_create_abc(None, data, external_client_id=external_client_id)
    return 201, _serialize_abc(event)


@router.delete('/clients/{client_id}/abc/{event_id}', response={204: None})
def delete_client_abc(request, client_id: int, event_id: int):
    external_client_id = _assert_client_accessible(request, client_id)
    try:
        event = ABCEvent.objects.get(id=event_id, external_client_id=external_client_id, session_run__isnull=True)
    except ABCEvent.DoesNotExist:
        raise HttpError(404, 'ABC event not found')
    event.delete()
    return 204, None


@router.get('/sessions/{session_id}/abc', response=list[ABCEventSchema])
def list_abc(request, session_id: int):
    _get_session_or_404(session_id, request)
    return [_serialize_abc(e) for e in ABCEvent.objects.filter(session_run_id=session_id)]


@router.post('/sessions/{session_id}/abc', response={201: ABCEventSchema})
@transaction.atomic
def add_abc(request, session_id: int, data: ABCEventCreateRequest, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    data.occurred_at = _clamp_to_manual_window(session, data.occurred_at)
    event, created = _get_or_create_abc(session_id, data, external_client_id=session.external_client_id)
    if closed and created:
        _record_closed_session_edit(request, session, 'Added ABC event', reason)
    return 201, _serialize_abc(event)


@router.delete('/sessions/{session_id}/abc/{event_id}', response={204: None})
@transaction.atomic
def delete_abc(request, session_id: int, event_id: int, reason: str = ''):
    session, closed = _session_for_data_change(request, session_id, reason)
    try:
        event = ABCEvent.objects.get(id=event_id, session_run_id=session_id)
    except ABCEvent.DoesNotExist:
        raise HttpError(404, 'ABC event not found')
    event.delete()
    if closed:
        _record_closed_session_edit(request, session, 'Deleted ABC event', reason)
    return 204, None


@router.get('/sessions/{session_id}/edit-impact', response=list[SessionEditImpactSchema])
def session_edit_impact(request, session_id: int):
    """Automatic target changes (mastery advancement, prompt fading) that were
    triggered when this session was submitted. Corrected data does not undo
    them, so whoever edits a completed session is shown this list to review."""
    session = _get_session_or_404(session_id, request)
    require_permission(request, 'sessions_edit_data')
    from apps.programs.models import TargetPromptLevelChange, TargetStatusChange

    impacts: list[dict] = []
    status_changes = (
        TargetStatusChange.objects
        .filter(session_run_id=session.id, trigger=TargetStatusChange.Trigger.AUTO_MASTERY)
        .select_related('target')
    )
    for change in status_changes:
        impacts.append({
            'kind': 'status',
            'target_id': change.target_id,
            'target_name': change.target.name,
            'from_value': change.from_status,
            'to_value': change.to_status,
            'current_value': change.target.status,
            'changed_at': change.created_at,
        })
    level_changes = (
        TargetPromptLevelChange.objects
        .filter(session_run_id=session.id, trigger=TargetPromptLevelChange.Trigger.AUTO_FADING)
        .select_related('target')
    )
    for change in level_changes:
        impacts.append({
            'kind': 'prompt_level',
            'target_id': change.target_id,
            'target_name': change.target.name,
            'from_value': change.from_level_label,
            'to_value': change.to_level_label,
            'current_value': None,
            'changed_at': change.created_at,
        })
    return sorted(impacts, key=lambda item: (item['target_name'], item['changed_at']))


# ---------------------------------------------------------------------------
# Session workflow — submit / approve / reject
# ---------------------------------------------------------------------------

@router.post('/sessions/{session_id}/submit', response=SessionSubmitResponse)
def submit(request, session_id: int, data: SessionSubmitRequest):
    session = _require_recording_access(request, session_id)
    if data.ended_at and session.entry_method != SessionRun.EntryMethod.MANUAL:
        session.ended_at = data.ended_at
    advanced, faded = submit_session(session, request.user, service_address=data.service_address)
    return {
        'session': _serialize_session(session),
        'advanced_targets': [
            TargetAdvancedSchema(
                name=t.name,
                from_status=t._pre_advance_status,
                to_status=t.status,
            )
            for t in advanced
        ],
        'faded_targets': [
            TargetFadedSchema(
                name=t.name,
                from_level_label=t._pre_fade_from_label,
                to_level_label=t._pre_fade_to_label,
            )
            for t in faded
        ],
    }


@router.post('/sessions/{session_id}/approve', response=SessionRunSchema)
@transaction.atomic
def approve(request, session_id: int):
    require_permission(request, 'session_approve')
    session = _get_session_or_404(session_id, request)
    session = SessionRun.objects.select_for_update().get(pk=session.pk)
    approve_session(session, request.user)
    return _serialize_session(session)


@router.post('/sessions/{session_id}/reject', response=SessionRunSchema)
@transaction.atomic
def reject(request, session_id: int, data: SessionRejectRequest):
    require_permission(request, 'session_approve')
    session = _get_session_or_404(session_id, request)
    session = SessionRun.objects.select_for_update().get(pk=session.pk)
    reject_session(session, request.user, data.reason)
    return _serialize_session(session)


# ---------------------------------------------------------------------------
# Offline batch sync — mobile sends everything in one shot after connectivity restored
# ---------------------------------------------------------------------------

@router.post('/sessions/{session_id}/sync', response=SessionSyncResult)
@transaction.atomic
def sync_session(request, session_id: int, data: SessionSyncPayload):
    """
    Idempotent batch endpoint for the mobile offline workflow.

    Mobile stores all events in local SQLite during an offline session, then
    calls this endpoint once back online. Safe to call multiple times:
    trials dedupe on (session, target_id, trial_number, sub_item_key);
    behaviors/abc dedupe on (session, client_event_id) when the mobile queue
    sends one — see _get_or_create_behavior/_get_or_create_abc.
    """
    session = _require_recording_access(request, session_id)
    session = SessionRun.objects.select_for_update().get(pk=session.pk)
    if not session.is_editable:
        raise HttpError(409, f'Session is {session.status} — sync not allowed')

    if data.ended_at:
        session.ended_at = data.ended_at
        session.save(update_fields=['ended_at'])

    trials_created = 0
    for t in data.trials:
        _validate_trial_hint(session, t.dict())
        if t.client_event_id:
            _, created = _get_or_create_trial(session_id, t.dict())
        else:
            trial, created = TrialEvent.objects.get_or_create(
                session_run_id=session_id,
                target_id=t.target_id,
                trial_number=t.trial_number,
                sub_item_key=t.sub_item_key,
                defaults={
                    'target_name': t.target_name,
                    'response_score': t.response_score,
                    'prompt_level_label': t.prompt_level_label,
                    'hinted_prompt_level_label': t.hinted_prompt_level_label,
                    'value_seconds': t.value_seconds,
                    'recorded_at': t.recorded_at,
                    'staff_notes': t.staff_notes,
                },
            )
            if not created and t.hinted_prompt_level_label is not None and trial.hinted_prompt_level_label != t.hinted_prompt_level_label:
                raise HttpError(409, 'This trial already has different hinted prompt data. The original entry was preserved.')
        if created:
            trials_created += 1

    behaviors_created = 0
    for b in data.behaviors:
        _, created = _get_or_create_behavior(session_id, b)
        if created:
            behaviors_created += 1

    abc_created = 0
    for a in data.abc:
        _, created = _get_or_create_abc(session_id, a, external_client_id=session.external_client_id)
        if created:
            abc_created += 1

    submitted = False
    if data.submit_after_sync:
        submit_session(session, request.user, service_address=data.service_address)
        submitted = True

    return SessionSyncResult(
        trials_created=trials_created,
        behaviors_created=behaviors_created,
        abc_created=abc_created,
        submitted=submitted,
    )


# ---------------------------------------------------------------------------
# Session media — photo/video attachments + async supervision review
# ---------------------------------------------------------------------------

def _serialize_media(media: SessionMedia, request) -> SessionMediaSchema:
    return SessionMediaSchema(
        id=media.id,
        session_run_id=media.session_run_id,
        target_id=media.target_id,
        target_name=media.target_name,
        media_type=media.media_type,
        file_url=request.build_absolute_uri(media.file.url),
        duration_seconds=media.duration_seconds,
        caption=media.caption,
        review_status=media.review_status,
        reviewed_by=media.reviewed_by.email if media.reviewed_by_id else None,
        reviewed_at=media.reviewed_at,
        uploaded_by=media.created_by.email if media.created_by_id else None,
        created_at=media.created_at,
        comment_count=media.comments.count(),
    )


def _get_media_or_404(media_id: int, request) -> SessionMedia:
    """Same ownership rule as _get_session_or_404 — staff only reach media on their own sessions."""
    _require_session_read(request)
    qs = SessionMedia.objects.select_related('session_run', 'created_by', 'reviewed_by').filter(
        session_run__external_client_id__in=_accessible_external_client_ids(request),
    )
    if request.user.role == 'staff':
        qs = qs.filter(session_run__staff_id=request.user.id)
    try:
        return qs.get(id=media_id)
    except SessionMedia.DoesNotExist:
        raise HttpError(404, 'Media not found')


@router.get('/sessions/{session_id}/media', response=list[SessionMediaSchema])
def list_session_media(request, session_id: int):
    session = _get_session_or_404(session_id, request)
    media = session.media.select_related('created_by', 'reviewed_by')
    return [_serialize_media(m, request) for m in media]


@router.post('/sessions/{session_id}/media', response={201: SessionMediaSchema})
def upload_session_media(
    request,
    session_id: int,
    file: UploadedFile = File(...),
    media_type: str = Form(...),
    target_id: int | None = Form(None),
    target_name: str = Form(''),
    caption: str = Form(''),
    duration_seconds: int | None = Form(None),
):
    session = _require_recording_access(request, session_id)
    if media_type not in SessionMedia.MediaType.values:
        raise HttpError(400, f'media_type must be one of {SessionMedia.MediaType.values}')
    validate_media_upload(file, media_type)

    try:
        media = SessionMedia.objects.create(
            session_run=session,
            target_id=target_id,
            target_name=target_name,
            media_type=media_type,
            file=file,
            duration_seconds=duration_seconds,
            caption=caption,
            created_by=request.user,
        )
    except Exception:
        from apps.notifications.service import notify_file_upload_failed
        notify_file_upload_failed(session, media_type, request.user)
        raise

    from apps.notifications.service import notify_session_attachment_added
    notify_session_attachment_added(media)

    return 201, _serialize_media(media, request)


@router.patch('/media/{media_id}', response=SessionMediaSchema)
def update_session_media(request, media_id: int, data: SessionMediaUpdateRequest):
    media = _get_media_or_404(media_id, request)
    is_reviewer = request.user.role in ('admin', 'supervisor')
    is_uploader = media.created_by_id == request.user.id

    if data.review_status is not None:
        require_permission(request, 'session_approve')
        if not is_reviewer:
            raise HttpError(403, 'Only a supervisor or admin can change review status')
        if data.review_status not in SessionMedia.ReviewStatus.values:
            raise HttpError(400, f'review_status must be one of {SessionMedia.ReviewStatus.values}')
        media.review_status = data.review_status
        media.reviewed_by = request.user
        media.reviewed_at = timezone.now()

    if data.caption is not None:
        if is_reviewer:
            require_permission(request, 'session_approve')
        else:
            _require_recording_access(request, media.session_run_id)
        if not (is_reviewer or is_uploader):
            raise HttpError(403, 'Only the uploader, a supervisor, or an admin can edit the caption')
        media.caption = data.caption

    media.save()
    return _serialize_media(media, request)


@router.delete('/media/{media_id}', response={204: None})
def delete_session_media(request, media_id: int):
    media = _get_media_or_404(media_id, request)
    if request.user.role in ('admin', 'supervisor'):
        require_permission(request, 'session_approve')
    else:
        _require_recording_access(request, media.session_run_id)
    if not (request.user.role in ('admin', 'supervisor') or media.created_by_id == request.user.id):
        raise HttpError(403, 'Only the uploader, a supervisor, or an admin can delete this')
    media.file.delete(save=False)
    media.delete()
    return 204, None


@router.get('/media/{media_id}/comments', response=list[SessionMediaCommentSchema])
def list_media_comments(request, media_id: int):
    media = _get_media_or_404(media_id, request)
    return [
        SessionMediaCommentSchema(
            id=c.id,
            session_media_id=c.session_media_id,
            timestamp_seconds=c.timestamp_seconds,
            body=c.body,
            author=c.created_by.email if c.created_by_id else None,
            created_at=c.created_at,
        )
        for c in media.comments.select_related('created_by')
    ]


@router.post('/media/{media_id}/comments', response={201: SessionMediaCommentSchema})
def create_media_comment(request, media_id: int, data: SessionMediaCommentCreateRequest):
    media = _get_media_or_404(media_id, request)
    comment = SessionMediaComment.objects.create(
        session_media=media,
        timestamp_seconds=data.timestamp_seconds,
        body=data.body,
        created_by=request.user,
    )
    return 201, SessionMediaCommentSchema(
        id=comment.id,
        session_media_id=comment.session_media_id,
        timestamp_seconds=comment.timestamp_seconds,
        body=comment.body,
        author=request.user.email,
        created_at=comment.created_at,
    )
