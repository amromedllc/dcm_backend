"""Synthetic facility connector identity regressions; no live DocuSeal calls."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
from django.test import TestCase, override_settings
from ninja.errors import HttpError
from apps.accounts.models import User
from apps.tenants.models import Organization, OrganizationTpmsAdminId
from apps.integrations.docuseal import _docuseal_account_user, list_uploaded_session_note_templates, create_session_note_submission
from shared.tenancy import tenant_context


@override_settings(DOCUSEAL_BASE_URL='https://forms.example.test')
class FacilityTemplatesTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic', slug='form-account', schema_name='form_account')
        self.other = Organization(name='Other', slug='other-form-account', schema_name='other_form_account')
        Organization.objects.bulk_create([self.org, self.other])
        scope = tenant_context(self.org.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=101)
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=202)
        self.staff = self.user('staff', 'staff')
        self.wrong = self.user('wrong-practice-admin', 'admin', external_admin_id=202)
        self.admin = self.user('facility-admin', 'admin')

    def user(self, name, role, **values):
        return User.objects.create_user(email=f'{name}@example.test', password='synthetic', role=role,
            **(dict(organization=self.org, external_admin_id=101) | values))

    def test_staff_and_supervisor_use_only_their_facility_admin(self):
        supervisor = self.user('supervisor', 'supervisor')
        self.assertEqual(_docuseal_account_user(self.staff).pk, self.admin.pk)
        self.assertEqual(_docuseal_account_user(supervisor).pk, self.admin.pk)
        self.assertEqual(_docuseal_account_user(self.admin).pk, self.admin.pk)

    def test_template_lookup_uses_facility_identity_for_staff(self):
        token = Mock(); token.json.return_value = {'token': 'synthetic-facility-token'}
        templates = Mock(); templates.json.return_value = {'data': [{'id': 123, 'name': 'Synthetic session form'}]}
        with patch('apps.integrations.docuseal.requests.get', side_effect=[token, templates]) as get:
            result = list_uploaded_session_note_templates(self.staff)
        self.assertEqual(result[0]['id'], 123)
        self.assertEqual(get.call_args_list[0].kwargs['params'], {'email': self.admin.email})

    def test_submission_still_records_the_actual_staff_identity(self):
        token = Mock(); token.json.return_value = {'token': 'synthetic-facility-token'}
        response = Mock(); response.json.return_value = [{'id': 456, 'slug': 'synthetic', 'embed_src': 'https://forms.example.test/s/synthetic'}]
        with patch('apps.integrations.docuseal.requests.get', return_value=token), patch('apps.integrations.docuseal.requests.post', return_value=response) as post:
            create_session_note_submission(self.staff, 123, '10')
        self.assertEqual(post.call_args.kwargs['json']['submitters'][0]['email'], self.staff.email)

    def test_inactive_or_other_facility_admin_is_never_used(self):
        self.admin.is_active = False
        self.admin.save()
        self.assertEqual(_docuseal_account_user(self.staff).pk, self.staff.pk)
        self.assertNotEqual(_docuseal_account_user(self.staff).pk, self.wrong.pk)

    def test_foreign_organization_and_unmapped_facility_are_rejected(self):
        self.staff.organization = self.other
        with self.assertRaises(HttpError):
            _docuseal_account_user(self.staff)
        self.staff.organization = self.org
        self.staff.external_admin_id = 999
        with self.assertRaises(HttpError):
            _docuseal_account_user(self.staff)

    def test_native_accounts_do_not_use_a_tpms_facility_admin(self):
        native = self.user('native-staff', 'staff', external_admin_id=None)
        self.assertEqual(_docuseal_account_user(native).pk, native.pk)
        admin = self.user('native-admin', 'admin', external_admin_id=None)
        self.assertEqual(_docuseal_account_user(native).pk, admin.pk)

    def test_provider_failure_is_not_reported_as_an_empty_catalog(self):
        import requests
        with patch('apps.integrations.docuseal.requests.get', side_effect=requests.Timeout):
            with self.assertRaises(HttpError) as error:
                list_uploaded_session_note_templates(self.staff)
        self.assertEqual(error.exception.status_code, 503)

    def test_administrator_from_another_tenant_is_not_a_connector_fallback(self):
        self.admin.is_active = False
        self.admin.save()
        self.user('foreign-tenant-admin', 'admin', organization=self.other)
        self.assertEqual(_docuseal_account_user(self.staff).pk, self.staff.pk)

    def test_nullable_staff_organization_requires_a_verified_facility_mapping(self):
        self.staff.organization = None
        self.assertEqual(_docuseal_account_user(self.staff).pk, self.admin.pk)
        with tenant_context(self.other.pk), self.assertRaises(HttpError):
            _docuseal_account_user(self.staff)

    def test_template_service_failure_is_a_retryable_error(self):
        import requests
        token = Mock(); token.json.return_value = {'token': 'synthetic-facility-token'}
        templates = Mock(); templates.raise_for_status.side_effect = requests.HTTPError('upstream-body')
        with patch('apps.integrations.docuseal.requests.get', side_effect=[token, templates]):
            with self.assertRaises(HttpError) as error:
                list_uploaded_session_note_templates(self.staff)
        self.assertEqual(error.exception.status_code, 502)
        self.assertNotIn('upstream-body', error.exception.message)
