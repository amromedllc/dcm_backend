"""Resolve DocuSeal download manifests and fetch bounded, same-origin PDF bytes."""
import json
import re
from urllib.parse import urljoin, urlsplit

import requests
from django.conf import settings
from ninja.errors import HttpError

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024


def _origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def _fetch(url):
    try:
        # Never forward application credentials or follow an unverified redirect.
        with requests.get(url, timeout=(5, 30), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise HttpError(502, f'DocuSeal document download returned HTTP {response.status_code}. Please retry after the form is complete.')
            chunks, size = [], 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise HttpError(502, 'The completed PDF exceeds the 20 MB limit')
                chunks.append(chunk)
            return b''.join(chunks)
    except requests.RequestException:
        raise HttpError(502, 'Could not retrieve the completed PDF. Please retry.') from None


def _is_pdf(data):
    return data.startswith(b'%PDF-') and b'%%EOF' in data[-2048:]


def _manifest(data):
    if len(data) <= MAX_MANIFEST_BYTES:
        try:
            links = json.loads(data)
            if isinstance(links, list) and 1 <= len(links) <= 50 and all(
                isinstance(link, str) and 0 < len(link) <= 8192 for link in links
            ):
                return links
        except (ValueError, UnicodeError):
            pass
    raise HttpError(502, 'DocuSeal did not return a completed PDF or a valid document download list. Please retry.')


def _document_url(base, link):
    try:
        url = urljoin(base + '/', link)
        parsed = urlsplit(url)
        if (any(ord(char) <= 32 or ord(char) == 127 for char in link)
                or '\\' in link or parsed.username or parsed.password or parsed.fragment
                or _origin(url) != _origin(base)):
            raise ValueError
        return url
    except ValueError:
        raise HttpError(502, 'DocuSeal returned a document link outside its configured origin. Ask an administrator to check the form server URL.') from None


def download_completed_form(slug):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', slug or ''):
        raise HttpError(409, 'The completed form has no valid download reference')
    base = settings.DOCUSEAL_BASE_URL.rstrip('/')
    parsed = urlsplit(base)
    try:
        if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError
        _origin(base)
    except ValueError:
        raise HttpError(503, 'Form downloads are not configured') from None
    endpoint = f'{base}/submitters/{slug}/download'
    data = _fetch(endpoint)
    if _is_pdf(data):
        return data
    links = _manifest(data)
    if len(links) > 1:
        # DocuSeal enforces that all submitters completed and this slug is the
        # last completed submitter before returning a combined-document link.
        data = _fetch(endpoint + '?combined=true')
        if _is_pdf(data):
            return data
        links = _manifest(data)
        if len(links) != 1:
            raise HttpError(502, 'A single combined PDF is not available. Complete all form signers and retry.')
    data = _fetch(_document_url(base, links[0]))
    if not _is_pdf(data):
        raise HttpError(502, 'The document link did not return a PDF. Please retry after the form is complete.')
    return data
