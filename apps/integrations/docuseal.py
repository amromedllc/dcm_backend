"""
SSO handoff into DocuSeal (docuseal/), which already exposes a
`GET /sso/login?token=<jwt>` endpoint built for a TherapyPMS-driven login.
This mints a token that endpoint will accept for a DCM user, scoping them to
a DocuSeal Account per facility/organization so PDF e-sign templates stay
correctly siloed per practice.
"""
import hmac
import logging
from datetime import timedelta

import jwt
import requests
from django.conf import settings
from django.utils import timezone

from apps.accounts.models import User
from ninja.errors import HttpError

logger = logging.getLogger(__name__)

SSO_TOKEN_TTL_MINUTES = 5
SESSION_NOTE_TREATMENT_TYPE = 'Session Note'


def _facility_for_user(user: User) -> tuple[str, str | None]:
    if user.external_admin_id is not None:
        # TherapyPMS DB removed — facility name is optional for DocuSeal SSO
        return str(user.external_admin_id), None

    if user.organization_id is not None:
        return f'dcm-org-{user.organization_id}', user.organization.name

    return f'dcm-user-{user.id}', None


def _sso_token(user: User, **extra_claims) -> str:
    facility_id, facility_name = _facility_for_user(user)
    now = timezone.now()
    payload = {
        'email': user.email,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'user_type': user.role,
        'facility_id': facility_id,
        'facility_name': facility_name,
        'iat': now.timestamp(),
        'exp': (now + timedelta(minutes=SSO_TOKEN_TTL_MINUTES)).timestamp(),
        **extra_claims,
    }
    return jwt.encode(payload, settings.DOCUSEAL_SSO_SECRET, algorithm='HS256')


def build_sso_redirect_url(user: User) -> str:
    token = _sso_token(user)
    return f'{settings.DOCUSEAL_BASE_URL}/sso/login?token={token}'


def build_template_url(user: User, template_id: int | str) -> str:
    """
    Deep-links straight into a specific template's preview page
    (/templates/{id}/preview) instead of the dashboard root —
    sso_login_controller already redirects there when `template_id` is present
    in the JWT.
    """
    token = _sso_token(user, template_id=template_id)
    return f'{settings.DOCUSEAL_BASE_URL}/sso/login?token={token}'


def build_upload_url(user: User) -> str:
    """
    Deep-links straight into DocuSeal's "new template" upload dialog instead
    of the dashboard root. DCM's upload button only exists to create Session
    Note templates, so nothing here needs a folder tag or other marker —
    everything uploaded through this link is, by construction, a Session Note
    template (see list_uploaded_session_note_templates below).
    """
    token = _sso_token(user, redirect_to='new_template')
    return f'{settings.DOCUSEAL_BASE_URL}/sso/login?token={token}'


def list_session_note_templates(user: User) -> list[dict]:
    """
    Session Note DocuSeal templates for this user's facility.

    Previously read from TPMS `docu_seal_template_names`. That database is
    gone — prefer templates uploaded through DCM's DocuSeal account instead.
    """
    return list_uploaded_session_note_templates(user)


def _docuseal_account_user(user: User) -> User:
    """Resolve the facility connector identity, without changing the caller's role.

    Staff may fill facility templates without having a provisioned DocuSeal
    account/token of their own. Use an active administrator of the exact same
    mapped facility; never use an administrator from another practice or tenant.
    """
    from django.db.models import Q
    from apps.tenants.models import OrganizationTpmsAdminId
    from shared.tenancy import current_org_id

    organization_id = current_org_id()
    if user.organization_id not in (None, organization_id):
        raise HttpError(403, 'The form account does not belong to this organization')
    admins = User.objects.filter(role='admin', is_active=True)
    if user.external_admin_id is not None:
        if not OrganizationTpmsAdminId.objects.filter(
            organization_id=organization_id, admin_id=user.external_admin_id, is_active=True,
        ).exists():
            raise HttpError(403, 'The form facility is not available in this organization')
        admins = admins.filter(external_admin_id=user.external_admin_id).filter(
            Q(organization_id=organization_id) | Q(organization_id__isnull=True))
    else:
        if user.organization_id != organization_id:
            raise HttpError(403, 'The form account is not linked to this organization')
        admins = admins.filter(organization_id=organization_id, external_admin_id__isnull=True)
    if user.role == 'admin' and user.is_active:
        return user
    return admins.order_by('id').first() or user


def _fetch_docuseal_access_token(user: User) -> str | None:
    account_user = _docuseal_account_user(user)
    try:
        response = requests.get(
            f'{settings.DOCUSEAL_BASE_URL}/public_access_token',
            params={'email': account_user.email},
            timeout=10,
        )
        response.raise_for_status()
        token = response.json().get('token')
        return token if isinstance(token, str) and token.strip() else None
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        # Do not log identities, capability URLs, credentials or upstream bodies.
        logger.warning('docuseal_account_token_unavailable')
        return None


def list_uploaded_session_note_templates(user: User) -> list[dict]:
    """Facility templates using the same administrator-backed connector for staff."""
    token = _fetch_docuseal_access_token(user)
    if not token:
        raise HttpError(503, 'Could not connect to the facility form account. Please retry or ask an administrator to check the DocuSeal connection.')

    try:
        response = requests.get(
            f'{settings.DOCUSEAL_BASE_URL}/api/templates',
            headers={'X-Auth-Token': token},
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException:
        logger.warning('docuseal_facility_templates_unavailable')
        raise HttpError(502, 'Could not load New Form Builder templates. Please retry.') from None

    return [
        {
            'id': template['id'],
            'external_template_id': str(template['id']),
            'name': template.get('name', ''),
            'treatment_type': SESSION_NOTE_TREATMENT_TYPE,
            'folder_name': template.get('folder_name', ''),
            'created_at': template.get('created_at', ''),
        }
        for template in response.json().get('data', [])
    ]


def create_session_note_submission(user: User, template_id: int, external_id: str) -> dict:
    """
    Creates a DocuSeal submission from an uploaded template so the caller can
    fill/sign it immediately (send_email=False — no email invite, this is
    filled in-session, not mailed out).

    `external_id` is set to the DCM SessionRun id so the form.completed
    webhook (see verify_webhook_signature + the /docuseal/webhook receiver)
    can match the submission back to the right session without us having to
    track DocuSeal's submission id ourselves ahead of time.

    Returns the first submitter's {id, slug, embed_src} — with one submitter
    (the staff member filling it out) per submission, there's only one.
    """
    token = _fetch_docuseal_access_token(user)
    if not token:
        raise RuntimeError('No DocuSeal access token available for this user')

    response = requests.post(
        f'{settings.DOCUSEAL_BASE_URL}/api/templates/{template_id}/submissions',
        headers={'X-Auth-Token': token},
        json={
            'send_email': False,
            'submitters': [
                {
                    'name': f'{user.first_name} {user.last_name}'.strip() or user.email,
                    'email': user.email,
                    'external_id': external_id,
                },
            ],
        },
        timeout=10,
    )
    response.raise_for_status()
    submitters = response.json()
    submitter = submitters[0]
    return {
        'id': submitter['id'],
        'slug': submitter['slug'],
        'url': submitter['embed_src'],
    }


def fetch_submitter_completed_at(user: User, submitter_id: int):
    """Fallback for environments where DocuSeal's form.completed webhook can't
    reach this install (e.g. a local dev instance with no public callback
    URL) — polls the submitter directly instead of waiting on the webhook.
    Returns a datetime, or None if still incomplete / the lookup failed.
    """
    token = _fetch_docuseal_access_token(user)
    if not token:
        return None

    try:
        response = requests.get(
            f'{settings.DOCUSEAL_BASE_URL}/api/submitters/{submitter_id}',
            headers={'X-Auth-Token': token},
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException:
        logger.exception('Failed to fetch DocuSeal submitter %s for %s', submitter_id, user.email)
        return None

    completed_at = response.json().get('completed_at')
    if not completed_at:
        return None

    from django.utils.dateparse import parse_datetime
    return parse_datetime(completed_at)


def verify_webhook_signature(request) -> bool:
    secret = request.headers.get('X-Dcm-Webhook-Secret') or ''
    return bool(settings.DOCUSEAL_WEBHOOK_SECRET) and hmac.compare_digest(secret, settings.DOCUSEAL_WEBHOOK_SECRET)


def build_submission_url(slug: str) -> str:
    """/s/{slug} is a public DocuSeal URL (no session/auth needed) — safe to
    reconstruct directly from a stored slug rather than re-minting anything."""
    return f'{settings.DOCUSEAL_BASE_URL}/s/{slug}'
