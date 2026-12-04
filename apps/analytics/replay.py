"""Read-only session replay, with the same scoring and observation rules as charts."""
from django.db.models import Q
from ninja.errors import HttpError

from apps.clients.id_aliases import client_identifier_aliases
from apps.programs.models import Target, TargetSubItem, default_measurement
from apps.programs.measurements import (
    aggregate_measurement, session_rate_statistics, MEASUREMENT_LABELS,
    MEASUREMENT_UNIT, DURATION_MEASUREMENTS, RATE_MEASUREMENTS,
)
from apps.sessions.models import SessionRun, TrialEvent, BehaviorEvent
from .trial_scoring import snapshot_targets, trial_configuration, trial_outcomes


def build_replay_frames(session, target, trials, behaviors, sub_item_key='', fallback=None, y_metric='configured'):
    """Progressive numerators, using the session's known recorded coverage for rates.

    A replay explains how the final session point is built, rather than inventing
    elapsed observation time between events. Unclosed/unknown coverage stays blank.
    """
    fallback = fallback or {}
    config = trial_configuration(target, sub_item_key, measurement=fallback.get('measurement', 'percent_correct'),
                                 success_score=fallback.get('success_score'), prompt_ranks={})
    measurement = config['measurement']
    timeline = []
    for event in trials:
        if (event.get('sub_item_key') or '') != sub_item_key:
            continue
        threshold = config['success_score']
        success = event['response_score'] >= threshold if threshold is not None else event['response_score'] > 0
        timeline.append((event['recorded_at'], f"trial:{event['id']}", 'trial', event, success))
    if not sub_item_key:
        for event in behaviors:
            window = event.get('observation_ended_at')
            timeline.append((window or event['occurred_at'], f"behavior:{event['id']}", 'window' if window else 'behavior', event, None))
    timeline.sort(key=lambda item: (item[0], item[2], item[3]['id']))
    count = successful = rating_count = prompt_scored = prompt_success_count = 0
    rating_sum = 0
    durations, frames = [], []
    windows = [event for event in behaviors if event.get('observation_ended_at')]
    rate_seconds, rate_count, rate_contributions = None, 0, {}
    if measurement in RATE_MEASUREMENTS:
        _, rate_seconds = session_rate_statistics(session, target['id'], windows)
        for event in behaviors:
            if not event.get('observation_ended_at'):
                rate_contributions[event['id']] = session_rate_statistics(session, target['id'], windows + [event])[0]
    for occurred_at, key, kind, event, success in timeline:
        rating, prompt_success = trial_outcomes(config, event) if kind == 'trial' else (None, None)
        if rating is not None:
            rating_sum += rating
            rating_count += 1
        if prompt_success is not None:
            prompt_scored += 1
            prompt_success_count += int(prompt_success)
        if kind == 'trial':
            count += 1
            successful += int(success)
            seconds = event.get('value_seconds')
            label = event.get('prompt_level_label') or 'Recorded response'
        elif kind == 'behavior':
            count += event['frequency_count']
            rate_count += rate_contributions.get(event['id'], 0)
            seconds = event.get('duration_seconds')
            label = f"{event['frequency_count']} recorded occurrence(s)"
        else:
            seconds = None
            label = 'Recorded observation window completed'
        if seconds is not None:
            durations.append(seconds)
        denominator = None
        numerator = count
        if measurement == 'percent_correct':
            numerator, denominator = successful, count
            value = successful / count * 100 if count else None
        elif measurement in RATE_MEASUREMENTS:
            numerator = rate_count if rate_seconds is not None else count
            denominator = rate_seconds
            value = aggregate_measurement(measurement, event_count=rate_count, seconds_elapsed=rate_seconds)
        elif measurement in DURATION_MEASUREMENTS:
            numerator = sum(durations)
            denominator = len(durations)
            value = aggregate_measurement(measurement, durations=durations) if durations else None
        else:
            value = successful if kind == 'trial' else count
            numerator = value
        if y_metric == 'avg_rating':
            numerator, denominator = rating_sum, rating_count
            value = rating_sum / rating_count if rating_count else None
        elif y_metric == 'rating':
            numerator, denominator, value = rating or 0, 1 if rating is not None else None, rating
        elif y_metric == 'prompt_success':
            numerator, denominator = prompt_success_count, prompt_scored
            value = prompt_success_count / prompt_scored * 100 if prompt_scored else None
        frames.append(dict(target_type=target.get('measurement_type', ''), is_step=bool(sub_item_key), hinted_prompt_level_label=event.get('hinted_prompt_level_label'),
            prompt_success=prompt_success, id=key, occurred_at=occurred_at, label=label,
            trial_number=event.get('trial_number'), response_score=event.get('response_score'),
            success=success, value=value, numerator=numerator, denominator=denominator,
            total_trials=count, duration_seconds=seconds))
    return measurement, frames


def get_program_replay(program, date_from, date_to, session_id=None, target_id=None, sub_item_key='', all_sessions=False, measurement=None, y_metric='configured'):
    targets = list(Target.objects.filter(program_id=program.pk).select_related('prompting_template'))
    target_map = {target.pk: target for target in targets}
    if target_id is not None and target_id not in target_map:
        raise HttpError(404, 'Target not found in this program')
    ids = list(target_map)
    trial_sessions = TrialEvent.objects.filter(target_id__in=ids).values_list('session_run_id', flat=True)
    behavior_sessions = BehaviorEvent.objects.filter(target_id__in=ids).values_list('session_run_id', flat=True)
    sessions = SessionRun.objects.filter(
        Q(pk__in=trial_sessions) | Q(pk__in=behavior_sessions),
        external_client_id__in=client_identifier_aliases(program.external_client_id),
        started_at__date__gte=date_from, started_at__date__lte=date_to,
    ).only('id', 'started_at', 'ended_at', 'submitted_at', 'reviewed_at', 'status', 'session_name', 'program_snapshot').order_by('-started_at', '-id')
    listed = list(sessions) if all_sessions else list(sessions[:200])
    selected = next((session for session in listed if session.pk == session_id), None) if session_id is not None else next(iter(listed), None)
    if session_id is not None and selected is None:
        raise HttpError(404, 'Session not found for this program and date range')
    response = dict(sessions=[dict(id=session.pk, label=session.session_name or f'Session {session.pk}',
                                 started_at=session.started_at, status=session.status) for session in listed],
                    session_id=None, session_status=None, targets=[], target_id=None, sub_item_key='',
                    measurement='', measurement_label='', measurement_unit='', frames=[],
                    all_sessions=all_sessions, measurement_options=[], excluded_measurement_sessions=0,
                    graph_metrics=[dict(value='configured', label='Configured measurement')], y_metric=y_metric, recorded_measurement='',
                    sessions_limited=not all_sessions and len(listed) == 200)
    if selected is None:
        return response
    selected_sessions = listed if all_sessions else [selected]
    scope = {'session_run_id__in': [session.pk for session in selected_sessions]} if all_sessions else {'session_run_id': selected.pk}
    trials = list(TrialEvent.objects.filter(**scope, target_id__in=ids).values(
        'id', 'session_run_id', 'target_id', 'target_name', 'trial_number', 'response_score', 'prompt_level_label',
        'sub_item_key', 'value_seconds', 'recorded_at', 'hinted_prompt_level_label'))
    behaviors = list(BehaviorEvent.objects.filter(**scope, target_id__in=ids).values(
        'id', 'session_run_id', 'target_id', 'target_name', 'occurred_at', 'duration_seconds', 'frequency_count', 'observation_ended_at'))
    frozen_by_session = {session.pk: snapshot_targets(session.program_snapshot) for session in selected_sessions}
    available = {}
    for event in trials + behaviors:
        tid = event['target_id']
        key = event.get('sub_item_key') or ''
        frozen = frozen_by_session.get(event.get('session_run_id', selected.pk), {})
        target = frozen.get(tid, {})
        child = next((item for item in target.get('sub_items', []) if item.get('key') == key), None)
        available[(tid, key)] = dict(id=tid, sub_item_key=key,
            name=f"{event['target_name']} > {child.get('label', key) if child else key}" if key else event['target_name'])
    if target_id is None:
        target_id, sub_item_key = next(iter(available), (None, ''))
    if (target_id, sub_item_key) not in available:
        raise HttpError(404, 'No recorded data for this target or step in this session')
    live_target = target_map[target_id]
    template = live_target.prompting_template
    fallback = dict(measurement=live_target.measurement or default_measurement(live_target.measurement_type),
                    success_score=template.success_score() if template else None)
    if sub_item_key:
        child = TargetSubItem.objects.filter(target_id=target_id, key=sub_item_key).select_related('prompting_template').first()
        if child:
            fallback['measurement'] = child.measurement or default_measurement(child.measurement_type)
            if child.prompting_template:
                fallback['success_score'] = child.prompting_template.success_score()
    # Build each session independently; never carry trial counts or coverage
    # across session boundaries, even when replaying a whole date range.
    groups = []
    graph_metrics = {'configured': 'Configured measurement'}
    for session in selected_sessions:
        session_trials = [event for event in trials if event['target_id'] == target_id
                          and event.get('session_run_id', selected.pk) == session.pk
                          and (event.get('sub_item_key') or '') == sub_item_key]
        session_behaviors = [event for event in behaviors if event['target_id'] == target_id
                             and event.get('session_run_id', selected.pk) == session.pk] if not sub_item_key else []
        if not session_trials and not session_behaviors:
            continue
        target = frozen_by_session[session.pk].get(target_id) or {'id': target_id}
        config = trial_configuration(target, sub_item_key, measurement=fallback['measurement'], success_score=fallback['success_score'], prompt_ranks={})
        if config['outcome_measurement'] == 'rating_scale' and config['rating_supported']:
            graph_metrics.update(avg_rating='Average Rating', rating='Recorded Rating')
        if config['fading_hint_mode'] in {'across_trials', 'across_sessions'}:
            graph_metrics['prompt_success'] = 'Prompt Success Rate'
        metric, frames = build_replay_frames(session, target, session_trials, session_behaviors, sub_item_key, fallback, y_metric)
        for frame in frames:
            frame.update(session_id=session.pk, session_label=session.session_name or f'Session {session.pk}',
                         session_status=session.status)
        groups.append((metric, frames))
    if y_metric not in graph_metrics:
        raise HttpError(400, 'This metric is not supported by the recorded target configuration')
    metrics = list(dict.fromkeys(metric for metric, _ in groups))
    chosen_measurement = measurement or next(iter(metrics), '')
    if measurement and measurement not in metrics:
        raise HttpError(404, 'No recorded data for this measurement in the selected sessions')
    frames = [frame for metric, group in groups if metric == chosen_measurement for frame in group]
    frames.sort(key=lambda frame: (frame['occurred_at'], frame['session_id'], frame['id'].split(':')[0], int(frame['id'].split(':')[1])))
    display_metric = chosen_measurement if y_metric == 'configured' else y_metric
    labels = dict(avg_rating='Average Rating', rating='Recorded Rating', prompt_success='Prompt Success Rate')
    units = dict(avg_rating='rating', rating='rating', prompt_success='%')
    response.update(graph_metrics=[dict(value=value, label=label) for value, label in graph_metrics.items()],
                    y_metric=y_metric, recorded_measurement=chosen_measurement, session_id=None if all_sessions else selected.pk,
                    session_status=None if all_sessions else selected.status, targets=list(available.values()),
                    target_id=target_id, sub_item_key=sub_item_key, measurement=display_metric,
                    measurement_label=labels.get(display_metric, MEASUREMENT_LABELS.get(display_metric, display_metric)),
                    measurement_unit=units.get(display_metric, MEASUREMENT_UNIT.get(display_metric, '')), frames=frames,
                    measurement_options=[dict(value=metric, label=MEASUREMENT_LABELS.get(metric, metric)) for metric in metrics],
                    excluded_measurement_sessions=sum(metric != chosen_measurement for metric, _ in groups))
    return response
