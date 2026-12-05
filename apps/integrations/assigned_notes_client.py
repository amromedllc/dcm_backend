"""Server-only transport for the TPMS assigned-session-note contract.

The custom-page request uses the agreed old_form_builder source and diagnostic
flag. Only validated note IDs, names, and opening URLs are exposed to the UI.
"""
import hashlib
import hmac
import logging

from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

import jwt
import requests
from django.conf import settings


logger = logging.getLogger(__name__)


class AssignedNotesError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def _resolve_employee_id(user) -> int | None:
    """Return the TPMS employee id to sign into the Old Form Builder token.

    Staff/supervisor logins already carry their own external_employee_id. An
    admin-only login has none (TPMS admins aren't employees), so the Old Form
    Builder API — which only accepts an employee id — has nothing to use. In
    that case, fall back to any other employee at the same TPMS facility
    (external_admin_id) within this user's own organization, so admins can
    still open Old Form Builder without a cross-tenant lookup.
    """
    employee_id = getattr(user, 'external_employee_id', None)
    if type(employee_id) is int and employee_id > 0:
        return employee_id
    admin_id = getattr(user, 'external_admin_id', None)
    organization_id = getattr(user, 'organization_id', None)
    if not admin_id or not organization_id:
        return None
    from apps.accounts.models import User
    return User.objects.filter(
        organization_id=organization_id,
        external_admin_id=admin_id,
        external_employee_id__isnull=False,
    ).exclude(external_employee_id__lte=0).order_by('id').values_list('external_employee_id', flat=True).first()


def _sign_token(employee_id: int, shared_secret: str) -> str:
    if type(employee_id) is not int or employee_id <= 0:
        raise AssignedNotesError('An employee-linked TherapyPMS account is required for Old Form Builder.', 403)
    if not shared_secret:
        raise AssignedNotesError('Old Form Builder is not configured. Please contact an administrator.', 503)
    now = int(datetime.now(timezone.utc).timestamp())
    return jwt.encode({
        'tpms_user_id': employee_id,
        'aud': 'tpms-progressly',
        'jti': str(uuid4()),
        'iat': now,
        'exp': now + 300,
    }, shared_secret, algorithm='HS256')


def fetch_assigned_session_notes(user, session_id: int = 0):
    """Fetch the custom-page list with a fresh token per call.

    session_id=0 lists the employee's assigned forms generically (used by the
    Templates page, with no session in view). Called from a specific session,
    pass that session's TPMS appointment id (SessionRun.external_appointment_id)
    instead, so the url TPMS returns for each note is tied to that appointment
    rather than opening a generic/untied form.

    Never retry a request with the same single-use token. Never return or log the
    request token, shared secret, or unfiltered upstream errors to the browser.
    """
    if type(session_id) is not int or session_id < 0:
        raise AssignedNotesError('Invalid session reference for Old Form Builder.', 400)
    token = _sign_token(
        _resolve_employee_id(user),
        getattr(settings, 'TPMS_PROGRESSLY_SHARED_SECRET', ''),
    )
    url = settings.TPMS_API_BASE_URL.rstrip('/') + '/api/v1/ios/progressly/sn-assigned-list'
    try:
        response = requests.post(
            url,
            headers={'Accept': 'application/json'},
            json={'token': token, 'session_id': session_id, 'source_type': 'old_form_builder', 'is_diagnostic': 'Yes'},
            timeout=settings.TPMS_API_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.Timeout:
        logger.warning('old_form_builder request_failed reason=timeout')
        raise AssignedNotesError('TherapyPMS took too long to respond. Please refresh forms and try again.') from None
    except requests.RequestException:
        logger.warning('old_form_builder request_failed reason=connection')
        raise AssignedNotesError('Old Form Builder could not be reached. Please try again.') from None
    if not 200 <= response.status_code < 300:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = None
        reason = _known_error_reason(error_payload)
        logger.warning('old_form_builder upstream_request_failed status=%d reason=%s',
                       response.status_code, reason or 'unrecognized')
        raise AssignedNotesError(_upstream_error_message(response.status_code, reason))
    try:
        payload = response.json()
    except ValueError:
        raise AssignedNotesError('Old Form Builder returned an invalid response.') from None
    return _parse_notes(payload)


def fetch_created_session_forms(user, session_id: int) -> list[dict]:
    """Fetch completed forms, preserving the opaque notes[].id for PDF export.

    Unlike assigned templates, this list is the completion signal for a session.
    Legacy URL-only records retain a null ID and remain usable for viewing.

    Never retry a request with the same single-use token. Never return or log
    the request token, shared secret, or unfiltered upstream errors to the
    browser.
    """
    if type(session_id) is not int or session_id <= 0:
        raise AssignedNotesError('Invalid session reference for Old Form Builder.', 400)
    token = _sign_token(
        _resolve_employee_id(user),
        getattr(settings, 'TPMS_PROGRESSLY_SHARED_SECRET', ''),
    )
    url = settings.TPMS_API_BASE_URL.rstrip('/') + '/api/v1/ios/progressly/sn-created-list'
    try:
        response = requests.post(
            url,
            headers={'Accept': 'application/json'},
            json={'token': token, 'session_id': session_id},
            timeout=settings.TPMS_API_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.Timeout:
        logger.warning('old_form_builder created_list_request_failed reason=timeout')
        raise AssignedNotesError('TherapyPMS took too long to respond. Please refresh and try again.') from None
    except requests.RequestException:
        logger.warning('old_form_builder created_list_request_failed reason=connection')
        raise AssignedNotesError('Old Form Builder could not be reached. Please try again.') from None
    if not 200 <= response.status_code < 300:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = None
        reason = _known_error_reason(error_payload)
        logger.warning('old_form_builder created_list_upstream_request_failed status=%d reason=%s',
                       response.status_code, reason or 'unrecognized')
        raise AssignedNotesError(
            _upstream_error_message(response.status_code, reason),
            response.status_code if 400 <= response.status_code <= 599 else 502,
        )
    try:
        payload = response.json()
    except ValueError:
        raise AssignedNotesError('Old Form Builder returned an invalid response.') from None
    urls = _parse_created_urls(payload)
    return [dict(id=row.get("id") if isinstance(row, dict) else None,
                 name=row.get("name") if isinstance(row, dict) and isinstance(row.get("name"), str) else "Completed form",
                 url=url) for row, url in zip(payload["notes"], urls)]


def _parse_created_urls(payload) -> list[str]:
    if not isinstance(payload, dict) or payload.get('status') != 'success' or not isinstance(payload.get('notes'), list):
        raise AssignedNotesError('Old Form Builder returned an invalid created forms list.')
    urls = []
    for note in payload['notes']:
        raw = note.get('url') if isinstance(note, dict) else note if isinstance(note, str) else None
        if not isinstance(raw, str) or not raw.strip():
            raise AssignedNotesError('Old Form Builder returned an invalid created form.')
        candidate = raw.strip()
        try:
            URLValidator(schemes=['https'])(candidate)
            parsed = urlsplit(candidate)
            if parsed.username is not None or parsed.password is not None:
                raise ValueError
        except (ValidationError, ValueError):
            raise AssignedNotesError('Old Form Builder returned an invalid form link.') from None
        urls.append(candidate)
    return urls


def _known_error_reason(payload) -> str | None:
    if not isinstance(payload, dict):
        return None
    messages = {
        'Invalid or expired token': 'invalid_or_expired_token',
        'Token has already been used': 'token_already_used',
        'Employee not found': 'employee_not_found',
    }
    for key in ('message', 'error', 'detail'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() in messages:
            return messages[value.strip()]
    return None


def _upstream_error_message(status: int, reason: str | None = None) -> str:
    prefix = f'TherapyPMS returned HTTP {status}. '
    if reason == 'invalid_or_expired_token':
        return prefix + ('Invalid or expired token. The Progressly shared signing secret must match '
                         'TherapyPMS services.progressly.sso_secret exactly. Ask your administrator '
                         'to verify the shared secret and server clocks.')
    if reason == 'token_already_used':
        return prefix + 'Token has already been used. Refresh forms to generate a fresh signed token and request ID.'
    if reason == 'employee_not_found':
        return prefix + ('Employee not found. Ask your administrator to verify this account’s TherapyPMS '
                         'employee ID and that the employee’s facility has setting_api_type.data_collection = 4 in TherapyPMS.')
    if status in (401, 403):
        return prefix + ('Old Form Builder authorization was rejected. Ask your administrator to verify '
                         'the shared Progressly signing secret, server time, and employee access in TherapyPMS.')
    if status in (400, 422):
        return prefix + 'The assigned-forms request was rejected. Ask your administrator to check the employee mapping and API request details.'
    if status in (404, 405) or 300 <= status < 400:
        return prefix + 'The assigned-forms API address or route needs to be checked by your administrator.'
    if status == 409:
        return prefix + 'TherapyPMS rejected the single-use request. Refresh forms to send a new token.'
    if status == 429:
        return prefix + 'Too many requests. Please wait before refreshing forms.'
    if status >= 500:
        return prefix + 'The assigned-forms service is unavailable. Please try again later.'
    return prefix + 'The assigned forms could not be loaded. Please contact your administrator.'


def _parse_notes(payload) -> list[dict]:
    if (not isinstance(payload, dict) or payload.get('status') != 'success'
            or payload.get('source_type') != 'old_form_builder'
            or not isinstance(payload.get('notes'), list)):
        raise AssignedNotesError('Old Form Builder returned an invalid assigned forms list.')
    notes = []
    for note in payload['notes']:
        if (not isinstance(note, dict) or type(note.get('id')) is not int or note['id'] <= 0
                or not isinstance(note.get('name'), str) or not note['name'].strip()
                or not isinstance(note.get('url'), str)):
            raise AssignedNotesError('Old Form Builder returned an invalid assigned form.')
        url = note['url'].strip()
        try:
            URLValidator(schemes=['https'])(url)
            parsed = urlsplit(url)
            if parsed.username is not None or parsed.password is not None:
                raise ValueError
        except (ValidationError, ValueError):
            raise AssignedNotesError('Old Form Builder returned an invalid form link.') from None
        # Never forward the upstream envelope or arbitrary extra fields.
        notes.append({'id': note['id'], 'name': note['name'].strip(), 'url': url})
    return notes


def fetch_created_session_notes(user, session_id: int) -> list[str]:
    """Preserve the existing URL-only completion API."""
    return [row['url'] for row in fetch_created_session_forms(user, session_id)]


def is_exportable_custom_form_id(value) -> bool:
    """TPMS exports saved custom forms only; keep the complete opaque ID."""
    return isinstance(value, str) and value.startswith('custom-') and 7 < len(value) <= 255


def download_created_session_form(user, session_id: int, created_note_id: str) -> bytes:
    """Export an exact opaque notes[].id, after checking session membership."""
    if not is_exportable_custom_form_id(created_note_id):
        raise AssignedNotesError('PDF export supports saved custom forms only. Use View form for built-in templates.', 422)
    forms = fetch_created_session_forms(user, session_id)
    if not any(row['id'] == created_note_id for row in forms):
        raise AssignedNotesError('The completed form was not found for this session.', 404)
    token = _sign_token(_resolve_employee_id(user), getattr(settings, 'TPMS_PROGRESSLY_SHARED_SECRET', ''))
    from apps.notes.form_download import MAX_PDF_BYTES, _is_pdf
    try:
        with requests.post(
            settings.TPMS_API_BASE_URL.rstrip('/') + '/api/v1/ios/progressly/sn-pdf',
            headers={'Accept': 'application/pdf'},
            json={'token': token, 'session_id': session_id, 'created_note_id': created_note_id},
            timeout=settings.TPMS_API_TIMEOUT_SECONDS, allow_redirects=False, stream=True,
        ) as response:
            if response.status_code == 422:
                raise AssignedNotesError('TherapyPMS rejected this PDF export (HTTP 422). Select a saved custom form; built-in templates are not supported.', 422)
            if response.status_code != 200:
                raise AssignedNotesError(
                    f'Old Form Builder PDF export returned HTTP {response.status_code}. Please retry.',
                    response.status_code if 400 <= response.status_code <= 599 else 502,
                )
            if response.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/pdf':
                raise AssignedNotesError('Old Form Builder did not return a PDF. Please check that the form is complete.')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise AssignedNotesError('The completed PDF exceeds the supported size.')
                chunks.append(chunk)
            pdf = b''.join(chunks)
            if not _is_pdf(pdf):
                raise AssignedNotesError('Old Form Builder returned an invalid PDF.')
            supplied_digest = response.headers.get('X-Document-SHA256')
            if supplied_digest is not None:
                digest = hashlib.sha256(pdf).hexdigest()
                if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                        or any(char not in '0123456789abcdefABCDEF' for char in supplied_digest)
                        or not hmac.compare_digest(supplied_digest.lower(), digest)):
                    raise AssignedNotesError('The exported PDF failed its document checksum check. Please retry.')
            # Snapshot preparation persists this same verified SHA-256 with the PDF.
            return pdf
    except requests.RequestException:
        raise AssignedNotesError('Old Form Builder PDF export is temporarily unavailable. Please retry.') from None
