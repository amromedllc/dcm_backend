import base64
import binascii
import hashlib
import io
import logging
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
import jwt
from ninja import Router, Body, File
from ninja.files import UploadedFile
from django.conf import settings
from django.contrib.auth import authenticate
from django.http import HttpResponseRedirect
from django.utils import timezone

from shared.uploads import validate_image_upload

logger = logging.getLogger(__name__)
from ninja.errors import HttpError
from django.db import transaction
from django.db.models import Q

from .security_audit import audit_security
from . import step_up
from .pin_security import verify_pin_attempt, set_account_pin, update_pin_protection
from . import mfa
from .models import PasswordResetLink, PasswordSetLink, User, UserMFA
from .auth import (
    INACTIVE_FACILITY_MESSAGE,
    INACTIVE_ORGANIZATION_MESSAGE,
    consume_refresh_token,
    create_access_token,
    create_refresh_token,
    decode_token,
    is_token_blocked,
    jwt_auth,
    jwt_auth_any_role,
    session_start_from_payload,
    token_tenant_mismatch,
    user_facility_is_active,
    user_organization_is_active,
)
from .permissions import (
    get_user_permissions,
    require_permission,
    resolve_permission_organization,
    user_has_any_delegated_permission,
)
from .schemas import (
    LoginRequest,
    StepUpRequest,
    LoginResponse,
    MfaAccountSetupStartRequest,
    MfaCodeRequest,
    MfaRemoveRequest,
    MfaSetupResponse,
    MfaSetupStartRequest,
    MfaStatusSchema,
    MfaTokenCodeRequest,
    MfaTokenRequest,
    TokenResponse,
    RefreshRequest,
    AccessTokenResponse,
    AccountProfileSchema,
    AccountSignatureSchema,
    UserSchema,
    CurrentUserSchema,
    UserCreateRequest,
    UserUpdateRequest,
    ErrorResponse,
    PasswordSetLinkGenerateRequest,
    PasswordSetLinkGenerateResponse,
    PasswordSetLinkInfoResponse,
    PasswordSetLinkSubmitRequest,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    PasswordResetLinkInfoResponse,
    PasswordResetConfirmRequest,
    StaffSchema,
    PinStatusResponse,
    SetPinRequest,
    TogglePinLockRequest,
    PinProtectionRequest,
    UpdateAccountLanguageRequest,
    UpdateAccountSignatureRequest,
    UpdateAccountTimezoneRequest,
    VerifyPinRequest,
    PinUnlockRequest,
    PinUnlockResponse,
)
from apps.clients.models import Client
from apps.integrations.tpms_auth_client import (
    TpmsAuthError,
    authenticate_raw as tpms_authenticate_raw,
    account_type_of,
    normalize_client_portal_payload,
    clear_tpms_access_token,
    get_ios_personal_info,
    get_ios_time_zone,
    get_tpms_access_token,
    store_tpms_access_token,
)


_CLIENT_ACCOUNT_TYPES = {'client', 'patient'}

# Self-service password-reset link: how long a requested link stays valid,
# and the minimum gap between two requests for the same account (mirrors
# apps.accounts.mfa.EMAIL_OTP_RESEND_COOLDOWN_SECONDS) so the request
# endpoint can't be used to spam a mailbox.
PASSWORD_RESET_LINK_TTL = timedelta(hours=1)
PASSWORD_RESET_RESEND_COOLDOWN_SECONDS = 60

router = Router()


def _issue_tokens(user: User, tenant_id: int) -> TokenResponse:
    if not user_facility_is_active(user, tenant_id):
        raise HttpError(403, INACTIVE_FACILITY_MESSAGE)
    # This app issues JWTs directly rather than calling django.contrib.auth's
    # login(), so the user_logged_in signal that normally stamps last_login
    # never fires — do it here instead, since every login/token-issuing path
    # (password login, MFA verify, password-set-link) already funnels
    # through this one function. Downstream: the provider admin screen's
    # "Active" status is keyed off last_login being non-null.
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())

    session_start = timezone.now().timestamp()
    session_id = secrets.token_hex(16)
    return TokenResponse(
        access_token=create_access_token(user, tenant_id, session_started_at=session_start, session_id=session_id, idle_started_at=session_start),
        refresh_token=create_refresh_token(user, tenant_id, session_started_at=session_start, session_id=session_id, idle_started_at=session_start),
        user_id=user.id,
        email=user.email,
        role=user.role,
        full_name=user.full_name,
    )


def _queue_login_appointment_sync(user: User, tenant_id: int) -> None:
    if user.external_admin_id is None:
        logger.info(
            'appointment_auto_sync login_not_eligible org=%s user=%s role=%s reason=missing_facility',
            tenant_id, user.pk, user.role,
        )
        return
    logger.info(
        'appointment_auto_sync login_eligible org=%s user=%s role=%s facility=%s',
        tenant_id, user.pk, user.role, user.external_admin_id,
    )
    try:
        from apps.integrations.tasks import queue_login_appointment_sync
        job = queue_login_appointment_sync(tenant_id, user.external_admin_id)
        if job is None:
            logger.info(
                'appointment_auto_sync not_queued org=%s user=%s facility=%s reason=facility_not_connected',
                tenant_id, user.pk, user.external_admin_id,
            )
        else:
            logger.info(
                'appointment_auto_sync queue_check_complete org=%s user=%s facility=%s job=%s status=%s',
                tenant_id, user.pk, user.external_admin_id, job.pk, job.status,
            )
    except Exception:
        logger.exception(
            'appointment_auto_sync queue_error org=%s user=%s facility=%s',
            tenant_id, user.pk, user.external_admin_id,
        )

    try:
        from apps.integrations.tasks import queue_login_client_sync, queue_login_provider_sync
        queue_login_client_sync(tenant_id, user.external_admin_id)
        queue_login_provider_sync(tenant_id, user.external_admin_id)
    except Exception:
        logger.exception(
            'roster_auto_sync queue_error org=%s user=%s facility=%s',
            tenant_id, user.pk, user.external_admin_id,
        )


@router.post('/login', response=LoginResponse, auth=None)
@audit_security('auth.login')
def login(request, data: LoginRequest):
    """
    Staff/provider accounts authenticate locally against their DCM password
    — no TherapyPMS round trip. That password only exists once an admin has
    shared a password-set link and the provider has used it (see
    generate_password_set_link / submit_password_set_link below); a synced
    provider who hasn't done that yet cannot log in here, by design — sync
    (apps.integrations.tpms_pull.pull_providers) is now the only place a
    staff-side DCM User gets provisioned, not this endpoint.

    Caregiver/client-portal accounts are unaffected by that cutover and
    still authenticate live through TherapyPMS's /ios/login — see
    _tpms_caregiver_auth. A caregiver never has a usable DCM password, so
    the local_user lookup below deliberately excludes that role and falls
    through to the TPMS path unchanged.
    """
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        raise HttpError(401, 'Invalid email or password')

    local_user = User.objects.filter(email__iexact=data.email).exclude(role=User.Role.CAREGIVER).first()
    if local_user is not None:
        if local_user.is_superuser or user_has_any_delegated_permission(local_user):
            platform_tokens = _platform_local_auth(request, tenant, data.email, data.password)
            if platform_tokens is None:
                raise HttpError(401, 'Invalid email or password')
            return _mfa_gate(tenant, platform_tokens)
        return _mfa_gate(tenant, _staff_local_auth(tenant, local_user, data.password))

    try:
        payload = tpms_authenticate_raw(data.email, data.password)
    except TpmsAuthError as exc:
        message = str(exc) or 'Invalid email or password'
        if 'unavailable' in message.lower() or 'invalid response' in message.lower():
            raise HttpError(502, message) from exc
        raise HttpError(401, 'Invalid email or password') from exc

    if account_type_of(payload) in _CLIENT_ACCOUNT_TYPES:
        return _mfa_gate(tenant, _tpms_caregiver_auth(request, tenant, data.email, payload))
    raise HttpError(401, 'Invalid email or password')


def _mfa_gate(tenant, tokens: TokenResponse):
    """Hold back the tokens if this account must (or chose to) use MFA — the
    client gets a short-lived challenge token instead and finishes signing in
    through /mfa/verify or the /mfa/setup/* endpoints."""
    user = User.objects.select_related('mfa').get(id=tokens.user_id)
    if not mfa.needs_mfa(user):
        _queue_login_appointment_sync(user, tenant.pk)
        return tokens
    setup_required = not user.mfa_enabled
    method = None
    if not setup_required:
        method = user.mfa.method
        if method == UserMFA.Method.EMAIL:
            try:
                mfa.send_email_otp(user)
            except HttpError as exc:
                # A code was already sent within the resend cooldown (e.g. signing
                # back in moments after finishing setup) — that earlier code, or one
                # from a still-open tab, may still be usable, so let the challenge
                # through rather than blocking sign-in on a rate limit.
                if exc.status_code != 429:
                    raise
    return LoginResponse(
        mfa_required=True,
        mfa_setup_required=setup_required,
        mfa_method=method,
        mfa_token=mfa.create_mfa_token(user, tenant.pk),
    )


def _safe_sso_redirect_target(redirecturl: str) -> str:
    if not redirecturl or not redirecturl.startswith('/') or redirecturl.startswith('//'):
        return '/'
    return redirecturl


def _sso_error_redirect(reason: str) -> HttpResponseRedirect:
    base = getattr(settings, 'FRONTEND_BASE_URL', 'https://app.progressly.io').rstrip('/')
    return HttpResponseRedirect(f'{base}/login?error={reason}')


def _sso_success_redirect(tokens: LoginResponse, redirecturl: str, tenant_id: int) -> HttpResponseRedirect:
    """Exchange a one-use handoff; bearer credentials never enter browser URLs."""
    import json
    from .auth import _redis
    from redis.exceptions import RedisError
    base = getattr(settings, 'FRONTEND_BASE_URL', 'https://app.progressly.io').rstrip('/')
    code = secrets.token_urlsafe(32)
    try:
        _redis().setex(f'dcm:sso:handoff:{code}', 60, json.dumps({
            'organization_id': tenant_id, 'tokens': {**tokens.dict(),
            'redirect_target': _safe_sso_redirect_target(redirecturl)},
        }))
    except RedisError:
        raise HttpError(503, 'Could not securely complete sign-in. Please retry.')
    return HttpResponseRedirect(f'{base}/sso-callback#{urlencode({"code": code})}')


@router.post('/sso/exchange', response=dict, auth=None)
def exchange_sso_handoff(request, data: dict = Body(...)):
    import json
    from .auth import _redis
    from redis.exceptions import RedisError
    code = data.get('code', '')
    if not isinstance(code, str) or not 32 <= len(code) <= 64:
        raise HttpError(401, 'Sign-in handoff expired. Please try again.')
    try:
        value = _redis().getdel(f'dcm:sso:handoff:{code}')
    except RedisError:
        raise HttpError(503, 'Could not securely complete sign-in. Please retry.')
    if not value:
        raise HttpError(401, 'Sign-in handoff expired. Please try again.')
    handoff = json.loads(value)
    tenant = getattr(request, 'tenant', None)
    if tenant is None or tenant.pk != handoff['organization_id']:
        raise HttpError(401, 'Sign-in handoff is not valid for this facility.')
    return handoff['tokens']


@router.get('/sso/login', auth=None)
@audit_security('auth.sso')
def sso_login(request, token: str, redirecturl: str = '/'):
    """
    SSO hand-off from TherapyPMS: TPMS has already authenticated this admin/
    supervisor/staff user and redirects the browser here with a short-lived
    JWT signed with TPMS_SSO_SECRET_KEY — a secret shared only for this
    handshake, deliberately never DCM's own JWT_SECRET_KEY (which signs DCM's
    session tokens).

    This only logs in a DCM User that already exists (synced via
    apps.integrations.tpms_pull) — unlike _tpms_caregiver_auth, it never
    provisions one. Any failure redirects to /login with an ?error= code
    rather than raising, since the caller is a browser mid-redirect, not an
    API client.

    `tpms_user_id` in the token is optional — when TPMS includes it, it must
    match this DCM user's external_employee_id, tightening the match beyond
    email + admin_id alone (two employees at the same practice could
    otherwise cross-match on a typo'd or stale email).
    """
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        return _sso_error_redirect('invalid_tenant')

    secret = getattr(settings, 'TPMS_SSO_SECRET_KEY', '')
    if not secret:
        logger.error('SSO login attempted but TPMS_SSO_SECRET_KEY is not configured')
        return _sso_error_redirect('sso_not_configured')

    try:
        payload = jwt.decode(token, secret, algorithms=['HS256'])
    except jwt.ExpiredSignatureError:
        return _sso_error_redirect('expired_token')
    except jwt.InvalidTokenError:
        return _sso_error_redirect('invalid_token')

    email = payload.get('email')
    admin_id = payload.get('adminid') or payload.get('user_id')
    if not email or admin_id is None:
        return _sso_error_redirect('invalid_token')
    try:
        admin_id = int(admin_id)
    except (TypeError, ValueError):
        return _sso_error_redirect('invalid_token')

    employee_id = payload.get('tpms_user_id')
    if employee_id is not None:
        try:
            employee_id = int(employee_id)
        except (TypeError, ValueError):
            return _sso_error_redirect('invalid_token')

    tenant_admin_ids = set(tenant.tpms_admin_ids.values_list('admin_id', flat=True))
    if admin_id not in tenant_admin_ids:
        return _sso_error_redirect('user_not_found')

    user_qs = User.objects.exclude(role=User.Role.CAREGIVER).filter(
        email__iexact=email, external_admin_id=admin_id, is_active=True,
    )
    if employee_id is not None:
        user_qs = user_qs.filter(external_employee_id=employee_id)
    user = user_qs.first()
    if user is None:
        return _sso_error_redirect('user_not_found')

    tokens = _mfa_gate(tenant, _issue_tokens(user, tenant.pk))
    request._security_actor_id = user.pk
    request._security_sso_outcome = 'challenge' if getattr(tokens, 'mfa_required', False) else 'success'
    return _sso_success_redirect(tokens, redirecturl, tenant.pk)


@router.post('/mfa/verify', response=TokenResponse, auth=None)
@audit_security('auth.mfa_verify')
def mfa_verify(request, data: MfaTokenCodeRequest):
    tenant = getattr(request, 'tenant', None)
    user, org_id = mfa.user_from_mfa_token(data.mfa_token, getattr(tenant, 'pk', None))
    request._security_actor_id = user.pk
    mfa.check_code(user, data.code)
    tokens = _issue_tokens(user, org_id)
    _queue_login_appointment_sync(user, org_id)
    return tokens


@router.post('/mfa/resend', response={204: None}, auth=None)
def mfa_login_resend(request, data: MfaTokenRequest):
    tenant = getattr(request, 'tenant', None)
    user, _org_id = mfa.user_from_mfa_token(data.mfa_token, getattr(tenant, 'pk', None))
    mfa.send_email_otp(user)
    return 204, None


@router.post('/mfa/setup/start', response=MfaSetupResponse, auth=None)
def mfa_login_setup_start(request, data: MfaSetupStartRequest):
    tenant = getattr(request, 'tenant', None)
    user, _org_id = mfa.user_from_mfa_token(data.mfa_token, getattr(tenant, 'pk', None))
    return mfa.start_setup(user, method=data.method)


@router.post('/mfa/setup/confirm', response=TokenResponse, auth=None)
@audit_security('auth.mfa_setup_confirm')
def mfa_login_setup_confirm(request, data: MfaTokenCodeRequest):
    tenant = getattr(request, 'tenant', None)
    user, org_id = mfa.user_from_mfa_token(data.mfa_token, getattr(tenant, 'pk', None))
    request._security_actor_id = user.pk
    mfa.check_code(user, data.code, activate=True)
    tokens = _issue_tokens(user, org_id)
    _queue_login_appointment_sync(user, org_id)
    return tokens


def _mfa_status(user: User) -> MfaStatusSchema:
    fresh = User.objects.select_related('mfa').get(id=user.id)
    method = fresh.mfa.method if hasattr(fresh, 'mfa') else None
    return MfaStatusSchema(enabled=fresh.mfa_enabled, required=fresh.mfa_required, method=method)


@router.get('/features', auth=jwt_auth_any_role)
def get_features(request):
    """Which optional features are switched on for this deployment and this user's TPMS
    facility (used to show or hide them in the web app)."""
    from shared import ai_client
    return {'ai_enabled': ai_client.is_enabled(request.user)}


@router.get('/account/step-up', response=dict, auth=jwt_auth_any_role)
def get_step_up_requirements(request):
    return step_up.requirements(request)


@router.post('/account/step-up', response=dict, auth=jwt_auth_any_role)
@audit_security('auth.step_up')
def verify_step_up(request, data: StepUpRequest):
    return step_up.verify(request, data)


@router.get('/account/mfa', response=MfaStatusSchema, auth=jwt_auth_any_role)
def get_my_mfa(request):
    return _mfa_status(request.user)


@router.post('/account/mfa/setup/start', response=MfaSetupResponse, auth=jwt_auth_any_role)
def start_my_mfa_setup(request, data: MfaAccountSetupStartRequest | None = None):
    return mfa.start_setup(request.user, method=data.method if data else UserMFA.Method.TOTP)


@router.post('/account/mfa/setup/confirm', response=MfaStatusSchema, auth=jwt_auth_any_role)
def confirm_my_mfa_setup(request, data: MfaCodeRequest):
    mfa.check_code(request.user, data.code, activate=True)
    return _mfa_status(request.user)


@router.post('/account/mfa/resend', response={204: None}, auth=jwt_auth_any_role)
def resend_my_mfa(request):
    mfa.send_email_otp(request.user)
    return 204, None


@router.post('/account/mfa/disable', response={204: None}, auth=jwt_auth_any_role)
def disable_my_mfa(request, data: MfaCodeRequest):
    if request.user.mfa_required:
        raise HttpError(400, 'Your organization requires MFA, so it cannot be turned off.')
    mfa.check_code(request.user, data.code)
    UserMFA.objects.filter(user=request.user).delete()
    return 204, None


@router.get('/account/pin', response=PinStatusResponse, auth=jwt_auth_any_role)
def get_my_pin_status(request):
    tenant = getattr(request, 'tenant', None)
    pin_lock_allowed = bool(tenant and getattr(tenant, 'pin_lock_allowed', False))
    return PinStatusResponse(
        pin_lock_allowed=pin_lock_allowed,
        pin_lock_enabled=bool(request.user.pin_lock_enabled),
        has_pin=request.user.has_pin,
        pin_length=request.user.pin_length,
    )


@router.post('/account/pin', response=PinStatusResponse, auth=jwt_auth_any_role)
@audit_security('pin.set')
def set_my_pin(request, data: SetPinRequest):
    tenant = getattr(request, 'tenant', None)
    if not (tenant and getattr(tenant, 'pin_lock_allowed', False)):
        raise HttpError(400, 'PIN lock is not allowed by your organization.')

    pin = data.pin.strip()
    if not (pin.isascii() and pin.isdigit() and len(pin) == 4):
        raise HttpError(400, 'PIN must be exactly 4 digits.')

    user = set_account_pin(request.user.pk, pin, current_pin=data.current_pin, password=data.password, request=request)
    return PinStatusResponse(
        pin_lock_allowed=True,
        pin_lock_enabled=True,
        has_pin=True,
        pin_length=user.pin_length,
    )


@router.post('/account/pin/toggle', response=PinStatusResponse, auth=jwt_auth_any_role)
@audit_security('pin.toggle')
def toggle_my_pin_lock(request, data: TogglePinLockRequest):
    tenant = getattr(request, 'tenant', None)
    if data.enabled and not (tenant and getattr(tenant, 'pin_lock_allowed', False)):
        raise HttpError(400, 'PIN lock is not allowed by your organization.')

    user = update_pin_protection(request.user.pk, enabled=data.enabled,
                                 current_pin=data.current_pin, password=data.password, request=request)
    return PinStatusResponse(
        pin_lock_allowed=bool(tenant and getattr(tenant, 'pin_lock_allowed', False)),
        pin_lock_enabled=user.pin_lock_enabled,
        has_pin=user.has_pin,
        pin_length=user.pin_length,
    )


@router.delete('/account/pin', response={204: None}, auth=jwt_auth_any_role)
@audit_security('pin.remove')
def remove_my_pin(request, data: PinProtectionRequest = Body(None)):
    data = data or PinProtectionRequest()
    update_pin_protection(request.user.pk, remove=True,
                          current_pin=data.current_pin, password=data.password, request=request)
    return 204, None


@router.post('/pin/verify', response=dict, auth=jwt_auth_any_role)
@audit_security('pin.verify')
def verify_my_pin(request, data: VerifyPinRequest):
    verify_pin_attempt(request.user.pk, data.pin, request=request)
    return {'valid': True}


@router.post('/pin/unlock', response=PinUnlockResponse, auth=None)
@audit_security('pin.unlock')
def unlock_with_pin(request, data: PinUnlockRequest):
    """Re-authenticate a PIN-locked app after its short-lived tokens expire."""
    try:
        payload = jwt.decode(
            data.refresh_token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            options={'verify_exp': False, 'require': ['exp', 'iat', 'sub', 'org_id', 'jti']},
        )
        session_started_at = session_start_from_payload(payload)
    except jwt.InvalidTokenError:
        raise HttpError(401, 'Session expired. Please sign in again.')

    if payload.get('type') != 'refresh' or not isinstance(payload.get('exp'), (int, float)):
        raise HttpError(401, 'Session expired. Please sign in again.')
    if not payload.get('org_id') or token_tenant_mismatch(payload, request):
        raise HttpError(401, 'Session expired. Please sign in again.')
    from redis.exceptions import RedisError
    try:
        blocked = is_token_blocked(payload)
    except RedisError:
        logger.exception('PIN token revocation check unavailable')
        raise HttpError(503, 'Could not securely unlock the session. Please retry.')
    if blocked:
        raise HttpError(401, 'Session expired. Please sign in again.')

    try:
        user = User.objects.get(id=int(payload['sub']), is_active=True)
    except (User.DoesNotExist, KeyError, TypeError, ValueError):
        raise HttpError(401, 'Session expired. Please sign in again.')

    request._security_actor_id = user.pk
    tenant = getattr(request, 'tenant', None)
    if not (
        tenant
        and tenant.pin_lock_allowed
        and user.pin_lock_enabled
        and user.has_pin
    ):
        raise HttpError(401, 'PIN unlock is not available for this session.')

    user = verify_pin_attempt(user.pk, data.pin, require_enabled=True, request=request)
    tenant_id = payload.get('org_id')
    # Prepare replacement credentials first; do not consume the old token if
    # signing or loading the replacement's configuration fails.
    # A new idle-session identity keeps the old locked credentials locked.
    session_id = secrets.token_hex(16)
    idle_started_at = timezone.now().timestamp()
    response = PinUnlockResponse(
        access_token=create_access_token(
            user, tenant_id, session_started_at=session_started_at,
            session_id=payload.get('sid') if payload.get('impersonating_admin_id') else session_id,
            idle_started_at=idle_started_at,
            impersonating_admin_id=payload.get('impersonating_admin_id'),
            impersonation_log_id=payload.get('impersonation_log_id'),
        ),
        refresh_token=create_refresh_token(
            user, tenant_id, session_started_at=session_started_at,
            session_id=payload.get('sid') if payload.get('impersonating_admin_id') else session_id,
            idle_started_at=idle_started_at,
            impersonating_admin_id=payload.get('impersonating_admin_id'),
            impersonation_log_id=payload.get('impersonation_log_id'),
        ),
    )
    try:
        consumed = consume_refresh_token(payload)
    except RedisError:
        logger.exception('PIN refresh-token rotation unavailable')
        raise HttpError(503, 'Could not securely unlock the session. Please retry.')
    except jwt.InvalidTokenError:
        raise HttpError(401, 'Session expired. Please sign in again.')
    if not consumed:
        raise HttpError(401, 'This session token was already used. Please sign in again.')
    return response


def _verify_actor_password(user: User, password: str) -> bool:
    return user.has_usable_password() and user.check_password(password)


@router.post('/users/{user_id}/mfa/remove', response={204: None}, auth=jwt_auth)
@audit_security('auth.mfa_remove')
def remove_user_mfa(request, user_id: int, data: MfaRemoveRequest):
    require_permission(request, 'admin_users_edit')
    step_up.require_step_up(request)
    try:
        user = User.objects.get(_same_practice_q(request.user), id=user_id)
    except User.DoesNotExist:
        raise HttpError(404, 'User not found')
    UserMFA.objects.filter(user=user).delete()
    return 204, None


def _platform_local_auth(request, tenant, email: str, password: str) -> TokenResponse | None:
    """Allow platform-side accounts into the web app with their Django
    password, without needing to belong to the tenant they're logging into:
    real superusers, and non-superusers holding any
    superadmin_delegated_permissions grant (e.g. a sales-team login scoped to
    Knowledge Base / Changelog / Organization creation — see
    accounts.permissions.user_has_any_delegated_permission). A delegated
    grant never widens past the specific permissions it names; this only
    changes *where* the account is allowed to log in from.

    Regular users must still authenticate through TherapyPMS; this fallback is
    only for platform-owned superadmin tools that used to require /admin.
    """
    user = authenticate(request, username=email, password=password)
    if user is None or not user.is_active:
        return None
    if not user.is_superuser and not user_has_any_delegated_permission(user):
        return None
    if tenant is not None and user.organization_id is None:
        user.organization = tenant
        user.save(update_fields=['organization'])
    tenant_id = tenant.pk if tenant is not None else user.organization_id
    if tenant_id is None:
        logger.error('Superadmin local login has no tenant context for email=%s', email)
        raise HttpError(401, 'Invalid email or password')
    return _issue_tokens(user, tenant_id)


def _staff_local_auth(tenant, user: User, password: str) -> TokenResponse:
    """Local-password staff/provider login — no TherapyPMS round trip.

    The user must already have a DCM password (set via an admin-issued
    password-set link, or created directly for a native/non-TPMS org — see
    create_user) and belong to this tenant. Credentials are checked before
    is_active, same order the old TPMS-proxied path used, so a wrong
    password never reveals whether the account is merely deactivated.
    """
    if not user.has_usable_password() or not user.check_password(password):
        raise HttpError(401, 'Invalid email or password')
    if not user.is_active:
        raise HttpError(403, 'Account is inactive')
    if not user_organization_is_active(user, tenant):
        raise HttpError(403, INACTIVE_ORGANIZATION_MESSAGE)

    tenant_admin_ids = set(tenant.tpms_admin_ids.values_list('admin_id', flat=True))
    if tenant_admin_ids:
        if user.external_admin_id not in tenant_admin_ids:
            raise HttpError(401, 'Invalid email or password')
        if not user_facility_is_active(user, tenant.pk):
            raise HttpError(403, INACTIVE_FACILITY_MESSAGE)
    elif user.organization_id != tenant.pk:
        # Native (non-TPMS) org — bind by Organization membership instead.
        raise HttpError(401, 'Invalid email or password')

    return _issue_tokens(user, tenant.pk)


def _tpms_caregiver_auth(request, tenant, email: str, payload: dict) -> TokenResponse:
    """Provision/refresh a caregiver DCM session bound to exactly one client.

    No sibling-list/sibling-login step (deliberate — see
    normalize_client_portal_payload's docstring): the base login payload's
    user.id already identifies the one linked patient.
    """
    try:
        profile = normalize_client_portal_payload(email, payload)
    except TpmsAuthError:
        raise HttpError(401, 'Invalid email or password')

    # Client.objects is tenant-scoped by TenantManager under the request's
    # tenant_context (set by TenantResolverMiddleware before this view runs),
    # so this lookup can only ever match a client in the login hostname's org.
    clients = list(Client.objects.filter(external_id=str(profile.external_client_id)).order_by('id'))
    if not clients:
        raise HttpError(403, 'Your portal account is not set up in DCM yet. Please contact your provider.')
    if len({c.external_admin_id for c in clients}) > 1:
        logger.error(
            'Ambiguous portal client external_id=%s resolved to multiple practices in org=%s',
            profile.external_client_id, tenant.pk,
        )
        raise HttpError(403, 'Invalid email or password')
    client = clients[0]

    # Practice binding — the caregiver analogue of the staff tenant check
    # above, using the Client row's own practice rather than a profile
    # field (a client-portal payload carries no practice id of its own).
    # Never guess a practice for a caregiver the way the staff path's
    # single-practice fallback does — always require an explicit match.
    if client.external_admin_id is None:
        raise HttpError(401, 'Invalid email or password')
    facility = tenant.tpms_admin_ids.filter(admin_id=client.external_admin_id).first()
    if facility is None:
        raise HttpError(401, 'Invalid email or password')
    if not facility.is_active:
        raise HttpError(403, INACTIVE_FACILITY_MESSAGE)

    provision_email = profile.email or email

    existing_row = User.objects.filter(email__iexact=provision_email).first()
    if existing_row and existing_row.role != User.Role.CAREGIVER:
        logger.error('Portal login email collides with a non-caregiver user id=%s', existing_row.id)
        raise HttpError(409, 'This email is already registered as a staff account.')

    with transaction.atomic():
        user, created = User.objects.get_or_create(
            email=provision_email,
            defaults={
                'first_name': profile.first_name,
                'last_name': profile.last_name,
                'role': User.Role.CAREGIVER,
                'is_active': True,
                'external_client_id': profile.external_client_id,
                'external_admin_id': client.external_admin_id,
                'external_employee_id': None,
                'organization': tenant,
            },
        )
        if created:
            user.set_unusable_password()
            user.save(update_fields=['password'])
        else:
            update_fields = []
            if profile.first_name and user.first_name != profile.first_name:
                user.first_name = profile.first_name
                update_fields.append('first_name')
            if profile.last_name and user.last_name != profile.last_name:
                user.last_name = profile.last_name
                update_fields.append('last_name')
            # Re-link rather than silently keep a stale pointer if the
            # portal account now maps to a different patient/practice.
            if user.external_client_id != profile.external_client_id:
                user.external_client_id = profile.external_client_id
                update_fields.append('external_client_id')
            if user.external_admin_id != client.external_admin_id:
                user.external_admin_id = client.external_admin_id
                update_fields.append('external_admin_id')
            if user.organization_id != tenant.pk:
                user.organization = tenant
                update_fields.append('organization')
            if not user.is_active:
                user.is_active = True
                update_fields.append('is_active')
            if update_fields:
                user.save(update_fields=update_fields)

    if profile.access_token:
        store_tpms_access_token(user.id, profile.access_token)

    return _issue_tokens(user, tenant.pk)


@router.post('/logout', auth=jwt_auth_any_role, response={204: None})
@audit_security('auth.logout')
def logout(request):
    """Revoke the current access token immediately. Token is blocklisted in Redis until expiry."""
    from .auth import blocklist_token
    payload = getattr(request, '_jwt_payload', {})
    blocklist_token(payload)
    clear_tpms_access_token(request.user.id)
    return 204, None


@router.post('/logout-all', auth=jwt_auth_any_role, response={204: None})
@audit_security('auth.logout_all')
def logout_all(request):
    """
    Revoke all active tokens for this user by rotating their token secret seed.
    Achieved by storing a per-user revocation timestamp in Redis — any token
    issued before this timestamp is rejected.
    """
    import redis as redis_lib
    from django.conf import settings
    r = redis_lib.from_url(settings.REDIS_URL, decode_responses=True)
    r.set(f'dcm:token:revoke_before:{request.user.id}', timezone.now().timestamp(), ex=60 * 60 * 24 * 30)
    clear_tpms_access_token(request.user.id)
    return 204, None



@router.post('/session/activity', auth=jwt_auth_any_role, response={204: None})
def record_session_activity(request):
    from .session_security import enforce_session_activity
    enforce_session_activity(request._jwt_payload, request.tenant, touch=True)
    return 204, None


@router.post('/refresh', response=AccessTokenResponse, auth=None)
def refresh_token(request, data: RefreshRequest):
    try:
        payload = decode_token(data.refresh_token)
        if payload.get('type') != 'refresh':
            raise HttpError(401, 'Invalid token type')
        if token_tenant_mismatch(payload, request):
            raise HttpError(401, 'Invalid or expired token')
        if is_token_blocked(payload):
            raise HttpError(401, 'Invalid or expired token')
        from .session_security import enforce_session_activity
        enforce_session_activity(payload, getattr(request, 'tenant', None))
        user = User.objects.get(id=int(payload['sub']), is_active=True)
        if not user_facility_is_active(user, int(payload['org_id'])):
            raise HttpError(403, INACTIVE_FACILITY_MESSAGE)
        # Reuse the tenant this refresh token was issued for — not
        # request.tenant again — so a refresh can never move a session to a
        # different tenant even if somehow presented elsewhere (defense in
        # depth; token_tenant_mismatch above already blocks that case).
        return AccessTokenResponse(access_token=create_access_token(
            user, payload['org_id'], session_started_at=session_start_from_payload(payload),
            session_id=payload.get('sid'), idle_started_at=payload.get('idle_started_at'),
            impersonating_admin_id=payload.get('impersonating_admin_id'),
            impersonation_log_id=payload.get('impersonation_log_id')))
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, User.DoesNotExist, KeyError):
        raise HttpError(401, 'Invalid or expired token')


def _user_avatar_url(request, user: User) -> str | None:
    if not user.avatar:
        return None
    try:
        return request.build_absolute_uri(user.avatar.url)
    except ValueError:
        return None


@router.get('/me', response=CurrentUserSchema, auth=jwt_auth_any_role)
def me(request):
    user = request.user
    tenant = getattr(request, 'tenant', None)
    payload = getattr(request, '_jwt_payload', {})
    user.automatic_logout_minutes = (
        tenant.automatic_logout_minutes
        if tenant is not None and tenant.automatic_logout_enabled
        else None
    )
    user.pin_lock_allowed = bool(tenant and getattr(tenant, 'pin_lock_allowed', False))
    user.pin_lock_enabled = bool(getattr(user, 'pin_lock_enabled', False))
    user.pin_length = getattr(user, 'pin_length', None)
    user.avatar_url = _user_avatar_url(request, user)
    impersonating_admin_id = payload.get('impersonating_admin_id') or None
    impersonation_log_id = payload.get('impersonation_log_id') or None
    user.impersonating_admin_id = impersonating_admin_id
    user.impersonation_log_id = impersonation_log_id
    user.impersonating_admin_name = None
    user.impersonation_started_at = None
    if impersonating_admin_id and impersonation_log_id:
        from .models import ImpersonationLog
        log = (
            ImpersonationLog.objects
            .select_related('admin')
            .filter(
                id=impersonation_log_id,
                session_id=payload.get('sid'),
                admin_id=impersonating_admin_id,
                target_user_id=user.id,
                status=ImpersonationLog.Status.ACTIVE,
            )
            .first()
        )
        if log:
            user.impersonating_admin_name = log.admin.full_name
            user.impersonation_started_at = log.started_at
    if user.is_caregiver:
        # Caregiver access is identity-scoped, not permission-key-scoped —
        # no RolePermission lookup, just the linked client's display info.
        user.permissions = {}
        client = Client.objects.filter(external_id=str(user.external_client_id)).first()
        user.caregiver_client = (
            {'external_id': user.external_client_id, 'full_name': client.full_name} if client else None
        )
        return user
    org = resolve_permission_organization(request)
    user.permissions = get_user_permissions(user, org)
    user.caregiver_client = None
    return user


@router.get('/me/debug', auth=jwt_auth)
def me_debug(request):
    """Debug endpoint — admin only."""
    if not request.user.has_role('admin'):
        raise HttpError(403, 'Admin access required')
    if getattr(request, 'tenant', None) and not request.tenant.is_active:
        raise HttpError(403, 'Forbidden')
    from apps.clients.models import Client

    out: dict = {
        'dcm_email': request.user.email,
        'dcm_role': request.user.role,
        'dcm_external_admin_id': request.user.external_admin_id,
        'external_employee_id': request.user.external_employee_id,
    }

    if request.user.external_admin_id is not None:
        out['dcm_practice_clients'] = list(
            Client.objects.filter(external_admin_id=request.user.external_admin_id)
            .values('id', 'first_name', 'last_name', 'external_id', 'external_admin_id')[:50]
        )
    return out


def _tpms_unwrap(payload: dict) -> dict:
    for key in ('data', 'user', 'result', 'personal_info', 'personalInfo', 'profile'):
        nested = payload.get(key)
        if isinstance(nested, dict):
            return {**payload, **nested}
    return payload


def _tpms_value(data: dict, *keys: str) -> str:
    for key in keys:
        if key in data and data[key] not in (None, ''):
            if isinstance(data[key], (dict, list)):
                continue
            return str(data[key]).strip()
        lower = key.lower()
        for existing, value in data.items():
            if existing.lower() == lower and value not in (None, ''):
                if isinstance(value, (dict, list)):
                    continue
                return str(value).strip()
    return ''


def _timezone_options(payload: dict) -> list[dict[str, str]]:
    rows = []
    for key in ('timezones', 'timezone_list', 'timezoneList', 'data', 'result'):
        value = payload.get(key)
        if isinstance(value, list):
            rows = value
            break
        if isinstance(value, dict):
            return [
                {'value': str(option_value), 'label': str(option_label)}
                for option_value, option_label in value.items()
                if option_value
            ]

    time_zone_map = payload.get('time_zone')
    if isinstance(time_zone_map, dict):
        return [
            {'value': str(option_value), 'label': str(option_label)}
            for option_value, option_label in time_zone_map.items()
            if option_value
        ]

    options: list[dict[str, str]] = []
    for row in rows:
        if isinstance(row, str) and row:
            options.append({'value': row, 'label': row})
        elif isinstance(row, dict):
            value = _tpms_value(row, 'value', 'timezone', 'time_zone', 'id', 'name')
            label = _tpms_value(row, 'label', 'name', 'timezone', 'time_zone', 'display_name') or value
            if value:
                options.append({'value': value, 'label': label})
    return options


_IANA_ZONE_PREFIXES = (
    'Africa/', 'America/', 'Antarctica/', 'Arctic/', 'Asia/', 'Atlantic/',
    'Australia/', 'Europe/', 'Indian/', 'Pacific/', 'UTC',
)


def _common_timezone_options() -> list[dict[str, str]]:
    """IANA zone names worth offering in the picker — real places, not the
    legacy Etc/GMT+N or fixed-offset aliases zoneinfo also lists."""
    now = timezone.now()
    options = []
    for name in sorted(available_timezones()):
        if not name.startswith(_IANA_ZONE_PREFIXES):
            continue
        try:
            offset = now.astimezone(ZoneInfo(name)).strftime('%z')
        except ZoneInfoNotFoundError:
            continue
        offset_label = f'GMT{offset[:3]}:{offset[3:]}' if offset else 'GMT'
        options.append({'value': name, 'label': f"{name.replace('_', ' ')} ({offset_label})"})
    return options


def _is_valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


# The app's UI strings are English-only today — this just records a
# preference for later use, it doesn't translate anything yet.
_LANGUAGE_OPTIONS = [
    {'value': 'en-US', 'label': 'English (US)'},
    {'value': 'en-GB', 'label': 'English (UK)'},
    {'value': 'es', 'label': 'Español'},
    {'value': 'fr', 'label': 'Français'},
    {'value': 'pt-BR', 'label': 'Português (Brasil)'},
    {'value': 'de', 'label': 'Deutsch'},
    {'value': 'zh-CN', 'label': '中文 (简体)'},
    {'value': 'vi', 'label': 'Tiếng Việt'},
    {'value': 'tl', 'label': 'Tagalog'},
    {'value': 'ar', 'label': 'العربية'},
]
_VALID_LANGUAGE_CODES = {option['value'] for option in _LANGUAGE_OPTIONS}


def _is_valid_language(code: str) -> bool:
    return code in _VALID_LANGUAGE_CODES


@router.get('/account/profile', response=AccountProfileSchema, auth=jwt_auth_any_role)
def account_profile(request):
    user = request.user
    display_name = user.full_name
    email = user.email
    current_timezone = user.timezone
    timezone_options = _common_timezone_options()
    access_token = get_tpms_access_token(user.id)

    if access_token:
        try:
            personal_info = _tpms_unwrap(get_ios_personal_info(access_token))
            first_name = _tpms_value(personal_info, 'employee_first_name', 'first_name', 'firstName')
            middle_name = _tpms_value(personal_info, 'employee_middle_name', 'middle_name', 'middleName')
            last_name = _tpms_value(personal_info, 'employee_last_name', 'last_name', 'lastName')
            display_name = (
                _tpms_value(
                    personal_info,
                    'employee_nickname',
                    'display_name',
                    'displayName',
                    'employee_full_name',
                    'full_name',
                    'fullName',
                    'name',
                )
                or f'{first_name} {middle_name} {last_name}'.strip()
                or display_name
            )
            email = _tpms_value(personal_info, 'employee_email', 'email', 'login_email', 'loginEmail') or email
            # A timezone the user already saved in DCM (user.timezone) wins — TPMS's
            # value is only a suggested default for a user who hasn't picked one yet.
            current_timezone = current_timezone or _tpms_value(
                personal_info,
                'employee_timezone',
                'timezone',
                'time_zone',
            ) or None
        except TpmsAuthError as exc:
            if exc.status_code in {401, 403}:
                raise HttpError(401, 'TherapyPMS session expired. Please log in again.') from exc
            raise HttpError(502, str(exc) or 'Failed to load personal info') from exc

        try:
            timezone_payload = get_ios_time_zone(access_token)
            timezone_data = _tpms_unwrap(timezone_payload)
            current_timezone = current_timezone or _tpms_value(
                timezone_data,
                'timezone',
                'selected_timezone',
                'selectedTimezone',
                'value',
            ) or None
            existing_values = {option['value'] for option in timezone_options}
            timezone_options = timezone_options + [
                option for option in _timezone_options(timezone_payload)
                if option['value'] not in existing_values
            ]
        except TpmsAuthError as exc:
            if exc.status_code in {401, 403}:
                raise HttpError(401, 'TherapyPMS session expired. Please log in again.') from exc
            raise HttpError(502, str(exc) or 'Failed to load timezone') from exc

    if current_timezone and not any(option['value'] == current_timezone for option in timezone_options):
        timezone_options.insert(0, {'value': current_timezone, 'label': current_timezone})

    return {
        'display_name': display_name,
        'email': email,
        'timezone': current_timezone,
        'timezone_options': timezone_options,
        'language': user.language,
        'language_options': _LANGUAGE_OPTIONS,
        'avatar_url': _user_avatar_url(request, user),
    }


@router.patch('/account/timezone', response=AccountProfileSchema, auth=jwt_auth_any_role)
def update_account_timezone(request, data: UpdateAccountTimezoneRequest):
    """Persists the user's display timezone (does not touch TPMS). A null
    value clears it, reverting display to the device's timezone."""
    if data.timezone and not _is_valid_timezone(data.timezone):
        raise HttpError(422, 'Unrecognized timezone')

    User.objects.filter(pk=request.user.pk).update(timezone=data.timezone or None)
    request.user.timezone = data.timezone or None
    return account_profile(request)


@router.patch('/account/language', response=AccountProfileSchema, auth=jwt_auth_any_role)
def update_account_language(request, data: UpdateAccountLanguageRequest):
    """Persists the user's language preference. The app's UI is English-only
    today, so this records the choice for later use without translating
    anything yet. A null value clears it back to the app default."""
    if data.language and not _is_valid_language(data.language):
        raise HttpError(422, 'Unrecognized language')

    User.objects.filter(pk=request.user.pk).update(language=data.language or None)
    request.user.language = data.language or None
    return account_profile(request)


def _validate_signature_data(signature_data: str) -> bytes:
    prefix = 'data:image/png;base64,'
    if not signature_data.startswith(prefix):
        raise HttpError(400, 'Signature must be a PNG image.')
    from PIL import Image, UnidentifiedImageError
    try:
        image_bytes = base64.b64decode(signature_data[len(prefix):], validate=True)
        with Image.open(io.BytesIO(image_bytes)) as image:
            if image.format != 'PNG' or image.width > 2000 or image.height > 700:
                raise HttpError(400, 'Signature image dimensions or format are not supported.')
            image.verify()
    except HttpError:
        raise
    except (binascii.Error, UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise HttpError(400, 'Signature must be a valid PNG image.')
    if not image_bytes or len(image_bytes) > 300_000:
        raise HttpError(400, 'Signature image must be smaller than 300 KB.')
    return image_bytes


@router.get('/account/signature', response=AccountSignatureSchema, auth=jwt_auth_any_role)
def account_signature(request):
    """Returns the current user's private saved signature."""
    return {'signature_data': request.user.signature_data}


@router.put('/account/signature', response=AccountSignatureSchema, auth=jwt_auth_any_role)
def save_account_signature(request, data: UpdateAccountSignatureRequest):
    """Stores a validated signature image for this user only."""
    _validate_signature_data(data.signature_data)
    User.objects.filter(pk=request.user.pk).update(signature_data=data.signature_data)
    request.user.signature_data = data.signature_data
    return {'signature_data': request.user.signature_data}


@router.delete('/account/signature', response=AccountSignatureSchema, auth=jwt_auth_any_role)
def delete_account_signature(request):
    """Removes the current user's saved signature; existing signed-note snapshots remain."""
    User.objects.filter(pk=request.user.pk).update(signature_data='')
    request.user.signature_data = ''
    return {'signature_data': ''}


@router.post('/account/avatar', response=AccountProfileSchema, auth=jwt_auth_any_role)
def upload_account_avatar(request, file: UploadedFile = File(...)):
    """Uploads/replaces the user's own profile picture."""
    validate_image_upload(file)
    user = request.user
    old_avatar = user.avatar
    user.avatar = file
    user.save(update_fields=['avatar', 'updated_at'])
    if old_avatar:
        old_avatar.delete(save=False)
    return account_profile(request)


@router.delete('/account/avatar', response=AccountProfileSchema, auth=jwt_auth_any_role)
def delete_account_avatar(request):
    """Removes the user's profile picture, reverting to the initials avatar."""
    user = request.user
    if user.avatar:
        user.avatar.delete(save=False)
        user.avatar = None
        user.save(update_fields=['avatar', 'updated_at'])
    return account_profile(request)


def _same_practice_q(user: User, prefix: str = '') -> Q:
    """
    Scopes a queryset to users in the same practice as `user` — either the
    same TPMS external_admin_id (externally-linked users) or the same
    Organization (native users). `prefix` lets this reach through a related
    field, e.g. _same_practice_q(user, 'created_by__') for APIKey.

    external_admin_id must be checked before organization_id: one Organization
    can front several TPMS practices at once (see tenants.OrganizationTpmsAdminId),
    so a TPMS-linked user's organization_id alone doesn't identify their practice
    — checking it first would match every other practice sharing that org too.

    User/APIKey live in SHARED_APPS — one global table for every tenant on
    the platform, not schema-isolated — so without this filter, these
    admin-only endpoints would read/modify another tenant's (or practice's)
    users or keys given nothing more than a role check and a guessable id.
    """
    if user.external_admin_id is not None:
        return Q(**{f'{prefix}external_admin_id': user.external_admin_id})
    if user.organization_id is not None:
        return Q(**{f'{prefix}organization_id': user.organization_id})
    # Neither identifier set — scope to nothing rather than risk matching
    # every other user who also happens to have both fields null.
    return Q(**{f'{prefix}pk': None})


@router.get('/users', response=list[UserSchema], auth=jwt_auth)
def list_users(request):
    if not request.user.has_role('admin', 'supervisor'):
        raise HttpError(403, 'Insufficient permissions')
    return list(
        User.objects.filter(_same_practice_q(request.user), is_active=True)
        .exclude(role=User.Role.CAREGIVER)
        .select_related('mfa')
        .order_by('last_name', 'first_name')
    )


def _latest_password_links(user_ids: list[int]) -> dict[int, PasswordSetLink]:
    """Most recent PasswordSetLink per user, in one query."""
    latest: dict[int, PasswordSetLink] = {}
    for link in PasswordSetLink.objects.filter(user_id__in=user_ids).order_by('user_id', '-created_at'):
        latest.setdefault(link.user_id, link)
    return latest


def _password_link_status(user: User, link: PasswordSetLink | None) -> tuple[str, datetime | None]:
    """Computed, not stored — see StaffSchema.password_link_status."""
    if user.last_login is not None:
        return 'active', None
    if link is None:
        return 'not_invited', None
    if link.used_at is None and link.expires_at > timezone.now():
        return 'invited', link.expires_at
    return 'expired', link.expires_at


@router.get('/admin/staffs', response=list[StaffSchema], auth=jwt_auth)
def list_admin_staffs(request, include_inactive: bool = False):
    """Return staff for the logged-in admin's practice.

    TPMS-linked practices use local DCM User rows (synced at login) scoped by
    external_admin_id. Native practices use Organization membership.
    """
    if not request.user.has_role('admin', 'supervisor'):
        raise HttpError(403, 'Admin or supervisor access required')
    if request.user.external_admin_id is None:
        return _list_native_staffs(request, include_inactive)

    qs = User.objects.filter(external_admin_id=request.user.external_admin_id).exclude(role=User.Role.CAREGIVER).select_related('mfa')
    if not include_inactive:
        qs = qs.filter(is_active=True)
    users = list(qs.order_by('last_name', 'first_name'))
    links = _latest_password_links([u.id for u in users])
    results = []
    for u in users:
        status, expires_at = _password_link_status(u, links.get(u.id))
        results.append(StaffSchema(
            id=u.external_employee_id or u.id,
            admin_id=u.external_admin_id,
            first_name=u.first_name,
            last_name=u.last_name,
            full_name=u.full_name,
            login_email=u.email,
            office_email=None,
            employee_type=u.role,
            is_active=u.is_active,
            dcm_user_id=u.id,
            role=u.role,
            mfa_required=u.mfa_required,
            mfa_enabled=u.mfa_enabled,
            password_link_status=status,
            password_link_expires_at=expires_at,
        ))
    return results


def _list_native_staffs(request, include_inactive: bool) -> list[StaffSchema]:
    """Native (non-TPMS) equivalent of list_admin_staffs — lists local Users
    bound to this admin's Organization instead of TPMS employees."""
    if request.user.organization_id is None:
        return []
    qs = User.objects.filter(organization_id=request.user.organization_id).select_related('mfa')
    if not include_inactive:
        qs = qs.filter(is_active=True)
    users = list(qs.order_by('last_name', 'first_name'))
    links = _latest_password_links([u.id for u in users])
    results = []
    for u in users:
        status, expires_at = _password_link_status(u, links.get(u.id))
        results.append(StaffSchema(
            id=u.id,
            admin_id=None,
            first_name=u.first_name,
            last_name=u.last_name,
            full_name=u.full_name,
            login_email=u.email,
            office_email=None,
            employee_type=u.role,
            is_active=u.is_active,
            dcm_user_id=u.id,
            role=u.role,
            mfa_required=u.mfa_required,
            mfa_enabled=u.mfa_enabled,
            password_link_status=status,
            password_link_expires_at=expires_at,
        ))
    return results


@router.post('/users/{user_id}/password-link', response=PasswordSetLinkGenerateResponse, auth=jwt_auth)
@audit_security('auth.password_link')
def generate_password_set_link(request, user_id: int, data: PasswordSetLinkGenerateRequest):
    """Admin-generated one-time link so a synced provider can set their DCM
    login password, instead of relying on TherapyPMS's /ios/login. See
    PasswordSetLink for why generating a new link expires any prior one."""
    require_permission(request, 'admin_users_edit')
    step_up.require_step_up(request)
    try:
        user = User.objects.get(_same_practice_q(request.user), id=user_id)
    except User.DoesNotExist:
        raise HttpError(404, 'User not found')
    if user.role == User.Role.CAREGIVER:
        raise HttpError(400, 'Caregiver accounts sign in through the client portal, not this flow.')
    if data.expires_at <= timezone.now():
        raise HttpError(400, 'Expiration must be in the future')

    link, raw_token = PasswordSetLink.generate(user, created_by=request.user, expires_at=data.expires_at)
    base_url = getattr(settings, 'FRONTEND_BASE_URL', '').rstrip('/')
    url = f'{base_url}/set-password?token={raw_token}'
    from apps.notifications.service import send_password_set_invite
    send_password_set_invite(user.email, user.first_name, url, link.expires_at)
    return PasswordSetLinkGenerateResponse(url=url, expires_at=link.expires_at)


@router.post('/password-link/set-password', response=LoginResponse, auth=None)
def submit_password_set_link(request, data: PasswordSetLinkSubmitRequest):
    """Registered before GET /password-link/{token} below — Ninja/Django
    tries url patterns in registration order and the {token} converter
    matches any string including the literal "set-password", so this route
    must come first or POSTs here 405 against the {token} route instead."""
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        raise HttpError(401, 'Invalid or expired link')
    if data.password != data.password_confirm:
        raise HttpError(400, 'Passwords do not match')

    if not data.token.startswith('pwl_'):
        raise HttpError(404, 'This link is invalid or has expired')
    token_hash = hashlib.sha256(data.token.encode()).hexdigest()

    with transaction.atomic():
        # select_for_update + a fresh used_at/expires_at check inside the
        # transaction — not just PasswordSetLink.verify() up front — so two
        # concurrent requests for the same token can't both pass the check
        # and both consume it.
        link = (
            PasswordSetLink.objects.select_for_update()
            .select_related('user')
            .filter(token_hash=token_hash)
            .first()
        )
        if link is None or link.used_at is not None or link.expires_at < timezone.now():
            raise HttpError(404, 'This link is invalid or has expired')

        user = link.user
        user.set_password(data.password)
        user.save(update_fields=['password'])
        link.used_at = timezone.now()
        link.save(update_fields=['used_at'])

    return _mfa_gate(tenant, _issue_tokens(user, tenant.pk))


@router.get('/password-link/{token}', response=PasswordSetLinkInfoResponse, auth=None)
def get_password_set_link(request, token: str):
    link = PasswordSetLink.verify(token)
    if link is None:
        raise HttpError(404, 'This link is invalid or has expired')
    return PasswordSetLinkInfoResponse(
        first_name=link.user.first_name,
        email_masked=mfa.mask_email(link.user.email),
        expires_at=link.expires_at,
    )


@router.post('/password-reset/request', response=ForgotPasswordResponse, auth=None)
def request_password_reset(request, data: ForgotPasswordRequest):
    """Public, self-service counterpart to generate_password_set_link above
    — the "forgot password" link on the login page. Always returns the same
    generic message regardless of whether the email matches an account, so
    this can't be used to enumerate registered emails. Caregiver/client-
    portal accounts are excluded, same as login() above — they authenticate
    through TherapyPMS, not a DCM password."""
    generic = ForgotPasswordResponse(
        detail='If an account exists for that email, a password reset link has been sent.'
    )

    user = User.objects.filter(email__iexact=data.email, is_active=True).exclude(role=User.Role.CAREGIVER).first()
    if user is None:
        return generic

    recent = PasswordResetLink.objects.filter(user=user).order_by('-created_at').first()
    if recent and (timezone.now() - recent.created_at).total_seconds() < PASSWORD_RESET_RESEND_COOLDOWN_SECONDS:
        return generic

    link, raw_token = PasswordResetLink.generate(user, expires_at=timezone.now() + PASSWORD_RESET_LINK_TTL)
    base_url = getattr(settings, 'FRONTEND_BASE_URL', '').rstrip('/')
    url = f'{base_url}/reset-password?token={raw_token}'
    from apps.notifications.service import send_password_reset_email
    send_password_reset_email(user.email, user.first_name, url, link.expires_at)
    return generic


@router.post('/password-reset/confirm', response=LoginResponse, auth=None)
def confirm_password_reset(request, data: PasswordResetConfirmRequest):
    """Registered before GET /password-reset/{token} below — same route-
    ordering reason as submit_password_set_link vs. get_password_set_link
    above (the {token} converter would otherwise swallow "confirm")."""
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        raise HttpError(401, 'Invalid or expired link')
    if data.password != data.password_confirm:
        raise HttpError(400, 'Passwords do not match')

    if not data.token.startswith('pwr_'):
        raise HttpError(404, 'This link is invalid or has expired')
    token_hash = hashlib.sha256(data.token.encode()).hexdigest()

    with transaction.atomic():
        # select_for_update + a fresh used_at/expires_at check inside the
        # transaction, not just PasswordResetLink.verify() up front — so two
        # concurrent requests for the same token can't both pass the check
        # and both consume it.
        link = (
            PasswordResetLink.objects.select_for_update()
            .select_related('user')
            .filter(token_hash=token_hash)
            .first()
        )
        if link is None or link.used_at is not None or link.expires_at < timezone.now():
            raise HttpError(404, 'This link is invalid or has expired')

        user = link.user
        user.set_password(data.password)
        user.save(update_fields=['password'])
        link.used_at = timezone.now()
        link.save(update_fields=['used_at'])

    return _mfa_gate(tenant, _issue_tokens(user, tenant.pk))


@router.get('/password-reset/{token}', response=PasswordResetLinkInfoResponse, auth=None)
def get_password_reset_link(request, token: str):
    link = PasswordResetLink.verify(token)
    if link is None:
        raise HttpError(404, 'This link is invalid or has expired')
    return PasswordResetLinkInfoResponse(
        first_name=link.user.first_name,
        email_masked=mfa.mask_email(link.user.email),
        expires_at=link.expires_at,
    )


_ROLE_RANK = {
    User.Role.REPORTING: 0,
    User.Role.STAFF: 0,
    User.Role.SUPERVISOR: 1,
    User.Role.ADMIN: 2,
}


def _assert_can_assign_role(request, target_role: str) -> None:
    if _ROLE_RANK.get(target_role, 0) > _ROLE_RANK.get(request.user.role, 0):
        raise HttpError(403, 'You cannot grant a role higher than your own')


@router.post('/users', response={201: UserSchema, 400: ErrorResponse}, auth=jwt_auth)
@audit_security('auth.account_create')
def create_user(request, data: UserCreateRequest):
    require_permission(request, 'admin_users_edit')
    step_up.require_step_up(request)
    if data.role == User.Role.CAREGIVER:
        return 400, ErrorResponse(detail='Caregiver accounts are provisioned by portal login only')
    _assert_can_assign_role(request, data.role)
    if User.objects.filter(email=data.email).exists():
        return 400, ErrorResponse(detail='A user with this email already exists')
    user = User.objects.create_user(
        email=data.email,
        first_name=data.first_name,
        last_name=data.last_name,
        role=data.role,
        password=data.password,
        organization=request.user.organization,
        external_admin_id=request.user.external_admin_id,
    )
    return 201, user


@router.patch('/users/{user_id}', response=UserSchema, auth=jwt_auth)
@audit_security('auth.account_update')
def update_user(request, user_id: int, data: UserUpdateRequest):
    require_permission(request, 'admin_users_edit')
    if any(getattr(data, field) is not None for field in ('role', 'is_active', 'mfa_required')):
        step_up.require_step_up(request)
    try:
        user = User.objects.get(_same_practice_q(request.user), id=user_id)
    except User.DoesNotExist:
        raise HttpError(404, 'User not found')
    if user.role == User.Role.CAREGIVER or data.role == User.Role.CAREGIVER:
        raise HttpError(400, 'Caregiver accounts are provisioned and managed by portal login only')
    if data.role is not None:
        _assert_can_assign_role(request, data.role)
    for field, value in data.dict(exclude_none=True).items():
        setattr(user, field, value)
    user.save()
    return user


# Partner API keys are created, listed and revoked only by a platform
# superadmin — see apps.tenants.api ("/organization/superadmin/api-keys").
# There is deliberately no practice-admin-facing key management endpoint.


@router.get('/admin/logs', auth=jwt_auth)
def get_logs(request, limit: int = 200, category: str = 'all'):
    if not request.user.is_superuser:
        raise HttpError(403, 'Superadmin access required')
    from shared.log_buffer import LOG_CATEGORIES
    if category not in LOG_CATEGORIES:
        raise HttpError(400, 'Invalid log category')
    if not 1 <= limit <= 1000:
        raise HttpError(400, 'Limit must be between 1 and 1000')
    from shared.log_buffer import get_recent_logs, get_recent_log_entries
    return {'logs': get_recent_logs(limit, category), 'entries': get_recent_log_entries(limit, category)}


@router.get('/admin/role-permissions', auth=jwt_auth)
def get_role_permissions(request):
    """Return the full permission matrix as {role: {perm_key: bool}}.

    Rows are loaded for the login facility only (JWT / tenant).
    """
    require_permission(request, 'admin_privileges')
    from .models import RolePermission
    from .permissions import PERMISSION_DEFAULTS, _apply_role_guarantees

    org = resolve_permission_organization(request)
    result: dict = {
        role: dict(defaults)
        for role, defaults in PERMISSION_DEFAULTS.items()
    }
    # Caregiver access is identity-scoped (see apps.caregiver_portal), never
    # permission-key-scoped — exclude it even if a legacy RolePermission row
    # exists, so it can never resurface as an editable row in the Privileges UI.
    rows = RolePermission.objects.filter(organization=org).exclude(role=User.Role.CAREGIVER)
    for row in rows:
        merged = {**result.get(row.role, {}), **(row.permissions or {})}
        result[row.role] = _apply_role_guarantees(row.role, merged)
    result.pop(User.Role.CAREGIVER, None)
    for role in list(result.keys()):
        result[role] = _apply_role_guarantees(role, result[role])
    return result


@router.put('/admin/role-permissions', auth=jwt_auth)
@audit_security('auth.permissions_change')
def save_role_permissions(request, body: dict = Body(...)):
    """Save the permission matrix for the login facility.
    Body: {role: {perm_key: bool}}. Persists one RolePermission row per role
    under the Organization resolved from the logged-in user's JWT/tenant.
    """
    require_permission(request, 'admin_privileges')
    step_up.require_step_up(request)
    from .models import RolePermission
    from .permissions import PERMISSION_DEFAULTS, _apply_role_guarantees

    org = resolve_permission_organization(request)

    # Caregiver is deliberately excluded — its access is identity-scoped
    # (apps.caregiver_portal), not permission-key-scoped, and must never
    # become toggleable via this admin page.
    valid_roles = {c[0] for c in User.Role.choices} - {User.Role.CAREGIVER}
    for role, perms in body.items():
        if role not in valid_roles:
            raise HttpError(400, f'Invalid role: {role}')
        if not isinstance(perms, dict):
            raise HttpError(400, f'Permissions must be an object for role {role}')

    saved: dict = {}
    for role, perms in body.items():
        # Supervisors must retain org-management tools to grant staff access.
        if role == User.Role.SUPERVISOR:
            perms = {
                **perms,
                'admin_users_view': True,
                'admin_users_edit': True,
                'admin_privileges': True,
            }
        # Any settings subsection implies Settings page access in the sidebar.
        if any(
            key.startswith('settings_') and key.endswith('_view') and key != 'settings_view' and bool(value)
            for key, value in perms.items()
        ):
            perms = {**perms, 'settings_view': True}
        RolePermission.objects.update_or_create(
            organization=org,
            role=role,
            defaults={'permissions': perms},
        )
        saved[role] = _apply_role_guarantees(role, {**PERMISSION_DEFAULTS.get(role, {}), **perms})

    return {
        'ok': True,
        'organization_id': org.pk,
        'organization_name': org.name,
        'permissions': saved,
    }
