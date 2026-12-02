import hmac
import logging
import json
from collections import deque
from threading import Lock
from datetime import datetime, timezone
from uuid import uuid4

from django.conf import settings
from django.http import HttpResponseForbidden, JsonResponse

_MAX_RECORDS = 1000
LOG_CATEGORIES = ('all', 'application', 'errors', 'api', 'api_errors', 'api_requests', 'email', 'audit')
_buffer: deque[tuple[frozenset[str], str]] = deque(maxlen=_MAX_RECORDS)
_entries: deque[dict] = deque(maxlen=_MAX_RECORDS)
_lock = Lock()


class RingBufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            message = record.getMessage()
        api = record.name in ('django.server', 'django.request', 'dcm.api.requests')
        categories = {'api' if api else 'application'}
        if record.levelno >= logging.ERROR and not api:
            categories.add('errors')
        if api and (record.levelno >= logging.ERROR or getattr(record, 'status_code', 0) >= 400):
            categories.add('api_errors')
        if record.name == 'dcm.api.requests':
            categories.add('api_requests')
        if record.name == 'dcm.email':
            categories = {'email'}
        if record.name == 'dcm.audit':
            categories = {'audit'}
            # Keep clinical identifiers and audit metadata out of the shared viewer.
            message = json.dumps({'event': getattr(record, 'event_type', 'audit_event'),
                                  'level': record.levelname})
        entry = {'id': str(uuid4()), 'timestamp': datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                 'level': record.levelname, 'logger': record.name,
                 'categories': sorted(categories), 'message': message}
        if record.name == 'dcm.api.requests':
            metadata = getattr(record, 'request_metadata', {})
            entry['request'] = {key: metadata[key] for key in
                                ('request_id', 'method', 'route', 'status', 'duration_ms') if key in metadata}
        with _lock:
            _buffer.append((frozenset(categories), message))
            _entries.append(entry)


def get_recent_logs(limit: int = 200, category: str = 'all') -> list[str]:
    if category not in LOG_CATEGORIES:
        raise ValueError('Invalid log category')
    with _lock:
        records = [message for kind, message in _buffer if category == 'all' or category in kind]
    if limit <= 0:
        return records
    return records[-limit:]


def get_recent_log_entries(limit: int = 200, category: str = 'all') -> list[dict]:
    if category not in LOG_CATEGORIES:
        raise ValueError('Invalid log category')
    with _lock:
        entries = [dict(entry) for entry in _entries if category == 'all' or category in entry['categories']]
    return entries[-limit:] if limit > 0 else entries


def logs_view(request):
    expected = getattr(settings, 'LOGS_ACCESS_TOKEN', '')
    provided = request.GET.get('token', '')
    if not expected or not hmac.compare_digest(expected, provided):
        return HttpResponseForbidden('Forbidden')
    limit = int(request.GET.get('limit', 200))
    return JsonResponse({'logs': get_recent_logs(limit)})
