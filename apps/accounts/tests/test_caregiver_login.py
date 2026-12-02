"""
Caregiver/client-portal login: the login-dispatch fix and the
role-partitioned JWT auth that makes it structural rather than a one-off
patch. See project memory / plan notes for the pre-existing bug this
closes — a TPMS client-portal (account_type='Client') login previously got
its patient id misread as an employee id and silently bound to the
practice with role='staff'.
"""
from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError
from django.test import TestCase
from django_tenants.utils import schema_context
from django.utils import timezone
from ninja.errors import HttpError

from apps.accounts.api import login
from apps.accounts.auth import JWTAuth, CaregiverJWTAuth, create_access_token, decode_token
from apps.accounts.models import User
from apps.accounts.schemas import LoginRequest
from apps.clients.models import Client
from apps.integrations.models import PullJob
from apps.integrations.tpms_auth_client import account_type_of, normalize_client_portal_payload, TpmsAuthError
from apps.tenants.models import Organization, OrganizationTpmsAdminId
from shared.tenancy import tenant_context


# Real payloads captured against production TherapyPMS this session.
STAFF_LOGIN_PAYLOAD = {
    'status': 'success', 'account_type': 'Provider', 'message': 'Provider logged in',
    'access_token': 'Bearer staff.jwt.token', 'admin_id': 501,
    'first_name': 'Jane', 'last_name': 'Smith', 'email': 'jane@example.com',
    'employee_type': 'RBT', 'is_admin': False,
}

CLIENT_PORTAL_LOGIN_PAYLOAD = {
    'status': 'success', 'account_type': 'Client', 'message': 'Client successfully logged in',
    'access_token': 'Bearer eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.client.jwt.token',
    'token_type': 'Bearer', 'has_sibling': True,
    'user': {'id': 13086, 'client_full_name': 'Antony  R', 'email': 'anto@amromed.org'},
    'tabs': {'main_tabs': ['My Schedule', 'My Calendar', 'My Info', 'My Invoice'],
             'my_info_tabs': ['Patient Info', 'Documents']},
}


class FakeRequest:
    def __init__(self, tenant):
        self.tenant = tenant


class TpmsPayloadNormalizationTests(TestCase):
    """Pure-function tests, no DB — the direct regression test for the
    original bug: a client-portal payload must never resolve as staff."""

    def test_account_type_of_client_portal(self):
        self.assertEqual(account_type_of(CLIENT_PORTAL_LOGIN_PAYLOAD), 'client')

    def test_account_type_of_staff(self):
        self.assertEqual(account_type_of(STAFF_LOGIN_PAYLOAD), 'provider')

    def test_normalize_client_portal_payload_extracts_patient_id_not_employee_id(self):
        profile = normalize_client_portal_payload('fallback@example.com', CLIENT_PORTAL_LOGIN_PAYLOAD)
        self.assertEqual(profile.external_client_id, 13086)
        self.assertEqual(profile.email, 'anto@amromed.org')
        # double-space in "Antony  R" must not produce an empty last_name
        self.assertEqual(profile.first_name, 'Antony')
        self.assertEqual(profile.last_name, 'R')
        self.assertTrue(profile.has_sibling)
        self.assertFalse(hasattr(profile, 'external_admin_id'))
        self.assertFalse(hasattr(profile, 'external_employee_id'))

    def test_normalize_client_portal_payload_missing_id_raises(self):
        with self.assertRaises(TpmsAuthError):
            normalize_client_portal_payload('fallback@example.com', {'account_type': 'Client', 'user': {}})


class LoginDispatchTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Test Org Caregiver', slug='test-org-caregiver', schema_name='test_org_caregiver',
        )
        OrganizationTpmsAdminId.objects.create(organization=self.org, admin_id=501)
        self.request = FakeRequest(tenant=self.org)

    def _caregiver_account(self):
        return User.objects.create_user(email='local-parent@example.com', password='synthetic-password',
            first_name='Synthetic', last_name='Parent', role=User.Role.CAREGIVER,
            external_client_id=13086, external_admin_id=501, organization=self.org)

    def _login(self, payload):
        # External payloads cannot create or change local identities anymore.
        with patch('apps.integrations.tpms_auth_client.authenticate_raw') as external:
            result = login(self.request, LoginRequest(email='local-parent@example.com', password='synthetic-password'))
            external.assert_not_called()
            return result

    def test_client_portal_login_never_yields_staff_role(self):
        """Core regression test for the pre-existing bug."""
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            Client.objects.create(
                first_name='Antony', last_name='R', external_id='13086',
                external_admin_id=501, organization=self.org,
            )
            self._caregiver_account()
            tokens = self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)
            self.assertEqual(tokens.role, User.Role.CAREGIVER)
            user = User.objects.get(id=tokens.user_id)
            self.assertEqual(user.role, User.Role.CAREGIVER)
            self.assertEqual(user.external_client_id, 13086)
            self.assertIsNone(user.external_employee_id)
            self.assertEqual(user.external_admin_id, 501)

    def test_client_login_queues_incremental_sync_after_initial_manual_sync(self):
        facility = OrganizationTpmsAdminId.objects.get(organization=self.org, admin_id=501)
        facility.integration_platform = Organization.IntegrationPlatform.THERAPY_PMS
        facility.last_appointment_sync_at = timezone.now()
        facility.save(update_fields=['integration_platform', 'last_appointment_sync_at'])
        with (
            schema_context(self.org.schema_name),
            tenant_context(self.org.pk),
            patch('apps.integrations.tasks.run_pull_job.delay') as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            Client.objects.create(
                first_name='Antony', last_name='R', external_id='13086',
                external_admin_id=501, organization=self.org,
            )
            self._caregiver_account()
            tokens = self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)
            self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)

        dispatch.assert_called_once()
        job = PullJob.objects.get(job_type=PullJob.JobType.APPOINTMENTS)
        self.assertTrue(job.params['auto_sync'])
        self.assertEqual(job.params['facility_admin_id'], 501)
        self.assertEqual(job.params['updated_after'], facility.last_appointment_sync_at.isoformat())
        today = timezone.localdate()
        try:
            expected_from_date = today.replace(year=today.year - 1)
        except ValueError:
            expected_from_date = today.replace(year=today.year - 1, day=28)
        self.assertEqual(job.params['from_date'], expected_from_date.isoformat())
        self.assertEqual(job.params['to_date'], (today + timedelta(days=90)).isoformat())
        self.assertEqual(tokens.role, User.Role.CAREGIVER)

    def test_client_login_queues_first_sync_without_initial_manual_pull(self):
        facility = OrganizationTpmsAdminId.objects.get(organization=self.org, admin_id=501)
        facility.integration_platform = Organization.IntegrationPlatform.THERAPY_PMS
        facility.save(update_fields=['integration_platform'])
        with (
            schema_context(self.org.schema_name),
            tenant_context(self.org.pk),
            patch('apps.integrations.tasks.run_pull_job.delay') as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            Client.objects.create(
                first_name='Antony', last_name='R', external_id='13086',
                external_admin_id=501, organization=self.org,
            )
            self._caregiver_account()
            self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)

        job = PullJob.objects.get(job_type=PullJob.JobType.APPOINTMENTS)
        dispatch.assert_called_once_with(job_id=job.id, org_id=self.org.pk)
        self.assertEqual(job.params['facility_admin_id'], 501)
        self.assertIsNone(job.params['updated_after'])

    def test_provider_login_queues_incremental_sync_after_initial_manual_sync(self):
        facility = OrganizationTpmsAdminId.objects.get(organization=self.org, admin_id=501)
        facility.integration_platform = Organization.IntegrationPlatform.THERAPY_PMS
        facility.last_appointment_sync_at = timezone.now()
        facility.save(update_fields=['integration_platform', 'last_appointment_sync_at'])
        provider = User.objects.create_user(
            email='provider@example.com',
            password='secret-pass',
            first_name='Pat',
            last_name='Provider',
            role=User.Role.STAFF,
            external_admin_id=501,
            external_employee_id=2956,
            organization=self.org,
        )
        with (
            schema_context(self.org.schema_name),
            tenant_context(self.org.pk),
            patch('apps.integrations.tasks.run_pull_job.delay') as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            tokens = login(
                self.request,
                LoginRequest(email=provider.email, password='secret-pass'),
            )

        dispatch.assert_called_once()
        self.assertEqual(tokens.user_id, provider.pk)
        self.assertTrue(PullJob.objects.get(job_type=PullJob.JobType.APPOINTMENTS).params['auto_sync'])

    def test_staff_login_with_local_password_works(self):
        """Staff/provider login no longer goes through TherapyPMS at all —
        it authenticates locally against a password set via an admin-issued
        password-set link (see submit_password_set_link)."""
        staff = User.objects.create_user(
            email='jane@example.com', password='secret-pass',
            first_name='Jane', last_name='Smith', role=User.Role.STAFF,
            external_admin_id=501, organization=self.org,
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            tokens = login(self.request, LoginRequest(email='jane@example.com', password='secret-pass'))
            self.assertEqual(tokens.role, User.Role.STAFF)
            self.assertEqual(tokens.user_id, staff.id)

    def test_client_portal_login_without_local_client_row_is_403(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            self._caregiver_account()
            with self.assertRaises(HttpError) as raised:
                self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)
            self.assertEqual(raised.exception.status_code, 403)

    def test_superuser_can_login_with_local_password(self):
        superuser = User.objects.create_superuser(
            email='super@example.com',
            password='secret-pass',
            first_name='Super',
            last_name='Admin',
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            tokens = login(self.request, LoginRequest(email=superuser.email, password='secret-pass'))

            self.assertEqual(tokens.user_id, superuser.id)
            self.assertEqual(tokens.role, User.Role.ADMIN)
            self.assertTrue(decode_token(tokens.access_token)['is_superuser'])

    def test_local_staff_user_bound_to_practice_can_login(self):
        local_user = User.objects.create_user(
            email='local@example.com',
            password='secret-pass',
            first_name='Local',
            last_name='User',
            role=User.Role.ADMIN,
            external_admin_id=501,  # matches self.org's OrganizationTpmsAdminId
            organization=self.org,
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            tokens = login(self.request, LoginRequest(email=local_user.email, password='secret-pass'))
            self.assertEqual(tokens.user_id, local_user.id)

    def test_local_staff_user_not_bound_to_this_practice_is_401(self):
        """Tenant binding (C-01's local-auth equivalent) — a local password
        alone isn't enough; the user must belong to one of this tenant's
        mapped TPMS practices, same as the old TPMS-proxied check did."""
        local_user = User.objects.create_user(
            email='local@example.com',
            password='secret-pass',
            first_name='Local',
            last_name='User',
            role=User.Role.ADMIN,
            external_admin_id=999,  # not in self.org's tpms_admin_ids
            organization=self.org,
        )
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            with self.assertRaises(HttpError) as ctx:
                login(self.request, LoginRequest(email=local_user.email, password='secret-pass'))
            self.assertEqual(ctx.exception.status_code, 401)

    def test_client_portal_login_wrong_practice_is_403(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            Client.objects.create(first_name='Synthetic', last_name='Client', external_id='13086',
                                  external_admin_id=999, organization=self.org)
            self._caregiver_account()
            with self.assertRaises(HttpError) as raised:
                self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)
            self.assertEqual(raised.exception.status_code, 403)

    def test_external_payload_cannot_provision_staff(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            with self.assertRaises(HttpError) as raised:
                self._login({**STAFF_LOGIN_PAYLOAD, 'account_type': 'something_unforeseen'})
            self.assertEqual(raised.exception.status_code, 401)
            self.assertFalse(User.objects.filter(email='local-parent@example.com').exists())

    def test_staff_login_blocked_if_email_already_caregiver(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            user = self._caregiver_account()
            with self.assertRaises(HttpError):
                login(self.request, LoginRequest(email=user.email, password='incorrect-password'))
            user.refresh_from_db()
            self.assertEqual(user.role, User.Role.CAREGIVER)

    def test_caregiver_login_blocked_if_email_already_staff(self):
        with schema_context(self.org.schema_name), tenant_context(self.org.pk):
            user = User.objects.create_user(email='local-parent@example.com', password='staff-password',
                first_name='Synthetic', last_name='Staff', role=User.Role.STAFF,
                external_admin_id=501, organization=self.org)
            with self.assertRaises(HttpError):
                self._login(CLIENT_PORTAL_LOGIN_PAYLOAD)
            user.refresh_from_db()
            self.assertEqual(user.role, User.Role.STAFF)


class UserModelConstraintTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Test Org Constraint', slug='test-org-constraint', schema_name='test_org_constraint',
        )

    def test_staff_role_with_client_link_rejected(self):
        with self.assertRaises(IntegrityError):
            User.objects.create(
                email='bad@example.com', role=User.Role.STAFF, external_client_id=123,
                organization=self.org,
            )

    def test_caregiver_role_without_client_link_rejected(self):
        with self.assertRaises(IntegrityError):
            User.objects.create(
                email='bad2@example.com', role=User.Role.CAREGIVER, external_client_id=None,
                organization=self.org,
            )


class RolePartitionedAuthTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Test Org Auth', slug='test-org-auth', schema_name='test_org_auth',
        )
        self.staff = User.objects.create(
            email='staff@example.com', role=User.Role.STAFF, organization=self.org,
        )
        self.caregiver = User.objects.create(
            email='caregiver@example.com', role=User.Role.CAREGIVER,
            external_client_id=13086, organization=self.org,
        )

    def _request(self):
        return FakeRequest(tenant=self.org)

    def test_staff_jwt_rejected_by_caregiver_auth(self):
        token = create_access_token(self.staff, self.org.pk)
        self.assertIsNone(CaregiverJWTAuth().authenticate(self._request(), token))

    def test_caregiver_jwt_rejected_by_default_jwt_auth(self):
        token = create_access_token(self.caregiver, self.org.pk)
        self.assertIsNone(JWTAuth().authenticate(self._request(), token))

    def test_caregiver_jwt_accepted_by_caregiver_auth(self):
        token = create_access_token(self.caregiver, self.org.pk)
        user = CaregiverJWTAuth().authenticate(self._request(), token)
        self.assertIsNotNone(user)
        self.assertEqual(user.id, self.caregiver.id)

    def test_staff_jwt_accepted_by_default_jwt_auth(self):
        token = create_access_token(self.staff, self.org.pk)
        user = JWTAuth().authenticate(self._request(), token)
        self.assertIsNotNone(user)
        self.assertEqual(user.id, self.staff.id)
