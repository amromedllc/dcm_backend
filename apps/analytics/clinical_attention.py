"""Current follow-up signals, never clinical scores or automatic status changes."""
from collections import defaultdict
from datetime import timedelta

from apps.notes.models import LessonNote
from apps.programs.models import Target, TargetStatus
from apps.sessions.models import SessionRun, TrialEvent


REVIEW_DAYS = 3
WINDOW_DAYS = 7
DISPLAY_LIMIT = 20


def missing_trial_targets(sessions, observed, eligible, canonical):
    """Use historical inclusion, but only return currently eligible live targets."""
    opportunities = defaultdict(set)
    for session in sessions:
        client_id = canonical.get(session['external_client_id'])
        if client_id is None:
            continue
        for program in (session['program_snapshot'] or {}).get('programs', []):
            for target in program.get('targets', []):
                key = (client_id, target.get('id'))
                if (target.get('measurement_type') == 'discrete_trial'
                        and key in eligible and program.get('id') == eligible[key]['program_id']):
                    opportunities[key].add(session['id'])
    return [dict(eligible[key], client_id=key[0], target_id=key[1], session_count=len(runs))
            for key, runs in sorted(opportunities.items()) if key not in observed]


def get_clinical_attention(clients, safe_ids, now):
    # Both local and external IDs must pass the existing ambiguity/access check.
    canonical = {}
    for client in clients:
        aliases = {client['id']}
        if client['external_id'] and client['external_id'].isdigit():
            aliases.add(int(client['external_id']))
        canonical.update({alias: client['id'] for alias in aliases if alias in safe_ids})

    overdue = {}
    for kind, model in [('sessions', SessionRun), ('notes', LessonNote)]:
        qs = model.objects.filter(external_client_id__in=safe_ids, status='submitted',
                                  submitted_at__lte=now - timedelta(days=REVIEW_DAYS))
        overdue[kind] = {
            'total': qs.count(),
            'items': [{'id': row['id'], 'client_id': canonical[row['external_client_id']],
                       'wait_days': int((now - row['submitted_at']).total_seconds() // 86400)}
                      for row in qs.order_by('submitted_at', 'id').values(
                          'id', 'external_client_id', 'submitted_at')[:DISPLAY_LIMIT]],
        }

    active_clients = {c['id'] for c in clients if c['status'] == 'active'}
    eligible = {}
    targets = Target.objects.filter(
        program__external_client_id__in=safe_ids, program__status='active',
        program__phase__in=['active', 'baseline'], program__is_template=False,
        program__category='skill_acquisition', measurement_type='discrete_trial',
        status__in=TargetStatus.objects.filter(is_active=True, is_staff_visible=True).values('key'),
    ).values('id', 'name', 'program_id', 'program__external_client_id', 'program__name')
    for target in targets:
        client_id = canonical.get(target['program__external_client_id'])
        if client_id in active_clients:
            eligible[(client_id, target['id'])] = {
                'target_name': target['name'], 'program_id': target['program_id'],
                'program_name': target['program__name'],
            }
    recent = SessionRun.objects.filter(external_client_id__in=safe_ids,
                                      started_at__gte=now - timedelta(days=WINDOW_DAYS), started_at__lte=now)
    # Include saved trials in open/rejected sessions too: late offline sync clears
    # the signal on refresh rather than counting missing observations as failures.
    observed = {(canonical[alias], target_id) for alias, target_id in TrialEvent.objects.filter(
        session_run__in=recent).values_list('session_run__external_client_id', 'target_id').distinct()}
    candidates = recent.filter(status__in=['submitted', 'approved']).order_by('id').values(
        'id', 'external_client_id', 'program_snapshot')
    missing = missing_trial_targets(candidates.iterator(), observed, eligible, canonical)
    return {'review_days': REVIEW_DAYS, 'window_days': WINDOW_DAYS, 'display_limit': DISPLAY_LIMIT,
            'overdue_reviews': overdue,
            'missing_target_data': {'total': len(missing), 'items': missing[:DISPLAY_LIMIT]}}
