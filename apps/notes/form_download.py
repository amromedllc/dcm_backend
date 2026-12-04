"""Bounded download of a completed submitter PDF. Never fetch a browser-supplied URL."""
import re
from urllib.parse import urlsplit

import requests
from django.conf import settings
from ninja.errors import HttpError

MAX_PDF_BYTES = 20 * 1024 * 1024


def download_completed_form(slug):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', slug or ''):
        raise HttpError(409, 'The completed form has no valid download reference')
    base = settings.DOCUSEAL_BASE_URL.rstrip('/')
    parsed = urlsplit(base)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
        raise HttpError(503, 'Form downloads are not configured')
    try:
        # No combined=true: the stored submitter need not be the last completed signer.
        # No redirects: do not follow a provider redirect to an unverified destination.
        with requests.get(f'{base}/submitters/{slug}/download', timeout=(5, 30),
                          stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise HttpError(502, 'The completed PDF is not available. Please retry later.')
            chunks, size = [], 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise HttpError(502, 'The completed PDF exceeds the 20 MB limit')
                chunks.append(chunk)
            data = b''.join(chunks)
    except requests.RequestException:
        raise HttpError(502, 'Could not retrieve the completed PDF. Please retry.') from None
    if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-2048:]:
        raise HttpError(502, 'The builder did not return a PDF. A completed PDF is required before requesting a signature.')
    return data
