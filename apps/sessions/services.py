from datetime import timedelta

from django.utils import timezone
from django.db import transaction
from django.db.models import Case, When
from ninja.errors import HttpError

from apps.programs.models import Program, Lesson, ProgramDataField
from apps.clients.id_aliases import client_identifier_aliases

RUNNABLE_PROGRAM_PHASES = {
    Program.Phase.BASELINE,
    Program.Phase.ACTIVE,
    Program.Phase.MAINTENANCE,
}


def _workflow_phase_for_target(target, phase: str) -> dict | None:
    wf = target.workflow_template or target.program.workflow_template
    if not wf:
        return None
    return next((p for p in wf.phases if p.get('phase') == phase), None)


def _maintenance_interval_days(row: dict) -> int:
    try:
        value = max(1, int(row.get('value') or 1))
    except (TypeError, ValueError):
        value = 1
    interval_type = row.get('type') or 'daily'
    if interval_type == 'weekly':
        return value * 7
    if interval_type == 'biweekly':
        return value * 14
    if interval_type == 'monthly':
        return value * 30
    return value


def _target_due_for_session(target) -> bool:
    """Keep mastered maintenance targets out of session snapshots until due.

    A target that has not yet completed a successful maintenance episode, or
    failed the most recent maintenance check, remains due every day because
    `maintenance_episodes_completed` is reset to 0 by the evaluator.
    """
    if target.status != 'mastered':
        return True

    phase = _workflow_phase_for_target(target, 'mastered')
    maintenance = (phase or {}).get('maintenance') or {}
    intervals = maintenance.get('intervals') or []
    if not intervals:
        return False
    if target.maintenance_episodes_completed <= 0:
        return True

    from apps.sessions.models import BehaviorEvent, TrialEvent
    from apps.programs.models import TargetStatusChange

    entered = (
        TargetStatusChange.objects
        .filter(target=target, to_status='mastered')
        .order_by('-created_at')
        .first()
    )
    data_since = {'session_run__submitted_at__isnull': False}
    if entered:
        data_since['session_run__submitted_at__gte'] = entered.created_at

    last_trial = (
        TrialEvent.objects
        .filter(target_id=target.id, **data_since)
        .order_by('-session_run__submitted_at')
        .values_list('session_run__submitted_at', flat=True)
        .first()
    )
    last_behavior = (
        BehaviorEvent.objects.filter(observation_ended_at__isnull=True)
        .filter(target_id=target.id, **data_since)
        .order_by('-session_run__submitted_at')
        .values_list('session_run__submitted_at', flat=True)
        .first()
    )
    last_seen = max([dt for dt in (last_trial, last_behavior) if dt], default=None)
    if not last_seen:
        return True

    interval_index = min(target.maintenance_episodes_completed - 1, len(intervals) - 1)
    due_at = last_seen + timedelta(days=_maintenance_interval_days(intervals[interval_index]))
    return timezone.now() >= due_at


def _snapshot_sub_items(target) -> list[dict]:
    children = list(target.child_items.select_related('prompting_template').order_by('display_order', 'id'))
    if children:
        return [
            {
                'key': item.key, 'label': item.label, 'status': item.status,
                'measurement_type': item.measurement_type,
                'measurement': item.measurement,
                'prompting_template_id': item.prompting_template_id,
                'prompting_template': {
                    'levels': item.prompting_template.levels,
                    'outcome_measurement': item.prompting_template.outcome_measurement,
                    'fading_hint_mode': item.prompting_template.fading_hint_mode,
                    'fading_hint_settings': item.prompting_template.fading_hint_settings,
                } if item.prompting_template else None,
                'workflow_template_id': item.workflow_template_id,
            }
            for item in children
        ]
    return target.sub_items


def _visible_prompting_levels(program: Program, target, instruction_package=None) -> tuple[dict | None, int]:
    pt = target.prompting_template or program.prompting_template
    if instruction_package is not None:
        from types import SimpleNamespace
        instruction_target = next((row for row in instruction_package.get('targets', []) if row['id'] == target.pk), {})
        frozen = instruction_target.get('prompting_template') or instruction_package.get('prompting_template')
        pt = SimpleNamespace(**frozen) if frozen else None
    if not pt:
        return None, 0
    hidden = set((instruction_package.get('hidden_prompt_level_labels', []) if instruction_package is not None else program.hidden_prompt_level_labels) or [])
    levels = [level for level in pt.levels if level.get('label') not in hidden]
    if not levels:
        levels = pt.levels
    current_label = None
    if pt.levels:
        current_idx = min(target.current_prompt_level_index, len(pt.levels) - 1)
        current_label = pt.levels[current_idx].get('label')
    visible_idx = next((idx for idx, level in enumerate(levels) if level.get('label') == current_label), 0)
    return {
        'id': pt.id,
        'name': pt.name,
        'levels': levels,
        'outcome_measurement': pt.outcome_measurement,
        'fading_hint_mode': pt.fading_hint_mode,
        'fading_hint_settings': pt.fading_hint_settings,
    }, visible_idx


def resolve_session_lesson(client_id, explicit_lesson_id=None, appointment=None, use_default=True):
    """Resolve configuration at start, never copy an old SessionRun's snapshot."""
    aliases = client_identifier_aliases(client_id)
    lesson_id = explicit_lesson_id or (appointment.lesson_id if appointment else None)
    if lesson_id:
        lesson = Lesson.objects.filter(id=lesson_id, external_client_id__in=aliases, is_active=True).first()
        if lesson is None or (explicit_lesson_id and not lesson.is_reusable and (appointment is None or appointment.lesson_id != lesson.id)):
            raise HttpError(404, 'Session setup not found for this client')
        return lesson
    if use_default:
        return Lesson.objects.filter(
            external_client_id__in=aliases, is_active=True, is_reusable=True, is_default=True,
        ).first()
    return None


@transaction.atomic
def build_program_snapshot(
    client_id: int, lesson_id: int | None = None, restrict_to_lesson: bool = False,
    program_ids: list[int] | None = None,
    rate_observation_mode: str = 'session',
) -> dict:
    """
    Captures the full program/target configuration as an immutable JSONB snapshot.
    Called once when a SessionRun is created.

    The snapshot includes:
    - Programs (filtered to active, scoped to lesson if provided)
    - Targets (only those visible to staff — Teaching/Baseline/Acquisition/Maintenance)
    - Full prompting template levels for each target

    This means changes a supervisor makes after a session starts never affect
    historical reporting — the snapshot is the source of truth for that session.

    program_ids, if given, further narrows whichever program set lesson_id/
    restrict_to_lesson already selected down to just those — used by group
    sessions, where each client in the group may only need a subset of their
    assigned programs run (e.g. just the shared social-skills program, not
    every 1:1 goal they also happen to have).
    """
    snapshot: dict = {
        'captured_at': timezone.now().isoformat(),
        'lesson_id': lesson_id,
        'lesson_name': None,
        'programs': [],
    }

    if lesson_id:
        try:
            lesson = Lesson.objects.get(id=lesson_id, is_active=True, external_client_id__in=client_identifier_aliases(client_id))
        except Lesson.DoesNotExist:
            raise HttpError(404, 'Lesson not found or not active')
        snapshot['lesson_name'] = lesson.name
        lesson_program_ids = list(lesson.lesson_programs.order_by('-is_pinned', 'display_order', 'id').values_list('program_id', flat=True))
        programs_qs = (
            Program.objects
            .filter(id__in=lesson_program_ids, external_client_id__in=client_identifier_aliases(client_id), status=Program.Status.ACTIVE, archived_at__isnull=True, phase__in=RUNNABLE_PROGRAM_PHASES)
            .order_by(Case(*[When(pk=pk, then=order) for order, pk in enumerate(lesson_program_ids)]))
            .select_related('prompting_template')
            .prefetch_related('targets__prompting_template', 'targets__child_items')
        )
    elif not restrict_to_lesson:
        programs_qs = (
            Program.objects
            .filter(external_client_id__in=client_identifier_aliases(client_id), status=Program.Status.ACTIVE, archived_at__isnull=True, phase__in=RUNNABLE_PROGRAM_PHASES)
            .select_related('prompting_template')
            .prefetch_related('targets__prompting_template', 'targets__child_items')
        )
    else:
        programs_qs = Program.objects.none()

    if program_ids is not None:
        programs_qs = programs_qs.filter(id__in=program_ids)

    session_fields = list(
        ProgramDataField.objects
        .filter(is_active=True, show_in_client_sessions=True)
        .order_by('display_order', 'name')
    )

    programs = list(programs_qs)
    # Keep lock ordering consistent with shared-template edits even when lessons
    # display programs in different orders. Display order below is unchanged.
    list(Program.objects.filter(pk__in=[p.pk for p in programs]).order_by('pk')
         .select_for_update().values_list('pk', flat=True))
    for program in programs:
        from apps.programs.instruction_versions import ensure_instruction_revision
        revision = ensure_instruction_revision(program.pk)
        # Use the same frozen package as the version reference, even if a later edit races.
        package = revision.content if revision else {}
        instruction_targets = {row['id']: row for row in package.get('targets', [])}
        targets_data = []
        for target in program.targets.visible_to_staff():
            if not _target_due_for_session(target):
                continue
            prompting_template, current_prompt_level_index = _visible_prompting_levels(program, target, package)
            phase_config = _workflow_phase_for_target(target, target.status) or {}
            minimum_trials = (phase_config.get('criteria') or {}).get('minimum_trials')
            targets_data.append({
                'id': target.id,
                'name': target.name,
                'status': target.status,
                'measurement_type': target.measurement_type,
                'measurement': target.measurement,
                'rate_observation_mode': rate_observation_mode if target.measurement_type == 'rate' and target.measurement in {'rate_per_minute', 'rate_per_hour'} else None,
                'timer_type': target.timer_type,
                'timer_duration_seconds': target.timer_duration_seconds,
                'sub_items': _snapshot_sub_items(target),
                'sub_item_progression': target.sub_item_progression,
                'sd_text': instruction_targets.get(target.pk, {}).get('sd_text', target.sd_text),
                'teaching_instructions': instruction_targets.get(target.pk, {}).get('teaching_instructions', target.teaching_instructions),
                'instructions_html': instruction_targets.get(target.pk, {}).get('instructions_html', target.instructions_html),
                'interval_seconds': target.interval_seconds,
                'interval_sync_with_session': target.interval_sync_with_session,
                'interval_warn_before_end': target.interval_warn_before_end,
                'interval_pause_on_warning': target.interval_pause_on_warning,
                'interval_warn_seconds_before': target.interval_warn_seconds_before,
                'interval_warning_sound': target.interval_warning_sound,
                'prompting_template': prompting_template,
                'current_prompt_level_index': current_prompt_level_index,
                # From the target's current-status workflow phase, if one is
                # configured — the live recording screen uses this to show
                # "X / Y trials" and turn the counter green once met. Mirrors
                # the same `minimum_trials` criteria apps.programs.services
                # evaluates mastery against after the session is submitted.
                'minimum_trials': minimum_trials,
            })

        snapshot['programs'].append({
            'instruction_revision_id': revision.pk if revision else None,
            'instruction_version': revision.number if revision else None,
            'instructions': package.get('instructions', program.instructions),
            'instructions_html': package.get('instructions_html', program.instructions_html),
            'professional_instructions_html': package.get('professional_instructions_html', program.professional_instructions_html),
            'instruction_materials': package.get('materials', []),
            'id': program.id,
            'name': program.name,
            'category': program.category,
            'treatment_area': program.treatment_area,
            'custom_fields': [
                {
                    'id': field.id,
                    'name': field.name,
                    'field_type': field.field_type,
                    'value': (program.custom_field_values or {}).get(str(field.id)),
                }
                for field in session_fields
            ],
            'targets': targets_data,
        })

    return snapshot


def _assert_editable(session_run) -> None:
    """Raise 409 if the session is no longer in the open state."""
    if not session_run.is_editable:
        raise HttpError(409, f'Session is {session_run.status} and cannot be modified')


def submit_session(session_run, staff_user, service_address=None) -> tuple[list, list]:
    """Move a session from open → submitted, then evaluate target workflow
    advancement and prompt-level fading.

    A supervisor or admin submitting a session already carries approval
    authority, so their submission skips the review queue and lands directly
    on approved — a plain staff submission still requires a separate
    supervisor/admin approval.

    Returns (advanced_targets, faded_targets) — the Target objects whose
    status was automatically advanced, and whose prompt level was automatically
    faded, respectively.
    """
    _assert_editable(session_run)
    if session_run.staff_id != staff_user.id and staff_user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Only the session owner or a supervisor can submit')

    # Only sessions where a DocuSeal Session Note template was actually
    # selected are gated — sessions that never started one submit as before.
    note = getattr(session_run, 'note', None)
    if note and note.docuseal_template_id and not note.docuseal_completed_at:
        raise HttpError(409, 'Session Note must be completed before submitting')

    from pydantic import ValidationError
    from .schemas import ServiceAddress

    if session_run.service_setting in ('Home', 'Office', 'School', 'Community'):
        try:
            address = ServiceAddress.model_validate(service_address or session_run.service_address)
        except ValidationError as exc:
            raise HttpError(400, 'A complete US service address (street, city, state, and ZIP code) is required before submitting this session.') from exc
        session_run.service_address = address.model_dump()
    else:
        session_run.service_address = {}

    auto_approve = staff_user.role in ('admin', 'supervisor')
    now = timezone.now()
    session_run.submitted_at = now
    session_run.ended_at = session_run.ended_at or now
    update_fields = ['submitted_at', 'ended_at', 'status', 'service_address']
    if auto_approve:
        session_run.status = session_run.Status.APPROVED
        session_run.reviewed_by = staff_user
        session_run.reviewed_at = now
        update_fields += ['reviewed_by', 'reviewed_at']
    else:
        session_run.status = session_run.Status.SUBMITTED
    session_run.save(update_fields=update_fields)

    from apps.notifications.service import notify_session_submitted, notify_session_approved
    if auto_approve:
        notify_session_approved(session_run)
    else:
        notify_session_submitted(session_run)

    from apps.programs.services import evaluate_session_mastery, evaluate_session_fading
    advanced = evaluate_session_mastery(session_run)
    faded = evaluate_session_fading(session_run)
    return advanced, faded


def approve_session(session_run, reviewer) -> None:
    """Move a session from submitted → approved."""
    if session_run.status != session_run.Status.SUBMITTED:
        raise HttpError(409, f'Session must be submitted before approval (current: {session_run.status})')
    session_run.status = session_run.Status.APPROVED
    session_run.reviewed_by = reviewer
    session_run.reviewed_at = timezone.now()
    session_run.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    from apps.notifications.service import notify_session_approved
    notify_session_approved(session_run)


def reject_session(session_run, reviewer, reason: str) -> None:
    """Move a session from submitted → rejected."""
    if session_run.status != session_run.Status.SUBMITTED:
        raise HttpError(409, f'Session must be submitted before rejection (current: {session_run.status})')
    if not reason.strip():
        raise HttpError(400, 'A rejection reason is required')
    session_run.status = session_run.Status.REJECTED
    session_run.reviewed_by = reviewer
    session_run.reviewed_at = timezone.now()
    session_run.rejection_reason = reason
    session_run.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'rejection_reason'])

    from apps.notifications.service import notify_session_rejected
    notify_session_rejected(session_run)
