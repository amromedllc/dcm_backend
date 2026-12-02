"""Synthetic workflow, authorization, history and reminder regressions."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from django.db import IntegrityError, transaction
from django.test import TestCase, SimpleTestCase
from django.utils import timezone
from ninja.errors import HttpError
from pydantic import ValidationError
from apps.accounts.models import User, RolePermission
from apps.audit.models import AuditLog
from apps.notifications.models import Notification, NotificationPreference
from apps.tenants.models import Organization
from shared.tenancy import tenant_context, CrossOrganizationReferenceError
from apps.training import api
from apps.training.models import TrainingCourse, TrainingAssignment, TrainingAttempt, CompetencyAssessment, TrainingReminder
from apps.training.reminders import send_organization_reminders
from apps.training.schemas import CourseInput, AttemptInput, AssessmentInput, ProgressInput, AssignInput, ReasonInput, StatusInput


def content(**kwargs):
    return CourseInput(**dict(dict(title='Synthetic onboarding', description='Synthetic training',
        lessons=[{'title': 'Read', 'content': 'Synthetic learning material'}],
        questions=[{'prompt': 'Choose the correct answer', 'options': ['Yes', 'No'], 'correct_option': 0}],
        criteria=['Demonstrates the procedure'], validity_days=365), **kwargs))


class SchemaTests(SimpleTestCase):
    def test_invalid_content(self):
        changes = [dict(title='  '), dict(lessons=[]), dict(pass_percent=101), dict(validity_days=0),
            dict(criteria=[' ']), dict(criteria=['Observe', ' observe ']),
            dict(questions=[{'prompt': 'Q', 'options': ['Same', 'Same'], 'correct_option': 0}]),
            dict(questions=[{'prompt': 'Q', 'options': ['A', 'B'], 'correct_option': 2}])]
        for url in ['javascript:alert(1)', 'http://example.test', 'invalid']:
            changes.append(dict(lessons=[{'title': 'Read', 'content': 'Text', 'resource_url': url}]))
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                content(**change)

    def test_strict_answers_and_observations(self):
        for answer in [True, '0', 0.5]:
            with self.assertRaises(ValidationError):
                AttemptInput(answers=[answer])
        for result in ['false', 1, None]:
            with self.assertRaises(ValidationError):
                AssessmentInput(results=[result])


class TrainingTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic clinic', slug='training', schema_name='training')
        self.other = Organization(name='Other synthetic clinic', slug='other-training', schema_name='other_training')
        Organization.objects.bulk_create([self.org, self.other])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.admin = self.user('admin', 'admin')
        self.supervisor = self.user('supervisor', 'supervisor')
        self.staff = self.user('staff', 'staff')
        self.peer = self.user('peer', 'staff')
        self.other_facility = self.user('other-facility', 'staff', external_admin_id=202)
        self.other_org = self.user('other-org', 'staff', organization=self.other)
        self.today = timezone.localdate()
        self.course = TrainingCourse.objects.create(**content().model_dump(), external_admin_id=101, status='published')
        self.assignment = TrainingAssignment.objects.create(course=self.course, learner=self.staff, due_date=self.today)

    def user(self, name, role, **kwargs):
        return User.objects.create_user(f'{name}@example.test', password='synthetic', role=role,
            **dict(dict(organization=self.org, external_admin_id=101), **kwargs))

    def request(self, user=None):
        return SimpleNamespace(user=user or self.admin, tenant=self.org, _jwt_payload={'org_id': self.org.pk})

    def denied(self, status, func, *args):
        with self.assertRaises(HttpError) as error:
            func(*args)
        self.assertEqual(error.exception.status_code, status)

    def learn(self):
        return api.complete_lesson(self.request(self.staff), self.assignment.pk, ProgressInput(lesson_index=0))

    def quiz(self, answer=0):
        return api.submit_attempt(self.request(self.staff), self.assignment.pk, AttemptInput(answers=[answer]))

    def finish(self):
        self.learn()
        self.quiz()
        return api.assess(self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[True], notes='Synthetic observation'))

    def test_draft_publish_copy_archive_and_immutability(self):
        status, draft = api.create_course(self.request(), content())
        self.assertEqual(status, 201)
        api.edit_course(self.request(), draft['id'], content(title='Revised title'))
        api.course_status(self.request(), draft['id'], StatusInput(status='published'))
        self.denied(409, api.edit_course, self.request(), draft['id'], content())
        _, copy = api.copy_course(self.request(), draft['id'])
        self.assertEqual(copy['status'], 'draft')
        self.assertNotEqual(copy['id'], draft['id'])
        api.course_status(self.request(), draft['id'], StatusInput(status='archived'))
        self.denied(409, api.course_status, self.request(), draft['id'], StatusInput(status='published'))
        self.assertTrue(AuditLog.objects.filter(model='TrainingCourse').exists())

    def test_staff_own_courses_and_no_answer_keys(self):
        TrainingCourse.objects.create(**content(title='Unassigned').model_dump(), external_admin_id=101)
        rows = api.courses(self.request(self.staff))
        self.assertEqual([r['id'] for r in rows], [self.course.pk])
        self.assertNotIn('correct_option', rows[0]['questions'][0])
        self.assertEqual(api.courses(self.request())[1]['questions'][0]['correct_option'], 0)
        self.assertEqual(api.assignments(self.request(self.peer)), [])
        self.assertEqual([r['id'] for r in api.assignments(self.request(self.staff))], [self.assignment.pk])

    def test_people_active_organization_and_facility(self):
        inactive = self.user('inactive', 'staff', is_active=False)
        ids = {p['id'] for p in api.people(self.request())}
        self.assertIn(self.staff.pk, ids)
        self.assertTrue(ids.isdisjoint({inactive.pk, self.other_facility.pk, self.other_org.pk}))
        native = self.user('native', 'admin', external_admin_id=None)
        self.assertEqual([p['id'] for p in api.people(self.request(native))], [native.pk])

    def test_cross_boundary_ids_are_not_found(self):
        with tenant_context(self.other.pk):
            other_course = TrainingCourse.objects.create(**content().model_dump(), external_admin_id=101, status='published')
            other_row = TrainingAssignment.objects.create(course=other_course, learner=self.other_org, due_date=self.today)
        practice_course = TrainingCourse.objects.create(**content().model_dump(), external_admin_id=202, status='published')
        practice_row = TrainingAssignment.objects.create(course=practice_course, learner=self.other_facility, due_date=self.today)
        for course in [other_course, practice_course]:
            self.denied(404, api.copy_course, self.request(), course.pk)
        for row in [other_row, practice_row]:
            self.denied(404, api.cancel, self.request(), row.pk, ReasonInput(reason='Correction'))
        self.assertEqual([r['id'] for r in api.assignments(self.request())], [self.assignment.pk])

    def test_disallowed_roles_rejected_for_all_routes(self):
        calls = [(api.courses, ()), (api.assignments, ()), (api.people, ()), (api.report_csv, ()),
            (api.create_course, (content(),)), (api.edit_course, (self.course.pk, content())),
            (api.copy_course, (self.course.pk,)), (api.course_status, (self.course.pk, StatusInput(status='archived'))),
            (api.assign, (AssignInput(course_id=self.course.pk, learner_id=self.peer.pk, due_date=self.today),)),
            (api.complete_lesson, (self.assignment.pk, ProgressInput(lesson_index=0))),
            (api.submit_attempt, (self.assignment.pk, AttemptInput(answers=[0]))),
            (api.assess, (self.assignment.pk, AssessmentInput(results=[True]))),
            (api.cancel, (self.assignment.pk, ReasonInput(reason='Correction')))]
        for role in ['caregiver', 'reporting', 'sales']:
            actor = self.user(role, role, **({'external_client_id': 901} if role == 'caregiver' else {}))
            for endpoint, args in calls:
                with self.subTest(role=role, endpoint=endpoint.__name__):
                    self.denied(403, endpoint, self.request(actor), *args)

    def test_staff_cannot_manage_even_if_manage_permission_granted(self):
        RolePermission.objects.create(organization=self.org, role='staff', permissions={'training_manage': True})
        self.denied(403, api.create_course, self.request(self.staff), content())
        self.denied(403, api.assess, self.request(self.staff), self.assignment.pk, AssessmentInput(results=[True]))

    def test_permission_denials_and_supervisor_personal_mode(self):
        RolePermission.objects.create(organization=self.org, role='supervisor', permissions={'training_manage': False})
        self.assertEqual(api.assignments(self.request(self.supervisor)), [])
        self.denied(403, api.people, self.request(self.supervisor))
        RolePermission.objects.create(organization=self.org, role='staff', permissions={'training_view': False})
        self.denied(403, api.courses, self.request(self.staff))
        self.denied(403, api.complete_lesson, self.request(self.staff), self.assignment.pk, ProgressInput(lesson_index=0))

    def test_assign_requires_published_course_and_scoped_active_person(self):
        for person in [self.other_facility, self.other_org, self.user('inactive', 'staff', is_active=False)]:
            self.denied(404, api.assign, self.request(), AssignInput(course_id=self.course.pk, learner_id=person.pk, due_date=self.today))
        self.course.status = 'draft'
        self.course.save()
        self.denied(409, api.assign, self.request(), AssignInput(course_id=self.course.pk, learner_id=self.peer.pk, due_date=self.today))
        self.course.status = 'published'
        self.course.save()
        self.denied(400, api.assign, self.request(), AssignInput(course_id=self.course.pk, learner_id=self.peer.pk, due_date=self.today - timedelta(days=1)))

    def test_duplicate_assignment_api_and_database_conflicts(self):
        self.denied(409, api.assign, self.request(), AssignInput(course_id=self.course.pk, learner_id=self.staff.pk, due_date=self.today))
        with self.assertRaises(IntegrityError), transaction.atomic():
            TrainingAssignment.objects.create(course=self.course, learner=self.staff, due_date=self.today)

    def test_notifications_respect_preferences(self):
        _, row = api.assign(self.request(), AssignInput(course_id=self.course.pk, learner_id=self.peer.pk, due_date=self.today))
        self.assertEqual(Notification.objects.get(recipient=self.peer).data, {'url': '/training'})
        api.cancel(self.request(), row['id'], ReasonInput(reason='Reassign'))
        NotificationPreference.objects.create(recipient=self.peer, event_type='training_assigned', web_enabled=False)
        api.assign(self.request(), AssignInput(course_id=self.course.pk, learner_id=self.peer.pk, due_date=self.today))
        self.assertEqual(Notification.objects.filter(recipient=self.peer).count(), 1)

    def test_only_learner_acknowledges_and_takes_quiz(self):
        for actor, status in [(self.admin, 403), (self.peer, 404)]:
            self.denied(status, api.complete_lesson, self.request(actor), self.assignment.pk, ProgressInput(lesson_index=0))
            self.denied(status, api.submit_attempt, self.request(actor), self.assignment.pk, AttemptInput(answers=[0]))
        self.denied(400, api.complete_lesson, self.request(self.staff), self.assignment.pk, ProgressInput(lesson_index=1))
        self.denied(409, api.submit_attempt, self.request(self.staff), self.assignment.pk, AttemptInput(answers=[0]))

    def test_failed_quiz_retry_assessment_completion_history(self):
        self.learn()
        self.learn()
        _, failed = self.quiz(1)
        self.assertFalse(failed['attempts'][0]['passed'])
        self.denied(409, api.assess, self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[True]))
        _, passed = self.quiz()
        self.assertEqual(len(passed['attempts']), 2)
        self.assertIsNone(passed['completed_at'])
        _, row = api.assess(self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[False]))
        self.assertIsNone(row['completed_at'])
        _, row = api.assess(self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[True]))
        self.assertEqual(row['status'], 'completed')
        self.assertEqual(row['expires_on'], self.today + timedelta(days=365))
        self.assertEqual(len(row['assessments']), 2)
        self.assertEqual(TrainingAttempt.objects.count(), 2)
        self.assertEqual(CompetencyAssessment.objects.count(), 2)
        self.denied(409, api.complete_lesson, self.request(self.staff), self.assignment.pk, ProgressInput(lesson_index=0))
        self.denied(409, api.assess, self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[False]))

    def test_quiz_rejects_missing_and_invalid_answers(self):
        self.learn()
        for answers in [[], [0, 1], [-1], [2]]:
            self.denied(400, api.submit_attempt, self.request(self.staff), self.assignment.pk, AttemptInput(answers=answers))
        self.assertEqual(TrainingAttempt.objects.count(), 0)

    def test_exact_quiz_threshold(self):
        self.course.questions *= 3
        self.course.criteria = []
        self.course.pass_percent = 67
        self.course.save()
        self.learn()
        _, row = api.submit_attempt(self.request(self.staff), self.assignment.pk, AttemptInput(answers=[0, 0, 1]))
        self.assertEqual(row['attempts'][0]['score'], 66)
        self.assertFalse(row['attempts'][0]['passed'])
        self.assertIsNone(row['completed_at'])

    def test_assessment_requires_each_criterion_and_no_self_assessment(self):
        self.denied(400, api.assess, self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[True, False]))
        self.assignment.learner = self.supervisor
        self.assignment.save()
        self.denied(403, api.assess, self.request(self.supervisor), self.assignment.pk, AssessmentInput(results=[True]))

    def test_reading_only_course_completes_without_expiry(self):
        self.course.questions = []
        self.course.criteria = []
        self.course.validity_days = None
        self.course.save()
        row = self.learn()
        self.assertEqual(row['status'], 'completed')
        self.assertIsNone(row['expires_on'])

    def test_archive_allows_existing_learner_to_finish(self):
        api.course_status(self.request(), self.course.pk, StatusInput(status='archived'))
        self.finish()
        self.assignment.refresh_from_db()
        self.assertIsNotNone(self.assignment.completed_at)

    def test_cancel_invalidates_and_preserves_evidence(self):
        self.finish()
        self.denied(400, api.cancel, self.request(), self.assignment.pk, ReasonInput(reason=' '))
        row = api.cancel(self.request(), self.assignment.pk, ReasonInput(reason='Observation recorded in error'))
        self.assertEqual(row['status'], 'cancelled')
        self.assertIsNotNone(row['completed_at'])
        self.assertEqual(len(row['assessments']), 1)
        self.denied(409, api.cancel, self.request(), self.assignment.pk, ReasonInput(reason='Again'))
        _, renewal = api.assign(self.request(), AssignInput(course_id=self.course.pk, learner_id=self.staff.pk, due_date=self.today))
        self.assertNotEqual(renewal['id'], self.assignment.pk)
        self.assertIsNone(renewal['completed_at'])

    def test_overdue_and_expiry_boundaries(self):
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(due_date=self.today - timedelta(days=1))
        self.assertEqual(api.assignments(self.request(self.staff))[0]['status'], 'overdue')
        self.finish()
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(expires_on=self.today)
        row = api.assignments(self.request(self.staff))[0]
        self.assertEqual(row['status'], 'completed')
        self.assertTrue(row['renewal_due'])
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(expires_on=self.today - timedelta(days=1))
        self.assertEqual(api.assignments(self.request(self.staff))[0]['status'], 'expired')

    def test_model_cross_organization_validation(self):
        row = TrainingAssignment(organization_id=self.org.pk, course=self.course, learner=self.other_org)
        with self.assertRaises(CrossOrganizationReferenceError):
            row._validate_cross_org_fks()

    def test_reminders_idempotent_and_preferences(self):
        send_organization_reminders()
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(event_type='training_reminder').count(), 1)
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(due_date=self.today - timedelta(days=1))
        NotificationPreference.objects.create(recipient=self.staff, event_type='training_reminder', web_enabled=False)
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 1)
        NotificationPreference.objects.filter(recipient=self.staff).update(web_enabled=True)
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 2)

    def test_reminders_skip_moved_staff_and_superseded_completions(self):
        self.staff.external_admin_id = 202
        self.staff.save()
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 0)
        self.staff.external_admin_id = 101
        self.staff.save()
        self.finish()
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 0)
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(expires_on=self.today + timedelta(days=10))
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.get().kind, 'renewal_due')
        api.assign(self.request(), AssignInput(course_id=self.course.pk, learner_id=self.staff.pk, due_date=self.today + timedelta(days=60)))
        TrainingAssignment.objects.filter(pk=self.assignment.pk).update(expires_on=self.today - timedelta(days=1))
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 1)

    def test_reminder_failure_rolls_back_claim_and_retries(self):
        with patch('apps.training.reminders.Notification.objects.create', side_effect=RuntimeError('Synthetic write failure')):
            with self.assertRaises(RuntimeError):
                send_organization_reminders()
        self.assertFalse(TrainingReminder.objects.exists())
        send_organization_reminders()
        self.assertEqual(TrainingReminder.objects.count(), 1)

    def test_csv_is_scoped_and_escapes_formulas(self):
        self.staff.first_name = '=synthetic'
        self.staff.save()
        response = api.report_csv(self.request(self.staff))
        text = response.content.decode()
        self.assertIn("'=synthetic", text)
        self.assertEqual(len(text.splitlines()), 2)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertIn('Due date', text)

    def test_deadlines_follow_learner_timezone(self):
        from datetime import datetime, timezone as dt_timezone
        from apps.training.dates import learner_today
        self.staff.timezone = 'Asia/Kolkata'
        with patch('apps.training.dates.timezone.now', return_value=datetime(2026, 11, 30, 20, 0, tzinfo=dt_timezone.utc)):
            self.assertEqual(learner_today(self.staff).isoformat(), '2026-12-01')
        self.staff.timezone = 'invalid-zone'
        self.assertEqual(learner_today(self.staff), timezone.localdate())

    def test_http_auth_serialization_and_input_validation(self):
        from ninja.testing import TestClient
        client = TestClient(api.router)
        self.assertEqual(client.get('/courses').status_code, 401)
        self.assertEqual(client.get('/courses', headers={'X-API-Key': 'synthetic-key'}).status_code, 401)
        params = dict(user=self.staff, tenant=self.org, _jwt_payload={'org_id': self.org.pk},
                      headers={'Authorization': 'Bearer synthetic-test-token'})
        # Mock only token verification; endpoint permissions and ORM writes remain real.
        with patch.object(api.jwt_auth, 'authenticate', return_value=self.staff):
            response = client.get('/courses', **params)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('correct_option', response.json()[0]['questions'][0])
            self.assertIsInstance(response.json()[0]['created_at'], str)
            response = client.post(f'/assignments/{self.assignment.pk}/lessons', json={'lesson_index': 0}, **params)
            self.assertEqual(response.status_code, 200)
            response = client.post(f'/assignments/{self.assignment.pk}/attempts', json={'answers': [0]}, **params)
            self.assertEqual(response.status_code, 201)
            self.assertTrue(response.json()['attempts'][0]['passed'])
            response = client.post(f'/assignments/{self.assignment.pk}/attempts', json={'answers': ['0']}, **params)
            self.assertEqual(response.status_code, 422)

    def test_task_establishes_schema_and_row_context(self):
        from apps.training.tasks import send_training_reminders
        with patch('apps.training.tasks.Organization.objects') as orgs, patch('apps.training.tasks.schema_context') as schema, patch('apps.training.tasks.tenant_context') as tenant, patch('apps.training.reminders.send_organization_reminders') as send:
            orgs.filter.return_value.exclude.return_value.iterator.return_value = [self.org]
            send_training_reminders()
            schema.assert_called_once_with(self.org.schema_name)
            tenant.assert_called_once_with(self.org.pk)
            send.assert_called_once_with()
