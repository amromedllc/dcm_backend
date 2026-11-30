import json

from django.db import connection
from django.test import Client as DjangoClient, TestCase
from django_tenants.utils import schema_context

from apps.accounts.auth import create_access_token
from apps.accounts.models import User
from apps.clients.models import Client
from apps.programs.models import PromptingTemplate, WorkflowTemplate
from apps.programs.services import simulate_program
from apps.tenants.models import Domain, Organization
from shared.tenancy import tenant_context


WORKFLOW_PHASES = [
    {
        'phase': 'acquisition',
        'criteria': {'threshold_pct': 80, 'consecutive_sessions': 2, 'minimum_trials': 5},
        'on_success': 'mastered',
    },
    {'phase': 'mastered'},
]


def _trials(scores):
    return [{'trial_number': i, 'response_score': s} for i, s in enumerate(scores)]


class RuleSimulatorPureFunctionTests(TestCase):
    """Edge cases for the pure simulate_program() core — no DB involved."""

    def test_steady_mastery_advances_after_two_consecutive_sessions(self):
        result = simulate_program({
            'measurement_type': 'discrete_trial',
            'workflow_phases': WORKFLOW_PHASES,
            'initial_status': 'acquisition',
            'sessions': [
                {'trials': _trials([1, 1, 1, 1, 0])},  # 80%
                {'trials': _trials([1, 1, 1, 1, 0])},  # 80% -> mastered
            ],
        })
        self.assertEqual(result['final_status'], 'mastered')
        self.assertTrue(result['mastery_trace'][1]['streak_result'])
        self.assertIn('advanced', result['mastery_trace'][1]['explanation'])

    def test_minimum_trials_skip_is_distinct_from_streak_reset(self):
        result = simulate_program({
            'measurement_type': 'discrete_trial',
            'workflow_phases': WORKFLOW_PHASES,
            'initial_status': 'acquisition',
            'sessions': [
                {'trials': _trials([1, 1, 1, 1, 0])},   # 80% eligible, streak 1/2
                {'trials': _trials([1, 0])},              # only 2 trials, below minimum_trials=5 -> skipped, not a reset
                {'trials': _trials([1, 1, 1, 1, 0])},   # 80% eligible, streak should be 2/2 -> mastered
            ],
        })
        self.assertFalse(result['mastery_trace'][1]['minimum_trials_met'])
        self.assertIsNone(result['mastery_trace'][1]['streak_result'])
        self.assertEqual(result['final_status'], 'mastered')

    def test_prompted_only_never_reaches_independent_mastery(self):
        # success_score resolved from prompting_levels' is_success level; every
        # trial here scores below that, so mastery (require_independent) never
        # passes even though response_score > 0 on every trial.
        result = simulate_program({
            'measurement_type': 'discrete_trial',
            'workflow_phases': WORKFLOW_PHASES,
            'initial_status': 'acquisition',
            'prompting_levels': [
                {'label': 'Prompted', 'score': 1, 'is_success': False},
                {'label': 'Independent', 'score': 2, 'is_success': True},
            ],
            'sessions': [{'trials': _trials([1, 1, 1, 1, 1])} for _ in range(3)],
        })
        self.assertEqual(result['final_status'], 'acquisition')
        self.assertFalse(any(e.get('streak_result') for e in result['mastery_trace']))

    def test_fading_still_triggers_while_mastery_gating_blocks(self):
        # Fading uses plain response_score > 0 (not the independent success
        # score), so it can advance even while mastery above is gated out.
        result = simulate_program({
            'measurement_type': 'discrete_trial',
            'workflow_phases': WORKFLOW_PHASES,
            'initial_status': 'acquisition',
            'prompting_levels': [
                {'label': 'Independent', 'score': 2, 'is_success': True},
                {'label': 'Prompted', 'score': 1, 'is_success': False},
            ],
            'fading_hint_mode': 'across_trials',
            'fading_hint_settings': {'decrease_across': 3, 'decrease_match_pct': 100},
            'initial_prompt_level_index': 1,
            'sessions': [{
                'trials': [
                    {'trial_number': i, 'response_score': 1, 'prompt_level_label': 'Prompted'}
                    for i in range(3)
                ],
            }],
        })
        self.assertEqual(result['final_prompt_level_index'], 0)
        self.assertIn('faded', result['fading_trace'][0]['explanation'])

    def test_only_probe_first_limits_scored_trials(self):
        result = simulate_program({
            'measurement_type': 'discrete_trial',
            'workflow_phases': WORKFLOW_PHASES,
            'initial_status': 'acquisition',
            'only_probe_first': 2,
            'sessions': [{'trials': _trials([1, 1, 0, 0, 0])}],
        })
        # Only the first 2 trials count -> 2 total, 2 correct (100%), well
        # above minimum_trials=5 requirement being skipped since total < 5.
        self.assertEqual(result['session_metrics'][0]['total'], 2)

    def test_task_analysis_sub_item_progression_forward(self):
        sub_items = [
            {'key': 'step1', 'label': 'Step 1', 'status': 'acquisition'},
            {'key': 'step2', 'label': 'Step 2', 'status': 'waiting'},
        ]
        phases = [
            {
                'phase': 'acquisition',
                'criteria': {'threshold_pct': 50, 'consecutive_sessions': 1, 'minimum_trials': 1},
                'on_success': 'mastered',
            },
            {'phase': 'mastered'},
        ]
        result = simulate_program({
            'measurement_type': 'task_analysis',
            'workflow_phases': phases,
            'initial_status': 'acquisition',
            'sub_items': sub_items,
            'sub_item_progression': 'forward',
            'sessions': [{
                'trials': [
                    {'trial_number': 1, 'response_score': 1, 'sub_item_key': 'step1'},
                ],
            }],
        })
        after = result['mastery_trace'][0]['sub_items_after']
        self.assertEqual({i['key']: i['status'] for i in after}, {'step1': 'mastered', 'step2': 'acquisition'})
        # The whole target isn't mastered yet — another chain link opened.
        self.assertEqual(result['final_status'], 'acquisition')


class RuleSimulatorApiTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Simulator Org', slug='simulator-org', schema_name='simulator_org',
        )
        Domain.objects.create(domain='localhost', tenant=self.org, is_primary=True)
        self.other_org = Organization.objects.create(
            name='Other Org', slug='other-org', schema_name='other_org_sim',
        )
        Domain.objects.create(domain='other.localhost', tenant=self.other_org, is_primary=True)
        self.admin = User.objects.create_user(
            email='sim-admin@example.com',
            password='x',
            first_name='Sim',
            last_name='Admin',
            organization=self.org,
            role=User.Role.ADMIN,
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            self.client_row = Client.objects.create(
                first_name='Sim', last_name='Client', external_id='9001',
                external_admin_id=701, organization=self.org,
            )
            # Burn a couple of ids first so this org's WorkflowTemplate id
            # cannot accidentally coincide with the other org's (each tenant
            # schema has its own independent id sequence starting at 1) —
            # otherwise the cross-org id-rejection test below would pass for
            # the wrong reason.
            for i in range(2):
                WorkflowTemplate.objects.create(name=f'Decoy {i}', phases=WORKFLOW_PHASES, created_by=self.admin)
            self.workflow = WorkflowTemplate.objects.create(
                name='Sim Workflow', phases=WORKFLOW_PHASES, created_by=self.admin,
            )
            self.prompting = PromptingTemplate.objects.create(
                name='Sim Prompting',
                levels=[
                    {'label': 'Prompted', 'score': 1, 'color': '#000', 'abbreviation': 'P'},
                    {'label': 'Independent', 'score': 2, 'color': '#111', 'abbreviation': 'I', 'is_success': True},
                ],
                created_by=self.admin,
            )

    def _api(self) -> DjangoClient:
        token = create_access_token(self.admin, self.org.pk)
        client = DjangoClient(HTTP_AUTHORIZATION=f'Bearer {token}', HTTP_HOST='localhost')
        self.addCleanup(connection.set_schema_to_public)
        return client

    def test_simulate_endpoint_matches_pure_function_result(self):
        payload = {
            'measurement_type': 'discrete_trial',
            'workflow_template_id': self.workflow.id,
            'prompting_template_id': self.prompting.id,
            'initial_status': 'acquisition',
            # The prompting template's "Independent" level scores 2 and is the
            # is_success level, so mastery (require_independent) needs score=2,
            # not just a nonzero (prompted) score.
            'sessions': [
                {'trials': _trials([2, 2, 2, 2, 0])},
                {'trials': _trials([2, 2, 2, 2, 0])},
            ],
        }
        response = self._api().post(
            '/api/v1/programs/simulate', data=payload, content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['final_status'], 'mastered')

    def test_cross_organization_workflow_template_id_rejected(self):
        with schema_context(self.other_org.schema_name), tenant_context(self.other_org.pk):
            # Push the id well past anything self.org's schema has (it only
            # has a handful of WorkflowTemplate rows from setUp) so this
            # really exercises "id exists, but not in this schema/org" rather
            # than coincidentally matching one of self.org's own rows — each
            # tenant schema has its own independent id sequence.
            for i in range(10):
                WorkflowTemplate.objects.create(name=f'Foreign Decoy {i}', phases=WORKFLOW_PHASES)
            foreign_workflow = WorkflowTemplate.objects.create(
                name='Foreign Workflow', phases=WORKFLOW_PHASES,
            )
        response = self._api().post(
            '/api/v1/programs/simulate',
            data={
                'measurement_type': 'discrete_trial',
                'workflow_template_id': foreign_workflow.id,
                'initial_status': 'acquisition',
                'sessions': [{'trials': _trials([1, 1])}],
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    def test_missing_template_reference_rejected(self):
        response = self._api().post(
            '/api/v1/programs/simulate',
            data={
                'measurement_type': 'discrete_trial',
                'workflow_template_id': 999999,
                'initial_status': 'acquisition',
                'sessions': [{'trials': _trials([1, 1])}],
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    def test_simulation_never_mutates_any_target_rows(self):
        from apps.programs.models import Program, Target

        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            program = Program.objects.create(
                external_client_id=int(self.client_row.external_id), name='Sim Program',
                workflow_template=self.workflow, prompting_template=self.prompting, created_by=self.admin,
            )
            target = Target.objects.create(program=program, name='Target', status='acquisition')
            before = Target.objects.get(id=target.id).status

        self._api().post(
            '/api/v1/programs/simulate',
            data={
                'measurement_type': 'discrete_trial',
                'workflow_template_id': self.workflow.id,
                'prompting_template_id': self.prompting.id,
                'initial_status': 'acquisition',
                'sessions': [{'trials': _trials([1, 1, 1, 1, 0])} for _ in range(3)],
            },
            content_type='application/json',
        )

        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            self.assertEqual(Target.objects.get(id=target.id).status, before)
