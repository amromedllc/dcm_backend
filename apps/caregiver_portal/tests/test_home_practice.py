"""Synthetic workflow, retry, history and cross-boundary regressions."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone
from ninja.errors import HttpError
from ninja.testing import TestClient
from pydantic import ValidationError

from apps.accounts.models import User, RolePermission
from apps.audit.models import AuditLog
from apps.clients.models import Client, ClientStaffAssignment
from apps.programs.models import Program, Target
from apps.sessions.models import SessionRun, TrialEvent
from apps.tenants.models import Organization, OrganizationTpmsAdminId
from shared.tenancy import tenant_context, CrossOrganizationReferenceError, TenantContextError
from apps.caregiver_portal import practice_api as api
from apps.caregiver_portal.models import PracticeAssignment, PracticeSubmission, PracticeReview
from apps.caregiver_portal.practice_schemas import AssignmentInput, ArchiveInput, SubmissionInput, ReviewInput


class SchemaTests(SimpleTestCase):
    def test_invalid_counts_and_unable_reports(self):
        base = dict(request_id=uuid4(), practice_date='2026-12-02', attempts=5, successes=3)
        for change in [dict(attempts=0), dict(successes=6), dict(successes=-1), dict(attempts=True),
                       dict(successes='3'), dict(successes=1.5), dict(unable_to_practice='false'),
                       dict(unable_to_practice=True), dict(attempts=None), dict(reason='Unexpected reason')]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                SubmissionInput(**(base | change))
        with self.assertRaises(ValidationError):
            SubmissionInput(request_id=uuid4(), practice_date='2026-12-02', unable_to_practice=True, reason='  ')
        valid = SubmissionInput(request_id=uuid4(), practice_date='2026-12-02', unable_to_practice=True, reason='Illness')
        self.assertIsNone(valid.attempts)

    def test_empty_instructions_and_archive_reason(self):
        with self.assertRaises(ValidationError):
            AssignmentInput(caregiver_id=1, title='Activity', instructions='  ', due_date='2026-12-02')
        with self.assertRaises(ValidationError):
            ArchiveInput(reason='  ')


class HomePracticeTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic clinic', slug='practice', schema_name='practice')
        self.other = Organization(name='Other synthetic clinic', slug='other-practice', schema_name='other_practice')
        Organization.objects.bulk_create([self.org, self.other])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=101)
        self.admin = self.user('admin', 'admin')
        self.supervisor = self.user('supervisor', 'supervisor')
        self.staff = self.user('staff', 'staff')
        self.peer = self.user('peer', 'staff')
        self.caregiver = self.user('caregiver', 'caregiver', external_client_id=9001)
        self.other_caregiver = self.user('other-caregiver', 'caregiver', external_client_id=9002)
        self.same_client_caregiver = self.user('same-client-caregiver', 'caregiver', external_client_id=9001)
        self.other_facility = self.user('other-facility', 'supervisor', external_admin_id=202)
        self.other_org = self.user('other-org', 'supervisor', organization=self.other)
        self.client = Client.objects.create(first_name='Synthetic', last_name='Learner', external_id='9001', external_admin_id=101)
        self.client_b = Client.objects.create(first_name='Other', last_name='Learner', external_id='9002', external_admin_id=101)
        ClientStaffAssignment.objects.create(client=self.client, user=self.staff)
        self.program = Program.objects.create(name='Synthetic program', external_client_id=9001)
        self.target = Target.objects.create(program=self.program, name='Synthetic target', measurement_type='discrete_trial')
        self.today = timezone.localdate()
        _, result = api.publish(self.request(), self.client.pk, self.activity())
        self.assignment_id = result['id']

    def user(self, name, role, **kwargs):
        return User.objects.create_user(f'{name}@example.test', password='synthetic', first_name=name, role=role,
            **(dict(organization=self.org, external_admin_id=101) | kwargs))

    def request(self, user=None):
        return SimpleNamespace(user=user or self.admin, tenant=self.org, _jwt_payload={'org_id': self.org.pk})

    def activity(self, **kwargs):
        return AssignmentInput(**(dict(caregiver_id=self.caregiver.pk, title='Request help', instructions='Practice five times.',
            due_date=self.today, program_id=self.program.pk, target_id=self.target.pk) | kwargs))

    def observation(self, **kwargs):
        return SubmissionInput(**(dict(request_id=uuid4(), practice_date=self.today, attempts=5, successes=3, notes='Synthetic observation') | kwargs))

    def submit(self, **kwargs):
        return api.submit(self.request(self.caregiver), self.assignment_id, self.observation(**kwargs))

    def denied(self, status, function, *args, **kwargs):
        with self.assertRaises(HttpError) as error:
            function(*args, **kwargs)
        self.assertEqual(error.exception.status_code, status)

    def test_assignment_options_and_publication_snapshot(self):
        self.user('wrong-facility-caregiver', 'caregiver', external_client_id=9001, external_admin_id=202)
        self.user('wrong-org-caregiver', 'caregiver', external_client_id=9001, organization=self.other)
        self.user('inactive-caregiver', 'caregiver', external_client_id=9001, is_active=False)
        options = api.options(self.request(), self.client.pk)
        self.assertEqual({row['id'] for row in options['caregivers']}, {self.caregiver.pk, self.same_client_caregiver.pk})
        self.assertEqual(options['programs'][0]['targets'][0]['id'], self.target.pk)
        self.program.name = 'Changed program'
        self.program.save()
        self.target.name = 'Changed target'
        self.target.save()
        row = api.portal_assignments(self.request(self.caregiver))['items'][0]
        self.assertEqual(row['program_name'], 'Synthetic program')
        self.assertEqual(row['target_name'], 'Synthetic target')
        self.assertEqual(row['instructions'], 'Practice five times.')

    def test_caregiver_only_sees_assigned_activity_and_reports(self):
        _, report = self.submit()
        for actor in [self.other_caregiver, self.same_client_caregiver]:
            self.assertEqual(api.portal_assignments(self.request(actor))['items'], [])
            self.denied(404, api.portal_submissions, self.request(actor), self.assignment_id)
            self.denied(404, api.submit, self.request(actor), self.assignment_id, self.observation())
        rows = api.portal_submissions(self.request(self.caregiver), self.assignment_id)['items']
        self.assertEqual(rows[0]['id'], report['id'])

    def test_facility_assignment_and_organization_rejections(self):
        self.denied(403, api.staff_assignments, self.request(self.other_org), self.client.pk)
        for actor in [self.peer, self.other_facility]:
            self.denied(404, api.staff_assignments, self.request(actor), self.client.pk)
            self.denied(404, api.staff_submissions, self.request(actor), self.assignment_id)
        with tenant_context(self.other.pk):
            request = SimpleNamespace(user=self.other_org, tenant=self.other, _jwt_payload={'org_id': self.other.pk})
            self.denied(404, api.staff_submissions, request, self.assignment_id)
            self.denied(404, api.archive, request, self.assignment_id, ArchiveInput(reason='Synthetic reason'))
        for change in [dict(external_client_id=9002), dict(external_admin_id=202), dict(organization=self.other)]:
            actor = self.user(f'moved-{len(change)}-{uuid4().hex}', 'caregiver', **(dict(external_client_id=9001) | change))
            self.denied(403 if 'organization' in change or 'external_admin_id' in change else 404,
                        api.portal_submissions, self.request(actor), self.assignment_id)

    def test_staff_can_read_assigned_client_but_cannot_manage(self):
        self.assertEqual(api.staff_assignments(self.request(self.staff), self.client.pk)['count'], 1)
        RolePermission.objects.create(organization=self.org, role='staff', permissions={'client_programs_edit': True})
        for function, args in [(api.options, (self.client.pk,)), (api.publish, (self.client.pk, self.activity())),
                               (api.revise, (self.assignment_id, self.activity())),
                               (api.archive, (self.assignment_id, ArchiveInput(reason='Synthetic reason')))]:
            self.denied(403, function, self.request(self.staff), *args)
        _, report = self.submit()
        self.denied(403, api.review, self.request(self.staff), report['id'], ReviewInput())

    def test_permissions_enforced_for_read_write_and_review(self):
        RolePermission.objects.create(organization=self.org, role='supervisor', permissions={'client_programs_edit': False})
        self.assertFalse(api.staff_assignments(self.request(self.supervisor), self.client.pk)['can_manage'])
        self.denied(403, api.publish, self.request(self.supervisor), self.client.pk, self.activity())
        _, report = self.submit()
        self.denied(403, api.review, self.request(self.supervisor), report['id'], ReviewInput())
        RolePermission.objects.create(organization=self.org, role='staff', permissions={'client_programs': False})
        self.denied(403, api.staff_submissions, self.request(self.staff), self.assignment_id)

    def test_disallowed_roles_cannot_use_staff_or_caregiver_endpoints(self):
        for role in ['reporting', 'sales', 'caregiver']:
            actor = self.caregiver if role == 'caregiver' else self.user(role, role)
            for function, args in [(api.staff_assignments, (self.client.pk,)), (api.options, (self.client.pk,)),
                                   (api.publish, (self.client.pk, self.activity())),
                                   (api.staff_submissions, (self.assignment_id,)),
                                   (api.revise, (self.assignment_id, self.activity())),
                                   (api.archive, (self.assignment_id, ArchiveInput(reason='Synthetic reason'))),
                                   (api.review, (9999, ReviewInput()))]:
                self.denied(403, function, self.request(actor), *args)
        for actor in [self.admin, self.staff]:
            self.denied(403, api.portal_assignments, self.request(actor))
            self.denied(403, api.submit, self.request(actor), self.assignment_id, self.observation())

    def test_invalid_related_ids_and_dates_rejected(self):
        for caregiver in [self.other_caregiver, self.user('bad-facility', 'caregiver', external_client_id=9001, external_admin_id=202),
                          self.user('inactive', 'caregiver', external_client_id=9001, is_active=False)]:
            self.denied(404, api.publish, self.request(), self.client.pk, self.activity(caregiver_id=caregiver.pk))
        other_program = Program.objects.create(name='Other program', external_client_id=9002)
        other_target = Target.objects.create(name='Other target', program=other_program, measurement_type='discrete_trial')
        self.denied(404, api.publish, self.request(), self.client.pk, self.activity(program_id=other_program.pk))
        self.denied(404, api.publish, self.request(), self.client.pk, self.activity(target_id=other_target.pk))
        self.denied(400, api.publish, self.request(), self.client.pk, self.activity(program_id=None))
        self.denied(400, api.publish, self.request(), self.client.pk, self.activity(due_date=self.today - timedelta(days=1)))
        self.denied(400, api.submit, self.request(self.caregiver), self.assignment_id, self.observation(practice_date=self.today + timedelta(days=1)))
        self.denied(400, api.submit, self.request(self.caregiver), self.assignment_id, self.observation(practice_date=self.today - timedelta(days=1)))
        self.client.status = 'inactive'
        self.client.save()
        self.denied(409, api.publish, self.request(), self.client.pk, self.activity())

    def test_submission_retries_are_idempotent_and_conflicting_payloads_rejected(self):
        data = self.observation()
        status, first = api.submit(self.request(self.caregiver), self.assignment_id, data)
        status_retry, retry = api.submit(self.request(self.caregiver), self.assignment_id, data)
        self.assertEqual((status, status_retry), (201, 200))
        self.assertEqual(first['id'], retry['id'])
        self.assertEqual(PracticeSubmission.objects.count(), 1)
        self.denied(409, api.submit, self.request(self.caregiver), self.assignment_id,
                    self.observation(request_id=data.request_id, successes=2))
        api.archive(self.request(), self.assignment_id, ArchiveInput(reason='Finished'))
        self.assertEqual(api.submit(self.request(self.caregiver), self.assignment_id, data)[0], 200)
        self.denied(409, api.submit, self.request(self.caregiver), self.assignment_id, self.observation())

    def test_unable_to_practice_and_missing_reports_are_not_failures(self):
        initial = api.staff_assignments(self.request(), self.client.pk)['items'][0]
        self.assertEqual(initial['submission_count'], 0)
        self.assertNotIn('score', initial)
        _, report = self.submit(unable_to_practice=True, attempts=None, successes=None, reason='Synthetic barrier')
        self.assertIsNone(report['attempts'])
        self.assertIsNone(report['successes'])
        self.assertEqual(SessionRun.objects.count(), 0)
        self.assertEqual(TrialEvent.objects.count(), 0)
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, 'waiting')

    def test_review_queue_feedback_and_immutable_review(self):
        _, report = self.submit()
        self.assertEqual(api.staff_assignments(self.request(), self.client.pk, pending_only=True)['count'], 1)
        self.assertEqual(api.staff_submissions(self.request(), self.assignment_id, pending_only=True)['count'], 1)
        api.review(self.request(self.supervisor), report['id'], ReviewInput(feedback='Thank you. Keep practicing.'))
        api.review(self.request(self.supervisor), report['id'], ReviewInput(feedback='Thank you. Keep practicing.'))
        self.assertEqual(PracticeReview.objects.count(), 1)
        self.assertEqual(api.staff_assignments(self.request(), self.client.pk, pending_only=True)['count'], 0)
        self.assertEqual(api.portal_submissions(self.request(self.caregiver), self.assignment_id)['items'][0]['review']['feedback'], 'Thank you. Keep practicing.')
        self.denied(409, api.review, self.request(), report['id'], ReviewInput(feedback='Changed'))
        self.assertEqual(AuditLog.objects.filter(model='PracticeReview').count(), 1)

    def test_revisions_preserve_instructions_reports_and_reviewability(self):
        _, report = self.submit()
        _, new = api.revise(self.request(), self.assignment_id, self.activity(instructions='Practice twice instead.'))
        old = PracticeAssignment.objects.get(pk=self.assignment_id)
        self.assertIsNotNone(old.archived_at)
        self.assertEqual(old.instructions, 'Practice five times.')
        self.assertEqual((new['version'], new['previous_id']), (2, old.pk))
        self.assertEqual(new['submission_count'], 0)
        self.assertEqual(PracticeSubmission.objects.get(pk=report['id']).assignment_id, old.pk)
        api.review(self.request(), report['id'], ReviewInput(feedback='Reviewed historical practice'))
        self.denied(409, api.revise, self.request(), old.pk, self.activity())
        self.denied(409, api.archive, self.request(), old.pk, ArchiveInput(reason='Again'))
        self.assertEqual(api.portal_assignments(self.request(self.caregiver))['count'], 2)

    def test_pagination_and_pending_count_do_not_count_missing_reports(self):
        for _ in range(21):
            self.submit()
        page = api.portal_submissions(self.request(self.caregiver), self.assignment_id)
        self.assertEqual((page['count'], len(page['items'])), (21, 20))
        self.assertEqual(len(api.staff_submissions(self.request(), self.assignment_id, offset=20)['items']), 1)
        row = api.staff_assignments(self.request(), self.client.pk)['items'][0]
        self.assertEqual((row['pending_count'], row['submission_count']), (21, 21))
        self.denied(400, api.staff_assignments, self.request(), self.client.pk, offset=-1)
        self.denied(400, api.portal_submissions, self.request(self.caregiver), self.assignment_id, offset=-1)

    def test_model_tenant_and_count_constraints(self):
        row = PracticeAssignment.objects.get(pk=self.assignment_id)
        row.caregiver = self.user('cross-org', 'caregiver', external_client_id=9001, organization=self.other)
        with self.assertRaises(CrossOrganizationReferenceError):
            row.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PracticeSubmission.objects.create(assignment_id=self.assignment_id, attempts=2, successes=3, practice_date=self.today)
        with tenant_context(None), self.assertRaises(TenantContextError):
            PracticeAssignment.objects.count()

    def test_http_authentication_and_input_validation(self):
        client = TestClient(api.portal_router)
        self.assertEqual(client.get('/assignments').status_code, 401)
        with patch.object(api.caregiver_auth, 'authenticate', return_value=self.caregiver):
            response = client.post(f'/assignments/{self.assignment_id}/submissions',
                headers={'Authorization': 'Bearer synthetic'}, user=self.caregiver, tenant=self.org,
                json={'request_id': str(uuid4()), 'practice_date': str(self.today), 'attempts': 1, 'successes': 2})
            self.assertEqual(response.status_code, 422)

    @override_settings(JWT_SECRET_KEY='synthetic-home-practice-tests-only-key-123456', JWT_ALGORITHM='HS256',
                       JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15, AUTH_SESSION_MAX_HOURS=8)
    def test_real_jwt_role_tenant_and_facility_gates(self):
        from apps.accounts.auth import create_access_token
        staff = TestClient(api.staff_router)
        portal = TestClient(api.portal_router)
        with patch('apps.accounts.auth.is_token_blocked', return_value=False), \
             patch('apps.accounts.session_security.enforce_session_activity'):
            for actor in [self.admin, self.caregiver]:
                headers = {'Authorization': f'Bearer {create_access_token(actor, self.org.pk)}'}
                staff_response = staff.get(f'/clients/{self.client.pk}/assignments', headers=headers, tenant=self.org)
                portal_response = portal.get('/assignments', headers=headers, tenant=self.org)
                self.assertEqual(staff_response.status_code, 200 if actor == self.admin else 401)
                self.assertEqual(portal_response.status_code, 200 if actor == self.caregiver else 401)
                successful = staff_response if actor == self.admin else portal_response
                self.assertEqual(successful.json()['today'], str(self.today))
                self.assertEqual(successful.json()['items'][0]['assigned_date'], str(self.today))
                wrong_tenant = portal.get('/assignments', headers=headers, tenant=self.other)
                self.assertEqual(wrong_tenant.status_code, 401)
            headers = {'Authorization': f'Bearer {create_access_token(self.caregiver, self.org.pk)}'}
            OrganizationTpmsAdminId.objects.filter(organization=self.org, admin_id=101).update(is_active=False)
            self.assertEqual(portal.get('/assignments', headers=headers, tenant=self.org).status_code, 403)
        self.assertEqual(staff.get(f'/clients/{self.client.pk}/assignments', headers={'X-API-Key': 'synthetic-partner'}, tenant=self.org).status_code, 401)

    @override_settings(JWT_SECRET_KEY='synthetic-home-practice-tests-only-key-123456', JWT_ALGORITHM='HS256',
                       JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15, AUTH_SESSION_MAX_HOURS=8)
    def test_http_publish_submit_retry_review_and_feedback_roundtrip(self):
        from apps.accounts.auth import create_access_token
        staff = TestClient(api.staff_router)
        portal = TestClient(api.portal_router)
        staff_headers = {'Authorization': f'Bearer {create_access_token(self.supervisor, self.org.pk)}'}
        portal_headers = {'Authorization': f'Bearer {create_access_token(self.caregiver, self.org.pk)}'}
        with patch('apps.accounts.auth.is_token_blocked', return_value=False), \
             patch('apps.accounts.session_security.enforce_session_activity'):
            response = staff.post(f'/clients/{self.client.pk}/assignments', headers=staff_headers, tenant=self.org,
                                  json=self.activity().model_dump(mode='json'))
            self.assertEqual(response.status_code, 201)
            assignment_id = response.json()['id']
            payload = self.observation().model_dump(mode='json')
            response = portal.post(f'/assignments/{assignment_id}/submissions', headers=portal_headers,
                                   tenant=self.org, json=payload)
            self.assertEqual(response.status_code, 201)
            report_id = response.json()['id']
            response = portal.post(f'/assignments/{assignment_id}/submissions', headers=portal_headers,
                                   tenant=self.org, json=payload)
            self.assertEqual((response.status_code, response.json()['id']), (200, report_id))
            response = staff.post(f'/submissions/{report_id}/review', headers=staff_headers, tenant=self.org,
                                  json={'feedback': 'Synthetic feedback'})
            self.assertEqual(response.status_code, 200)
            response = portal.get(f'/assignments/{assignment_id}/submissions', headers=portal_headers, tenant=self.org)
            self.assertEqual(response.json()['items'][0]['review']['feedback'], 'Synthetic feedback')

    def test_same_caregiver_loses_access_after_link_or_organization_change(self):
        for field, value in [('external_client_id', 9002), ('external_admin_id', 202), ('organization_id', self.other.pk)]:
            original = getattr(self.caregiver, field)
            setattr(self.caregiver, field, value)
            self.caregiver.save()
            self.denied(404 if field == 'external_client_id' else 403, api.submit,
                        self.request(self.caregiver), self.assignment_id, self.observation())
            setattr(self.caregiver, field, original)
            self.caregiver.save()

    def test_practice_date_uses_caregiver_timezone_at_assignment_boundary(self):
        from datetime import datetime, timezone as dt_timezone
        self.caregiver.timezone = 'America/Los_Angeles'
        self.caregiver.save()
        assigned = datetime(2026, 12, 2, 1, tzinfo=dt_timezone.utc)
        PracticeAssignment.objects.filter(pk=self.assignment_id).update(created_at=assigned)
        with patch('django.utils.timezone.now', return_value=assigned):
            self.submit(practice_date='2026-12-01')
