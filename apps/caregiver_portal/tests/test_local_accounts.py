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

    def test_missing_permissions_and_other_facility_cannot_create(self):
        self.admin.role = 'staff'
        from apps.accounts.models import RolePermission
        RolePermission.objects.create(organization=self.org, role='staff',
            permissions={'caregivers_view': True, 'caregivers_create': False, 'caregivers_edit': False})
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

    def grant_caregiver_permissions(self, role, edit=True):
        from apps.accounts.models import RolePermission
        self.admin.role = role
        self.admin.save(update_fields=['role'])
        RolePermission.objects.update_or_create(organization=self.org, role=role,
            defaults={'permissions': {'caregivers_view': True, 'caregivers_create': edit, 'caregivers_edit': edit}})
        from apps.clients.models import ClientStaffAssignment
        ClientStaffAssignment.objects.get_or_create(client=self.client_row, user=self.admin)

    def test_permission_grants_allow_creation_for_non_admin_roles(self):
        from apps.caregiver_portal.practice_api import caregiver_client_options, list_caregivers
        for role in ['supervisor', 'staff', 'reporting']:
            with self.subTest(role=role):
                self.grant_caregiver_permissions(role)
                self.data.email = f'{role}-parent@example.com'
                user, _ = self.provision()
                self.assertEqual(caregiver_client_options(self.request), [
                    {'id': self.client_row.pk, 'full_name': self.client_row.full_name}])
                self.assertIn(user.pk, [row['id'] for row in list_caregivers(self.request)['items']])

    def test_view_only_can_list_but_cannot_create_or_manage(self):
        from apps.caregiver_portal.practice_api import list_caregivers
        from apps.accounts.schemas import UserUpdateRequest, PasswordSetLinkGenerateRequest
        user, _ = self.provision()
        self.grant_caregiver_permissions('staff', edit=False)
        self.assertEqual(list_caregivers(self.request)['count'], 1)
        with self.assertRaises(HttpError):
            self.provision()
        with self.assertRaises(HttpError):
            accounts.update_user(self.request, user.pk, UserUpdateRequest(is_active=False))
        with self.assertRaises(HttpError):
            accounts.generate_password_set_link(self.request, user.pk, PasswordSetLinkGenerateRequest(
                expires_at=timezone.now() + timedelta(days=1)))

    def test_list_includes_inactive_and_excludes_other_organization(self):
        from apps.caregiver_portal.practice_api import list_caregivers
        user, _ = self.provision()
        user.is_active = False; user.save()
        User.objects.create_user(email='other-parent@example.com', first_name='Other', last_name='Parent',
            role='caregiver', organization=self.other, caregiver_client_id=self.client_row.pk)
        result = list_caregivers(self.request)
        self.assertEqual(result['count'], 1)
        self.assertFalse(result['items'][0]['is_active'])
        self.assertEqual(result['items'][0]['client_id'], self.client_row.pk)
        self.assertEqual(result['items'][0]['invitation_status'], 'invited')
        self.assertEqual(list_caregivers(self.request, offset=25)['items'], [])
        with self.assertRaises(HttpError):
            list_caregivers(self.request, offset=-1)

    def test_permission_grants_allow_non_admin_to_manage_caregiver(self):
        from apps.accounts.schemas import UserUpdateRequest, PasswordSetLinkGenerateRequest
        user, _ = self.provision()
        self.grant_caregiver_permissions('reporting')
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.notifications.service.send_password_set_invite') as invite:
            accounts.generate_password_set_link(self.request, user.pk, PasswordSetLinkGenerateRequest(
                expires_at=timezone.now() + timedelta(days=1)))
            invite.assert_called_once()
            accounts.update_user(self.request, user.pk, UserUpdateRequest(is_active=False))
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_facility_list_and_management_are_scoped(self):
        from apps.caregiver_portal.practice_api import list_caregivers
        from apps.accounts.schemas import UserUpdateRequest
        self.admin.external_admin_id = 101
        self.admin.save(update_fields=['external_admin_id'])
        other = User.objects.create_user(email='other-facility@example.com', first_name='Other', last_name='Parent',
            role='caregiver', organization=self.org, caregiver_client_id=self.client_row.pk, external_admin_id=202)
        self.assertEqual(list_caregivers(self.request)['count'], 0)
        with patch('apps.accounts.step_up.require_step_up'), self.assertRaises(HttpError):
            accounts.update_user(self.request, other.pk, UserUpdateRequest(is_active=False))

    def test_native_scope_cannot_list_or_manage_another_facility(self):
        from apps.caregiver_portal.practice_api import list_caregivers
        from apps.accounts.schemas import UserUpdateRequest
        user = User.objects.create_user(email='facility-parent@example.com', first_name='Other', last_name='Parent',
            role='caregiver', organization=self.org, caregiver_client_id=self.client_row.pk, external_admin_id=202)
        self.assertEqual(list_caregivers(self.request)['count'], 0)
        with patch('apps.accounts.step_up.require_step_up'), self.assertRaises(HttpError):
            accounts.update_user(self.request, user.pk, UserUpdateRequest(is_active=False))

    def set_grants(self, **grants):
        from apps.accounts.models import RolePermission
        from apps.clients.models import ClientStaffAssignment
        self.admin.role = 'staff'; self.admin.save(update_fields=['role'])
        RolePermission.objects.update_or_create(organization=self.org, role='staff', defaults={
            'permissions': {'caregivers_view': True, 'caregivers_create': False,
                            'caregivers_edit': False, 'caregivers_delete': False, **grants}})
        ClientStaffAssignment.objects.get_or_create(client=self.client_row, user=self.admin)

    def test_admin_has_all_caregiver_permissions_even_when_saved_false(self):
        from apps.accounts.models import RolePermission
        from apps.accounts.permissions import get_user_permissions
        keys = ['caregivers_view', 'caregivers_create', 'caregivers_edit', 'caregivers_delete']
        RolePermission.objects.create(organization=self.org, role='admin', permissions=dict.fromkeys(keys, False))
        effective = get_user_permissions(self.admin, self.org)
        self.assertTrue(all(effective[key] for key in keys))

    def test_users_edit_does_not_grant_caregiver_creation(self):
        self.set_grants(admin_users_view=True, admin_users_edit=True)
        with self.assertRaises(HttpError):
            self.provision()

    def test_create_and_edit_are_independent(self):
        from apps.accounts.schemas import UserUpdateRequest
        self.set_grants(caregivers_create=True)
        user, _ = self.provision()
        with self.assertRaises(HttpError):
            accounts.update_user(self.request, user.pk, UserUpdateRequest(first_name='Updated'))
        self.set_grants(caregivers_edit=True)
        accounts.update_user(self.request, user.pk, UserUpdateRequest(first_name='Updated'))
        user.refresh_from_db()
        self.assertEqual(user.first_name, 'Updated')
        self.data.email = 'another-parent@example.com'
        with self.assertRaises(HttpError):
            self.provision()

    def test_delete_preserves_history_and_prevents_reactivation(self):
        from apps.caregiver_portal.practice_api import delete_caregiver, list_caregivers
        from apps.caregiver_portal.models import PracticeAssignment
        from apps.accounts.schemas import UserUpdateRequest
        user, _ = self.provision()
        assignment = PracticeAssignment.objects.create(client=self.client_row, caregiver=user,
            title='Synthetic activity', instructions='Practice safely', due_date=timezone.now().date())
        self.set_grants(caregivers_delete=True)
        with patch('apps.accounts.step_up.require_step_up') as step:
            self.assertEqual(delete_caregiver(self.request, user.pk), (204, None))
        step.assert_called_once()
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.caregiver_deleted_at)
        self.assertTrue(PracticeAssignment.objects.filter(pk=assignment.pk, caregiver=user).exists())
        self.assertEqual(list_caregivers(self.request)['count'], 0)
        self.set_grants(caregivers_edit=True)
        with self.assertRaises(HttpError):
            accounts.update_user(self.request, user.pk, UserUpdateRequest(is_active=True))
        with self.assertRaises(HttpError):
            _scope(SimpleNamespace(user=user, tenant=self.org))

    def test_delete_requires_permission_view_and_matching_boundary(self):
        from apps.caregiver_portal.practice_api import delete_caregiver
        user, _ = self.provision()
        self.set_grants(caregivers_edit=True)
        with self.assertRaises(HttpError):
            delete_caregiver(self.request, user.pk)
        self.set_grants(caregivers_delete=True, caregivers_view=False)
        with self.assertRaises(HttpError):
            delete_caregiver(self.request, user.pk)
        self.set_grants(caregivers_delete=True)
        user.external_admin_id = 999; user.save()
        with patch('apps.accounts.step_up.require_step_up'), self.assertRaises(HttpError):
            delete_caregiver(self.request, user.pk)
        user.external_admin_id = None; user.organization = self.other; user.save()
        with patch('apps.accounts.step_up.require_step_up'), self.assertRaises(HttpError):
            delete_caregiver(self.request, user.pk)
        self.assertTrue(User.objects.get(pk=user.pk).is_active)

    def test_delete_is_a_step_up_action_and_wrong_method_is_rejected(self):
        from apps.accounts.step_up import _action
        _action('/home-practice/caregivers/7', 'DELETE', 'a' * 64)
        with self.assertRaises(HttpError):
            _action('/home-practice/caregivers/7', 'POST', 'a' * 64)

    def test_edit_permission_cannot_modify_account_in_another_organization(self):
        from apps.accounts.schemas import UserUpdateRequest
        user, _ = self.provision()
        self.set_grants(caregivers_edit=True)
        user.organization = self.other; user.save()
        with self.assertRaises(HttpError):
            accounts.update_user(self.request, user.pk, UserUpdateRequest(first_name='Unauthorized'))
        user.refresh_from_db()
        self.assertNotEqual(user.first_name, 'Unauthorized')

    def edit_data(self, **changes):
        from apps.caregiver_portal.practice_schemas import CaregiverUpdateInput
        return CaregiverUpdateInput(**({'email': self.data.email, 'first_name': 'Parent',
            'last_name': 'Updated', 'client_id': self.client_row.pk} | changes))

    def test_edit_email_client_revokes_access_and_preserves_practice_history(self):
        from apps.caregiver_portal.practice_api import update_caregiver, _caregivers
        from apps.caregiver_portal.models import PracticeAssignment
        from apps.accounts.models import PasswordResetLink
        user, token = self.provision()
        _, reset_token = PasswordResetLink.generate(user, expires_at=timezone.now() + timedelta(hours=1))
        activity = PracticeAssignment.objects.create(client=self.client_row, caregiver=user,
            title='Synthetic activity', instructions='Practice safely', due_date=timezone.now().date())
        target = Client.objects.create(first_name='Another', last_name='Synthetic')
        with patch('apps.accounts.step_up.require_step_up') as step, patch('apps.accounts.auth._redis') as redis:
            result = update_caregiver(self.request, user.pk,
                self.edit_data(email='updated-parent@example.com', client_id=target.pk))
        step.assert_called_once()
        redis.return_value.set.assert_called_once()
        self.assertEqual(redis.return_value.set.call_args.args[0], f'dcm:token:revoke_before:{user.pk}')
        user.refresh_from_db(); activity.refresh_from_db()
        self.assertEqual(user.email, 'updated-parent@example.com')
        self.assertEqual(user.caregiver_client_id, target.pk)
        self.assertIsNone(user.external_client_id)
        self.assertEqual(activity.client_id, self.client_row.pk)
        self.assertEqual(activity.caregiver_id, user.pk)
        self.assertFalse(_caregivers(self.client_row).filter(pk=user.pk).exists())
        self.assertTrue(_caregivers(target).filter(pk=user.pk).exists())
        self.assertIsNone(PasswordSetLink.verify(token))
        self.assertIsNone(PasswordResetLink.verify(reset_token))
        self.assertEqual(result['client_id'], target.pk)
        self.assertEqual(_scope(SimpleNamespace(user=user, tenant=self.org))[1], target)

    def test_edit_rejects_duplicate_email_case_insensitively(self):
        from apps.caregiver_portal.practice_api import update_caregiver
        user, _ = self.provision()
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis') as redis:
            with self.assertRaises(HttpError) as raised:
                update_caregiver(self.request, user.pk, self.edit_data(email='ADMIN@example.com'))
        self.assertEqual(raised.exception.status_code, 409)
        redis.assert_not_called()
        user.refresh_from_db()
        self.assertEqual(user.email, self.data.email)

    def test_edit_requires_edit_permission_and_lists_clients_without_create(self):
        from apps.caregiver_portal.practice_api import update_caregiver, caregiver_client_options
        user, _ = self.provision()
        self.set_grants(caregivers_create=True)
        with self.assertRaises(HttpError):
            update_caregiver(self.request, user.pk, self.edit_data())
        self.set_grants(caregivers_edit=True)
        self.assertEqual(caregiver_client_options(self.request)[0]['id'], self.client_row.pk)
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis') as redis:
            update_caregiver(self.request, user.pk, self.edit_data())
        redis.assert_not_called()

    def test_edit_rejects_other_tenant_facility_and_unassigned_client(self):
        from apps.caregiver_portal.practice_api import update_caregiver
        user, _ = self.provision()
        with tenant_context(self.other.pk):
            foreign = Client.objects.create(first_name='Foreign', last_name='Synthetic')
        other_facility = Client.objects.create(first_name='Other facility', last_name='Synthetic', external_admin_id=999)
        unassigned = Client.objects.create(first_name='Unassigned', last_name='Synthetic')
        self.set_grants(caregivers_edit=True)
        for target in [foreign, other_facility, unassigned]:
            with self.subTest(client_id=target.pk), patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis') as redis:
                with self.assertRaises(HttpError):
                    update_caregiver(self.request, user.pk, self.edit_data(client_id=target.pk))
                redis.assert_not_called()
        user.refresh_from_db()
        self.assertEqual(user.caregiver_client_id, self.client_row.pk)

    def test_session_invalidation_failure_leaves_identity_and_links_unchanged(self):
        from apps.caregiver_portal.practice_api import update_caregiver
        from redis.exceptions import ConnectionError
        user, token = self.provision()
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis', side_effect=ConnectionError('Synthetic unavailable')):
            with self.assertRaises(HttpError) as raised:
                update_caregiver(self.request, user.pk, self.edit_data(email='updated-parent@example.com'))
        self.assertEqual(raised.exception.status_code, 503)
        user.refresh_from_db()
        self.assertEqual(user.email, self.data.email)
        self.assertIsNotNone(PasswordSetLink.verify(token))

    def test_email_client_edits_are_step_up_actions(self):
        from apps.accounts.step_up import _action
        _action('/home-practice/caregivers/7', 'PATCH', 'a' * 64)

    def test_relink_updates_external_patient_id_in_same_facility(self):
        from apps.caregiver_portal.practice_api import update_caregiver
        user, _ = self.provision()
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=101)
        self.admin.external_admin_id = 101; self.admin.save()
        user.external_admin_id = 101; user.save()
        self.client_row.external_admin_id = 101; self.client_row.save()
        target = Client.objects.create(first_name='New', last_name='Synthetic', external_id='9005', external_admin_id=101)
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis'):
            update_caregiver(self.request, user.pk, self.edit_data(client_id=target.pk))
        user.refresh_from_db()
        self.assertEqual(user.external_client_id, 9005)
        self.assertEqual(user.external_admin_id, 101)
        self.assertEqual(user.caregiver_client_id, target.pk)

    def test_revoked_caregiver_mfa_challenge_cannot_finish_signin(self):
        from django.test import override_settings
        from apps.accounts.mfa import create_mfa_token, user_from_mfa_token
        user, _ = self.provision()
        with override_settings(JWT_SECRET_KEY='synthetic-mfa-secret-at-least-32-characters', JWT_ALGORITHM='HS256'):
            token = create_mfa_token(user, self.org.pk)
            with patch('apps.accounts.auth.is_token_blocked', return_value=True), self.assertRaises(HttpError):
                user_from_mfa_token(token, self.org.pk)
            with patch('apps.accounts.auth.is_token_blocked', return_value=False):
                resolved, org_id = user_from_mfa_token(token, self.org.pk)
                self.assertEqual(resolved.pk, user.pk)
                self.assertEqual(org_id, self.org.pk)

    def test_optional_contact_details_create_edit_and_list(self):
        from apps.caregiver_portal.practice_schemas import CaregiverCreateInput
        from apps.caregiver_portal.practice_api import update_caregiver, list_caregivers
        self.data = CaregiverCreateInput(email='parent@example.com', first_name='Parent', last_name='Test',
            relationship='parent', phone_number='+1 (202) 555-0100', preferred_contact_method='phone',
            preferred_language=' Spanish ')
        user, _ = self.provision()
        self.assertEqual(user.caregiver_relationship, 'parent')
        self.assertEqual(user.phone_number, '+1 (202) 555-0100')
        self.assertEqual(user.caregiver_preferred_language, 'Spanish')
        row = list_caregivers(self.request)['items'][0]
        self.assertEqual(row['relationship'], 'parent')
        self.assertEqual(row['preferred_contact_method'], 'phone')
        self.assertEqual(row['phone_number'], user.phone_number)
        self.assertEqual(row['preferred_language'], 'Spanish')
        self.assertEqual(row['created_at'], user.created_at)
        self.assertIsNone(row['last_login'])
        with patch('apps.accounts.step_up.require_step_up'), patch('apps.accounts.auth._redis') as redis:
            update_caregiver(self.request, user.pk, self.edit_data(relationship='guardian',
                phone_number='202-555-0101', preferred_contact_method='email', preferred_language='English'))
        redis.assert_not_called()
        user.refresh_from_db()
        self.assertEqual(user.caregiver_relationship, 'guardian')
        self.assertEqual(user.phone_number, '202-555-0101')
        self.assertEqual(user.caregiver_preferred_contact, 'email')
        self.assertEqual(user.caregiver_preferred_language, 'English')
        self.assertFalse(user.is_staff)
        self.assertEqual(user.role, 'caregiver')

    def test_omitted_optional_fields_preserve_existing_values_and_blank_clears(self):
        from apps.caregiver_portal.practice_api import update_caregiver
        user, _ = self.provision()
        user.phone_number = '202-555-0100'
        user.caregiver_relationship = 'grandparent'
        user.caregiver_preferred_contact = 'phone'
        user.caregiver_preferred_language = 'English'
        user.save()
        with patch('apps.accounts.step_up.require_step_up'):
            update_caregiver(self.request, user.pk, self.edit_data())
        user.refresh_from_db()
        self.assertEqual(user.phone_number, '202-555-0100')
        self.assertEqual(user.caregiver_relationship, 'grandparent')
        self.assertEqual(user.caregiver_preferred_contact, 'phone')
        self.assertEqual(user.caregiver_preferred_language, 'English')
        with patch('apps.accounts.step_up.require_step_up'):
            update_caregiver(self.request, user.pk, self.edit_data(relationship='', phone_number='',
                preferred_contact_method='', preferred_language=''))
        user.refresh_from_db()
        self.assertEqual(user.caregiver_relationship, '')
        self.assertEqual(user.phone_number, '')
        self.assertEqual(user.caregiver_preferred_contact, '')
        self.assertEqual(user.caregiver_preferred_language, '')

    def test_contact_details_reject_invalid_choices_and_overlong_values(self):
        from pydantic import ValidationError
        for changes in [dict(relationship='signing_authority'), dict(preferred_contact_method='sms'),
                        dict(phone_number='call me'), dict(phone_number='1' * 21),
                        dict(preferred_language='x' * 65)]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.edit_data(**changes)

    def test_view_exposes_last_login_without_allowing_contact_edits(self):
        from apps.caregiver_portal.practice_api import list_caregivers, update_caregiver
        user, _ = self.provision()
        user.last_login = timezone.now(); user.save()
        self.set_grants()
        row = list_caregivers(self.request)['items'][0]
        self.assertEqual(row['last_login'], user.last_login)
        with self.assertRaises(HttpError):
            update_caregiver(self.request, user.pk, self.edit_data(phone_number='202-555-0100'))
        user.refresh_from_db()
        self.assertEqual(user.phone_number, '')
