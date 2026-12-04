"""
GET /notes?session_run_id= — filters notes down to the ones linked to one
session run, powering the session panel's "view the note filled for this
session" link-back.
"""
from datetime import date
from unittest.mock import patch
from django.utils import timezone

from django.test import TestCase
from django_tenants.utils import schema_context

from apps.accounts.models import User
from apps.notes.models import LessonNote, NoteTemplate
from apps.sessions.models import SessionRun
from apps.tenants.models import Organization
from shared.tenancy import tenant_context


class SessionNoteFilterTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='SF Org', slug='sf-org', schema_name='sf_org',
        )
        self.staff = User.objects.create_user(
            email='sf-staff@example.com', password='x', first_name='S', last_name='F',
            organization=self.org, role=User.Role.STAFF,
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            self.tmpl = NoteTemplate.objects.create(name='Plain', fields=[])
            self.session_a = SessionRun.objects.create(external_client_id=1, staff=self.staff)
            self.session_b = SessionRun.objects.create(external_client_id=1, staff=self.staff)
            self.note_a = LessonNote.objects.create(
                external_client_id=1, staff=self.staff, template=self.tmpl,
                session_run=self.session_a, note_date=date(2026, 5, 1),
            )
            self.note_unlinked = LessonNote.objects.create(
                external_client_id=1, staff=self.staff, template=self.tmpl,
                note_date=date(2026, 5, 1),
            )

    def test_filters_to_the_linked_session_only(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            from apps.notes.api import list_notes

            class FakeRequest:
                user = self.staff

            result = list_notes(FakeRequest(), session_run_id=self.session_a.id)
            self.assertEqual([r['id'] for r in result], [self.note_a.id])

    def test_no_match_for_a_different_session(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            from apps.notes.api import list_notes

            class FakeRequest:
                user = self.staff

            result = list_notes(FakeRequest(), session_run_id=self.session_b.id)
            self.assertEqual(result, [])

    def test_opened_external_form_is_visible_but_empty_tracker_is_hidden(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            from apps.notes.api import list_notes
            from types import SimpleNamespace

            external = LessonNote.objects.create(
                external_client_id=1, staff=self.staff, session_run=self.session_b,
                note_date=date(2026, 5, 1), old_form_opened_at=timezone.now(),
                old_form_name='Synthetic session form',
                old_form_url='https://forms.example.test/synthetic-form',
            )
            tracker = LessonNote.objects.create(
                external_client_id=1, staff=self.staff, note_date=date(2026, 5, 1),
            )
            with patch('apps.notes.api._require_notes_read'):
                result = list_notes(SimpleNamespace(user=self.staff))
            by_id = {row['id']: row for row in result}
            self.assertIn(external.id, by_id)
            self.assertNotIn(tracker.id, by_id)
            self.assertEqual(by_id[external.id]['source'], 'old_form_builder')
            self.assertEqual(by_id[external.id]['form_url'], 'https://forms.example.test/synthetic-form')
            self.assertEqual(by_id[external.id]['template_name'], 'Synthetic session form')
            self.assertEqual(by_id[external.id]['status'], 'draft')
            self.assertIsNone(by_id[external.id]['submitted_at'])

    def test_external_notes_preserve_staff_and_client_filters(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            from apps.notes.api import list_notes
            from types import SimpleNamespace

            own = LessonNote.objects.create(
                external_client_id=1, staff=self.staff, note_date=date(2026, 5, 1),
                docuseal_template_id=123,
            )
            other_staff = LessonNote.objects.create(
                external_client_id=1, staff=None, note_date=date(2026, 5, 1),
                old_form_opened_at=timezone.now(),
            )
            other_client = LessonNote.objects.create(
                external_client_id=2, staff=self.staff, note_date=date(2026, 5, 1),
                old_form_opened_at=timezone.now(),
            )
            with patch('apps.notes.api._require_notes_read'), patch(
                'apps.notes.api.client_identifier_aliases', return_value=[1],
            ):
                result = list_notes(SimpleNamespace(user=self.staff), client_id=1)
            ids = {row['id'] for row in result}
            self.assertIn(own.id, ids)
            self.assertNotIn(other_staff.id, ids)
            self.assertNotIn(other_client.id, ids)
            self.assertEqual(next(row for row in result if row['id'] == own.id)['source'], 'docuseal')
