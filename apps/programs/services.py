from __future__ import annotations

from django.db.models import Sum

from apps.programs.models import Target, TargetPromptLevelChange, TargetStatusChange, TargetSubItem, TargetSubItemStatusChange
from apps.programs.measurements import (
    aggregate_measurement,
    objective_key_for_measurement,
    DURATION_MEASUREMENTS,
    RATE_MEASUREMENTS,
)


# Target types whose data is recorded as BehaviorEvents rather than trials.
# 'frequency' is a legacy MeasurementType value (no longer offered when
# creating a target) that some existing rows still carry — kept as a plain
# string so this set survives the enum no longer defining it.
BEHAVIOR_MEASUREMENT_TYPES = {
    Target.MeasurementType.DURATION,
    Target.MeasurementType.RATE,
    Target.MeasurementType.SCATTERPLOT,
    'frequency',
}


def _scorable_sub_items(sub_items: list[dict]) -> list[dict]:
    scorable = [
        item for item in sub_items
        if not item.get('status') or item.get('status') in {'probe', 'acquisition'}
    ]
    return scorable or sub_items


def _sync_target_sub_items_json(target: Target) -> None:
    items = [
        {'key': item.key, 'label': item.label, 'status': item.status}
        for item in target.child_items.all().order_by('display_order', 'id')
    ]
    if items and target.sub_items != items:
        target.sub_items = items
        target.save(update_fields=['sub_items', 'updated_at'])


def _transition_sub_item(sub_item: TargetSubItem, next_status: str, session_run_id: int) -> bool:
    if not next_status or sub_item.status == next_status:
        return False
    old_status = sub_item.status
    sub_item.status = next_status
    sub_item.save(update_fields=['status', 'updated_at'])
    TargetSubItemStatusChange.objects.create(
        sub_item=sub_item,
        from_status=old_status,
        to_status=next_status,
        trigger=TargetSubItemStatusChange.Trigger.AUTO_MASTERY,
        session_run_id=session_run_id,
    )
    return True


def _advance_sub_items_if_needed(target: Target, session_run_id: int) -> bool:
    if target.measurement_type not in {
        Target.MeasurementType.TASK_ANALYSIS,
        Target.MeasurementType.SET_OF_TARGETS,
        Target.MeasurementType.SHAPING,
    }:
        return False

    children = list(target.child_items.all().order_by('display_order', 'id'))
    if not children:
        return False

    open_statuses = {'probe', 'acquisition'}
    waiting = [item for item in children if item.status == TargetSubItem.Status.WAITING]
    current = [item for item in children if item.status in open_statuses]

    if target.sub_item_progression == Target.SubItemProgression.TOTAL_TASK:
        changed = False
        for item in current:
            changed = _transition_sub_item(item, TargetSubItem.Status.MASTERED, session_run_id) or changed
        if waiting:
            for item in waiting:
                changed = _transition_sub_item(item, TargetSubItem.Status.ACQUISITION, session_run_id) or changed
            _sync_target_sub_items_json(target)
            return True
        _sync_target_sub_items_json(target)
        return changed and any(item.status != TargetSubItem.Status.MASTERED for item in children)

    changed = False
    for item in current:
        changed = _transition_sub_item(item, TargetSubItem.Status.MASTERED, session_run_id) or changed

    if waiting:
        next_item = waiting[-1] if target.sub_item_progression == Target.SubItemProgression.BACKWARD else waiting[0]
        _transition_sub_item(next_item, TargetSubItem.Status.ACQUISITION, session_run_id)
        _sync_target_sub_items_json(target)
        return True

    _sync_target_sub_items_json(target)
    return False


def evaluate_session_mastery(session_run) -> list[Target]:
    """
    Called immediately after a SessionRun is approved.

    For every target that had trial events in this session, checks whether the
    target's current workflow phase criteria are now satisfied across the required
    number of consecutive approved sessions. Advances any target that qualifies.

    Returns the list of targets whose status was changed.
    """
    from apps.sessions.models import BehaviorEvent, TrialEvent

    trial_target_ids = (
        TrialEvent.objects
        .filter(session_run=session_run)
        .values_list('target_id', flat=True)
        .distinct()
    )
    behavior_target_ids = (
        BehaviorEvent.objects
        .filter(session_run=session_run)
        .values_list('target_id', flat=True)
        .distinct()
    )
    trial_target_ids = set(trial_target_ids)
    occurrence_target_ids = set(BehaviorEvent.objects.filter(
        session_run=session_run, observation_ended_at__isnull=True,
    ).values_list('target_id', flat=True))
    target_ids = trial_target_ids | set(behavior_target_ids)

    advanced: list[Target] = []
    for target in Target.objects.filter(id__in=target_ids).select_related('workflow_template', 'program__workflow_template'):
        if target.mastery_mode != 'automatic':
            continue
        if target.measurement_type != 'rate' and target.id not in occurrence_target_ids | trial_target_ids:
            continue
        if _advance_if_criteria_met(target, session_run.id):
            advanced.append(target)

    return advanced


def evaluate_session_fading(session_run) -> list[Target]:
    """
    Called immediately after a SessionRun is submitted (same call site as
    evaluate_session_mastery). For every target that had trial events in this
    session, checks whether its PromptingTemplate has automatic prompt fading
    hints enabled, then moves the target toward a less intrusive prompt or back
    toward a more intrusive prompt accordingly.

    Returns the list of targets whose prompt level was changed.
    """
    from apps.sessions.models import TrialEvent

    target_ids = (
        TrialEvent.objects
        .filter(session_run=session_run)
        .values_list('target_id', flat=True)
        .distinct()
    )

    faded: list[Target] = []
    for target in Target.objects.filter(id__in=target_ids).select_related(
        'prompting_template', 'program__prompting_template',
    ):
        prompting_template = target.prompting_template or target.program.prompting_template
        if not prompting_template or prompting_template.fading_hint_mode not in {'across_trials', 'across_sessions'}:
            continue
        if _fade_if_criteria_met(target, session_run.id):
            faded.append(target)

    return faded


def _pass_stats_core(
    *,
    measurement_type: str,
    sub_items: list[dict],
    trial_rows: list[tuple],
    max_score: int | None,
) -> tuple[int, int]:
    """Pure (DB-free) core of the pass/correct counting used by `_pass_stats`
    and by the simulator (`simulate_session`). `trial_rows` is a list of
    `(response_score, trial_number, sub_item_key, value_seconds)` tuples —
    the same shape `_pass_stats` pulls out of a TrialEvent queryset — so this
    function has no knowledge of the ORM and can be called with synthetic
    (unsaved) trial data as well as real ones.

    `max_score` is the already-resolved independent/success score (or None
    to use the plain `response_score > 0` rule) — callers decide whether
    `require_independent` applies, this function just applies the cutoff.
    """
    if not sub_items:
        total = len(trial_rows)
        if max_score is not None:
            correct = sum(1 for score, *_ in trial_rows if (score or 0) >= max_score)
        else:
            correct = sum(1 for score, *_ in trial_rows if (score or 0) > 0)
        return total, correct

    if measurement_type == Target.MeasurementType.SHAPING:
        terminal_key = sub_items[-1].get('key')
        total = len(trial_rows)
        correct = sum(1 for _, _, key, _ in trial_rows if key == terminal_key)
        return total, correct

    expected_keys = {item.get('key') for item in _scorable_sub_items(sub_items)}
    duration_keys = {
        item.get('key') for item in sub_items
        if item.get('measurement_type') == 'duration'
    }
    scored_keys: dict[int, set] = {}
    correct_keys: dict[int, set] = {}
    for score, trial_number, key, value_seconds in trial_rows:
        scored_keys.setdefault(trial_number, set()).add(key)
        if key in duration_keys:
            is_correct = value_seconds is not None
        else:
            is_correct = (score or 0) >= max_score if max_score is not None else (score or 0) > 0
        if is_correct:
            correct_keys.setdefault(trial_number, set()).add(key)

    total = 0
    correct = 0
    for trial_number, keys in scored_keys.items():
        if keys != expected_keys:
            continue
        total += 1
        if correct_keys.get(trial_number) == expected_keys:
            correct += 1
    return total, correct


def _meets_threshold(total: int, value: float | None, min_trials: int, threshold_pct: float, threshold_direction: str) -> bool | None:
    """Pure core shared by the trial and behavior branches of
    `_session_criteria_result` (and by the simulator): None means the
    session did not collect the configured minimum amount of data (skipped,
    not a failure); True/False is the pass/fail result once eligible."""
    if value is None or total < min_trials:
        return None
    return value <= threshold_pct if threshold_direction == 'max' else value >= threshold_pct


def _pass_stats(target: Target, trials_qs, *, require_independent: bool = False) -> tuple[int, int]:
    """
    Returns (total_passes, correct_passes) for one target's trials in one session.

    - Plain targets (no sub_items — discrete_trial and friends): one TrialEvent row
      is one pass; correct means response_score > 0 by default. Unchanged from
      before sub_items existed.
    - Shaping: one row per pass (whichever sub_item_key/level was reached that trial);
      correct only if the level reached is the terminal (last) entry in target.sub_items.
      `require_independent` doesn't apply here — correctness is already defined by
      reaching the terminal level, not by response_score.
    - Task analysis / set of targets: multiple rows share one trial_number, together
      forming one pass. A pass only counts once every sub_item has been scored in it
      (an in-progress/incomplete pass doesn't count toward total or correct), and is
      correct only if every one of those rows was scored correct — independent
      completion of the whole chain/set, not a per-step average.

    `require_independent`: when True, a pass only counts as correct if its score
    equals the target's configured *success* score — the level an admin marked
    is_success on the prompting template (falling back to the highest configured
    score for templates with nothing marked) — the same rule apps.analytics uses
    for accuracy charts. Used by mastery (_advance_if_criteria_met), since
    advancing to the next phase should require independent performance, not
    merely a nonzero (still-prompted) score. NOT used by fading
    (_fade_if_criteria_met): fading evaluates trials already filtered down to
    the target's *current* (often sub-maximal) prompt level, so requiring the
    success score there would make it impossible to ever satisfy — fading keeps
    the plain response_score > 0 rule.
    """
    max_score = None
    if require_independent and target.prompting_template:
        max_score = target.prompting_template.success_score()

    if not target.sub_items:
        trial_rows = [(score, None, None, None) for score in trials_qs.values_list('response_score', flat=True)]
    else:
        trial_rows = list(trials_qs.values_list('response_score', 'trial_number', 'sub_item_key', 'value_seconds'))

    return _pass_stats_core(
        measurement_type=target.measurement_type,
        sub_items=target.sub_items,
        trial_rows=trial_rows,
        max_score=max_score,
    )


def _limit_trials_if_configured(trials_qs, criteria: dict):
    only_first = criteria.get('only_probe_first') or criteria.get('only_first_trials') or criteria.get('first_trials')
    try:
        limit = int(only_first or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return trials_qs
    trial_numbers = list(
        trials_qs
        .values_list('trial_number', flat=True)
        .distinct()
        .order_by('trial_number')[:limit]
    )
    return trials_qs.filter(trial_number__in=trial_numbers)


def _behavior_metric_value(target: Target, session, criteria: dict) -> tuple[int, float | None]:
    """Returns (sample_count, value) for behavior-style workflow objectives.

    `minimum_trials` maps to minimum behavior events for behavior targets, keeping
    the existing workflow JSON shape without adding another field.
    """
    from apps.sessions.models import BehaviorEvent

    events = BehaviorEvent.objects.filter(session_run=session, target_id=target.id, observation_ended_at__isnull=True)
    total_events = events.aggregate(total=Sum('frequency_count'))['total'] or 0
    objective_key = str(criteria.get('objective_key') or '').lower()

    if 'rate_' in objective_key or (not objective_key and (target.measurement in RATE_MEASUREMENTS or target.measurement_type == 'rate')):
        from .measurements import session_rate_statistics
        rows = list(BehaviorEvent.objects.filter(session_run=session, target_id=target.id).values(
            'occurred_at', 'observation_ended_at', 'frequency_count',
        ))
        count, seconds = session_rate_statistics(session, target.id, rows)
        measurement = ('rate_per_minute' if 'per_minute' in objective_key else 'rate_per_hour') if objective_key else (target.measurement or 'rate_per_minute')
        return count, aggregate_measurement(measurement, event_count=count, seconds_elapsed=seconds)

    # No explicit workflow objective_key — the target's own `measurement`
    # fully decides which metric to roll up to (min/max/avg/total duration,
    # rate per hour/minute, or raw frequency).
    if not objective_key and target.measurement:
        m = target.measurement
        if m in DURATION_MEASUREMENTS:
            durations = [d for d in events.values_list('duration_seconds', flat=True) if d is not None]
            return len(durations), aggregate_measurement(m, durations=durations)
        return total_events, float(total_events)  # frequency / percent_correct

    if target.measurement_type == Target.MeasurementType.DURATION or 'duration' in objective_key:
        durations = [d for d in events.values_list('duration_seconds', flat=True) if d is not None]
        if not durations:
            return 0, 0.0
        if 'min_duration' in objective_key:
            return len(durations), float(min(durations))
        if 'max_duration' in objective_key:
            return len(durations), float(max(durations))
        if 'avg_duration' in objective_key:
            return len(durations), float(sum(durations) / len(durations))
        return len(durations), float(sum(durations))

    return total_events, float(total_events)


def _session_criteria_result(target: Target, session, phase_config: dict, criteria: dict) -> bool | None:
    """Return True/False for eligible sessions, or None when minimum data was not collected."""
    min_trials = criteria.get('minimum_trials', 5)
    threshold = criteria.get('threshold_pct', 80)
    threshold_direction = str(criteria.get('threshold_direction') or 'min').lower()

    # An explicit workflow objective_key wins; otherwise fall back to the one
    # implied by the target's own `measurement` (so a Duration target set to
    # "Min. Observed Duration" is evaluated on the minimum, not the total,
    # without every WorkflowTemplate having to spell it out).
    objective_key = str(
        criteria.get('objective_key')
        or phase_config.get('objective_key')
        or objective_key_for_measurement(target.measurement)
        or ''
    ).lower()
    criteria = {**criteria, 'objective_key': objective_key}

    if target.measurement_type in BEHAVIOR_MEASUREMENT_TYPES or objective_key in {
        'increase_frequency', 'reduce_frequency',
        'increase_rate_per_hour', 'reduce_rate_per_hour',
        'increase_rate_per_minute', 'reduce_rate_per_minute',
        'increase_total_duration', 'reduce_total_duration',
        'increase_min_duration', 'reduce_min_duration',
        'increase_max_duration', 'reduce_max_duration',
        'increase_avg_duration', 'reduce_avg_duration',
    }:
        total, value = _behavior_metric_value(target, session, criteria)
        return _meets_threshold(total, value, min_trials, threshold, threshold_direction)

    from apps.sessions.models import TrialEvent

    trials = TrialEvent.objects.filter(session_run=session, target_id=target.id)
    trials = _limit_trials_if_configured(trials, criteria)
    total, correct = _pass_stats(target, trials, require_independent=True)
    pct = (correct / total * 100) if total else None
    return _meets_threshold(total, pct, min_trials, threshold, threshold_direction)


def _session_meets_criteria(target: Target, session, phase_config: dict, criteria: dict) -> bool:
    return _session_criteria_result(target, session, phase_config, criteria) is True


def _uses_behavior_events(target: Target, criteria: dict | None = None) -> bool:
    objective_key = str((criteria or {}).get('objective_key') or '').lower()
    return target.measurement_type in BEHAVIOR_MEASUREMENT_TYPES or objective_key in {
        'increase_frequency', 'reduce_frequency',
        'increase_rate_per_hour', 'reduce_rate_per_hour',
        'increase_rate_per_minute', 'reduce_rate_per_minute',
        'increase_total_duration', 'reduce_total_duration',
        'increase_min_duration', 'reduce_min_duration',
        'increase_max_duration', 'reduce_max_duration',
        'increase_avg_duration', 'reduce_avg_duration',
    }


def _recent_sessions_for_target(target: Target, limit: int, criteria: dict | None = None):
    from apps.sessions.models import SessionRun

    event_filter = (
        {'behavior_events__target_id': target.id, 'behavior_events__observation_ended_at__isnull': True}
        if _uses_behavior_events(target, criteria)
        else {'trial_events__target_id': target.id}
    )
    if target.measurement_type == 'rate':
        event_filter.pop('behavior_events__observation_ended_at__isnull', None)
    return list(
        SessionRun.objects
        .filter(
            status__in=[SessionRun.Status.SUBMITTED, SessionRun.Status.APPROVED],
            **event_filter,
        )
        .distinct()
        .order_by('-submitted_at')[:limit]
    )


def _transition_target(target: Target, next_status: str, session_run_id: int) -> bool:
    if not next_status or next_status == target.status:
        return False

    old_status = target.status
    target.status = next_status
    target._pre_advance_status = old_status
    target.save(update_fields=['status', 'updated_at'])

    TargetStatusChange.objects.create(
        target=target,
        from_status=old_status,
        to_status=next_status,
        trigger=TargetStatusChange.Trigger.AUTO_MASTERY,
        session_run_id=session_run_id,
    )

    _maybe_create_phase_line(target, old_status, next_status, session_run_id)
    _maybe_auto_open_waiting_targets(target, session_run_id)

    from apps.notifications.service import notify_target_advanced, notify_target_mastered
    from apps.sessions.models import SessionRun
    try:
        sr = SessionRun.objects.get(id=session_run_id)
        notify_target_advanced(target, sr)
        if next_status == 'mastered':
            notify_target_mastered(target, sr)
    except Exception:
        pass

    return True


def _maybe_create_phase_line(target: Target, old_status: str, next_status: str, session_run_id: int) -> None:
    wf = target.workflow_template or target.program.workflow_template
    if not wf:
        return
    phase_config = next((p for p in wf.phases if p.get('phase') == next_status), None)
    if not phase_config or not phase_config.get('auto_phase_line'):
        return

    from apps.analytics.models import GraphAnnotation
    from apps.sessions.models import SessionRun

    try:
        session = SessionRun.objects.get(id=session_run_id)
        date = (session.submitted_at or session.ended_at or session.started_at).date()
        label = phase_config.get('phase_line_label') or phase_config.get('label') or next_status.title()
        GraphAnnotation.objects.get_or_create(
            program=target.program,
            target=target,
            annotation_type=GraphAnnotation.AnnotationType.PHASE_LINE,
            date=date,
            label=label,
            defaults={
                'color': phase_config.get('color') or '#666666',
                'style': phase_config.get('phase_line_style') or GraphAnnotation.LineStyle.SOLID,
                'notes': f'Automatic workflow transition: {old_status} to {next_status}',
            },
        )
    except Exception:
        pass



def validate_auto_open_config(phase: dict) -> None:
    for key in ('auto_open_waiting', 'auto_open_all'):
        if key in phase and type(phase[key]) is not bool:
            raise ValueError(f'{key} must be a boolean')
    if 'auto_open_status' in phase and phase['auto_open_status'] not in ('probe', 'acquisition'):
        raise ValueError('auto_open_status must be probe or acquisition')
    if 'auto_open_direction' in phase and phase['auto_open_direction'] not in ('first', 'last', 'all'):
        raise ValueError('auto_open_direction must be first, last, or all')
    if 'auto_open_max_targets' in phase:
        count = phase['auto_open_max_targets']
        if type(count) is not int or count < 1:
            raise ValueError('auto_open_max_targets must be a positive integer')

def _maybe_auto_open_waiting_targets(target: Target, session_run_id: int) -> None:
    if target.status != 'mastered':
        return
    wf = target.workflow_template or target.program.workflow_template
    if not wf:
        return
    phase_config = next((p for p in wf.phases if p.get('phase') == 'mastered'), None)
    if not phase_config or not phase_config.get('auto_open_waiting'):
        return
    try:
        validate_auto_open_config(phase_config)
    except ValueError:
        return

    open_status = phase_config.get('auto_open_status') or 'acquisition'
    direction = phase_config.get('auto_open_direction') or 'first'
    try:
        max_open = int(phase_config.get('auto_open_max_targets') or 1)
    except (TypeError, ValueError):
        max_open = 1

    currently_open = target.program.targets.exclude(id=target.id).filter(status=open_status).count()
    slots = max(0, max_open - currently_open)
    if phase_config.get('auto_open_all') or direction == 'all':
        slots = target.program.targets.filter(status='waiting').count()
    if slots <= 0:
        return

    qs = target.program.targets.filter(status='waiting')
    if direction == 'last':
        qs = qs.order_by('-display_order', '-id')
    else:
        qs = qs.order_by('display_order', 'id')

    for waiting in qs[:slots]:
        _transition_target(waiting, open_status, session_run_id)


def _evaluate_maintenance(target: Target, session_run_id: int, phase_config: dict) -> bool:
    maintenance = phase_config.get('maintenance') or {}
    criteria = {
        'threshold_pct': maintenance.get('threshold_pct', 100),
        'threshold_direction': maintenance.get('threshold_direction', 'min'),
        'minimum_trials': maintenance.get('minimum_trials', 1),
        'objective_key': phase_config.get('objective_key'),
    }

    from apps.sessions.models import SessionRun

    try:
        session = SessionRun.objects.get(id=session_run_id)
    except SessionRun.DoesNotExist:
        return False

    if _session_meets_criteria(target, session, phase_config, criteria):
        target.maintenance_episodes_completed += 1
        intervals = maintenance.get('intervals') or []
        if target.maintenance_episodes_completed >= max(1, len(intervals)):
            target.maintenance_episodes_completed = 0
            target.save(update_fields=['maintenance_episodes_completed', 'updated_at'])
            next_status = phase_config.get('on_success') or 'closed'
            if next_status == 'maintenance':
                next_status = 'closed'
            return _transition_target(target, next_status, session_run_id)
        target.save(update_fields=['maintenance_episodes_completed', 'updated_at'])
        return False

    target.maintenance_episodes_completed = 0
    target.save(update_fields=['maintenance_episodes_completed', 'updated_at'])
    if maintenance.get('on_failure') != 'back_to_acquisition':
        return False

    revert_sessions = int(maintenance.get('revert_sessions') or 1)
    recent_sessions = _recent_sessions_for_target(target, max(revert_sessions * 5, 25), criteria)
    eligible_results = [
        result for session in recent_sessions
        if (result := _session_criteria_result(target, session, phase_config, criteria)) is not None
    ]
    if len(eligible_results) < revert_sessions:
        return False
    if all(result is False for result in eligible_results[:revert_sessions]):
        return _transition_target(target, 'acquisition', session_run_id)
    return False


def _advance_if_criteria_met(target: Target, session_run_id: int) -> bool:
    """
    Returns True if the target's status was advanced.

    Looks up the WorkflowTemplate phase entry matching target.status, then checks
    whether the last `consecutive_sessions` approved sessions all met the
    threshold_pct and minimum_trials criteria. If so, transitions to on_success.
    """
    wf = target.workflow_template or target.program.workflow_template
    if not wf:
        return False
    phase_config = next(
        (p for p in wf.phases if p.get('phase') == target.status),
        None,
    )
    if phase_config is None:
        return False

    if target.status == 'mastered' and phase_config.get('maintenance'):
        return _evaluate_maintenance(target, session_run_id, phase_config)

    if 'criteria' not in phase_config:
        return False

    next_status = phase_config.get('on_success')

    criteria = {**phase_config['criteria'], 'objective_key': phase_config.get('objective_key')}
    n_consecutive = criteria.get('consecutive_sessions', 3)

    # Most-recent-first, excluding sessions that did not meet the minimum data
    # requirement so under-run sessions do not count for or against mastery.
    recent_sessions = _recent_sessions_for_target(target, max(n_consecutive * 5, 25), criteria)
    eligible_results = [
        result for session in recent_sessions
        if (result := _session_criteria_result(target, session, phase_config, criteria)) is not None
    ]

    if len(eligible_results) < n_consecutive:
        return False

    mastered = all(result is True for result in eligible_results[:n_consecutive])
    if not mastered:
        failure_status = phase_config.get('on_failure_status') or phase_config.get('on_regression')
        return _transition_target(target, failure_status, session_run_id) if failure_status else False

    if _advance_sub_items_if_needed(target, session_run_id):
        return True

    return _transition_target(target, next_status, session_run_id)


def _fade_if_criteria_met(target: Target, session_run_id: int) -> bool:
    """
    Returns True if the target's current_prompt_level_index was changed.

    Uses the target's PromptingTemplate automatic fading hints, looks at the
    target's current prompt level, and advances (moves toward the top of the
    least-to-most hierarchy) or regresses based on the configured match
    thresholds. Mixed/plateaued performance is a no-op.
    """
    prompting_template = target.prompting_template or target.program.prompting_template
    all_levels = prompting_template.levels if prompting_template else []
    levels = [level for level in all_levels if not level.get('exclude_from_fading')]
    if len(levels) != len(all_levels):
        current_full_idx = min(target.current_prompt_level_index, len(all_levels) - 1) if all_levels else 0
        current_label = all_levels[current_full_idx].get('label') if all_levels else None
        if current_label and any(level.get('label') == current_label for level in levels):
            idx = next((i for i, level in enumerate(levels) if level.get('label') == current_label), 0)
        else:
            idx = 0
    else:
        idx = min(target.current_prompt_level_index, len(levels) - 1) if levels else 0
    if len(levels) < 2:
        return False

    if len(levels) == len(all_levels) and idx != target.current_prompt_level_index:
        # Stale index (e.g. prompting_template's levels were edited down) —
        # correct silently, no audit row: this is a data-integrity fix, not a
        # fading decision.
        Target.objects.filter(id=target.id).update(current_prompt_level_index=idx)

    current_label = levels[idx].get('label')

    hint_mode = prompting_template.fading_hint_mode if prompting_template else None
    if prompting_template and hint_mode in {'across_trials', 'across_sessions'}:
        hint_settings = prompting_template.fading_hint_settings or {}
        rules = {
            'consecutive_sessions': hint_settings.get('decrease_across', 3),
            'threshold_pct': hint_settings.get('decrease_match_pct', 100),
            'minimum_trials': 1,
            'regression_threshold_pct': hint_settings.get('increase_match_pct', 0),
            'regression_consecutive_sessions': hint_settings.get(
                'increase_across',
                hint_settings.get('decrease_across', 3),
            ),
        }
    else:
        return False
    n_consecutive = rules.get('consecutive_sessions', 3)
    n_regression_consecutive = rules.get('regression_consecutive_sessions', n_consecutive)
    threshold_pct = rules.get('threshold_pct', 90)
    min_trials = rules.get('minimum_trials', 5)
    regression_threshold_pct = rules.get('regression_threshold_pct', 50)

    from apps.sessions.models import SessionRun, TrialEvent

    if hint_mode == 'across_trials':
        trials = TrialEvent.objects.filter(
            session_run_id=session_run_id, target_id=target.id, prompt_level_label=current_label,
        )
        total, correct = _pass_stats(target, trials)
        if total < min(n_consecutive, n_regression_consecutive):
            return False

        pct = correct / total * 100 if total else 0
        all_advance = total >= n_consecutive and pct >= threshold_pct
        all_regress = total >= n_regression_consecutive and pct <= regression_threshold_pct

        if all_advance:
            new_idx = idx - 1
            if new_idx < 0:
                return False
        elif all_regress:
            new_idx = idx + 1
            if new_idx >= len(levels):
                return False
        else:
            return False

        new_label = levels[new_idx].get('label')
        current_full_idx = next(
            (i for i, level in enumerate(all_levels) if level.get('label') == current_label),
            idx,
        )
        new_full_idx = next(
            (i for i, level in enumerate(all_levels) if level.get('label') == new_label),
            new_idx,
        )
        target.current_prompt_level_index = new_full_idx
        target.save(update_fields=['current_prompt_level_index', 'updated_at'])

        target._pre_fade_from_label = current_label
        target._pre_fade_to_label = new_label
        TargetPromptLevelChange.objects.create(
            target=target,
            from_level_index=current_full_idx,
            to_level_index=new_full_idx,
            from_level_label=current_label,
            to_level_label=new_label,
            trigger=TargetPromptLevelChange.Trigger.AUTO_FADING,
            session_run_id=session_run_id,
        )

        from apps.notifications.service import notify_target_prompt_level_changed
        try:
            sr = SessionRun.objects.get(id=session_run_id)
            direction = 'advanced' if all_advance else 'regressed'
            notify_target_prompt_level_changed(target, sr, direction, new_label)
        except Exception:
            pass

        return True

    recent_sessions = list(
        SessionRun.objects
        .filter(
            status__in=[SessionRun.Status.SUBMITTED, SessionRun.Status.APPROVED],
            trial_events__target_id=target.id,
        )
        .distinct()
        .order_by('-submitted_at')[:max(n_consecutive, n_regression_consecutive)]
    )

    if len(recent_sessions) < min(n_consecutive, n_regression_consecutive):
        return False

    all_advance = True
    all_regress = True
    if len(recent_sessions) < n_consecutive:
        all_advance = False
    for session in recent_sessions[:n_consecutive]:
        trials = TrialEvent.objects.filter(
            session_run=session, target_id=target.id, prompt_level_label=current_label,
        )
        total, correct = _pass_stats(target, trials)
        if total < min_trials:
            # Insufficient data at this level for this session — blocks the
            # whole evaluation this run, same conservative behavior as mastery.
            return False
        pct = correct / total * 100
        if pct < threshold_pct:
            all_advance = False

    if len(recent_sessions) < n_regression_consecutive:
        all_regress = False
    for session in recent_sessions[:n_regression_consecutive]:
        trials = TrialEvent.objects.filter(
            session_run=session, target_id=target.id, prompt_level_label=current_label,
        )
        total, correct = _pass_stats(target, trials)
        if total < min_trials:
            return False
        pct = correct / total * 100
        if pct > regression_threshold_pct:
            all_regress = False

    if all_advance:
        new_idx = idx - 1
        if new_idx < 0:
            return False  # already at the least-intrusive level
    elif all_regress:
        new_idx = idx + 1
        if new_idx >= len(levels):
            return False  # already at the most-intrusive level
    else:
        return False

    new_label = levels[new_idx].get('label')
    current_full_idx = next(
        (i for i, level in enumerate(all_levels) if level.get('label') == current_label),
        idx,
    )
    new_full_idx = next(
        (i for i, level in enumerate(all_levels) if level.get('label') == new_label),
        new_idx,
    )
    target.current_prompt_level_index = new_full_idx
    target.save(update_fields=['current_prompt_level_index', 'updated_at'])

    target._pre_fade_from_label = current_label
    target._pre_fade_to_label = new_label
    TargetPromptLevelChange.objects.create(
        target=target,
        from_level_index=current_full_idx,
        to_level_index=new_full_idx,
        from_level_label=current_label,
        to_level_label=new_label,
        trigger=TargetPromptLevelChange.Trigger.AUTO_FADING,
        session_run_id=session_run_id,
    )

    from apps.notifications.service import notify_target_prompt_level_changed
    from apps.sessions.models import SessionRun as _SessionRun
    try:
        sr = _SessionRun.objects.get(id=session_run_id)
        direction = 'advanced' if all_advance else 'regressed'
        notify_target_prompt_level_changed(target, sr, direction, new_label)
    except Exception:
        pass

    return True


# ---------------------------------------------------------------------------
# Rule simulator — pure, DB-free evaluation shared with the dry-run endpoint.
#
# These functions never touch Target/TargetSubItem/TrialEvent/SessionRun rows
# and never write audit records; they operate entirely on the plain dicts the
# `/programs/simulate` endpoint receives (or synthesizes from inline draft
# workflow_phases/prompting_levels in the template builder). They reuse the
# same arithmetic (`_pass_stats_core`, `_meets_threshold`) that
# `evaluate_session_mastery` / `evaluate_session_fading` use on real data, so
# a simulated run and a real run of the same trial sequence agree exactly.
# ---------------------------------------------------------------------------

def simulate_session_metric(
    *,
    measurement_type: str,
    sub_items: list[dict],
    trials: list[dict] | None,
    behavior_metric: dict | None,
    only_first: int | None,
    success_score: int | None,
) -> dict:
    """Computes one synthetic session's metric using the exact same math the
    live code uses. Returns {'total': int, 'correct': int|None, 'value': float|None}.

    `trials`: list of {trial_number, response_score, sub_item_key, value_seconds,
    prompt_level_label} for discrete_trial/task_analysis/set_of_targets/shaping.
    `behavior_metric`: {'sample_count': int, 'value': float} precomputed by the
    caller for duration/rate targets (the simulator does not re-derive
    durations/rates from raw timestamps — callers pass the metric they want
    evaluated, e.g. "rate_per_minute": 4.5 across 3 observations).
    """
    if behavior_metric is not None:
        return {
            'total': int(behavior_metric.get('sample_count') or 0),
            'correct': None,
            'value': behavior_metric.get('value'),
        }

    rows = trials or []
    if only_first:
        trial_numbers = sorted({r.get('trial_number') for r in rows})[:only_first]
        rows = [r for r in rows if r.get('trial_number') in trial_numbers]

    trial_rows = [
        (r.get('response_score'), r.get('trial_number'), r.get('sub_item_key'), r.get('value_seconds'))
        for r in rows
    ]
    total, correct = _pass_stats_core(
        measurement_type=measurement_type,
        sub_items=sub_items or [],
        trial_rows=trial_rows,
        max_score=success_score,
    )
    value = (correct / total * 100) if total else None
    return {'total': total, 'correct': correct, 'value': value}


def simulate_mastery_sequence(
    *,
    workflow_phases: list[dict],
    measurement_type: str,
    sub_items: list[dict],
    sub_item_progression: str,
    mastery_mode: str,
    initial_status: str,
    session_metrics: list[dict],
) -> list[dict]:
    """Forward simulation of `_advance_if_criteria_met`'s phase-transition logic
    across an ordered list of synthetic sessions.

    `session_metrics[i]` is the dict `simulate_session_metric` returned for
    session i, computed with `require_independent=True` semantics (callers
    must pass `success_score` to `simulate_session_metric` for mastery, unlike
    fading). Returns one trace entry per session: status before/after, whether
    minimum_trials was met, streak progress, and an explanation.
    """
    status = initial_status
    results: list[dict] = []
    # Eligible (non-skipped) pass/fail results seen so far for the *current*
    # phase, most-recent-last — mirrors `_recent_sessions_for_target`'s
    # most-recent-first window but built forward as sessions arrive.
    streak: list[bool] = []
    sub_items_state = [dict(item) for item in (sub_items or [])]

    def phase_config_for(phase: str) -> dict | None:
        return next((p for p in workflow_phases if p.get('phase') == phase), None)

    for idx, metric in enumerate(session_metrics):
        entry = {
            'session_index': idx,
            'status_before': status,
            'status_after': status,
            'total': metric['total'],
            'value': metric.get('value'),
            'minimum_trials_met': None,
            'streak_result': None,
            'streak_progress': None,
            'explanation': '',
            'sub_items_after': [dict(i) for i in sub_items_state],
        }

        if mastery_mode != 'automatic':
            entry['explanation'] = 'Mastery mode is manual — automatic transitions are disabled.'
            results.append(entry)
            continue

        phase_config = phase_config_for(status)
        if phase_config is None or 'criteria' not in phase_config:
            entry['explanation'] = f'No workflow criteria configured for phase "{status}".'
            results.append(entry)
            continue

        criteria = phase_config['criteria']
        min_trials = criteria.get('minimum_trials', 5)
        threshold_pct = criteria.get('threshold_pct', 80)
        threshold_direction = str(criteria.get('threshold_direction') or 'min').lower()
        n_consecutive = criteria.get('consecutive_sessions', 3)

        result = _meets_threshold(metric['total'], metric.get('value'), min_trials, threshold_pct, threshold_direction)
        entry['minimum_trials_met'] = result is not None

        if result is None:
            entry['explanation'] = (
                f'Skipped: only {metric["total"]} trial(s) scored, below minimum_trials={min_trials}. '
                'Does not count toward or against the streak.'
            )
            results.append(entry)
            continue

        streak.append(result)
        entry['streak_result'] = result
        tail = streak[-n_consecutive:]
        entry['streak_progress'] = f'{len(tail)}/{n_consecutive}'

        if len(streak) < n_consecutive:
            entry['explanation'] = (
                f'{"Met" if result else "Did not meet"} {threshold_pct}% threshold, '
                f'but only {len(streak)} of {n_consecutive} required consecutive sessions evaluated so far.'
            )
            results.append(entry)
            continue

        mastered = all(tail)
        if not mastered:
            failure_status = phase_config.get('on_failure_status') or phase_config.get('on_regression')
            if failure_status:
                status = failure_status
                streak = []
                entry['explanation'] = (
                    f'Did not hold {threshold_pct}% across the last {n_consecutive} sessions — '
                    f'regressed to "{failure_status}".'
                )
            else:
                entry['explanation'] = (
                    f'Did not hold {threshold_pct}% across the last {n_consecutive} sessions — held in "{status}" '
                    '(no on_failure_status/on_regression configured).'
                )
            entry['status_after'] = status
            results.append(entry)
            continue

        # Criteria met for n_consecutive sessions — advance, honoring sub-item
        # progression the same way `_advance_sub_items_if_needed` does.
        advanced_sub_items = False
        if sub_items_state and measurement_type in {'task_analysis', 'set_of_targets', 'shaping'}:
            advanced_sub_items = _simulate_advance_sub_items(sub_items_state, sub_item_progression)

        if advanced_sub_items:
            entry['sub_items_after'] = [dict(i) for i in sub_items_state]
            entry['explanation'] = (
                f'Mastery criteria met — advanced sub-item chain ({sub_item_progression}); '
                'target phase unchanged until the whole chain is mastered.'
            )
            streak = []
        else:
            next_status = phase_config.get('on_success')
            status = next_status or status
            streak = []
            entry['explanation'] = (
                f'Mastery criteria held for {n_consecutive} consecutive sessions at {threshold_pct}% — '
                f'advanced to "{status}".'
            )
        entry['status_after'] = status
        results.append(entry)

    return results


def _simulate_advance_sub_items(sub_items_state: list[dict], progression: str) -> bool:
    """Pure analogue of `_advance_sub_items_if_needed`, operating on plain
    {'key','label','status'} dicts instead of TargetSubItem rows."""
    open_statuses = {'probe', 'acquisition'}
    waiting = [item for item in sub_items_state if item.get('status') == 'waiting']
    current = [item for item in sub_items_state if item.get('status') in open_statuses]
    if not waiting and not current:
        return False

    if progression == 'total_task':
        for item in current:
            item['status'] = 'mastered'
        if waiting:
            for item in waiting:
                item['status'] = 'acquisition'
            return True
        return any(item.get('status') != 'mastered' for item in sub_items_state)

    for item in current:
        item['status'] = 'mastered'
    if waiting:
        next_item = waiting[-1] if progression == 'backward' else waiting[0]
        next_item['status'] = 'acquisition'
        return True
    return False


def simulate_fading_sequence(
    *,
    prompting_levels: list[dict],
    fading_hint_mode: str,
    fading_hint_settings: dict,
    measurement_type: str,
    sub_items: list[dict],
    initial_prompt_level_index: int,
    sessions: list[dict],
) -> list[dict]:
    """Forward simulation of `_fade_if_criteria_met` across synthetic sessions.

    `sessions[i]['trials']` is the same per-trial shape `simulate_session_metric`
    takes, but evaluated per-prompt-level using the plain
    `response_score > 0` rule (never the mastery success_score) — matching
    `_fade_if_criteria_met`, which intentionally does not require independent
    responses for fading.
    """
    levels = [lvl for lvl in prompting_levels if not lvl.get('exclude_from_fading')]
    results: list[dict] = []
    if fading_hint_mode not in {'across_trials', 'across_sessions'} or len(levels) < 2:
        for idx in range(len(sessions)):
            results.append({
                'session_index': idx,
                'prompt_level_before': initial_prompt_level_index,
                'prompt_level_after': initial_prompt_level_index,
                'explanation': 'Fading is disabled (no across_trials/across_sessions hint mode, or fewer than 2 fadeable levels).',
            })
        return results

    idx = min(initial_prompt_level_index, len(levels) - 1)
    n_consecutive = fading_hint_settings.get('decrease_across', 3)
    n_regression_consecutive = fading_hint_settings.get('increase_across', n_consecutive)
    threshold_pct = fading_hint_settings.get('decrease_match_pct', 100)
    regression_threshold_pct = fading_hint_settings.get('increase_match_pct', 0)
    min_trials = 1

    session_window: list[tuple[int, float]] = []  # (total, pct) at current label, most-recent-last

    for i, session in enumerate(sessions):
        current_label = levels[idx].get('label')
        trials = [t for t in (session.get('trials') or []) if t.get('prompt_level_label') == current_label]
        trial_rows = [
            (t.get('response_score'), t.get('trial_number'), t.get('sub_item_key'), t.get('value_seconds'))
            for t in trials
        ]
        total, correct = _pass_stats_core(
            measurement_type=measurement_type, sub_items=sub_items or [], trial_rows=trial_rows, max_score=None,
        )
        entry = {
            'session_index': i,
            'prompt_level_before': idx,
            'prompt_level_after': idx,
            'prompt_level_label': current_label,
            'total': total,
            'explanation': '',
        }

        if fading_hint_mode == 'across_trials':
            if total < min(n_consecutive, n_regression_consecutive):
                entry['explanation'] = f'Only {total} trial(s) at "{current_label}" — not enough to evaluate fading this session.'
                results.append(entry)
                continue
            pct = correct / total * 100 if total else 0
            all_advance = total >= n_consecutive and pct >= threshold_pct
            all_regress = total >= n_regression_consecutive and pct <= regression_threshold_pct
        else:
            session_window.append((total, (correct / total * 100) if total else 0))
            window = session_window[-max(n_consecutive, n_regression_consecutive):]
            advance_window = window[-n_consecutive:]
            regress_window = window[-n_regression_consecutive:]
            if len(window) < min(n_consecutive, n_regression_consecutive) or any(t < min_trials for t, _ in window):
                entry['explanation'] = f'Not enough consecutive sessions yet at "{current_label}" to evaluate fading.'
                results.append(entry)
                continue
            all_advance = len(advance_window) >= n_consecutive and all(p >= threshold_pct for _, p in advance_window)
            all_regress = len(regress_window) >= n_regression_consecutive and all(p <= regression_threshold_pct for _, p in regress_window)

        if all_advance and idx > 0:
            idx -= 1
            session_window = []
            entry['explanation'] = f'Independent responding at/above {threshold_pct}% — faded to a less intrusive prompt level.'
        elif all_regress and idx < len(levels) - 1:
            idx += 1
            session_window = []
            entry['explanation'] = f'Accuracy at/below {regression_threshold_pct}% — re-prompted to a more intrusive level.'
        else:
            entry['explanation'] = 'Performance held — no prompt-level change.'

        entry['prompt_level_after'] = idx
        results.append(entry)

    return results


def simulate_program(payload: dict) -> dict:
    """Top-level orchestrator for `POST /programs/simulate`. `payload` is a
    plain dict already validated/resolved by the API layer (inline
    workflow_phases/prompting_levels or the phases/levels pulled from an
    org-scoped template). Returns the full per-session trace plus chart-ready
    series. Purely a read — never touches Target/TargetSubItem rows."""
    measurement_type = payload['measurement_type']
    sub_items = payload.get('sub_items') or []
    sub_item_progression = payload.get('sub_item_progression') or 'total_task'
    mastery_mode = payload.get('mastery_mode') or 'automatic'
    initial_status = payload.get('initial_status') or (payload.get('workflow_phases') or [{}])[0].get('phase', 'probe')
    workflow_phases = payload.get('workflow_phases') or []
    prompting_levels = payload.get('prompting_levels') or []
    fading_hint_mode = payload.get('fading_hint_mode') or 'none'
    fading_hint_settings = payload.get('fading_hint_settings') or {}
    initial_prompt_level_index = payload.get('initial_prompt_level_index') or 0
    sessions = payload.get('sessions') or []
    only_first = payload.get('only_probe_first') or payload.get('first_trials')

    success_score = None
    for lvl in prompting_levels:
        if lvl.get('is_success'):
            success_score = lvl['score']
            break
    if success_score is None and prompting_levels:
        success_score = max((lvl.get('score', 0) for lvl in prompting_levels), default=None)

    session_metrics = [
        simulate_session_metric(
            measurement_type=measurement_type,
            sub_items=sub_items,
            trials=session.get('trials'),
            behavior_metric=session.get('behavior_metric'),
            only_first=only_first,
            success_score=success_score,
        )
        for session in sessions
    ]

    mastery_trace = simulate_mastery_sequence(
        workflow_phases=workflow_phases,
        measurement_type=measurement_type,
        sub_items=sub_items,
        sub_item_progression=sub_item_progression,
        mastery_mode=mastery_mode,
        initial_status=initial_status,
        session_metrics=session_metrics,
    )
    fading_trace = simulate_fading_sequence(
        prompting_levels=prompting_levels,
        fading_hint_mode=fading_hint_mode,
        fading_hint_settings=fading_hint_settings,
        measurement_type=measurement_type,
        sub_items=sub_items,
        initial_prompt_level_index=initial_prompt_level_index,
        sessions=sessions,
    )

    chart_series = [
        {
            'session_index': i,
            'value': session_metrics[i].get('value'),
            'status': mastery_trace[i]['status_after'] if i < len(mastery_trace) else initial_status,
            'prompt_level_index': fading_trace[i]['prompt_level_after'] if i < len(fading_trace) else initial_prompt_level_index,
        }
        for i in range(len(sessions))
    ]

    return {
        'session_metrics': session_metrics,
        'mastery_trace': mastery_trace,
        'fading_trace': fading_trace,
        'chart_series': chart_series,
        'final_status': mastery_trace[-1]['status_after'] if mastery_trace else initial_status,
        'final_prompt_level_index': fading_trace[-1]['prompt_level_after'] if fading_trace else initial_prompt_level_index,
    }
