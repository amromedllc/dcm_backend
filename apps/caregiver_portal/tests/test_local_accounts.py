"""Local caregiver provisioning and auth with synthetic in-memory fixtures."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from ninja.errors import HttpError

from apps.accounts import api as accounts
from apps.accounts.models import User, PasswordSetLink
from apps.accounts.schemas import LoginRequest, PasswordSetLinkSubmitRequest, ForgotPasswordRequest
from apps.caregiver_portal.api import _scope, portal_schedule
from apps.caregiver_portal.practice_api import create_caregiver, _caregivers
from apps.caregiver_portal.practice_schemas import CaregiverCreateInput
from apps.clients.models import Client
from apps.tenants.models import Organization, OrganizationTpmsAdminId
from shared.tenancy import tenant_context


class LocalCaregiverTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic', slug='local', schema_name='local')
        self.other = Organization(name='Other synthetic', slug='other', schema_name='other')
        Organization.objects.bulk_create([self.org, self.other])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.admin = User.objects.create_user(email='admin@example.com', password='synthetic-pass',
            first_name='Local', last_name='Admin', role='admin', organization=self.org)
        self.client_row = Client.objects.create(first_name='Synthetic', last_name='Client')
        self.request = SimpleNamespace(user=self.admin, tenant=self.org, META={})
        self.data = CaregiverCreateInput(email='parent@example.com', first_name='Parent', last_name='Test')

    def provision(self):
        with patch('apps.accounts.step_up.require_step_up') as step, patch('apps.notifications.service.send_password_set_invite') as invite:
            result = create_caregiver(self.request, self.client_row.pk, self.data)
        step.assert_called_once()
        invite.assert_called_once()
        return User.objects.get(pk=result['id']), result['url'].split('token=')[1]

    def test_create_setup_login_and_schedule_without_external_auth(self):
        user, token = self.provision()
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.caregiver_client_id, self.client_row.pk)
        self.assertEqual(list(_caregivers(self.client_row)), [user])
        request = SimpleNamespace(tenant=self.org, META={})
        with patch('apps.accounts.api._issue_tokens', return_value='local-tokens'), patch('apps.accounts.api._mfa_gate', side_effect=lambda org, tokens: tokens), patch('apps.integrations.tpms_auth_client.authenticate_raw') as external:
            result = accounts.submit_password_set_link(request, PasswordSetLinkSubmitRequest(
                token=token, password='synthetic-password', password_confirm='synthetic-password'))
            self.assertEqual(result, 'local-tokens')
            self.assertEqual(accounts.login(request, LoginRequest(email=user.email, password='synthetic-password')), 'local-tokens')
            external.assert_not_called()
        user.refresh_from_db()
        self.assertEqual(_scope(SimpleNamespace(user=user, tenant=self.org))[1], self.client_row)
        self.assertEqual(portal_schedule(SimpleNamespace(user=user, tenant=self.org)), [])
        with self.assertRaises(HttpError):
            accounts.submit_password_set_link(request, PasswordSetLinkSubmitRequest(
                token=token, password='synthetic-password', password_confirm='synthetic-password'))

    def test_non_admin_and_other_facility_cannot_create(self):
        self.admin.role = 'supervisor'
        with self.assertRaises(HttpError) as raised:
            self.provision()
        self.assertEqual(raised.exception.status_code, 403)
        self.admin.role = 'admin'
        self.admin.external_admin_id = 101
        self.client_row.external_admin_id = 202
        self.client_row.save()
        with self.assertRaises(HttpError):
            self.provision()
        self.assertFalse(User.objects.filter(email=self.data.email).exists())

    def test_duplicate_does_not_relink_existing_user(self):
        user, _ = self.provision()
        with self.assertRaises(HttpError) as raised:
            self.provision()
        self.assertEqual(raised.exception.status_code, 409)
        user.refresh_from_db()
        self.assertEqual(user.caregiver_client_id, self.client_row.pk)

    def test_cross_organization_client_and_link_rejected(self):
        with tenant_context(self.other.pk):
            other_client = Client.objects.create(first_name='Other', last_name='Client')
        with patch('apps.accounts.step_up.require_step_up'), self.assertRaises(HttpError):
            create_caregiver(self.request, other_client.pk, self.data)
        user, token = self.provision()
        with self.assertRaises(HttpError):
            _scope(SimpleNamespace(user=user, tenant=self.other))
        with self.assertRaises(HttpError):
            accounts.submit_password_set_link(SimpleNamespace(tenant=self.other), PasswordSetLinkSubmitRequest(
                token=token, password='synthetic-password', password_confirm='synthetic-password'))
        self.assertIsNone(PasswordSetLink.objects.get(user=user).used_at)

    def test_bad_password_inactive_and_facility_binding_rejected(self):
        user, _ = self.provision()
        user.set_password('synthetic-password'); user.save()
        request = SimpleNamespace(tenant=self.org, META={})
        for password, active in [('wrong-password', True), ('synthetic-password', False)]:
            user.is_active = active; user.save()
            with self.assertRaises(HttpError):
                accounts.login(request, LoginRequest(email=user.email, password=password))
        user.is_active = True
        user.external_admin_id = 101; user.save()
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=101, is_active=False)
        with self.assertRaises(HttpError):
            accounts.login(request, LoginRequest(email=user.email, password='synthetic-password'))

    def test_unknown_login_never_calls_therapy_pms_and_caregiver_can_reset(self):
        user, _ = self.provision()
        with patch('apps.integrations.tpms_auth_client.authenticate_raw') as external, self.assertRaises(HttpError):
            accounts.login(SimpleNamespace(tenant=self.org, META={}), LoginRequest(email='unknown@example.com', password='synthetic-password'))
        external.assert_not_called()
        with patch('apps.notifications.service.send_password_reset_email') as send:
            accounts.request_password_reset(SimpleNamespace(tenant=self.org), ForgotPasswordRequest(email=user.email))
        send.assert_called_once()

    def test_ambiguous_clinical_identifier_is_rejected(self):
        user, _ = self.provision()
        Client.objects.create(first_name='Other', last_name='Client', external_id=str(self.client_row.pk))
        with self.assertRaises(HttpError) as raised:
            _scope(SimpleNamespace(user=user, tenant=self.org))
        self.assertEqual(raised.exception.status_code, 403)

    def test_shared_host_password_flows_resolve_local_organization(self):
        import json
        from shared.middleware import _password_flow_org_id
        user, token = self.provision()
        for path, body in [
            ('/api/v1/auth/password-link/' + token, {}),
            ('/api/v1/auth/password-link/set-password', {'token': token}),
            ('/api/v1/auth/password-reset/request', {'email': user.email}),
        ]:
            with self.subTest(path=path.split('/')[-2]):
                self.assertEqual(_password_flow_org_id(SimpleNamespace(path=path, body=json.dumps(body).encode())), self.org.pk)
        self.assertIsNone(_password_flow_org_id(SimpleNamespace(
            path='/api/v1/auth/password-link/pwl_invalid', body=b'')))

    def test_new_endpoint_is_an_allowed_step_up_action(self):
        from apps.accounts.step_up import _action
        _action('/home-practice/clients/31/caregivers', 'POST', 'a' * 64)
        with self.assertRaises(HttpError):
            _action('/home-practice/clients/31/caregivers', 'GET', 'a' * 64)

    def test_local_login_preserves_mfa_gate(self):
        user, _ = self.provision()
        user.set_password('synthetic-password'); user.save()
        with patch('apps.accounts.api._issue_tokens', return_value='tokens'), patch('apps.accounts.api._mfa_gate', return_value='mfa-challenge') as gate:
            result = accounts.login(SimpleNamespace(tenant=self.org, META={}), LoginRequest(
                email=user.email, password='synthetic-password'))
        self.assertEqual(result, 'mfa-challenge')
        gate.assert_called_once_with(self.org, 'tokens')

    def test_password_reset_confirmation_and_replay(self):
        from apps.accounts.models import PasswordResetLink
        from apps.accounts.schemas import PasswordResetConfirmRequest
        user, _ = self.provision()
        _, token = PasswordResetLink.generate(user, expires_at=timezone.now() + timedelta(hours=1))
        data = PasswordResetConfirmRequest(token=token, password='replacement-password', password_confirm='replacement-password')
        request = SimpleNamespace(tenant=self.org)
        with patch('apps.accounts.api._issue_tokens', return_value='tokens'), patch('apps.accounts.api._mfa_gate', side_effect=lambda org, tokens: tokens):
            self.assertEqual(accounts.confirm_password_reset(request, data), 'tokens')
        user.refresh_from_db()
        self.assertTrue(user.check_password('replacement-password'))
        with self.assertRaises(HttpError):
            accounts.confirm_password_reset(request, data)

    def test_schedule_returns_only_linked_client_appointments(self):
        from apps.sessions.models import Appointment
        user, _ = self.provision()
        for identifier in [self.client_row.pk, self.client_row.pk + 1]:
            Appointment.objects.create(external_client_id=identifier, start_time=timezone.now(),
                end_time=timezone.now() + timedelta(hours=1))
        rows = portal_schedule(SimpleNamespace(user=user, tenant=self.org))
        self.assertEqual(len(rows), 1)

    def test_expired_invite_cannot_set_password(self):
        user, token = self.provision()
        PasswordSetLink.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.assertRaises(HttpError):
            accounts.submit_password_set_link(SimpleNamespace(tenant=self.org), PasswordSetLinkSubmitRequest(
                token=token, password='synthetic-password', password_confirm='synthetic-password'))
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

    def test_permission_denial_creates_no_account(self):
        with patch('apps.caregiver_portal.practice_api.require_permission', side_effect=HttpError(403, 'Denied')):
            with self.assertRaises(HttpError):
                create_caregiver(self.request, self.client_row.pk, self.data)
        self.assertFalse(User.objects.filter(email=self.data.email).exists())
