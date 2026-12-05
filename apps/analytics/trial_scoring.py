"""Pure helpers for historical trial scoring and session-level eligibility."""
from collections import Counter


def snapshot_targets(snapshot):
    return {target['id']: target for program in (snapshot or {}).get('programs', [])
            for target in program.get('targets', [])}


def trial_configuration(target, sub_item_key, *, measurement, success_score, prompt_ranks):
    if target is None:
        target = {}
    child = next((item for item in target.get('sub_items', []) if item.get('key') == sub_item_key), None)
    source = child or target
    measurement = source.get('measurement') or target.get('measurement') or measurement
    # Older child snapshots contain a template ID only. Use the legacy fallback
    # for those; new snapshots freeze the actual levels as well.
    legacy_child_template = child and child.get('prompting_template_id') and 'prompting_template' not in child
    template = None if legacy_child_template else source.get('prompting_template') or target.get('prompting_template')
    if template is not None:
        levels = template.get('levels', [])
        success_score = next((level['score'] for level in levels if level.get('is_success')),
                             max((level['score'] for level in levels), default=None))
        prompt_ranks = {level['label']: len(levels) - 1 - index for index, level in enumerate(levels)}
    elif 'prompting_template' in source:
        success_score, prompt_ranks = None, {}
    return dict(measurement=measurement, success_score=success_score, prompt_ranks=prompt_ranks,
                outcome_measurement=(template or {}).get('outcome_measurement', 'binary'),
                rating_supported=measurement == 'percent_correct' and source.get('measurement_type', 'discrete_trial') in {'discrete_trial', 'trial_by_trial'},
                fading_hint_mode=(template or {}).get('fading_hint_mode', 'none'),
                simple_responses=bool((template or {}).get('fading_hint_settings', {}).get('use_simple_responses')))


def eligible_trials(events, configurations, minimum, session_counts=None):
    """Apply a requested trial minimum before combining sessions or groups.

    Non-percentage measurements are exempt. Child steps are separate series.
    """
    if minimum <= 1:
        return events
    def key(event):
        return event['session_run_id'], event['target_id'], event.get('sub_item_key', '')
    counts = session_counts if session_counts is not None else Counter(key(event) for event in events)
    return [event for event in events if configurations[id(event)]['measurement'] != 'percent_correct'
            or counts[key(event)] >= minimum]


def trial_outcomes(configuration, event):
    """Only score fading when the recorded hint and frozen ranks are known."""
    score = event['response_score']
    rating = score if configuration['outcome_measurement'] == 'rating_scale' and configuration['rating_supported'] else None
    hint = event.get('hinted_prompt_level_label')
    ranks = configuration['prompt_ranks']
    actual = event.get('prompt_level_label')
    prompt_success = None
    if configuration['fading_hint_mode'] in {'across_trials', 'across_sessions'} and hint in ranks and actual in ranks:
        prompt_success = score > 0 if configuration['simple_responses'] else ranks[actual] <= ranks[hint]
    return rating, prompt_success
