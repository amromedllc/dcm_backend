"""Synthetic in-memory caregiver inbox, event delivery and boundary checks."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from ninja.errors import HttpError
from ninja.testing import TestClient

from apps.accounts.auth import create_access_token
from apps.accounts.models import User
from apps.clients.models import Client
from apps.sessions.models import Appointment
from apps.tenants.models import Organization
from shared.tenancy import tenant_context
from apps.caregiver_portal import notification_api as inbox, practice_api as practice
from apps.caregiver_portal.models import CaregiverNotification, PracticeAssignment, PracticeSubmission
from apps.caregiver_portal.notifications import notify_practice, create_appointment_reminders
from apps.caregiver_portal.practice_schemas import AssignmentInput, ReviewInput


class CaregiverNotificationTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic', slug='inbox', schema_name='inbox')
        self.other = Organization(name='Other synthetic', slug='other-inbox', schema_name='other_inbox')
        Organization.objects.bulk_create([self.org, self.other])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.client = Client.objects.create(first_name='Synthetic', last_name='Learner')
        self.client_b = Client.objects.create(first_name='Other', last_name='Learner')
        self.admin = User.objects.create_user(email='admin@example.com', first_name='Admin', role='admin', organization=self.org)
        self.caregiver = self.user('parent', self.client.pk)
        self.peer = self.user('peer', self.client.pk)
        self.other_caregiver = self.user('other-parent', self.client_b.pk)

    def user(self, name, client_id):
        return User.objects.create_user(email=f'{name}@example.com', first_name='Synthetic',
            role='caregiver', organization=self.org, caregiver_client_id=client_id)

    def request(self, user=None):
        return SimpleNamespace(user=user or self.caregiver, tenant=self.org)

    def publish(self):
        _, output = practice.publish(self.request(self.admin), self.client.pk, AssignmentInput(
            caregiver_id=self.caregiver.pk, title='Synthetic activity', instructions='Practice safely.',
            due_date=timezone.now().date()))
        return PracticeAssignment.objects.get(pk=output['id'])

    def test_publish_revise_and_review_create_scoped_events_once(self):
        assignment = self.publish()
        self.assertEqual(CaregiverNotification.objects.count(), 1)
        notify_practice(assignment)
        self.assertEqual(CaregiverNotification.objects.count(), 1)
        practice.revise(self.request(self.admin), assignment.pk, AssignmentInput(
            caregiver_id=self.caregiver.pk, title='Updated activity', instructions='New instructions.',
            due_date=timezone.now().date()))
        submission = PracticeSubmission.objects.create(assignment=assignment, practice_date=timezone.now().date(), attempts=2, successes=1)
        practice.review(self.request(self.admin), submission.pk, ReviewInput(feedback='Synthetic feedback'))
        practice.review(self.request(self.admin), submission.pk, ReviewInput(feedback='Synthetic feedback'))
        rows = inbox.list_notifications(self.request())
        self.assertEqual(rows['count'], 3)
        self.assertEqual(rows['unread_count'], 3)
        self.assertEqual({row['event_type'] for row in rows['items']}, {'practice_assigned', 'practice_revised', 'practice_reviewed'})
        self.assertTrue(all(row['href'] == '/portal/home-practice' for row in rows['items']))
        self.assertEqual(inbox.list_notifications(self.request(self.peer))['count'], 0)
        self.assertEqual(inbox.list_notifications(self.request(self.other_caregiver))['count'], 0)

    def test_read_and_read_all_are_idempotent_and_recipient_scoped(self):
        assignment = self.publish()
        notice = CaregiverNotification.objects.get()
        with self.assertRaises(HttpError) as raised:
            inbox.mark_read(self.request(self.peer), notice.pk)
        self.assertEqual(raised.exception.status_code, 404)
        inbox.mark_read(self.request(), notice.pk)
        notice.refresh_from_db(); read_at = notice.read_at
        inbox.mark_read(self.request(), notice.pk)
        notice.refresh_from_db()
        self.assertEqual(notice.read_at, read_at)
        self.assertEqual(inbox.list_notifications(self.request(), unread_only=True)['count'], 0)
        self.assertEqual(inbox.read_all(self.request(self.peer))['updated'], 0)
        self.assertEqual(inbox.read_all(self.request())['updated'], 0)
        self.assertEqual(assignment.caregiver_id, self.caregiver.pk)

    def test_client_relink_hides_old_events_and_stops_old_delivery(self):
        assignment = self.publish()
        self.caregiver.caregiver_client_id = self.client_b.pk; self.caregiver.save()
        self.assertEqual(inbox.list_notifications(self.request())['count'], 0)
        self.assertIsNone(notify_practice(assignment))
        old = CaregiverNotification.objects.get()
        with self.assertRaises(HttpError):
            inbox.mark_read(self.request(), old.pk)
        self.assertEqual(inbox.read_all(self.request())['updated'], 0)
        old.refresh_from_db(); self.assertIsNone(old.read_at)

    def test_other_tenant_and_staff_cannot_read_or_write_inbox(self):
        self.publish()
        notice = CaregiverNotification.objects.get()
        for request in [self.request(self.admin), SimpleNamespace(user=self.caregiver, tenant=self.other)]:
            for action in [lambda: inbox.list_notifications(request), lambda: inbox.mark_read(request, notice.pk), lambda: inbox.read_all(request)]:
                with self.assertRaises(HttpError): action()
        with tenant_context(self.other.pk):
            self.assertEqual(CaregiverNotification.objects.count(), 0)

    def test_appointment_reminders_deduplicate_and_follow_schedule(self):
        now = timezone.now()
        upcoming = Appointment.objects.create(external_client_id=self.client.pk, start_time=now + timedelta(minutes=15), end_time=now + timedelta(hours=1))
        for minutes, status in [(60, 'scheduled'), (-5, 'scheduled'), (10, 'cancelled')]:
            Appointment.objects.create(external_client_id=self.client.pk, start_time=now + timedelta(minutes=minutes), end_time=now + timedelta(hours=2), status=status)
        create_appointment_reminders(); create_appointment_reminders()
        self.assertEqual(CaregiverNotification.objects.count(), 2)
        self.assertEqual(inbox.list_notifications(self.request())['items'][0]['href'], '/portal')
        self.assertEqual(inbox.list_notifications(self.request(self.other_caregiver))['count'], 0)
        upcoming.start_time = now + timedelta(minutes=25); upcoming.save()
        create_appointment_reminders()
        self.assertEqual(CaregiverNotification.objects.count(), 4)

    def test_inactive_deleted_and_wrong_facility_caregivers_get_no_reminder(self):
        self.caregiver.is_active = False; self.caregiver.save()
        self.peer.caregiver_deleted_at = timezone.now(); self.peer.save()
        wrong = self.user('wrong-facility', self.client.pk)
        wrong.external_admin_id = 101; wrong.save()
        now = timezone.now()
        Appointment.objects.create(external_client_id=self.client.pk, start_time=now + timedelta(minutes=15), end_time=now + timedelta(hours=1))
        create_appointment_reminders()
        self.assertEqual(CaregiverNotification.objects.count(), 0)

    def test_events_rollback_with_failed_source_transaction(self):
        from django.db import transaction
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.publish()
                raise RuntimeError('Synthetic rollback')
        self.assertEqual(CaregiverNotification.objects.count(), 0)
        self.assertEqual(PracticeAssignment.objects.count(), 0)

    def test_pagination_and_bulk_read_stay_scoped(self):
        for number in range(27):
            CaregiverNotification.objects.create(client=self.client, recipient=self.caregiver, event_key=f'synthetic:{number}', event_type='practice_assigned', title='Synthetic update')
        CaregiverNotification.objects.create(client=self.client, recipient=self.peer, event_key='synthetic:peer', event_type='practice_assigned', title='Peer update')
        self.assertEqual(len(inbox.list_notifications(self.request())['items']), 25)
        self.assertEqual(len(inbox.list_notifications(self.request(), offset=25)['items']), 2)
        self.assertEqual(inbox.read_all(self.request())['updated'], 27)
        self.assertEqual(inbox.list_notifications(self.request())['unread_count'], 0)
        self.assertEqual(inbox.list_notifications(self.request(self.peer))['unread_count'], 1)
        with self.assertRaises(HttpError): inbox.list_notifications(self.request(), offset=-1)

    @override_settings(JWT_SECRET_KEY='synthetic-notification-tests-secret-123456789', JWT_ALGORITHM='HS256', JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15, AUTH_SESSION_MAX_HOURS=8)
    def test_http_auth_rejects_staff_partner_and_wrong_tenant(self):
        self.publish()
        api = TestClient(inbox.router)
        with patch('apps.accounts.auth.is_token_blocked', return_value=False), patch('apps.accounts.session_security.enforce_session_activity'):
            for actor, expected in [(self.caregiver, 200), (self.admin, 401)]:
                headers = {'Authorization': f'Bearer {create_access_token(actor, self.org.pk)}'}
                response = api.get('', headers=headers, tenant=self.org)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(api.get('', headers=headers, tenant=self.other).status_code, 401)
        self.assertEqual(api.get('', headers={'X-API-Key': 'synthetic-key'}, tenant=self.org).status_code, 401)
