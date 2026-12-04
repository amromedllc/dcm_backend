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
    def calculate(self, measurement='frequency', child=None, seconds=None, score=1, snapshot=None, x_axis='daily', group_by='target'):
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
            result = services.get_trial_data_by_day([1], start.date(), start.date(), x_axis=x_axis, group_by=group_by)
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


class RecordedReplayTests(TestCase):
    def session(self, snapshot=None):
        start = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
        return SimpleNamespace(id=10, started_at=start, ended_at=start + timedelta(minutes=10),
            submitted_at=None, reviewed_at=None, program_snapshot=snapshot or {})

    def trial(self, id, seconds=0, score=1, sub_item_key='', value_seconds=None):
        return dict(id=id, target_id=1, response_score=score, sub_item_key=sub_item_key,
                    trial_number=id, value_seconds=value_seconds, prompt_level_label='Recorded prompt',
                    recorded_at=self.session().started_at + timedelta(seconds=seconds))

    def test_actual_scores_accumulate_in_recorded_time_order(self):
        from apps.analytics.replay import build_replay_frames
        target = dict(id=1, measurement='percent_correct', prompting_template={'levels': [
            {'label': 'Incorrect', 'score': 0}, {'label': 'Success', 'score': 2, 'is_success': True}]})
        metric, frames = build_replay_frames(self.session(), target,
            [self.trial(30, seconds=30, score=2), self.trial(10, seconds=10, score=1), self.trial(20, seconds=20, score=2)], [])
        self.assertEqual([frame['id'] for frame in frames], ['trial:10', 'trial:20', 'trial:30'])
        self.assertEqual([frame['value'] for frame in frames[:2]], [0, 50])
        self.assertAlmostEqual(frames[-1]['value'], 200 / 3)
        self.assertEqual(frames[-1]['numerator'], 2)
        self.assertEqual(frames[-1]['denominator'], 3)

    def test_task_steps_remain_separate_and_use_their_frozen_scores(self):
        from apps.analytics.replay import build_replay_frames
        target = dict(id=1, measurement='percent_correct', sub_items=[dict(key='step',
            prompting_template={'levels': [{'label': 'Done', 'score': 1, 'is_success': True}]})])
        _, frames = build_replay_frames(self.session(), target,
            [self.trial(1, sub_item_key='other'), self.trial(2, sub_item_key='step')], [], 'step', {'success_score': 4})
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]['value'], 100)

    def test_duration_replays_real_recorded_seconds(self):
        from apps.analytics.replay import build_replay_frames
        events = [dict(id=i, occurred_at=self.session().started_at + timedelta(seconds=i),
                  observation_ended_at=None, frequency_count=1, duration_seconds=seconds) for i, seconds in enumerate([0, 30, 60], 1)]
        _, frames = build_replay_frames(self.session(), {'id': 1, 'measurement': 'avg_observed_duration'}, [], events)
        self.assertEqual([frame['value'] for frame in frames], [0, 15, 30])
        self.assertEqual(frames[-1]['denominator'], 3)

    def test_rate_uses_known_recorded_coverage_not_playback_time(self):
        from apps.analytics.replay import build_replay_frames
        target = {'id': 1, 'measurement': 'rate_per_minute', 'rate_observation_mode': 'target_windows'}
        session = self.session({'programs': [{'targets': [target]}]})
        events = [dict(id=1, occurred_at=session.started_at, observation_ended_at=session.ended_at,
                       frequency_count=0, duration_seconds=None)]
        for id in [2, 3]:
            events.append(dict(id=id, occurred_at=session.started_at + timedelta(minutes=id),
                               observation_ended_at=None, frequency_count=1, duration_seconds=None))
        _, frames = build_replay_frames(session, target, [], events)
        self.assertEqual(frames[-1]['value'], 0.2)
        self.assertEqual(frames[-1]['denominator'], 600)
        self.assertEqual(frames[-1]['numerator'], 2)
        self.assertEqual(frames[-1]['total_trials'], 2)

    def test_unknown_rate_coverage_stays_blank_and_observed_zero_is_zero(self):
        from apps.analytics.replay import build_replay_frames
        target = {'id': 1, 'measurement': 'rate_per_minute', 'rate_observation_mode': 'target_windows'}
        session = self.session({'programs': [{'targets': [target]}]})
        event = dict(id=1, occurred_at=session.started_at, observation_ended_at=None, frequency_count=1, duration_seconds=None)
        _, frames = build_replay_frames(session, target, [], [event])
        self.assertIsNone(frames[0]['value'])
        self.assertEqual(frames[0]['numerator'], 1)
        event.update(observation_ended_at=session.ended_at, frequency_count=0)
        _, frames = build_replay_frames(session, target, [], [event])
        self.assertEqual(frames[0]['value'], 0)

    def test_replay_rejects_inaccessible_program_before_reading_events(self):
        from apps.analytics import api, replay
        from ninja.errors import HttpError
        request = SimpleNamespace(user=SimpleNamespace(timezone='UTC'))
        with patch.object(api, '_require_analytics_read'), \
             patch('apps.programs.api._get_program_or_404', side_effect=HttpError(404, 'Not found')), \
             patch.object(replay, 'get_program_replay') as read:
            with self.assertRaises(HttpError):
                api.program_replay(request, program_id=2)
            read.assert_not_called()

    def test_replay_rejects_target_from_another_program(self):
        from apps.analytics import replay
        from ninja.errors import HttpError
        with patch.object(replay.Target, 'objects') as tm, patch.object(replay.SessionRun, 'objects') as sm:
            tm.filter.return_value.select_related.return_value = [SimpleNamespace(pk=1)]
            with self.assertRaises(HttpError):
                replay.get_program_replay(SimpleNamespace(pk=1), date(2026, 11, 1), date(2026, 11, 2), target_id=2)
            tm.filter.assert_called_once_with(program_id=1)
            sm.filter.assert_not_called()


class ReplayBoundaryTests(TestCase):
    def test_cross_client_session_selection_is_filtered_and_rejected(self):
        from apps.analytics import replay
        from ninja.errors import HttpError
        program = SimpleNamespace(pk=1, external_client_id=575)
        with patch.object(replay.Target, 'objects') as tm, patch.object(replay.TrialEvent, 'objects') as trials, \
             patch.object(replay.BehaviorEvent, 'objects') as behaviors, patch.object(replay.SessionRun, 'objects') as sessions, \
             patch.object(replay, 'client_identifier_aliases', return_value={575, 9000}):
            tm.filter.return_value.select_related.return_value = [SimpleNamespace(pk=1)]
            trials.filter.return_value.values_list.return_value = [10]
            behaviors.filter.return_value.values_list.return_value = []
            sessions.filter.return_value.only.return_value.order_by.return_value.__getitem__.return_value = []
            with self.assertRaises(HttpError) as error:
                replay.get_program_replay(program, date(2026, 11, 1), date(2026, 11, 2), session_id=999)
            self.assertEqual(error.exception.status_code, 404)
            self.assertEqual(sessions.filter.call_args.kwargs['external_client_id__in'], {575, 9000})
            trials.filter.return_value.values.assert_not_called()
            behaviors.filter.return_value.values.assert_not_called()

    def test_permission_denial_does_not_load_program_or_replay(self):
        from apps.analytics import api, replay
        from ninja.errors import HttpError
        request = SimpleNamespace(user=SimpleNamespace(timezone='UTC'))
        with patch.object(api, '_require_analytics_read', side_effect=HttpError(403, 'Denied')), \
             patch('apps.programs.api._get_program_or_404') as program, patch.object(replay, 'get_program_replay') as read:
            with self.assertRaises(HttpError):
                api.program_replay(request, program_id=1)
            program.assert_not_called()
            read.assert_not_called()

    def test_replay_frame_contract_preserves_unknown_rate(self):
        from apps.analytics.schemas import ReplayFrameSchema
        frame = ReplayFrameSchema(id='behavior:1', occurred_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            label='Recorded occurrence', trial_number=None, response_score=None, success=None,
            value=None, numerator=1, denominator=None, total_trials=1, duration_seconds=None)
        self.assertIsNone(frame.value)
        self.assertIsNone(frame.denominator)


class RecordedReplayResponseTests(TestCase):
    def test_complete_recorded_response_matches_schema(self):
        from apps.analytics import replay
        from apps.analytics.schemas import AnalyticsReplaySchema
        fixture = RecordedReplayTests()
        frozen = dict(id=1, measurement='percent_correct', prompting_template={'levels': [
            {'label': 'Success', 'score': 1, 'is_success': True}]})
        session = fixture.session({'programs': [{'targets': [frozen]}]})
        session.pk, session.status, session.session_name = 10, 'open', 'Recorded session'
        event = fixture.trial(1)
        event['target_name'] = 'Synthetic target'
        target = SimpleNamespace(pk=1, measurement='percent_correct', prompting_template=None)
        with patch.object(replay.Target, 'objects') as tm, patch.object(replay.TrialEvent, 'objects') as trials, \
             patch.object(replay.BehaviorEvent, 'objects') as behaviors, patch.object(replay.SessionRun, 'objects') as sessions, \
             patch.object(replay, 'client_identifier_aliases', return_value={575}):
            tm.filter.return_value.select_related.return_value = [target]
            trials.filter.return_value.values_list.return_value = [10]
            behaviors.filter.return_value.values_list.return_value = []
            sessions.filter.return_value.only.return_value.order_by.return_value.__getitem__.return_value = [session]
            trials.filter.return_value.values.return_value = [event]
            behaviors.filter.return_value.values.return_value = []
            result = replay.get_program_replay(SimpleNamespace(pk=1, external_client_id=575),
                                               date(2026, 11, 1), date(2026, 11, 2))
        contract = AnalyticsReplaySchema(**result)
        self.assertEqual(contract.session_id, 10)
        self.assertEqual(contract.target_id, 1)
        self.assertEqual(contract.frames[0].value, 100)
        self.assertEqual(contract.session_status, 'open')


class AllSessionReplayTests(TestCase):
    def calculate(self, older_measurement='percent_correct', measurement=None):
        from apps.analytics import replay
        fixture = RecordedReplayTests()
        levels = {'levels': [{'label': 'Success', 'score': 1, 'is_success': True}]}
        older = fixture.session({'programs': [{'targets': [{'id': 1, 'measurement': older_measurement, 'prompting_template': levels}]}]})
        older.pk, older.status, older.session_name = 10, 'submitted', 'Older session'
        newer = fixture.session({'programs': [{'targets': [{'id': 1, 'measurement': 'percent_correct', 'prompting_template': levels}]}]})
        newer.pk, newer.status, newer.session_name = 20, 'open', 'Newer session'
        newer.started_at += timedelta(hours=1)
        events = [fixture.trial(1, score=1), fixture.trial(2, seconds=10, score=0), fixture.trial(3, seconds=3600, score=1)]
        for event, sid in zip(events, [10, 10, 20]):
            event.update(session_run_id=sid, target_name='Synthetic target')
        target = SimpleNamespace(pk=1, measurement='percent_correct', prompting_template=None)
        with patch.object(replay.Target, 'objects') as tm, patch.object(replay.TrialEvent, 'objects') as trials, \
             patch.object(replay.BehaviorEvent, 'objects') as behaviors, patch.object(replay.SessionRun, 'objects') as sessions, \
             patch.object(replay, 'client_identifier_aliases', return_value={575}):
            tm.filter.return_value.select_related.return_value = [target]
            trials.filter.return_value.values_list.return_value = [10, 20]
            behaviors.filter.return_value.values_list.return_value = []
            sessions.filter.return_value.only.return_value.order_by.return_value.__iter__.return_value = iter([newer, older])
            trials.filter.return_value.values.return_value = events
            behaviors.filter.return_value.values.return_value = []
            result = replay.get_program_replay(SimpleNamespace(pk=1, external_client_id=575),
                date(2026, 11, 1), date(2026, 11, 2), all_sessions=True, measurement=measurement)
            self.assertEqual(trials.filter.call_args.kwargs['session_run_id__in'], [20, 10])
        return result

    def test_all_sessions_keep_independent_calculations_and_chronological_frames(self):
        from apps.analytics.schemas import AnalyticsReplaySchema
        result = self.calculate()
        contract = AnalyticsReplaySchema(**result)
        self.assertTrue(contract.all_sessions)
        self.assertIsNone(contract.session_id)
        self.assertFalse(contract.sessions_limited)
        self.assertEqual([frame.session_id for frame in contract.frames], [10, 10, 20])
        self.assertEqual([frame.value for frame in contract.frames], [100, 50, 100])
        self.assertEqual(contract.frames[-1].denominator, 1)

    def test_historical_measurements_are_selectable_without_mixing_units(self):
        result = self.calculate(older_measurement='frequency')
        self.assertEqual(result['measurement'], 'percent_correct')
        self.assertEqual(result['excluded_measurement_sessions'], 1)
        self.assertEqual(len(result['frames']), 1)
        self.assertEqual({option['value'] for option in result['measurement_options']}, {'percent_correct', 'frequency'})
        result = self.calculate(older_measurement='frequency', measurement='frequency')
        self.assertEqual([frame['session_id'] for frame in result['frames']], [10, 10])
        self.assertEqual(result['measurement_unit'], 'count')

    def test_conflicting_single_and_all_session_parameters_are_rejected(self):
        from apps.analytics import api
        from ninja.errors import HttpError
        request = SimpleNamespace(user=SimpleNamespace(timezone='UTC'))
        with patch.object(api, '_require_analytics_read'), \
             patch('apps.programs.api._get_program_or_404', return_value=SimpleNamespace(external_client_id=575)):
            with self.assertRaises(HttpError) as error:
                api.program_replay(request, 1, session_id=10, all_sessions=True)
            self.assertEqual(error.exception.status_code, 400)


class RatingAndFadingMetricsTests(TestCase):
    def target(self, rating=False, simple=False):
        return {'id': 1, 'measurement': 'percent_correct', 'prompting_template': {
            'outcome_measurement': 'rating_scale' if rating else 'binary',
            'fading_hint_mode': 'none' if rating else 'across_trials',
            'fading_hint_settings': {'use_simple_responses': simple},
            'levels': [{'label': 'Physical', 'score': 0}, {'label': 'Model', 'score': 1},
                       {'label': 'Independent', 'score': 2, 'is_success': True}]}}

    def test_rating_zero_is_a_real_rating_and_not_missing_data(self):
        from apps.analytics.trial_scoring import trial_configuration, trial_outcomes
        config = trial_configuration(self.target(rating=True), '', measurement='percent_correct', success_score=None, prompt_ranks={})
        self.assertEqual(trial_outcomes(config, {'response_score': 0}), (0, None))

    def test_rating_replay_has_mean_and_individual_rating_views(self):
        from apps.analytics.replay import build_replay_frames
        fixture = RecordedReplayTests()
        trials = [fixture.trial(1, score=0), fixture.trial(2, seconds=1, score=2)]
        _, frames = build_replay_frames(fixture.session(), self.target(rating=True), trials, [], y_metric='avg_rating')
        self.assertEqual([frame['value'] for frame in frames], [0, 1])
        self.assertEqual(frames[-1]['denominator'], 2)
        _, frames = build_replay_frames(fixture.session(), self.target(rating=True), trials, [], y_metric='rating')
        self.assertEqual([frame['value'] for frame in frames], [0, 2])

    def test_prompt_success_is_not_independent_response_accuracy(self):
        from apps.analytics.replay import build_replay_frames
        fixture = RecordedReplayTests()
        trials = []
        for id, (label, score) in enumerate([('Model', 1), ('Physical', 0), ('Independent', 2)], 1):
            event = fixture.trial(id, seconds=id, score=score)
            event.update(prompt_level_label=label, hinted_prompt_level_label='Model')
            trials.append(event)
        legacy = fixture.trial(4, seconds=4, score=2)
        legacy['prompt_level_label'] = 'Independent'
        trials.append(legacy)
        _, frames = build_replay_frames(fixture.session(), self.target(), trials, [], y_metric='prompt_success')
        self.assertEqual([frame['prompt_success'] for frame in frames], [True, False, True, None])
        self.assertEqual(frames[-1]['denominator'], 3)
        self.assertAlmostEqual(frames[-1]['value'], 200 / 3)

    def test_simple_negative_response_does_not_count_as_prompt_success(self):
        from apps.analytics.trial_scoring import trial_configuration, trial_outcomes
        config = trial_configuration(self.target(simple=True), '', measurement='percent_correct', success_score=None, prompt_ranks={})
        self.assertEqual(trial_outcomes(config, dict(response_score=0, prompt_level_label='Model', hinted_prompt_level_label='Model'))[1], False)

    def test_unknown_historical_hint_is_not_reconstructed(self):
        from apps.analytics.replay import build_replay_frames
        fixture = RecordedReplayTests()
        _, frames = build_replay_frames(fixture.session(), self.target(), [fixture.trial(1)], [], y_metric='prompt_success')
        self.assertIsNone(frames[0]['value'])
        self.assertEqual(frames[0]['denominator'], 0)

    def test_new_hint_must_be_from_this_session_snapshot(self):
        from apps.sessions.api import _validate_trial_hint
        from ninja.errors import HttpError
        session = SimpleNamespace(program_snapshot={'programs': [{'targets': [self.target()]}]})
        payload = dict(target_id=1, hinted_prompt_level_label='Model', sub_item_key='')
        _validate_trial_hint(session, payload)
        for invalid in [dict(payload, target_id=999), dict(payload, hinted_prompt_level_label='Unknown')]:
            with self.subTest(payload=invalid), self.assertRaises(HttpError) as error:
                _validate_trial_hint(session, invalid)
            self.assertEqual(error.exception.status_code, 422)

    def test_hint_payload_is_optional_and_length_bounded(self):
        from apps.sessions.schemas import TrialEventCreateRequest
        from pydantic import ValidationError
        fixture = RecordedReplayTests().trial(1)
        payload = {key: fixture[key] for key in ['target_id', 'response_score', 'prompt_level_label', 'trial_number', 'recorded_at']}
        payload['target_name'] = 'Synthetic target'
        self.assertIsNone(TrialEventCreateRequest(**payload).hinted_prompt_level_label)
        with self.assertRaises(ValidationError):
            TrialEventCreateRequest(**payload, hinted_prompt_level_label='x' * 101)


class TrialHintRetryTests(TestCase):
    def test_same_event_hint_retry_is_idempotent_but_changed_hint_conflicts(self):
        from apps.sessions import api
        from ninja.errors import HttpError
        from contextlib import nullcontext
        payload = dict(client_event_id='synthetic-event', response_score=1,
                       prompt_level_label='Model', hinted_prompt_level_label='Model')
        saved = SimpleNamespace(response_score=1, prompt_level_label='Model', hinted_prompt_level_label='Model')
        with patch.object(api.TrialEvent, 'objects') as manager, patch.object(api.transaction, 'atomic', return_value=nullcontext()):
            manager.get_or_create.return_value = saved, False
            trial, created = api._get_or_create_trial(10, payload)
            self.assertIs(trial, saved)
            self.assertFalse(created)
            with self.assertRaises(HttpError) as error:
                api._get_or_create_trial(10, dict(payload, hinted_prompt_level_label='Physical'))
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(saved.hinted_prompt_level_label, 'Model')

    def test_non_discrete_rating_configuration_does_not_invent_rating_scores(self):
        from apps.analytics.trial_scoring import trial_configuration, trial_outcomes
        target = RatingAndFadingMetricsTests().target(rating=True)
        target.update(measurement='avg_observed_duration', measurement_type='duration')
        config = trial_configuration(target, '', measurement='percent_correct', success_score=None, prompt_ranks={})
        self.assertIsNone(trial_outcomes(config, {'response_score': 2})[0])


class MeasurementGroupingTests(TestCase):
    def test_grouping_does_not_turn_observed_duration_into_percent_correct(self):
        result = TrialServiceTests().calculate(measurement='avg_observed_duration', seconds=12.5, group_by='module')
        self.assertEqual(result['measurement'], 'avg_observed_duration')
        self.assertEqual(result['total_duration_seconds'], 12.5)
        self.assertEqual(result['duration_count'], 1)
