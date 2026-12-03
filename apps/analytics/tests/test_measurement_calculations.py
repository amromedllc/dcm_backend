"""Synthetic chart regression cases; service tests mock database queries."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo
from apps.analytics.measurement_windows import chart_rate, session_seconds_on_day, session_window_statistics


class ObservationWindowTests(TestCase):
    def test_full_window_and_subminute_rate(self):
        start = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
        seconds = session_seconds_on_day(start, start + timedelta(hours=1), start.date(), timezone.utc)
        self.assertEqual(chart_rate(6, seconds, True), 6)
        self.assertEqual(chart_rate(6, seconds), 0.1)
        self.assertEqual(chart_rate(1, 30), 2)

    def test_unknown_window_is_not_count_or_zero_rate(self):
        self.assertIsNone(chart_rate(6, None))
        self.assertIsNone(chart_rate(0, 0))
        self.assertEqual(chart_rate(0, 60), 0)

    def test_midnight_clipping(self):
        zone = ZoneInfo('Asia/Kolkata')
        start = datetime(2026, 11, 1, 23, 30, tzinfo=zone)
        end = start + timedelta(hours=1)
        for day in [date(2026, 11, 1), date(2026, 11, 2)]:
            self.assertEqual(session_seconds_on_day(start, end, day, zone), 1800)

    def test_dst_uses_elapsed_time(self):
        zone = ZoneInfo('America/New_York')
        start = datetime(2026, 11, 1, tzinfo=zone)
        self.assertEqual(session_seconds_on_day(start, datetime(2026, 11, 2, tzinfo=zone), start.date(), zone), 90000)

    def test_calendar_windows_include_silent_session_time(self):
        zone = timezone.utc
        start = datetime(2026, 11, 2, 23, 30, tzinfo=zone)
        result = session_window_statistics(1, start, start + timedelta(hours=2), start.date(), zone)
        self.assertEqual(result['daily'], 1800)
        self.assertEqual(result['weekly'], 7200)
        self.assertEqual(result['monthly'], 7200)

    def test_calendar_rate_denominator_respects_selected_date_range(self):
        start = datetime(2026, 11, 2, 23, 30, tzinfo=timezone.utc)
        result = session_window_statistics(1, start, start + timedelta(hours=2), start.date(), timezone.utc, start.date(), start.date())
        self.assertEqual(result['weekly'], 1800)
        self.assertEqual(result['monthly'], 1800)
        self.assertEqual(result['session'], 1800)

    def test_month_boundary_and_repeated_clock_hour(self):
        zone = ZoneInfo('America/New_York')
        start = datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=zone)
        end = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=zone)
        self.assertEqual(session_seconds_on_day(start, end, start.date(), zone), 3600)
        start = datetime(2026, 10, 31, 23, 30, tzinfo=timezone.utc)
        result = session_window_statistics(1, start, start + timedelta(hours=2), start.date(), timezone.utc)
        self.assertEqual(result['monthly'], 1800)
        self.assertEqual(result['session'], 7200)


class BehaviorServiceTests(TestCase):
    def calculate(self, measurement, events, sessions):
        from apps.analytics import services
        target = SimpleNamespace(id=1, module_id=None, submodule_id=None, measurement=measurement)
        with patch.object(services.BehaviorEvent, 'objects') as em, patch.object(services.Target, 'objects') as tm, \
             patch.object(services.SessionRun, 'objects') as sm, \
             patch.object(services, '_module_name_map', return_value={}), \
             patch.object(services, '_submodule_name_map', return_value={}), \
             patch.object(services, '_target_rate_data', return_value=[]), services.dj_timezone.override(timezone.utc):
            em.filter.return_value.filter.return_value.values.return_value = events
            tm.filter.return_value.only.return_value = [target]
            sm.filter.return_value.only.return_value = sessions
            result = services.get_behavior_data_by_day([1], date(2026, 11, 1), date(2026, 11, 1))
            em.filter.assert_called_once_with(observation_ended_at__isnull=True)
            self.assertEqual(em.filter.return_value.filter.call_args.kwargs['target_id__in'], [1])
            return result[0]

    def event(self, session=10, duration=None, count=1):
        return {'occurred_at__date': date(2026, 11, 1), 'occurred_at': datetime(2026, 11, 1, 9, tzinfo=timezone.utc),
                'session_run_id': session, 'target_id': 1, 'target_name': 'Synthetic target',
                'frequency_count': count, 'duration_seconds': duration}

    def session(self, id=10, minutes=60):
        start = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
        return SimpleNamespace(id=id, started_at=start, ended_at=start + timedelta(minutes=minutes) if minutes else None,
                               submitted_at=None, reviewed_at=None)

    def test_rate_deduplicates_windows_across_events(self):
        result = self.calculate('rate_per_hour', [self.event(count=2), self.event(), self.event(session=20, count=3)], [self.session(), self.session(20, 30)])
        self.assertEqual(result['observation_seconds'], 5400)
        self.assertEqual(result['measurement_value'], 4)

    def test_unknown_window(self):
        result = self.calculate('rate_per_minute', [self.event(count=5)], [self.session(minutes=0)])
        self.assertIsNone(result['measurement_value'])
        self.assertIsNone(result['observation_seconds'])

    def test_duration_statistics_and_frequency(self):
        events = [self.event(duration=0), self.event(duration=30), self.event(duration=60)]
        for measurement, expected in [('frequency', 3), ('total_observed_duration', 90), ('min_observed_duration', 0), ('max_observed_duration', 60), ('avg_observed_duration', 30)]:
            with self.subTest(measurement=measurement):
                result = self.calculate(measurement, events, [self.session()])
                self.assertEqual(result['measurement_value'], expected)
                self.assertEqual(result['duration_count'], 3)

    def test_occurrences_are_not_percent_correct(self):
        self.assertIsNone(self.calculate('percent_correct', [self.event()], [self.session()])['measurement_value'])


class TrialServiceTests(TestCase):
    def calculate(self, measurement='frequency', child=None, seconds=None, score=1, snapshot=None, x_axis='daily'):
        from apps.analytics import services
        start = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
        target = SimpleNamespace(id=1, module_id=None, submodule_id=None, measurement=measurement)
        session = SimpleNamespace(id=10, started_at=start, ended_at=start + timedelta(hours=1), submitted_at=None, reviewed_at=None)
        session.program_snapshot = snapshot or {}
        event = {'id': 12, 'trial_number': 2, 'recorded_at': start, 'recorded_at__date': start.date(), 'target_id': 1, 'target_name': 'Synthetic target',
                 'response_score': score, 'sub_item_key': 'step' if child else '', 'session_run_id': 10,
                 'prompt_level_label': 'Synthetic prompt', 'session_run__started_at': start, 'value_seconds': seconds}
        with patch.object(services.TrialEvent, 'objects') as em, patch.object(services.Target, 'objects') as tm, \
             patch.object(services.SessionRun, 'objects') as sm, \
             patch.object(services, '_module_name_map', return_value={}), \
             patch.object(services, '_submodule_name_map', return_value={}), \
             patch.object(services, '_max_scores_for_targets', return_value={1: 2}), \
             patch.object(services, '_prompt_rank_maps', return_value={}), \
             patch.object(services, '_sub_item_series', return_value={(1, 'step'): child} if child else {}), \
             services.dj_timezone.override(timezone.utc):
            em.filter.return_value.values.return_value = [event]
            tm.filter.return_value.only.return_value = [target]
            sm.filter.return_value.only.return_value = [session]
            result = services.get_trial_data_by_day([1], start.date(), start.date(), x_axis=x_axis)
            self.assertEqual(em.filter.call_args.kwargs['target_id__in'], [1])
            return result[0]

    def test_configured_measurement_and_success_threshold_are_returned(self):
        result = self.calculate(score=1)
        self.assertEqual(result['measurement'], 'frequency')
        self.assertEqual(result['correct_count'], 0)
        self.assertEqual(result['observation_seconds'], 3600)
        self.assertEqual(self.calculate(score=2)['correct_count'], 1)
        from apps.analytics.schemas import TrialDataPointSchema
        TrialDataPointSchema(**result)

    def test_duration_child_retains_seconds_and_own_scoring_template(self):
        child = {'series_id': -11, 'name': 'Synthetic step', 'measurement': 'avg_observed_duration', 'success_score': 1}
        result = self.calculate(child=child, seconds=12.5)
        self.assertEqual(result['target_id'], -11)
        self.assertEqual(result['measurement'], 'avg_observed_duration')
        self.assertEqual(result['duration_count'], 1)
        self.assertEqual(result['total_duration_seconds'], 12.5)
        self.assertEqual(result['min_duration_seconds'], 12.5)
        self.assertEqual(result['max_duration_seconds'], 12.5)
        self.assertEqual(result['correct_count'], 1)

    def test_nullable_rate_is_valid_api_data(self):
        from apps.analytics.schemas import BehaviorDataPointSchema
        sample = dict(date=date(2026, 11, 1), target_id=1, target_name='Synthetic rate',
                      module_id=None, module_name=None, submodule_id=None, submodule_name=None,
                      frequency=1, total_duration_seconds=0, measurement='rate_per_minute', measurement_value=None)
        self.assertIsNone(BehaviorDataPointSchema(**sample).measurement_value)


class HistoricalTrialServiceTests(TrialServiceTests):
    def test_snapshot_scoring_and_measurement_override_live_configuration(self):
        snapshot = {'programs': [{'targets': [{'id': 1, 'measurement': 'percent_correct',
                    'prompting_template': {'levels': [{'label': 'Independent', 'score': 1, 'is_success': True}]}}]}]}
        result = self.calculate(score=1, measurement='frequency', snapshot=snapshot)
        self.assertEqual(result['correct_count'], 1)
        self.assertEqual(result['measurement'], 'percent_correct')

    def test_individual_trial_retains_identity_and_session(self):
        result = self.calculate(x_axis='trial')
        self.assertEqual(result['trial_id'], 12)
        self.assertEqual(result['trial_number'], 2)
        self.assertEqual(result['session_id'], 10)
        self.assertIsNotNone(result['recorded_at'])
        self.assertEqual(result['total_trials'], 1)

    def test_session_mode_returns_valid_numbered_session(self):
        result = self.calculate(x_axis='session')
        self.assertEqual(result['session_id'], 10)
        self.assertEqual(result['session_label'], 'Session 1')


class SessionMinimumTests(TestCase):
    def test_two_short_sessions_cannot_combine_to_meet_minimum(self):
        from apps.analytics.trial_scoring import eligible_trials
        events = [{'session_run_id': session, 'target_id': 1} for session in [10, 10, 10, 20, 20, 20]]
        configs = {id(event): {'measurement': 'percent_correct'} for event in events}
        self.assertEqual(eligible_trials(events, configs, 5), [])

    def test_short_session_is_excluded_without_losing_qualifying_session(self):
        from apps.analytics.trial_scoring import eligible_trials
        events = [{'session_run_id': session, 'target_id': 1} for session in [10] * 3 + [20] * 5]
        configs = {id(event): {'measurement': 'percent_correct'} for event in events}
        self.assertEqual([event['session_run_id'] for event in eligible_trials(events, configs, 5)], [20] * 5)

    def test_steps_do_not_combine_and_duration_measurements_are_exempt(self):
        from apps.analytics.trial_scoring import eligible_trials
        events = [{'session_run_id': 10, 'target_id': 1, 'sub_item_key': key} for key in ['a', 'b', 'duration']]
        configs = {id(event): {'measurement': 'percent_correct'} for event in events}
        configs[id(events[-1])]['measurement'] = 'avg_observed_duration'
        self.assertEqual(eligible_trials(events, configs, 2), [events[-1]])


class FrozenScoringTests(TestCase):
    def test_child_without_override_inherits_frozen_parent(self):
        from apps.analytics.trial_scoring import trial_configuration
        target = {'measurement': 'percent_correct', 'prompting_template': {'levels': [
            {'label': 'Prompted', 'score': 0}, {'label': 'Independent', 'score': 1, 'is_success': True}]},
            'sub_items': [{'key': 'step', 'prompting_template': None}]}
        result = trial_configuration(target, 'step', measurement='frequency', success_score=5, prompt_ranks={})
        self.assertEqual(result['success_score'], 1)
        self.assertEqual(result['prompt_ranks'], {'Prompted': 1, 'Independent': 0})

    def test_explicit_child_scoring_is_preserved(self):
        from apps.analytics.trial_scoring import trial_configuration
        target = {'sub_items': [{'key': 'step', 'measurement': 'avg_observed_duration',
                  'prompting_template': {'levels': [{'label': 'Done', 'score': 2, 'is_success': True}]}}]}
        result = trial_configuration(target, 'step', measurement='percent_correct', success_score=5, prompt_ranks={})
        self.assertEqual(result['success_score'], 2)
        self.assertEqual(result['measurement'], 'avg_observed_duration')


class GraphApiScopeTests(TestCase):
    def test_new_graph_options_still_require_resource_access(self):
        from apps.analytics import api
        from ninja.errors import HttpError
        request = SimpleNamespace(user=SimpleNamespace(timezone='UTC'))
        for endpoint, options, service in [
            (api.program_trial_data, {'x_axis': 'trial', 'min_trials': 5}, 'get_trial_data_by_day'),
            (api.program_behavior_data, {'x_axis': 'session'}, 'get_behavior_data_by_day'),
        ]:
            with self.subTest(endpoint=endpoint.__name__), \
                 patch.object(api, '_require_analytics_read'), \
                 patch('apps.programs.api._get_program_or_404', side_effect=HttpError(404, 'Not found')) as guard, \
                 patch.object(api, service) as calculate:
                with self.assertRaises(HttpError):
                    endpoint(request, program_id=999, **options)
                guard.assert_called_once_with(request, 999)
                calculate.assert_not_called()


class BehaviorSessionGraphTests(TestCase):
    def test_same_day_sessions_have_separate_counts_and_durations(self):
        from apps.analytics import services
        fixture = BehaviorServiceTests()
        target = SimpleNamespace(id=1, module_id=None, submodule_id=None, measurement='total_observed_duration')
        events = [fixture.event(session=10, duration=30), fixture.event(session=20, duration=90)]
        with patch.object(services.BehaviorEvent, 'objects') as em, patch.object(services.Target, 'objects') as tm, \
             patch.object(services.SessionRun, 'objects') as sm, \
             patch.object(services, '_module_name_map', return_value={}), \
             patch.object(services, '_submodule_name_map', return_value={}):
            em.filter.return_value.filter.return_value.values.return_value = events
            tm.filter.return_value.only.return_value = [target]
            sm.filter.return_value.only.return_value = [fixture.session(), fixture.session(20)]
            result = services.get_behavior_data_by_day([1], date(2026, 11, 1), date(2026, 11, 1), x_axis='session')
        self.assertEqual([(point['session_id'], point['measurement_value']) for point in result], [(10, 30), (20, 90)])

    def test_rate_session_crossing_midnight_counts_observed_time_once(self):
        from apps.analytics import services
        start = datetime(2026, 11, 1, 23, 30, tzinfo=timezone.utc)
        end = start + timedelta(hours=1)
        session = SimpleNamespace(id=10, started_at=start, ended_at=end, submitted_at=None, reviewed_at=None,
            program_snapshot={'programs': [{'targets': [{'id': 1, 'rate_observation_mode': 'target_windows'}]}]})
        rows = [dict(target_id=1, target_name='Synthetic rate', session_run_id=10, occurred_at=start,
                     observation_ended_at=end, frequency_count=0)]
        for offset in [15, 45]:
            rows.append(dict(target_id=1, target_name='Synthetic rate', session_run_id=10,
                        occurred_at=start + timedelta(minutes=offset), observation_ended_at=None, frequency_count=1))
        metadata = {1: dict(measurement='rate_per_hour', module_id=None, submodule_id=None)}
        with patch.object(services.BehaviorEvent, 'objects') as em, patch.object(services.SessionRun, 'objects') as sm, \
             services.dj_timezone.override(timezone.utc):
            em.filter.return_value.filter.return_value.values.return_value = rows
            sm.filter.return_value.only.return_value = [session]
            result = services._target_rate_data([1], metadata, start.date(), end.date(), {}, {}, x_axis='session')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['frequency'], 2)
        self.assertEqual(result[0]['observation_seconds'], 3600)
        self.assertEqual(result[0]['measurement_value'], 2)


class TrialSessionEligibilityTests(TestCase):
    def test_minimum_uses_full_session_when_date_range_clips_trials(self):
        from apps.analytics.trial_scoring import eligible_trials
        event = {'session_run_id': 10, 'target_id': 1, 'sub_item_key': ''}
        configs = {id(event): {'measurement': 'percent_correct'}}
        self.assertEqual(eligible_trials([event], configs, 5, {(10, 1, ''): 5}), [event])

    def test_invalid_options_are_rejected_before_querying_events(self):
        from apps.analytics import api
        from ninja.errors import HttpError
        request = SimpleNamespace(user=SimpleNamespace(timezone='UTC'))
        for options in [{'min_trials': 0}, {'min_trials': 10001}, {'x_axis': 'invalid'}]:
            with self.subTest(options=options), patch.object(api, '_require_analytics_read'), \
                 patch.object(api, '_assert_analytics_resource'), patch.object(api, 'get_trial_data_by_day') as calculate:
                with self.assertRaises(HttpError) as error:
                    api.program_trial_data(request, program_id=1, **options)
                self.assertEqual(error.exception.status_code, 400)
                calculate.assert_not_called()
