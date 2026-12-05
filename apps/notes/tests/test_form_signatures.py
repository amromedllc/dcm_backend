"""Synthetic workflow, retry, evidence integrity and cross-boundary regressions."""
import hashlib
import tempfile
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from ninja.errors import HttpError
from pydantic import ValidationError
from apps.accounts.models import User
from apps.clients.models import Client, ClientStaffAssignment
from apps.notes.models import LessonNote, NoteSignature
from apps.tenants.models import Organization, OrganizationTpmsAdminId
from shared.tenancy import tenant_context
from apps.notes import form_signatures as api
from apps.notes.form_signature_schemas import FormApprovalInput, FormSignInput

PDF = b'%PDF-1.4\nSynthetic form\n%%EOF\n'


class FormSignatureTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic clinic', slug='form-signatures', schema_name='form_signatures')
        self.other = Organization(name='Other clinic', slug='other-forms', schema_name='other_forms')
        Organization.objects.bulk_create([self.org, self.other])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        config = override_settings(CLIENT_DOCUMENT_ROOT=self.storage.name)
        config.enable()
        self.addCleanup(config.disable)
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=101)
        self.admin = self.user('admin', 'admin')
        self.staff = self.user('staff', 'staff')
        self.peer = self.user('peer', 'staff')
        self.caregiver = self.user('caregiver', 'caregiver', external_client_id=9001)
        self.other_caregiver = self.user('other-caregiver', 'caregiver', external_client_id=9002)
        self.client = Client.objects.create(first_name='Synthetic', last_name='Learner', external_id='9001', external_admin_id=101)
        Client.objects.create(first_name='Other', last_name='Learner', external_id='9002', external_admin_id=101)
        ClientStaffAssignment.objects.create(client=self.client, user=self.staff)
        self.note = LessonNote.objects.create(external_client_id=9001, staff=self.staff,
            note_date=date(2026, 12, 4), docuseal_template_id=123, docuseal_submitter_id=456, docuseal_slug='synthetic-slug')
        completed = patch('apps.integrations.docuseal.fetch_submitter_completed_at', return_value=timezone.now())
        completed.start()
        self.addCleanup(completed.stop)

    def user(self, name, role, **kwargs):
        return User.objects.create_user(email=f'{name}@example.test', password='synthetic', first_name=name,
            role=role, **(dict(organization=self.org, external_admin_id=101) | kwargs))

    def request(self, user=None):
        return SimpleNamespace(user=user or self.admin, tenant=self.org, _jwt_payload={'org_id': self.org.pk}, META={})

    def prepare(self, pdf=PDF):
        with patch('apps.notes.form_signatures.download_completed_form', return_value=pdf):
            return api.prepare(self.request(), self.note.pk)

    def approve(self, row):
        api.download_staff(self.request(), self.note.pk, row['id']).close()
        return api.approve_snapshot(self.request(), self.note.pk, row['id'], FormApprovalInput(sha256=row['sha256']))

    def review(self, row, user=None):
        api.portal_download(self.request(user or self.caregiver), row['id']).close()

    def sign(self, row, user=None):
        return api.portal_sign(self.request(user or self.caregiver), row['id'],
            FormSignInput(sha256=row['sha256'], signer_name='Synthetic caregiver', consent=True))

    def denied(self, status, fn, *args):
        with self.assertRaises(HttpError) as raised:
            fn(*args)
        self.assertEqual(raised.exception.status_code, status)

    def test_prepare_retry_and_pending_privacy(self):
        first = self.prepare()
        self.assertEqual(first['id'], self.prepare()['id'])
        self.assertEqual(self.note.form_snapshots.count(), 1)
        self.assertEqual(first['sha256'], hashlib.sha256(PDF).hexdigest())
        self.assertEqual(api.portal_list(self.request(self.caregiver)), [])
        self.denied(404, api.portal_detail, self.request(self.caregiver), first['id'])

    def test_review_approval_signing_and_duplicate_retry(self):
        row = self.prepare()
        self.assertEqual(self.approve(row)['status'], 'awaiting_signature')
        self.denied(409, self.sign, row)
        self.review(row)
        self.assertEqual(self.sign(row)['status'], 'signed')
        self.assertEqual(self.sign(row)['status'], 'signed')
        self.assertEqual(NoteSignature.objects.filter(form_snapshot_id=row['id']).count(), 1)
        self.note.refresh_from_db()
        self.assertEqual(self.note.status, 'draft')

    def test_new_version_preserves_signed_history_and_requires_approval(self):
        first = self.prepare()
        self.approve(first)
        self.review(first)
        self.sign(first)
        second = self.prepare(PDF.replace(b'Synthetic', b'Updated'))
        self.assertEqual(second['version'], 2)
        self.assertEqual(api.portal_detail(self.request(self.caregiver), first['id'])['status'], 'signed')
        self.assertFalse(api.portal_detail(self.request(self.caregiver), first['id'])['is_current'])
        self.denied(404, api.portal_detail, self.request(self.caregiver), second['id'])
        self.approve(second)
        self.review(second)
        self.sign(second)
        self.assertEqual(NoteSignature.objects.filter(note=self.note).count(), 2)

    def test_superseded_unsigned_form_cannot_be_signed(self):
        first = self.prepare()
        self.approve(first)
        self.review(first)
        self.prepare(PDF.replace(b'Synthetic', b'Revised'))
        self.denied(409, self.sign, first)

    def test_client_staff_facility_and_organization_boundaries(self):
        row = self.prepare()
        self.approve(row)
        self.denied(404, api.portal_detail, self.request(self.other_caregiver), row['id'])
        self.denied(403, api.snapshots, self.request(self.peer), self.note.pk)
        self.denied(403, api.approve_snapshot, self.request(self.staff), self.note.pk, row['id'], FormApprovalInput(sha256=row['sha256']))
        for actor in [self.user('wrong-facility', 'caregiver', external_client_id=9001, external_admin_id=202),
                      self.user('wrong-org', 'caregiver', external_client_id=9001, organization=self.other)]:
            self.denied(403, api.portal_detail, self.request(actor), row['id'])
        with tenant_context(self.other.pk):
            self.denied(404, api.snapshots, self.request(), self.note.pk)

    def test_wrong_checksum_and_tampered_storage_are_rejected(self):
        row = self.prepare()
        self.denied(409, api.approve_snapshot, self.request(), self.note.pk, row['id'], FormApprovalInput(sha256='0' * 64))
        self.approve(row)
        snapshot = self.note.form_snapshots.get(pk=row['id'])
        with snapshot.file.open('wb') as handle:
            handle.write(b'tampered')
        self.denied(409, self.review, row)
        self.denied(409, self.sign, row)

    def test_incomplete_and_old_builder_notes_cannot_be_prepared(self):
        with patch('apps.integrations.docuseal.fetch_submitter_completed_at', return_value=None):
            self.denied(409, api.prepare, self.request(), self.note.pk)
        self.note.docuseal_submitter_id = None
        self.note.save()
        self.denied(409, api.prepare, self.request(), self.note.pk)

    def test_consent_is_required(self):
        for value in [False, 1, 'true', None]:
            with self.subTest(consent=value), self.assertRaises(ValidationError):
                FormSignInput(sha256='0' * 64, signer_name='Synthetic', consent=value)

    def test_note_list_reports_latest_signature_status_and_keeps_native_notes(self):
        from apps.notes.api import list_notes
        native = LessonNote.objects.create(external_client_id=9001, staff=self.staff,
            note_date=date(2026, 12, 4), body={'text': 'Synthetic native note'})
        row = self.prepare()
        result = {item['id']: item for item in list_notes(self.request(), client_id=self.client.pk)}
        self.assertIsNone(result[native.pk]['caregiver_form_status'])
        self.assertEqual(result[self.note.pk]['caregiver_form_status'], 'pending_approval')
        self.approve(row)
        self.review(row)
        self.sign(row)
        result = {item['id']: item for item in list_notes(self.request(), client_id=self.client.pk)}
        self.assertEqual(result[self.note.pk]['caregiver_form_status'], 'signed')

    def test_approval_requires_review_and_notifies_only_linked_caregiver(self):
        from apps.caregiver_portal.models import CaregiverNotification
        row = self.prepare()
        self.denied(409, api.approve_snapshot, self.request(), self.note.pk, row['id'], FormApprovalInput(sha256=row['sha256']))
        with self.captureOnCommitCallbacks(execute=True):
            self.approve(row)
        notices = CaregiverNotification.objects.filter(event_type='form_signature_requested')
        self.assertEqual(list(notices.values_list('recipient_id', flat=True)), [self.caregiver.pk])

    def test_relinked_or_disabled_caregiver_loses_access(self):
        row = self.prepare()
        self.approve(row)
        self.review(row)
        self.caregiver.external_client_id = 9002
        self.caregiver.save()
        self.denied(404, self.sign, row)
        self.caregiver.external_client_id = 9001
        self.caregiver.is_active = False
        self.caregiver.save()
        self.denied(403, self.sign, row)

    def test_one_caregiver_signature_per_version(self):
        row = self.prepare()
        self.approve(row)
        self.review(row)
        self.sign(row)
        second = self.user('second-caregiver', 'caregiver', external_client_id=9001)
        self.review(row, second)
        self.denied(409, self.sign, row, second)

    @override_settings(JWT_SECRET_KEY='synthetic-form-signature-test-key-123456', JWT_ALGORITHM='HS256',
                       JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15, AUTH_SESSION_MAX_HOURS=8)
    def test_real_http_jwt_routes_and_consent_validation(self):
        from ninja.testing import TestClient
        from apps.accounts.auth import create_access_token
        staff, portal = TestClient(api.staff_router), TestClient(api.portal_router)
        row = self.prepare()
        self.approve(row)
        with patch('apps.accounts.auth.is_token_blocked', return_value=False), patch('apps.accounts.session_security.enforce_session_activity'):
            admin_header = {'Authorization': f'Bearer {create_access_token(self.admin, self.org.pk)}'}
            caregiver_header = {'Authorization': f'Bearer {create_access_token(self.caregiver, self.org.pk)}'}
            self.assertEqual(staff.get(f'/notes/{self.note.pk}/form-snapshots', headers=admin_header, tenant=self.org).status_code, 200)
            self.assertEqual(staff.get(f'/notes/{self.note.pk}/form-snapshots', headers=caregiver_header, tenant=self.org).status_code, 401)
            self.assertEqual(portal.get('', headers=admin_header, tenant=self.org).status_code, 401)
            self.assertEqual(portal.get(f'/{row["id"]}', headers=caregiver_header, tenant=self.org).status_code, 200)
            self.assertEqual(portal.post(f'/{row["id"]}/sign', headers=caregiver_header, tenant=self.org,
                json={'sha256': row['sha256'], 'signer_name': 'Synthetic', 'consent': False}).status_code, 422)

    def test_snapshot_metadata_cannot_be_rewritten(self):
        from django.core.exceptions import ValidationError
        row = self.prepare()
        snapshot = self.note.form_snapshots.get(pk=row['id'])
        snapshot.sha256 = '0' * 64
        with self.assertRaises(ValidationError):
            snapshot.save()

    def test_snapshot_history_protects_note_from_deletion(self):
        from apps.notes.api import delete_note
        self.prepare()
        self.denied(409, delete_note, self.request(), self.note.pk)

    def test_signature_snapshot_must_belong_to_same_note(self):
        from django.core.exceptions import ValidationError
        row = self.prepare()
        other = LessonNote.objects.create(external_client_id=9001, staff=self.staff,
            note_date=date(2026, 12, 4), body={'text': 'Another synthetic note'})
        with self.assertRaises(ValidationError):
            NoteSignature.objects.create(note=other, form_snapshot_id=row['id'], signer_id=self.caregiver.pk,
                signer_name='Synthetic', signer_role='caregiver', signature_type='caregiver')

    def test_request_requires_an_active_linked_caregiver(self):
        row = self.prepare()
        api.download_staff(self.request(), self.note.pk, row['id']).close()
        self.caregiver.is_active = False
        self.caregiver.save()
        self.denied(409, api.approve_snapshot, self.request(), self.note.pk, row['id'], FormApprovalInput(sha256=row['sha256']))

    def test_native_edits_work_but_snapshotted_notes_cannot_be_rewritten(self):
        from apps.notes.api import update_note
        from apps.notes.schemas import NoteUpdateRequest
        update_note(self.request(), self.note.pk, NoteUpdateRequest(note_date=date(2026, 12, 3)))
        self.note.refresh_from_db()
        self.assertEqual(self.note.note_date, date(2026, 12, 3))
        self.prepare()
        self.denied(409, update_note, self.request(), self.note.pk, NoteUpdateRequest(body={'text': 'Changed'}))

    def test_staff_session_form_options_do_not_require_template_management(self):
        from apps.accounts.models import RolePermission
        from apps.sessions.models import SessionRun
        from apps.integrations.api import get_form_builder_settings, list_docuseal_uploaded_templates
        RolePermission.objects.create(organization=self.org, role='staff', permissions={
            'templates_view': False, 'notes_create': True, 'client_sessions': True})
        session = SessionRun.objects.create(external_client_id=9001, staff=self.staff)
        with patch('apps.integrations.api.list_uploaded_session_note_templates', return_value=[{'id': 123}]) as remote:
            self.assertTrue(get_form_builder_settings(self.request(self.staff), session.pk)['new_enabled'])
            self.assertEqual(list_docuseal_uploaded_templates(self.request(self.staff), session.pk), [{'id': 123}])
            self.denied(403, list_docuseal_uploaded_templates, self.request(self.staff))
            self.denied(403, get_form_builder_settings, self.request(self.staff))
        remote.assert_called_once()

    def test_staff_cannot_load_another_recorders_form_options(self):
        from apps.sessions.models import SessionRun
        from apps.integrations.api import get_form_builder_settings, list_docuseal_uploaded_templates
        session = SessionRun.objects.create(external_client_id=9001, staff=self.peer)
        with patch('apps.integrations.api.list_uploaded_session_note_templates') as remote:
            self.denied(404, get_form_builder_settings, self.request(self.staff), session.pk)
            self.denied(404, list_docuseal_uploaded_templates, self.request(self.staff), session.pk)
        remote.assert_not_called()

    def test_staff_can_fill_own_session_form_without_template_management(self):
        from apps.accounts.models import RolePermission
        from apps.sessions.models import SessionRun
        from apps.integrations.api import start_session_note, SessionNoteStartRequest
        RolePermission.objects.create(organization=self.org, role='staff', permissions={
            'templates_view': False, 'notes_create': True, 'client_sessions': True})
        session = SessionRun.objects.create(external_client_id=9001, staff=self.staff)
        with patch('apps.integrations.api.create_session_note_submission', return_value={'id': 789, 'slug': 'synthetic'}) as remote:
            result = start_session_note(self.request(self.staff), session.pk, SessionNoteStartRequest(template_id=123))
            self.assertEqual(result['template_id'], 123)
        remote.assert_called_once()
        foreign = SessionRun.objects.create(external_client_id=9001, staff=self.peer)
        with patch('apps.integrations.api.create_session_note_submission') as remote:
            self.denied(404, start_session_note, self.request(self.staff), foreign.pk, SessionNoteStartRequest(template_id=123))
        remote.assert_not_called()

    def test_old_builder_session_options_use_note_permissions_and_owned_session(self):
        from apps.accounts.models import RolePermission
        from apps.sessions.models import SessionRun
        from apps.integrations.api import get_old_assigned_notes
        from django.http import HttpResponse
        RolePermission.objects.create(organization=self.org, role='staff', permissions={
            'templates_view': False, 'notes_create': True, 'client_sessions': True})
        session = SessionRun.objects.create(external_client_id=9001, external_appointment_id=777, staff=self.staff)
        with patch('apps.integrations.form_builders.form_builder_mode', return_value='old'), patch(
            'apps.integrations.assigned_notes_client.fetch_assigned_session_notes', return_value=[]) as remote:
            self.assertEqual(get_old_assigned_notes(self.request(self.staff), HttpResponse(), session.pk), [])
        remote.assert_called_once_with(self.staff, 777)

    def old_note(self):
        from apps.sessions.models import SessionRun
        OrganizationTpmsAdminId.objects.filter(admin_id=101).update(form_builder_mode='both')
        session = SessionRun.objects.create(external_client_id=9001, external_appointment_id=123, staff=self.staff)
        self.note.docuseal_template_id = None
        self.note.docuseal_submitter_id = None
        self.note.docuseal_slug = ''
        self.note.old_form_opened_at = timezone.now()
        self.note.session_run = session
        self.note.save()
        return session

    def prepare_old(self, identifier='custom-456-123', pdf=PDF):
        from apps.notes.form_signature_schemas import FormPrepareInput
        with patch('apps.integrations.assigned_notes_client.download_created_session_form', return_value=pdf) as export:
            result = api.prepare(self.request(), self.note.pk, FormPrepareInput(created_note_id=identifier))
            export.assert_called_once_with(self.admin, 123, identifier)
            return result

    def test_old_pdf_review_approval_signature_and_retry(self):
        self.old_note()
        row = self.prepare_old()
        self.assertEqual(row['id'], self.prepare_old()['id'])
        self.assertEqual(row['source_created_note_id'], 'custom-456-123')
        snapshot = self.note.form_snapshots.get(pk=row['id'])
        self.assertIsNone(snapshot.source_submitter_id)
        self.approve(row)
        self.review(row)
        self.assertEqual(self.sign(row)['status'], 'signed')
        self.assertEqual(self.sign(row)['status'], 'signed')

    def test_multiple_completed_forms_have_independent_current_versions(self):
        self.old_note()
        first = self.prepare_old()
        second = self.prepare_old('custom-789-123')  # Identical bytes must not merge different forms.
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(first['id'], self.prepare_old()['id'])
        self.approve(first)
        self.approve(second)
        self.review(first)
        self.sign(first)
        revised = self.prepare_old(pdf=PDF.replace(b'Synthetic', b'Revised'))
        self.assertEqual(revised['version'], 3)
        self.assertFalse(api.portal_detail(self.request(self.caregiver), first['id'])['is_current'])
        self.assertTrue(api.portal_detail(self.request(self.caregiver), second['id'])['is_current'])
        self.review(second)
        self.assertEqual(self.sign(second)['status'], 'signed')

    def test_old_form_policy_assignment_and_session_client_rejections(self):
        session = self.old_note()
        from apps.notes.form_signature_schemas import FormPrepareInput
        data = FormPrepareInput(created_note_id='custom-456-123')
        self.denied(403, api.prepare, self.request(self.peer), self.note.pk, data)
        session.external_client_id = 9002
        session.save()
        self.denied(409, api.prepare, self.request(), self.note.pk, data)
        session.external_client_id = 9001
        session.external_appointment_id = None
        session.save()
        self.denied(409, api.prepare, self.request(), self.note.pk, data)
        OrganizationTpmsAdminId.objects.filter(admin_id=101).update(form_builder_mode='new')
        self.denied(403, api.completed_forms, self.request(), self.note.pk)

    def test_old_form_id_is_immutable_and_required(self):
        from django.core.exceptions import ValidationError
        self.old_note()
        self.denied(409, api.prepare, self.request(), self.note.pk)
        row = self.prepare_old()
        snapshot = self.note.form_snapshots.get(pk=row['id'])
        snapshot.source_created_note_id = 'custom-different-123'
        with self.assertRaises(ValidationError):
            snapshot.save()

    def test_completed_form_ids_exclude_legacy_url_only_results(self):
        self.old_note()
        with patch('apps.integrations.assigned_notes_client.fetch_created_session_forms', return_value=[
                {'id': 'custom-456-123', 'name': 'Synthetic', 'url': 'https://tpms.example.test/form'},
                {'id': None, 'name': 'Legacy', 'url': 'https://tpms.example.test/legacy'},
                {'id': '19-123', 'name': 'Built-in', 'url': 'https://tpms.example.test/builtin'}]):
            rows = api.completed_forms(self.request(), self.note.pk)
        self.assertEqual([row['id'] for row in rows], ['custom-456-123'])

    def test_old_form_list_status_covers_all_prepared_forms(self):
        from apps.notes.api import list_notes
        self.old_note()
        first = self.prepare_old()
        second = self.prepare_old('custom-789-123')
        self.approve(second)
        self.review(second)
        self.sign(second)
        row = next(row for row in list_notes(self.request(), client_id=self.client.pk) if row['id'] == self.note.pk)
        self.assertEqual(row['caregiver_form_status'], 'pending_approval')
        self.assertEqual(row['source'], 'old_form_builder')
        self.approve(first)
        self.review(first)
        self.prepare_old(pdf=PDF.replace(b'Synthetic', b'Revised'))
        self.denied(409, self.sign, first)

    def test_old_export_rechecks_note_session_after_fetch(self):
        session = self.old_note()
        from apps.notes.form_signature_schemas import FormPrepareInput
        def change_session(*args):
            session.external_appointment_id = 999
            session.save()
            return PDF
        with patch('apps.integrations.assigned_notes_client.download_created_session_form', side_effect=change_session):
            self.denied(409, api.prepare, self.request(), self.note.pk, FormPrepareInput(created_note_id='custom-456-123'))
        self.assertEqual(self.note.form_snapshots.count(), 0)

    @override_settings(JWT_SECRET_KEY='synthetic-form-signature-test-key-123456', JWT_ALGORITHM='HS256',
                       JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15, AUTH_SESSION_MAX_HOURS=8)
    def test_old_prepare_body_over_authenticated_route(self):
        from ninja.testing import TestClient
        from apps.accounts.auth import create_access_token
        self.old_note()
        client = TestClient(api.staff_router)
        with patch('apps.accounts.auth.is_token_blocked', return_value=False), patch('apps.accounts.session_security.enforce_session_activity'), patch('apps.integrations.assigned_notes_client.download_created_session_form', return_value=PDF) as export:
            response = client.post(f'/notes/{self.note.pk}/form-snapshots',
                headers={'Authorization': f'Bearer {create_access_token(self.admin, self.org.pk)}'}, tenant=self.org,
                json={'created_note_id': 'custom-456-123'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['source_created_note_id'], 'custom-456-123')
        export.assert_called_once_with(self.admin, 123, 'custom-456-123')

    def test_builtin_export_is_rejected_locally_without_creating_snapshot(self):
        self.old_note()
        from apps.notes.form_signature_schemas import FormPrepareInput
        with patch('apps.integrations.assigned_notes_client.requests.post') as post:
            self.denied(422, api.prepare, self.request(), self.note.pk, FormPrepareInput(created_note_id='19-123'))
            post.assert_not_called()
        self.assertFalse(self.note.form_snapshots.exists())

    def test_old_export_http_errors_pass_through_without_snapshot(self):
        self.old_note()
        from apps.integrations.assigned_notes_client import AssignedNotesError
        from apps.notes.form_signature_schemas import FormPrepareInput
        for status in (401, 403, 404, 409, 422, 429, 503):
            with self.subTest(status=status), patch('apps.integrations.assigned_notes_client.download_created_session_form',
                    side_effect=AssignedNotesError('Synthetic export error', status)):
                self.denied(status, api.prepare, self.request(), self.note.pk,
                            FormPrepareInput(created_note_id='custom-456-123'))
        self.assertFalse(self.note.form_snapshots.exists())
