from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from typing import TypedDict

from django.utils import timezone as dj_timezone

from apps.programs.models import Program, Target, ProgramModule, ProgramSubmodule, TargetSubItem, default_measurement
from apps.programs.measurements import (
    aggregate_measurement, MEASUREMENT_LABELS, MEASUREMENT_UNIT,
    DURATION_MEASUREMENTS, RATE_MEASUREMENTS, objective_key_for_measurement,
)
from apps.sessions.models import TrialEvent, BehaviorEvent, ABCEvent, SessionRun
from .models import AssessmentRecord
from .measurement_windows import session_seconds_on_day, session_window_statistics, chart_rate


# ---------------------------------------------------------------------------
# Type hints for aggregated data points
# ---------------------------------------------------------------------------

class TrialDataPoint(TypedDict):
    date: date
    target_id: int | str
    target_name: str
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    total_trials: int
    correct_count: int
    pct_correct: float
    measurement: str
    duration_count: int
    total_duration_seconds: float
    min_duration_seconds: float | None
    max_duration_seconds: float | None
    duration_seconds: float
    observation_seconds: float | None
    observation_windows: list[dict]
    prompt_level_sum: float
    prompt_level_count: int


class BehaviorDataPoint(TypedDict):
    date: date
    target_id: int
    target_name: str
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    frequency: int
    total_duration_seconds: int
    min_duration_seconds: float
    max_duration_seconds: float
    avg_duration_seconds: float
    measurement: str
    measurement_value: float | None
    duration_count: int
    observation_seconds: float | None
    observation_windows: list[dict]
    measurement_label: str
    measurement_unit: str


class ABCDataPoint(TypedDict):
    date: date
    series_id: str
    series_name: str
    count: int
    total_duration_seconds: int


class AssessmentDataPoint(TypedDict):
    date: date
    series_id: str
    series_name: str
    score: float
    max_score: float | None
    pct_score: float | None


class TargetSummary(TypedDict):
    target_id: int
    target_name: str
    status: str
    phase: str | None
    module_id: int | None
    module_name: str | None
    submodule_id: int | None
    submodule_name: str | None
    total_trials: int
    total_sessions: int
    avg_pct_correct: float
    last_session_date: date | None
    trend: str      # improving | declining | stable | insufficient_data


class ProgramReport(TypedDict):
    program_id: int
    program_name: str
    category: str
    treatment_area: str
    status: str
    targets: list[TargetSummary]


class ClientProgressReport(TypedDict):
    client_id: int
    date_from: date
    date_to: date
    total_sessions: int
    approved_sessions: int
    submitted_sessions: int
    total_programs: int
    active_programs: int
    mastered_targets: int
    total_targets: int
    programs: list[ProgramReport]


class MasteryEvent(TypedDict):
    target_id: int
    target_name: str
    program_id: int
    program_name: str
    treatment_area: str
    program_status: str
    program_tags: list[str]
    mastered_at: datetime


class ProgramProgressStats(TypedDict):
    program_id: int
    program_name: str
    treatment_area: str
    status: str  # Clinical program phase/status shown in the UI.
    tags: list[str]
    status_counts: dict[str, int]
    avg_trials_to_mastery: float | None
    avg_sessions_to_mastery: float | None


class ClientProgressOverview(TypedDict):
    client_id: int
    mastery_events: list[MasteryEvent]
    programs: list[ProgramProgressStats]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _max_scores_for_targets(target_ids: list[int]) -> dict[int, int | None]:
    """Returns {target_id: success_score} for the given target IDs."""
    result: dict[int, int | None] = {}
    for target in Target.objects.filter(id__in=target_ids).select_related('prompting_template'):
        result[target.id] = target.prompting_template.success_score() if target.prompting_template else None
    return result


def _prompt_rank_maps(target_ids: list[int]) -> dict[int, dict[str, int]]:
    """{target_id: {prompt_level_label: support_rank}}.

    PromptingTemplate.levels is ordered most-intrusive first, so the rank is
    reversed: 0 == the last (independent) level, higher == more prompting
    support. Averaging this per day gives a "how much help did the learner
    need" line that trends down as prompts fade.
    """
    result: dict[int, dict[str, int]] = {}
    for target in Target.objects.filter(id__in=target_ids).select_related('prompting_template'):
        levels = (target.prompting_template.levels if target.prompting_template else None) or []
        n = len(levels)
        ranks: dict[str, int] = {}
        for idx, lvl in enumerate(levels):
            label = (lvl or {}).get('label')
            if label:
                ranks[label] = n - 1 - idx
        result[target.id] = ranks
    return result


def _module_name_map(module_ids: set[int]) -> dict[int, str]:
    return {m.id: m.name for m in ProgramModule.objects.filter(id__in=module_ids)}


def _submodule_name_map(submodule_ids: set[int]) -> dict[int, str]:
    return {s.id: s.name for s in ProgramSubmodule.objects.filter(id__in=submodule_ids)}


def _sub_item_series(target_ids: list[int]) -> dict[tuple[int, str], dict]:
    result: dict[tuple[int, str], dict] = {}
    for item in TargetSubItem.objects.filter(target_id__in=target_ids).select_related('target', 'prompting_template'):
        result[(item.target_id, item.key)] = {
            'series_id': -item.id,
            'measurement': item.measurement or default_measurement(item.measurement_type),
            'success_score': item.prompting_template.success_score() if item.prompting_template else None,
            'name': f'{item.target.name} > {item.label}',
            'status': item.status,
            'target': item.target,
        }
    return result


def _compute_trend(points: list[float]) -> str:
    """
    Compares the average accuracy of the first half of data points against the second half.
    Returns: improving | declining | stable | insufficient_data
    """
    if len(points) < 4:
        return 'insufficient_data'
    mid = len(points) // 2
    first_half_avg = sum(points[:mid]) / mid
    second_half_avg = sum(points[mid:]) / (len(points) - mid)
    delta = second_half_avg - first_half_avg
    if delta >= 5:
        return 'improving'
    if delta <= -5:
        return 'declining'
    return 'stable'


# ---------------------------------------------------------------------------
# Trial data — powers line graphs
# ---------------------------------------------------------------------------

def get_trial_data_by_day(
    target_ids: list[int],
    date_from: date,
    date_to: date,
    group_by: str = 'target',
    x_axis: str = 'daily',
    min_trials: int = 1,
) -> list[TrialDataPoint]:
    """
    Returns daily trial accuracy between two dates, one series per day+group.

    group_by='target' (default) — one series per target (or per sub-item for
    task-analysis-style targets, via _sub_item_series), suitable for
    rendering per-target accuracy lines on a program graph.

    group_by='prompt_level' — collapses all targets into one series per
    prompt_level_label, useful for automatic-prompt-fading programs.

    group_by='user' — collapses all targets into one series per the staff
    member who ran the session (SessionRun.staff), useful for comparing
    accuracy across RBTs.

    group_by='module' / 'submodule' — collapses all targets into clinical
    groupings configured on the program.
    """
    if not target_ids:
        return []

    max_scores = _max_scores_for_targets(target_ids)
    prompt_ranks = _prompt_rank_maps(target_ids)

    base_fields = [
        'recorded_at__date', 'target_id', 'target_name', 'response_score',
        'sub_item_key', 'session_run_id', 'prompt_level_label', 'hinted_prompt_level_label',
        'session_run__started_at', 'value_seconds', 'id', 'trial_number', 'recorded_at',
    ]
    qs = TrialEvent.objects.filter(
        target_id__in=target_ids,
        recorded_at__date__gte=date_from,
        recorded_at__date__lte=date_to,
    )
    if group_by == 'user':
        raw = list(qs.values(*base_fields, 'session_run__staff_id', 'session_run__staff__first_name', 'session_run__staff__last_name'))
    else:
        raw = list(qs.values(*base_fields))

    session_ids = {e['session_run_id'] for e in raw}
    sessions = {
        session.id: session
        for session in SessionRun.objects.filter(id__in=session_ids).only(
            'id', 'started_at', 'ended_at', 'submitted_at', 'reviewed_at', 'program_snapshot',
        )
    }
    session_seconds = {
        sid: (session.ended_at - session.started_at).total_seconds()
        for sid, session in sessions.items() if session.ended_at
    }

    target_meta: dict[int, dict] = {
        t.id: {'module_id': t.module_id, 'submodule_id': t.submodule_id, 'measurement': t.measurement or default_measurement(t.measurement_type)}
        for t in Target.objects.filter(id__in=target_ids).only('id', 'module_id', 'submodule_id', 'measurement', 'measurement_type')
    }
    mod_ids = {m['module_id'] for m in target_meta.values() if m['module_id']}
    sub_ids = {m['submodule_id'] for m in target_meta.values() if m['submodule_id']}
    mod_names = _module_name_map(mod_ids)
    sub_names = _submodule_name_map(sub_ids)
    child_series = _sub_item_series(target_ids) if group_by == 'target' else {}

    from .trial_scoring import snapshot_targets, trial_configuration, eligible_trials, trial_outcomes
    frozen_targets = {sid: snapshot_targets(getattr(session, 'program_snapshot', {}))
                      for sid, session in sessions.items()}
    configurations = {}
    for event in raw:
        tid = event['target_id']
        child = child_series.get((tid, event.get('sub_item_key') or ''))
        configurations[id(event)] = trial_configuration(
            frozen_targets.get(event['session_run_id'], {}).get(tid),
            event.get('sub_item_key') or '',
            measurement=child['measurement'] if child else target_meta.get(tid, {}).get('measurement', 'percent_correct'),
            success_score=child['success_score'] if child and child['success_score'] is not None else max_scores.get(tid),
            prompt_ranks=prompt_ranks.get(tid, {}),
        )
    session_counts = None
    if min_trials > 1:
        from django.db.models import Count
        session_counts = {
            (row['session_run_id'], row['target_id'], row['sub_item_key']): row['total']
            for row in TrialEvent.objects.filter(target_id__in=target_ids, session_run_id__in=session_ids)
            .values('session_run_id', 'target_id', 'sub_item_key').annotate(total=Count('id'))
        }
    raw = eligible_trials(raw, configurations, min_trials, session_counts)

    grouped: dict[tuple, dict] = defaultdict(lambda: {
        'total': 0, 'correct': 0, 'name': '', 'parent_target_id': None, 'session_ids': set(),
        'prompt_rank_sum': 0.0, 'prompt_rank_count': 0, 'durations': [], 'measurement': 'percent_correct',
        'rating_sum': 0.0, 'rating_count': 0, 'prompt_success_count': 0, 'prompt_scored_count': 0,
    })
    for event in raw:
        if group_by == 'hinted_prompt_level':
            series_id = event.get('hinted_prompt_level_label') or 'Hint not recorded'
            series_name = series_id
        elif group_by == 'prompt_level':
            series_id: int | str = event['prompt_level_label'] or 'Unscored'
            series_name = series_id
        elif group_by == 'user':
            series_id = event['session_run__staff_id'] or 0
            full_name = f"{event.get('session_run__staff__first_name') or ''} {event.get('session_run__staff__last_name') or ''}".strip()
            series_name = full_name or 'Unknown'
        elif group_by == 'module':
            meta = target_meta.get(event['target_id'], {})
            module_id = meta.get('module_id')
            series_id = f'module:{module_id}' if module_id else 'module:unassigned'
            series_name = mod_names.get(module_id) if module_id else 'Unassigned Module'
        elif group_by == 'submodule':
            meta = target_meta.get(event['target_id'], {})
            submodule_id = meta.get('submodule_id')
            series_id = f'submodule:{submodule_id}' if submodule_id else 'submodule:unassigned'
            series_name = sub_names.get(submodule_id) if submodule_id else 'Unassigned Submodule'
        else:
            child = child_series.get((event['target_id'], event.get('sub_item_key') or ''))
            frozen_target = frozen_targets.get(event['session_run_id'], {}).get(event['target_id'], {})
            frozen_child = next((item for item in frozen_target.get('sub_items', [])
                                 if item.get('key') == event.get('sub_item_key') and event.get('sub_item_key')), None)
            series_id = child['series_id'] if child else (
                f"target:{event['target_id']}:step:{event['sub_item_key']}" if frozen_child else event['target_id'])
            series_name = (f"{event['target_name']} > {frozen_child['label']}" if frozen_child
                           else child['name'] if child else event['target_name'])

        configuration = configurations[id(event)]
        measurement = configuration['measurement']

        bucket = event['session_run_id'] if x_axis == 'session' else event['recorded_at__date']
        if x_axis == 'trial':
            bucket = event['id']
        key = (bucket, series_id, measurement)
        rating, prompt_success = trial_outcomes(configuration, event)
        if rating is not None:
            grouped[key]['rating_sum'] += rating
            grouped[key]['rating_count'] += 1
        if prompt_success is not None:
            grouped[key]['prompt_scored_count'] += 1
            grouped[key]['prompt_success_count'] += int(prompt_success)
        grouped[key]['measurement'] = measurement
        if event['value_seconds'] is not None:
            grouped[key]['durations'].append(event['value_seconds'])
        grouped[key]['total'] += 1
        grouped[key]['name'] = series_name
        grouped[key]['parent_target_id'] = event['target_id']
        grouped[key]['session_ids'].add(event['session_run_id'])
        grouped[key]['date'] = min(grouped[key].get('date', event['recorded_at__date']), event['recorded_at__date'])
        grouped[key]['started_at'] = event.get('session_run__started_at')
        grouped[key]['trial_id'] = event.get('id')
        grouped[key]['trial_number'] = event.get('trial_number')
        grouped[key]['recorded_at'] = event.get('recorded_at')
        grouped[key]['response_score'] = event['response_score']
        grouped[key]['prompt_level_label'] = event.get('prompt_level_label')
        grouped[key]['hinted_prompt_level_label'] = event.get('hinted_prompt_level_label')
        max_score = configuration['success_score']
        is_correct = (
            event['response_score'] >= max_score if max_score is not None
            else event['response_score'] > 0
        )
        if is_correct:
            grouped[key]['correct'] += 1
        rank = configuration['prompt_ranks'].get(event.get('prompt_level_label'))
        if rank is not None:
            grouped[key]['prompt_rank_sum'] += rank
            grouped[key]['prompt_rank_count'] += 1

    result: list[TrialDataPoint] = []
    def sort_key(item):
        (_, series_id, _), data = item
        started = data.get('started_at')
        day = data.get('date')
        return (
            started.isoformat() if started else (day.isoformat() if day else ''),
            str(series_id),
        )

    session_order: dict[int, int] = {}
    if x_axis == 'session':
        first_by_session: dict[int, str] = {}
        for (bucket, _, _), data in grouped.items():
            if isinstance(bucket, int):
                started = data.get('started_at')
                day = data.get('date')
                first_by_session[bucket] = started.isoformat() if started else (day.isoformat() if day else '')
        ordered_session_ids = sorted(first_by_session, key=lambda sid: (first_by_session[sid], sid))
        session_order = {sid: idx + 1 for idx, sid in enumerate(ordered_session_ids)}

    for (bucket, sid, _), data in sorted(grouped.items(), key=sort_key):
        total = data['total']
        correct = data['correct']
        meta = target_meta.get(data['parent_target_id'], {})
        mid = meta.get('module_id') if group_by in {'target', 'module'} else None
        subid = meta.get('submodule_id') if group_by in {'target', 'submodule'} else None
        duration_seconds = sum(session_seconds.get(rid, 0.0) for rid in data['session_ids'])
        windows = []
        observation_windows = []
        for rid in data['session_ids']:
            session = sessions.get(rid)
            start = session.started_at if session else None
            end = (session.ended_at or session.submitted_at or session.reviewed_at) if session else None
            observation_windows.append(session_window_statistics(rid, start, end, data['date'], dj_timezone.get_current_timezone(), date_from, date_to))
            if x_axis == 'session':
                seconds = (end.timestamp() - start.timestamp()) if start and end and end > start else None
            else:
                seconds = session_seconds_on_day(start, end, data['date'], dj_timezone.get_current_timezone())
            windows.append(seconds)
        observation_seconds = sum(windows) if windows and all(w is not None for w in windows) else None
        session_id = next(iter(data['session_ids'])) if x_axis in {'session', 'trial'} else None
        point_date = data.get('date') or bucket
        result.append({
            'date': point_date,
            'observation_seconds': observation_seconds,
            'observation_windows': observation_windows,
            'hinted_prompt_level_label': data['hinted_prompt_level_label'] if x_axis == 'trial' else None,
            'response_score': data['response_score'] if x_axis == 'trial' else None,
            'prompt_level_label': data['prompt_level_label'] if x_axis == 'trial' else None,
            'trial_id': data['trial_id'] if x_axis == 'trial' else None,
            'trial_number': data['trial_number'] if x_axis == 'trial' else None,
            'recorded_at': data['recorded_at'] if x_axis == 'trial' else None,
            'rating_sum': data['rating_sum'], 'rating_count': data['rating_count'],
            'prompt_success_count': data['prompt_success_count'], 'prompt_scored_count': data['prompt_scored_count'],
            'measurement': data['measurement'],
            'duration_count': len(data['durations']),
            'total_duration_seconds': sum(data['durations']),
            'min_duration_seconds': min(data['durations']) if data['durations'] else None,
            'max_duration_seconds': max(data['durations']) if data['durations'] else None,
            'session_id': session_id,
            'session_label': f'Session {session_order[session_id]}' if session_id in session_order else (f'Session {session_id}' if session_id else None),
            'target_id': sid,
            'target_name': data['name'],
            'module_id': mid,
            'module_name': mod_names.get(mid) if mid else None,
            'submodule_id': subid,
            'submodule_name': sub_names.get(subid) if subid else None,
            'total_trials': total,
            'correct_count': correct,
            'pct_correct': round(correct / total * 100, 1) if total else 0.0,
            'duration_seconds': duration_seconds,
            'prompt_level_sum': round(data['prompt_rank_sum'], 2),
            'prompt_level_count': data['prompt_rank_count'],
        })
    return result


# ---------------------------------------------------------------------------
# Behavior data — powers frequency/duration graphs
# ---------------------------------------------------------------------------

def get_behavior_data_by_day(
    target_ids: list[int],
    date_from: date,
    date_to: date,
    x_axis: str = 'daily',
) -> list[BehaviorDataPoint]:
    """Returns daily behavior frequency and duration per target."""
    if not target_ids:
        return []

    raw = list(
        BehaviorEvent.objects.filter(observation_ended_at__isnull=True)
        .filter(
            target_id__in=target_ids,
            occurred_at__date__gte=date_from,
            occurred_at__date__lte=date_to,
        )
        .values(
            'occurred_at__date', 'occurred_at', 'target_id', 'target_name',
            'frequency_count', 'duration_seconds', 'session_run_id',
        )
    )

    sessions = {
        session.id: session
        for session in SessionRun.objects.filter(id__in={e['session_run_id'] for e in raw}).only(
            'id', 'started_at', 'ended_at', 'submitted_at', 'reviewed_at',
        )
    }

    target_meta: dict[int, dict] = {
        t.id: {'module_id': t.module_id, 'submodule_id': t.submodule_id, 'measurement': t.measurement or default_measurement(t.measurement_type)}
        for t in Target.objects.filter(id__in=target_ids).only(
            'id', 'module_id', 'submodule_id', 'measurement', 'measurement_type',
        )
    }
    mod_ids = {m['module_id'] for m in target_meta.values() if m['module_id']}
    sub_ids = {m['submodule_id'] for m in target_meta.values() if m['submodule_id']}
    mod_names = _module_name_map(mod_ids)
    sub_names = _submodule_name_map(sub_ids)

    grouped: dict[tuple, dict] = defaultdict(
        lambda: {'freq': 0, 'dur': 0, 'name': '', 'durations': [], 'session_ids': set()}
    )
    for event in raw:
        bucket = event['session_run_id'] if x_axis == 'session' else event['occurred_at__date']
        key = (bucket, event['target_id'])
        g = grouped[key]
        g['freq'] += event['frequency_count']
        g['dur'] += event['duration_seconds'] or 0
        g['name'] = event['target_name']
        g['date'] = min(g.get('date', event['occurred_at__date']), event['occurred_at__date'])
        if event['duration_seconds'] is not None:
            g['durations'].append(event['duration_seconds'])
        g['session_ids'].add(event['session_run_id'])

    result: list[BehaviorDataPoint] = []
    for (bucket, tid), data in sorted(grouped.items()):
        day = data['date']
        meta = target_meta.get(tid, {})
        mid = meta.get('module_id')
        sid = meta.get('submodule_id')
        measurement = meta.get('measurement') or ''

        windows = []
        observation_windows = []
        for session_id in data['session_ids']:
            session = sessions.get(session_id)
            observation_windows.append(session_window_statistics(
                session_id, session.started_at if session else None,
                (session.ended_at or session.submitted_at or session.reviewed_at) if session else None,
                day, dj_timezone.get_current_timezone(), date_from, date_to,
            ))
            windows.append(observation_windows[-1]['session'] if x_axis == 'session' else observation_windows[-1]['daily'])
        observation_seconds = sum(windows) if windows and all(w is not None for w in windows) else None
        if measurement in DURATION_MEASUREMENTS:
            value = aggregate_measurement(measurement, durations=data['durations']) if data['durations'] else None
        elif measurement in RATE_MEASUREMENTS:
            value = chart_rate(data['freq'], observation_seconds, measurement == 'rate_per_hour')
        elif measurement == 'percent_correct':
            # Occurrences have no correct/incorrect response denominator.
            value = None
        else:
            value = float(data['freq'])

        durations = data['durations']
        result.append({
            'date': day,
            'session_id': bucket if x_axis == 'session' else None,
            'session_label': f'Session {bucket}' if x_axis == 'session' else None,
            'target_id': tid,
            'target_name': data['name'],
            'module_id': mid,
            'module_name': mod_names.get(mid) if mid else None,
            'submodule_id': sid,
            'submodule_name': sub_names.get(sid) if sid else None,
            'frequency': data['freq'],
            'total_duration_seconds': data['dur'],
            'min_duration_seconds': round(min(durations), 2) if durations else 0.0,
            'max_duration_seconds': round(max(durations), 2) if durations else 0.0,
            'avg_duration_seconds': round(sum(durations) / len(durations), 2) if durations else 0.0,
            'measurement': measurement,
            'duration_count': len(durations),
            'observation_seconds': observation_seconds,
            'observation_windows': observation_windows,
            'measurement_value': round(value, 6) if value is not None else None,
            'measurement_label': MEASUREMENT_LABELS.get(measurement, 'Frequency'),
            'measurement_unit': MEASUREMENT_UNIT.get(measurement, 'count'),
        })
    # Explicit rate periods use their own denominator, including observed
    # zero-occurrence days. Legacy snapshots keep their original session basis.
    rate_ids = [tid for tid, meta in target_meta.items() if meta['measurement'] in RATE_MEASUREMENTS]
    if rate_ids:
        explicit = _target_rate_data(rate_ids, target_meta, date_from, date_to, mod_names, sub_names, x_axis=x_axis)
        replaced = {(point.get('session_id') if x_axis == 'session' else point['date'], point['target_id']) for point in explicit}
        result = [point for point in result if (point.get('session_id') if x_axis == 'session' else point['date'], point['target_id']) not in replaced]
        result.extend(explicit)
    return sorted(result, key=lambda point: (point.get('session_id') if x_axis == 'session' else point['date'], point['target_id']))


def _target_rate_data(target_ids, metadata, date_from, date_to, mod_names, sub_names, x_axis='daily'):
    from apps.programs.measurements import rate_statistics, uses_target_windows

    zone = dj_timezone.get_current_timezone()
    lower = datetime.combine(date_from, time.min, tzinfo=zone)
    upper = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=zone)
    # Include periods crossing the selected date range and all occurrences in
    # their sessions, then clip numerators and coverage to each chart bucket.
    from django.db.models import Q
    rows = list(BehaviorEvent.objects.filter(target_id__in=target_ids).filter(
        Q(occurred_at__gte=lower, occurred_at__lt=upper)
        | Q(observation_ended_at__gt=lower, occurred_at__lt=upper),
    ).values('target_id', 'target_name', 'session_run_id', 'occurred_at',
             'observation_ended_at', 'frequency_count'))
    sessions = {session.id: session for session in SessionRun.objects.filter(
        id__in={row['session_run_id'] for row in rows},
    ).only('id', 'program_snapshot', 'started_at', 'ended_at', 'submitted_at', 'reviewed_at')}
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row['target_id'], row['session_run_id'])].append(row)
    daily = {}
    for (tid, session_id), events in grouped.items():
        session = sessions.get(session_id)
        if not session:
            continue
        explicit = uses_target_windows(session.program_snapshot, tid) or any(e['observation_ended_at'] for e in events)
        legacy = None if explicit else (session.started_at, session.ended_at or session.submitted_at or session.reviewed_at)
        day = date_from
        while day <= date_to:
            start = datetime.combine(day, time.min, tzinfo=zone)
            end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
            count, seconds = rate_statistics(events, lower=start, upper=end, legacy_window=legacy)
            # Unknown coverage remains visible for occurrence days, never zero.
            has_events = any(e['observation_ended_at'] is None and start <= e['occurred_at'] < end for e in events)
            if seconds is not None or has_events:
                key = (session_id if x_axis == 'session' else day, tid)
                entry = daily.setdefault(key, {'count': 0, 'seconds': 0, 'unknown': False, 'windows': [], 'name': events[0]['target_name']})
                entry['date'] = min(entry.get('date', day), day)
                entry['count'] += count
                entry['seconds'] += seconds or 0
                entry['unknown'] |= seconds is None
                week = day - timedelta(days=day.weekday())
                month = day.replace(day=1)
                next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
                def bucket(first, after):
                    return rate_statistics(events,
                        lower=max(lower, datetime.combine(first, time.min, tzinfo=zone)),
                        upper=min(upper, datetime.combine(after, time.min, tzinfo=zone)), legacy_window=legacy)[1]
                entry['windows'].append({'session_id': session_id, 'daily': seconds,
                    'weekly': bucket(week, week + timedelta(days=7)),
                    'monthly': bucket(month, next_month), 'session': bucket(date_from, date_to + timedelta(days=1))})
            day += timedelta(days=1)
    result = []
    for (bucket, tid), data in daily.items():
        day = data['date']
        meta = metadata[tid]
        measurement = meta['measurement']
        seconds = None if data['unknown'] else data['seconds']
        result.append({'date': day, 'session_id': bucket if x_axis == 'session' else None,
            'session_label': f'Session {bucket}' if x_axis == 'session' else None, 'target_id': tid, 'target_name': data['name'],
            'module_id': meta['module_id'], 'module_name': mod_names.get(meta['module_id']),
            'submodule_id': meta['submodule_id'], 'submodule_name': sub_names.get(meta['submodule_id']),
            'frequency': data['count'], 'total_duration_seconds': 0, 'duration_count': 0,
            'min_duration_seconds': 0, 'max_duration_seconds': 0, 'avg_duration_seconds': 0,
            'measurement': measurement, 'measurement_value': chart_rate(data['count'], seconds, measurement == 'rate_per_hour'),
            'observation_seconds': seconds, 'observation_windows': data['windows'],
            'measurement_label': MEASUREMENT_LABELS.get(measurement, ''), 'measurement_unit': MEASUREMENT_UNIT.get(measurement, '')})
    return result


# ---------------------------------------------------------------------------
# ABC data — powers antecedent/behavior/consequence analysis graphs
# ---------------------------------------------------------------------------

_ABC_GROUP_FIELD = {
    'antecedent': 'antecedent',
    'behavior': 'behavior_description',
    'consequence': 'consequence',
    'setting': 'setting',
}


def get_abc_data_by_day(
    external_client_id: int,
    date_from: date,
    date_to: date,
    *,
    group_by: str = 'behavior',
    antecedent: str | None = None,
    behavior: str | None = None,
    consequence: str | None = None,
    setting: str | None = None,
) -> list[ABCDataPoint]:
    """Returns daily ABC event counts grouped by one ABC dimension."""
    from apps.clients.id_aliases import client_identifier_aliases

    field = _ABC_GROUP_FIELD.get(group_by, 'behavior_description')
    qs = ABCEvent.objects.filter(
        external_client_id__in=client_identifier_aliases(external_client_id),
        occurred_at__date__gte=date_from,
        occurred_at__date__lte=date_to,
    )
    if antecedent:
        qs = qs.filter(antecedent__icontains=antecedent)
    if behavior:
        qs = qs.filter(behavior_description__icontains=behavior)
    if consequence:
        qs = qs.filter(consequence__icontains=consequence)
    if setting:
        qs = qs.filter(setting__icontains=setting)

    raw = list(qs.values('occurred_at__date', field, 'duration_seconds'))
    grouped: dict[tuple, dict] = defaultdict(lambda: {'count': 0, 'duration': 0, 'name': ''})
    for event in raw:
        value = (event.get(field) or '').strip() or 'Unspecified'
        key = (event['occurred_at__date'], value)
        grouped[key]['count'] += 1
        grouped[key]['duration'] += event.get('duration_seconds') or 0
        grouped[key]['name'] = value

    result: list[ABCDataPoint] = []
    for (day, value), data in sorted(grouped.items()):
        result.append({
            'date': day,
            'series_id': f'{group_by}:{value}',
            'series_name': data['name'],
            'count': data['count'],
            'total_duration_seconds': data['duration'],
        })
    return result


# ---------------------------------------------------------------------------
# Assessment data — powers assessment score graphs
# ---------------------------------------------------------------------------

_ASSESSMENT_GROUP_FIELD = {
    'assessment': 'assessment_name',
    'domain': 'domain',
    'metric': 'metric',
}


def get_assessment_data(
    external_client_id: int,
    date_from: date,
    date_to: date,
    *,
    group_by: str = 'domain',
    assessment_name: str | None = None,
    domain: str | None = None,
    metric: str | None = None,
) -> list[AssessmentDataPoint]:
    """Returns assessment score records grouped by assessment, domain, or metric."""
    from apps.clients.id_aliases import client_identifier_aliases

    field = _ASSESSMENT_GROUP_FIELD.get(group_by, 'domain')
    qs = AssessmentRecord.objects.filter(
        external_client_id__in=client_identifier_aliases(external_client_id),
        assessed_on__gte=date_from,
        assessed_on__lte=date_to,
    )
    if assessment_name:
        qs = qs.filter(assessment_name__icontains=assessment_name)
    if domain:
        qs = qs.filter(domain__icontains=domain)
    if metric:
        qs = qs.filter(metric__icontains=metric)

    result: list[AssessmentDataPoint] = []
    for row in qs.values('assessed_on', field, 'score', 'max_score').order_by('assessed_on', field):
        value = (row.get(field) or '').strip() or 'Unspecified'
        max_score = row.get('max_score')
        score = float(row['score'])
        pct_score = round(score / max_score * 100, 1) if max_score else None
        result.append({
            'date': row['assessed_on'],
            'series_id': f'{group_by}:{value}',
            'series_name': value,
            'score': score,
            'max_score': max_score,
            'pct_score': pct_score,
        })
    return result


# ---------------------------------------------------------------------------
# Mastery-criteria threshold — powers the optional horizontal reference line
# ("Mastery Criteria") on the program graph
# ---------------------------------------------------------------------------

def _mastered_threshold_pct(phases: list) -> int | None:
    """The % correct a target must sustain to transition into 'mastered',
    pulled from a WorkflowTemplate.phases list. Prefers the criterion on the
    phase whose `on_success` is 'mastered'; otherwise falls back to the
    strictest `threshold_pct` defined anywhere in the workflow.
    """
    explicit: int | None = None
    fallback: int | None = None
    for phase in phases:
        if not isinstance(phase, dict):
            continue
        raw = (phase.get('criteria') or {}).get('threshold_pct')
        try:
            pct = int(raw)
        except (TypeError, ValueError):
            continue
        fallback = pct if fallback is None else max(fallback, pct)
        if phase.get('on_success') == 'mastered':
            explicit = pct
    return explicit if explicit is not None else fallback


def _trial_metric_for_objective(objective_key: str, measurement: str) -> str | None:
    key = (objective_key or objective_key_for_measurement(measurement) or '').lower()
    for prefix in ('increase_', 'reduce_'):
        if key.startswith(prefix):
            key = key[len(prefix):]
    if key in ('frequency',):
        return 'count'
    if key in ('rate_per_minute', 'rate_per_hour'):
        return key
    if key in ('', 'percent_correct'):
        return 'pct_correct'
    return None


def _mastered_threshold_for_target(phases: list, measurement: str) -> tuple[float, str] | None:
    explicit: tuple[float, str] | None = None
    fallback: tuple[float, str] | None = None
    for phase in phases:
        if not isinstance(phase, dict):
            continue
        criteria = phase.get('criteria') or {}
        raw = criteria.get('threshold_pct')
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        metric = _trial_metric_for_objective(criteria.get('objective_key') or phase.get('objective_key') or '', measurement)
        if metric is None:
            continue
        candidate = (value, metric)
        if fallback is None or value > fallback[0]:
            fallback = candidate
        if phase.get('on_success') == 'mastered':
            explicit = candidate
    return explicit or fallback


def _duration_threshold_for_target(phases: list) -> tuple[float, str] | None:
    """Same phase-picking rule as `_mastered_threshold_for_target` (prefer the
    phase whose `on_success == 'mastered'`, else the one with the largest
    threshold) but returns the raw (threshold_seconds, direction) pair
    without routing through `_trial_metric_for_objective` — that helper only
    recognizes pct_correct/count/rate metrics, so duration targets always
    fell through as unsupported. Used to color the "All Trials" duration
    table by whether each occurrence met the target's goal."""
    explicit: tuple[float, str] | None = None
    fallback: tuple[float, str] | None = None
    for phase in phases:
        if not isinstance(phase, dict):
            continue
        criteria = phase.get('criteria') or {}
        raw = criteria.get('threshold_pct')
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        direction = str(criteria.get('threshold_direction') or 'min').lower()
        candidate = (value, direction)
        if fallback is None or value > fallback[0]:
            fallback = candidate
        if phase.get('on_success') == 'mastered':
            explicit = candidate
    return explicit or fallback


def get_program_mastery_criteria_detail(program_id: int) -> tuple[float | None, str | None, bool]:
    thresholds: list[tuple[float, str]] = []
    for phases, measurement in (
        Target.objects
        .filter(program_id=program_id, workflow_template__isnull=False)
        .values_list('workflow_template__phases', 'measurement')
    ):
        if not isinstance(phases, list):
            continue
        result = _mastered_threshold_for_target(phases, measurement)
        if result is not None:
            thresholds.append(result)

    if not thresholds:
        return None, None, False
    counts = Counter(thresholds)
    (value, metric), _count = counts.most_common(1)[0]
    return value, metric, len(counts) > 1


def get_program_mastery_criteria(program_id: int) -> tuple[int | None, bool]:
    """Returns (pct, varies) for a program's targets:
    - pct: the most common per-target mastery threshold (% correct), or None
      when no target carries a WorkflowTemplate with a threshold.
    - varies: True when the program's targets disagree on the threshold, so
      the graph can label the line as an approximation.
    """
    value, metric, varies = get_program_mastery_criteria_detail(program_id)
    if value is None or metric != 'pct_correct':
        return None, False
    return int(value), varies


# ---------------------------------------------------------------------------
# Program summary — powers the target card grid on the program detail page
# ---------------------------------------------------------------------------

def _behavior_activity_by_target(target_ids: list[int], date_from: date, date_to: date) -> dict[int, dict]:
    """Timed / counted behavior events per target: how many, in which sessions, on which dates.

    Duration, frequency and rate targets record behavior events instead of scored trials, so
    summaries use this for targets that have no trials in the period."""
    stats: dict[int, dict] = defaultdict(lambda: {'events': 0, 'sessions': set(), 'dates': []})
    for row in (
        BehaviorEvent.objects.filter(observation_ended_at__isnull=True)
        .filter(target_id__in=target_ids, occurred_at__date__gte=date_from, occurred_at__date__lte=date_to)
        .values('target_id', 'session_run_id', 'occurred_at__date')
    ):
        entry = stats[row['target_id']]
        entry['events'] += 1
        if row['session_run_id'] is not None:
            entry['sessions'].add(row['session_run_id'])
        entry['dates'].append(row['occurred_at__date'])
    return stats


def get_program_summary(program_id: int, date_from: date, date_to: date) -> list[TargetSummary]:
    """
    Returns one summary record per target: status, total trials, avg accuracy, trend.
    Powers the program overview dashboard — one request for all the target cards.
    """
    targets = list(
        Target.objects
        .filter(program_id=program_id)
        .select_related('prompting_template', 'module', 'submodule')
    )
    if not targets:
        return []

    target_ids = [t.id for t in targets]
    max_scores = _max_scores_for_targets(target_ids)

    raw = list(
        TrialEvent.objects
        .filter(
            target_id__in=target_ids,
            recorded_at__date__gte=date_from,
            recorded_at__date__lte=date_to,
        )
        .values('recorded_at__date', 'target_id', 'response_score', 'session_run_id', 'sub_item_key')
    )

    behavior_stats = _behavior_activity_by_target(target_ids, date_from, date_to)

    # Per-target aggregation
    child_series = _sub_item_series(target_ids)
    per_target: dict[int, dict] = defaultdict(lambda: {
        'totals': 0, 'correct': 0, 'sessions': set(), 'dates': [], 'daily_pct': defaultdict(dict),
    })
    for event in raw:
        child = child_series.get((event['target_id'], event.get('sub_item_key') or ''))
        tid = child['series_id'] if child else event['target_id']
        per_target[tid]['totals'] += 1
        per_target[tid]['sessions'].add(event['session_run_id'])
        per_target[tid]['parent_target_id'] = event['target_id']
        if child:
            per_target[tid]['name'] = child['name']
            per_target[tid]['status'] = child['status']
        max_score = max_scores.get(event['target_id'])
        is_correct = (
            event['response_score'] >= max_score if max_score is not None
            else event['response_score'] > 0
        )
        if is_correct:
            per_target[tid]['correct'] += 1
        per_target[tid]['dates'].append(event['recorded_at__date'])
        day_key = event['recorded_at__date']
        per_target[tid]['daily_pct'].setdefault(day_key, {'total': 0, 'correct': 0})
        per_target[tid]['daily_pct'][day_key]['total'] += 1
        if is_correct:
            per_target[tid]['daily_pct'][day_key]['correct'] += 1

    result: list[TargetSummary] = []
    for target in targets:
        tid = target.id
        if any(child['target'].id == target.id for child in child_series.values()):
            continue
        data = per_target.get(tid)
        if not data or data['totals'] == 0:
            activity = behavior_stats.get(tid)
            result.append({
                'target_id': tid,
                'target_name': target.name,
                'status': target.status,
                'phase': getattr(target, 'phase', None),
                'module_id': target.module_id,
                'module_name': target.module.name if target.module_id else None,
                'submodule_id': target.submodule_id,
                'submodule_name': target.submodule.name if target.submodule_id else None,
                'total_trials': activity['events'] if activity else 0,
                'total_sessions': len(activity['sessions']) if activity else 0,
                'avg_pct_correct': 0.0,
                'last_session_date': max(activity['dates']) if activity and activity['dates'] else None,
                'trend': 'insufficient_data',
            })
            continue

        total = data['totals']
        correct = data['correct']
        avg = round(correct / total * 100, 1) if total else 0.0

        daily_pcts = [
            round(v['correct'] / v['total'] * 100, 1)
            for v in data['daily_pct'].values()
            if v['total'] > 0
        ]
        trend = _compute_trend(sorted(daily_pcts))

        result.append({
            'target_id': tid,
            'target_name': target.name,
            'status': target.status,
            'phase': getattr(target, 'phase', None),
            'module_id': target.module_id,
            'module_name': target.module.name if target.module_id else None,
            'submodule_id': target.submodule_id,
            'submodule_name': target.submodule.name if target.submodule_id else None,
            'total_trials': total,
            'total_sessions': len(data['sessions']),
            'avg_pct_correct': avg,
            'last_session_date': max(data['dates']) if data['dates'] else None,
            'trend': trend,
        })

    for child in child_series.values():
        tid = child['series_id']
        target = child['target']
        data = per_target.get(tid)
        if not data or data['totals'] == 0:
            result.append({
                'target_id': tid,
                'target_name': child['name'],
                'status': child['status'],
                'phase': None,
                'module_id': target.module_id,
                'module_name': target.module.name if target.module_id else None,
                'submodule_id': target.submodule_id,
                'submodule_name': target.submodule.name if target.submodule_id else None,
                'total_trials': 0,
                'total_sessions': 0,
                'avg_pct_correct': 0.0,
                'last_session_date': None,
                'trend': 'insufficient_data',
            })
            continue
        total = data['totals']
        correct = data['correct']
        daily_pcts = [
            round(v['correct'] / v['total'] * 100, 1)
            for v in data['daily_pct'].values()
            if v['total'] > 0
        ]
        result.append({
            'target_id': tid,
            'target_name': child['name'],
            'status': child['status'],
            'phase': None,
            'module_id': target.module_id,
            'module_name': target.module.name if target.module_id else None,
            'submodule_id': target.submodule_id,
            'submodule_name': target.submodule.name if target.submodule_id else None,
            'total_trials': total,
            'total_sessions': len(data['sessions']),
            'avg_pct_correct': round(correct / total * 100, 1) if total else 0.0,
            'last_session_date': max(data['dates']) if data['dates'] else None,
            'trend': _compute_trend(sorted(daily_pcts)),
        })

    return result


# ---------------------------------------------------------------------------
# Module summary — per-module analytics (subset of program summary)
# ---------------------------------------------------------------------------

def get_module_summary(module_id: int, date_from: date, date_to: date) -> list[TargetSummary]:
    """Same as get_program_summary but scoped to a single module."""
    targets = list(
        Target.objects
        .filter(module_id=module_id)
        .select_related('prompting_template', 'module', 'submodule')
    )
    if not targets:
        return []

    target_ids = [t.id for t in targets]
    max_scores = _max_scores_for_targets(target_ids)

    raw = list(
        TrialEvent.objects
        .filter(
            target_id__in=target_ids,
            recorded_at__date__gte=date_from,
            recorded_at__date__lte=date_to,
        )
        .values('recorded_at__date', 'target_id', 'response_score', 'session_run_id')
    )

    per_target: dict[int, dict] = defaultdict(lambda: {
        'totals': 0, 'correct': 0, 'sessions': set(), 'dates': [], 'daily_pct': defaultdict(dict),
    })
    for event in raw:
        tid = event['target_id']
        per_target[tid]['totals'] += 1
        per_target[tid]['sessions'].add(event['session_run_id'])
        max_score = max_scores.get(tid)
        is_correct = (
            event['response_score'] >= max_score if max_score is not None
            else event['response_score'] > 0
        )
        if is_correct:
            per_target[tid]['correct'] += 1
        per_target[tid]['dates'].append(event['recorded_at__date'])
        day_key = event['recorded_at__date']
        per_target[tid]['daily_pct'].setdefault(day_key, {'total': 0, 'correct': 0})
        per_target[tid]['daily_pct'][day_key]['total'] += 1
        if is_correct:
            per_target[tid]['daily_pct'][day_key]['correct'] += 1

    result: list[TargetSummary] = []
    for target in targets:
        tid = target.id
        data = per_target.get(tid)
        if not data or data['totals'] == 0:
            result.append({
                'target_id': tid,
                'target_name': target.name,
                'status': target.status,
                'phase': getattr(target, 'phase', None),
                'module_id': target.module_id,
                'module_name': target.module.name if target.module_id else None,
                'submodule_id': target.submodule_id,
                'submodule_name': target.submodule.name if target.submodule_id else None,
                'total_trials': 0,
                'total_sessions': 0,
                'avg_pct_correct': 0.0,
                'last_session_date': None,
                'trend': 'insufficient_data',
            })
            continue
        total = data['totals']
        correct = data['correct']
        avg = round(correct / total * 100, 1) if total else 0.0
        daily_pcts = [
            round(v['correct'] / v['total'] * 100, 1)
            for v in data['daily_pct'].values() if v['total'] > 0
        ]
        result.append({
            'target_id': tid,
            'target_name': target.name,
            'status': target.status,
            'phase': getattr(target, 'phase', None),
            'module_id': target.module_id,
            'module_name': target.module.name if target.module_id else None,
            'submodule_id': target.submodule_id,
            'submodule_name': target.submodule.name if target.submodule_id else None,
            'total_trials': total,
            'total_sessions': len(data['sessions']),
            'avg_pct_correct': avg,
            'last_session_date': max(data['dates']) if data['dates'] else None,
            'trend': _compute_trend(sorted(daily_pcts)),
        })
    return result


# ---------------------------------------------------------------------------
# Client progress report — all programs + targets in one round-trip
# ---------------------------------------------------------------------------

def get_client_progress_report(
    client_id: int,
    date_from: date,
    date_to: date,
) -> ClientProgressReport:
    """
    Aggregates the full client progress report in 4 DB queries:
    1. Programs + targets for this client
    2. Session counts
    3. All trial events in the date range
    4. Target status change history (mastery events)

    client_id may be either the local DCM Client.id (the staff-facing report
    page's convention) or the TPMS patient id (the caregiver portal's — see
    apps.caregiver_portal.api._scope). Program.external_client_id is always
    the local id, while SessionRun.external_client_id is normalized to the
    TPMS id (see apps.sessions.api._canonical_external_client_id), so both
    forms need resolving here regardless of which one the caller passed in.
    """
    from apps.clients.models import Client
    from apps.clients.id_aliases import client_identifier_aliases
    client = Client.objects.filter(id=client_id).first() or Client.objects.filter(external_id=str(client_id)).first()
    dcm_client_id = client.id if client else client_id
    external_client_id = (
        int(client.external_id) if client and client.external_id and client.external_id.isdigit()
        else dcm_client_id
    )

    # ── 1. Programs and targets ──────────────────────────────────────────────
    programs = list(
        Program.objects
        .filter(external_client_id__in=client_identifier_aliases(dcm_client_id))
        .prefetch_related('targets__prompting_template', 'targets__module', 'targets__submodule')
        .order_by('display_order', 'name')
    )

    all_targets: list[Target] = []
    for program in programs:
        all_targets.extend(program.targets.all())

    target_ids = [t.id for t in all_targets]
    max_scores = _max_scores_for_targets(target_ids)

    # ── 2. Session counts ────────────────────────────────────────────────────
    sessions_qs = SessionRun.objects.filter(
        external_client_id__in=client_identifier_aliases(dcm_client_id),
        started_at__date__gte=date_from,
        started_at__date__lte=date_to,
    ).values('status')

    total_sessions = 0
    approved_sessions = 0
    submitted_sessions = 0
    for row in sessions_qs:
        total_sessions += 1
        if row['status'] == 'approved':
            approved_sessions += 1
        elif row['status'] == 'submitted':
            submitted_sessions += 1

    # ── 3. Trial events ──────────────────────────────────────────────────────
    raw_trials = list(
        TrialEvent.objects
        .filter(
            target_id__in=target_ids,
            recorded_at__date__gte=date_from,
            recorded_at__date__lte=date_to,
        )
        .values('target_id', 'target_name', 'response_score',
                'recorded_at__date', 'session_run_id')
    )

    # Aggregate per target
    per_target: dict[int, dict] = defaultdict(lambda: {
        'totals': 0, 'correct': 0,
        'sessions': set(), 'dates': [],
        'daily_pct': defaultdict(lambda: {'total': 0, 'correct': 0}),
    })
    for event in raw_trials:
        tid = event['target_id']
        per_target[tid]['totals'] += 1
        per_target[tid]['sessions'].add(event['session_run_id'])
        per_target[tid]['dates'].append(event['recorded_at__date'])
        max_score = max_scores.get(tid)
        is_correct = (
            event['response_score'] >= max_score if max_score is not None
            else event['response_score'] > 0
        )
        if is_correct:
            per_target[tid]['correct'] += 1
        day = event['recorded_at__date']
        per_target[tid]['daily_pct'][day]['total'] += 1
        if is_correct:
            per_target[tid]['daily_pct'][day]['correct'] += 1

    behavior_stats = _behavior_activity_by_target(target_ids, date_from, date_to)

    # ── 4. Build per-program report ──────────────────────────────────────────
    mastered_targets = 0
    total_targets = len(all_targets)
    program_reports: list[ProgramReport] = []

    # Group targets by program
    targets_by_program: dict[int, list[Target]] = defaultdict(list)
    for t in all_targets:
        targets_by_program[t.program_id].append(t)

    for program in programs:
        target_summaries: list[TargetSummary] = []

        for target in targets_by_program.get(program.id, []):
            tid = target.id
            if target.status == 'mastered':
                mastered_targets += 1

            data = per_target.get(tid)
            if not data or data['totals'] == 0:
                activity = behavior_stats.get(tid)
                target_summaries.append({
                    'target_id': tid,
                    'target_name': target.name,
                    'status': target.status,
                    'phase': getattr(target, 'phase', None),
                    'module_id': target.module_id,
                    'module_name': target.module.name if target.module_id else None,
                    'submodule_id': target.submodule_id,
                    'submodule_name': target.submodule.name if target.submodule_id else None,
                    'total_trials': activity['events'] if activity else 0,
                    'total_sessions': len(activity['sessions']) if activity else 0,
                    'avg_pct_correct': 0.0,
                    'last_session_date': max(activity['dates']) if activity and activity['dates'] else None,
                    'trend': 'insufficient_data',
                })
                continue

            total = data['totals']
            correct = data['correct']
            avg = round(correct / total * 100, 1) if total else 0.0
            daily_pcts = [
                round(v['correct'] / v['total'] * 100, 1)
                for v in data['daily_pct'].values()
                if v['total'] > 0
            ]
            target_summaries.append({
                'target_id': tid,
                'target_name': target.name,
                'status': target.status,
                'phase': getattr(target, 'phase', None),
                'module_id': target.module_id,
                'module_name': target.module.name if target.module_id else None,
                'submodule_id': target.submodule_id,
                'submodule_name': target.submodule.name if target.submodule_id else None,
                'total_trials': total,
                'total_sessions': len(data['sessions']),
                'avg_pct_correct': avg,
                'last_session_date': max(data['dates']) if data['dates'] else None,
                'trend': _compute_trend(sorted(daily_pcts)),
            })

        program_reports.append({
            'program_id': program.id,
            'program_name': program.name,
            'category': program.category,
            'treatment_area': program.treatment_area,
            'status': program.status,
            'targets': target_summaries,
        })

    active_programs = sum(1 for p in programs if p.status == 'active')

    return {
        'client_id': client_id,
        'date_from': date_from,
        'date_to': date_to,
        'total_sessions': total_sessions,
        'approved_sessions': approved_sessions,
        'submitted_sessions': submitted_sessions,
        'total_programs': len(programs),
        'active_programs': active_programs,
        'mastered_targets': mastered_targets,
        'total_targets': total_targets,
        'programs': program_reports,
    }


# ---------------------------------------------------------------------------
# Client progress overview — cumulative mastery timeline + per-program rollup,
# consolidated across every program for one client (powers the Progress screen)
# ---------------------------------------------------------------------------

def get_client_progress_overview(client_id: int) -> ClientProgressOverview:
    """
    Two things, computed across ALL of a client's programs at once:
    1. mastery_events — every target's transition into 'mastered', with its
       program/treatment-area/tags/status attached, so the frontend can
       bucket (day/week/month), filter (by tag/status), and toggle
       cumulative vs. per-period entirely client-side without another round
       trip — same source data powers both the "Accumulated" chart and the
       "Recently Mastered" list.
    2. programs — per-program rollup: current target counts by status, plus
       avg trials/sessions to mastery (lifetime — mastery is a point-in-time
       fact, not a report-window metric).

    Mirrors get_client_progress_report's client_id resolution (accepts either
    the local Client.id or the TPMS external id).
    """
    from apps.clients.models import Client
    from apps.clients.id_aliases import client_identifier_aliases
    from apps.programs.models import TargetStatusChange

    client = Client.objects.filter(id=client_id).first() or Client.objects.filter(external_id=str(client_id)).first()
    dcm_client_id = client.id if client else client_id

    programs = list(
        Program.objects
        .filter(external_client_id__in=client_identifier_aliases(dcm_client_id))
        .prefetch_related('targets')
        .order_by('display_order', 'name')
    )

    all_targets: list[Target] = []
    for program in programs:
        all_targets.extend(program.targets.all())
    target_ids = [t.id for t in all_targets]

    targets_by_program: dict[int, list[Target]] = defaultdict(list)
    for t in all_targets:
        targets_by_program[t.program_id].append(t)

    mastery_ts: dict[int, 'date'] = {}
    for change in (
        TargetStatusChange.objects
        .filter(target_id__in=target_ids, to_status='mastered')
        .order_by('target_id', 'created_at')
        .values('target_id', 'created_at')
    ):
        mastery_ts.setdefault(change['target_id'], change['created_at'])

    # Trials/sessions up to each target's mastery timestamp, in one query.
    trials_by_target: dict[int, list[dict]] = defaultdict(list)
    for row in (
        TrialEvent.objects
        .filter(target_id__in=mastery_ts.keys())
        .values('target_id', 'recorded_at', 'session_run_id')
    ):
        trials_by_target[row['target_id']].append(row)

    trials_to_mastery: dict[int, int] = {}
    sessions_to_mastery: dict[int, int] = {}
    for tid, mastered_at in mastery_ts.items():
        rows = [r for r in trials_by_target.get(tid, []) if r['recorded_at'] <= mastered_at]
        trials_to_mastery[tid] = len(rows)
        sessions_to_mastery[tid] = len({r['session_run_id'] for r in rows})

    # ── Mastery events (raw — frontend buckets/filters/cumulates) ───────────
    targets_by_id = {t.id: t for t in all_targets}
    programs_by_id = {p.id: p for p in programs}
    mastery_events: list[MasteryEvent] = []
    for tid, mastered_at in mastery_ts.items():
        target = targets_by_id[tid]
        program = programs_by_id[target.program_id]
        mastery_events.append({
            'target_id': tid,
            'target_name': target.name,
            'program_id': program.id,
            'program_name': program.name,
            'treatment_area': program.treatment_area,
            'program_status': program.phase,
            'program_tags': program.tags or [],
            'mastered_at': mastered_at,
        })
    mastery_events.sort(key=lambda e: e['mastered_at'])

    # ── Per-program rollup ─────────────────────────────────────────────────
    program_stats: list[ProgramProgressStats] = []
    for program in programs:
        targets = targets_by_program.get(program.id, [])
        status_counts: dict[str, int] = defaultdict(int)
        for t in targets:
            status_counts[t.status] += 1

        mastered_ids = [t.id for t in targets if t.id in trials_to_mastery]
        avg_trials = (
            round(sum(trials_to_mastery[tid] for tid in mastered_ids) / len(mastered_ids), 1)
            if mastered_ids else None
        )
        avg_sessions = (
            round(sum(sessions_to_mastery[tid] for tid in mastered_ids) / len(mastered_ids), 1)
            if mastered_ids else None
        )

        program_stats.append({
            'program_id': program.id,
            'program_name': program.name,
            'treatment_area': program.treatment_area,
            'status': program.phase,
            'tags': program.tags or [],
            'status_counts': dict(status_counts),
            'avg_trials_to_mastery': avg_trials,
            'avg_sessions_to_mastery': avg_sessions,
        })

    return {
        'client_id': client_id,
        'mastery_events': mastery_events,
        'programs': program_stats,
    }


def compute_program_baseline(program_id: int, sessions: int = 3) -> list[dict]:
    """Per-target baseline from the first `sessions` sessions that collected
    trial data — % of trials scored as a success, using the same rule the graphs
    use. Targets with no trial data are omitted."""
    targets = list(Target.objects.filter(program_id=program_id).order_by('display_order', 'id'))
    max_scores = _max_scores_for_targets([t.id for t in targets])
    results: list[dict] = []
    for target in targets:
        events = list(
            TrialEvent.objects.filter(target_id=target.id)
            .order_by('session_run__started_at', 'recorded_at')
            .values('session_run_id', 'response_score', 'recorded_at')
        )
        if not events:
            continue
        first_sessions: list[int] = []
        for event in events:
            if event['session_run_id'] not in first_sessions:
                first_sessions.append(event['session_run_id'])
        first_sessions = first_sessions[:sessions]
        used = [e for e in events if e['session_run_id'] in first_sessions]
        max_score = max_scores.get(target.id)
        correct = sum(
            1 for e in used
            if (e['response_score'] >= max_score if max_score is not None else e['response_score'] > 0)
        )
        results.append({
            'target_id': target.id,
            'target_name': target.name,
            'sessions_used': len(first_sessions),
            'total_trials': len(used),
            'correct_trials': correct,
            'percent_correct': round(100 * correct / len(used), 1),
            'first_date': dj_timezone.localtime(min(e['recorded_at'] for e in used)).date(),
            'last_date': dj_timezone.localtime(max(e['recorded_at'] for e in used)).date(),
        })
    return results


def get_duration_occurrences(target_ids: list[int], date_from: date, date_to: date) -> list[dict]:
    """Every individual timed occurrence (one BehaviorEvent with a duration),
    numbered 1..N within its session and target. Powers the "All Trials"
    duration view, which shows each occurrence rather than a daily summary."""
    if not target_ids:
        return []

    thresholds: dict[int, tuple[float, str] | None] = {}
    for target_id, phases in (
        Target.objects.filter(id__in=target_ids, workflow_template__isnull=False)
        .values_list('id', 'workflow_template__phases')
    ):
        thresholds[target_id] = _duration_threshold_for_target(phases) if isinstance(phases, list) else None

    events = (
        BehaviorEvent.objects.filter(observation_ended_at__isnull=True)
        .filter(
            target_id__in=target_ids,
            duration_seconds__isnull=False,
            session_run__isnull=False,
            occurred_at__date__gte=date_from,
            occurred_at__date__lte=date_to,
        )
        .order_by('session_run__started_at', 'session_run_id', 'target_id', 'occurred_at', 'id')
        .values(
            'session_run_id', 'session_run__started_at', 'session_run__session_name',
            'target_id', 'target_name', 'duration_seconds',
        )
    )
    counters: dict[tuple[int, int], int] = defaultdict(int)
    result: list[dict] = []
    for event in events:
        key = (event['session_run_id'], event['target_id'])
        counters[key] += 1
        threshold = thresholds.get(event['target_id'])
        meets_criteria = None
        if threshold is not None:
            threshold_seconds, direction = threshold
            meets_criteria = (
                event['duration_seconds'] <= threshold_seconds if direction == 'max'
                else event['duration_seconds'] >= threshold_seconds
            )
        result.append({
            'session_id': event['session_run_id'],
            'session_label': event['session_run__session_name'] or '',
            'started_at': event['session_run__started_at'],
            'target_id': event['target_id'],
            'target_name': event['target_name'],
            'index': counters[key],
            'duration_seconds': event['duration_seconds'],
            'meets_criteria': meets_criteria,
        })
    return result


def get_assessment_summary(program_id: int) -> dict:
    """Per-area (module) summary for an assessment program.

    A skill's score for a session is the average of its scored trials as a
    percentage of the highest score its scoring template allows (a 0/1/2 rating
    scale tops out at 2; with no template a trial is 0 or 1). "Latest" is the
    most recent session that scored the skill and "previous" the one before it,
    so repeating the assessment shows change over time."""
    targets = list(
        Target.objects.filter(program_id=program_id)
        .select_related('module', 'prompting_template')
        .order_by('module__display_order', 'module__name', 'display_order', 'id')
    )
    ids = [t.id for t in targets]

    def top_score(target) -> int:
        levels = (target.prompting_template.levels if target.prompting_template else None) or []
        return max([lvl.get('score', 0) for lvl in levels] + [1]) if levels else 1

    per_session: dict[int, dict[int, dict]] = defaultdict(dict)
    for row in (
        TrialEvent.objects.filter(target_id__in=ids)
        .values('target_id', 'session_run_id', 'response_score', 'recorded_at__date')
    ):
        entry = per_session[row['target_id']].setdefault(
            row['session_run_id'], {'total': 0, 'count': 0, 'date': row['recorded_at__date']},
        )
        entry['total'] += row['response_score']
        entry['count'] += 1
        entry['date'] = max(entry['date'], row['recorded_at__date'])

    areas: dict[int | None, dict] = {}
    for target in targets:
        module_id = target.module_id
        area = areas.setdefault(module_id, {
            'module_id': module_id,
            'module_name': target.module.name if module_id else 'Other skills',
            'skills': [],
        })
        top = top_score(target)
        sessions = sorted(per_session.get(target.id, {}).items(), key=lambda item: (item[1]['date'], item[0]))
        pcts = [round(v['total'] / v['count'] / top * 100, 1) for _, v in sessions if v['count']]
        latest = pcts[-1] if pcts else None
        previous = pcts[-2] if len(pcts) >= 2 else None
        area['skills'].append({
            'target_id': target.id,
            'target_name': target.name,
            'latest_pct': latest,
            'previous_pct': previous,
            'change': round(latest - previous, 1) if latest is not None and previous is not None else None,
            'last_date': sessions[-1][1]['date'] if sessions else None,
            'sessions_scored': len(sessions),
        })

    result_areas = []
    for area in areas.values():
        skills = area['skills']
        latest = [s['latest_pct'] for s in skills if s['latest_pct'] is not None]
        both = [(s['latest_pct'], s['previous_pct']) for s in skills if s['previous_pct'] is not None]
        dates = [s['last_date'] for s in skills if s['last_date']]
        result_areas.append({
            'module_id': area['module_id'],
            'module_name': area['module_name'],
            'total_skills': len(skills),
            'scored_skills': len(latest),
            'latest_avg_pct': round(sum(latest) / len(latest), 1) if latest else None,
            'change': round(sum(a - b for a, b in both) / len(both), 1) if both else None,
            'last_date': max(dates) if dates else None,
            'skills': skills,
        })
    return {'program_id': program_id, 'areas': result_areas}
