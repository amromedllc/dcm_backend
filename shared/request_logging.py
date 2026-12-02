"""Request metadata only: no URL parameters, headers, bodies, or user identifiers."""
import json
import logging
from time import perf_counter
from uuid import uuid4

logger = logging.getLogger('dcm.api.requests')


class APIRequestLoggingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith('/api/v1/'):
            return self.get_response(request)
        started = perf_counter()
        status = 500
        try:
            response = self.get_response(request)
            status = response.status_code
            return response
        finally:
            # Resolver route is the template, never the concrete clinical URL.
            route = getattr(getattr(request, 'resolver_match', None), 'route', None) or '<unmatched>'
            method = request.method if request.method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS') else 'OTHER'
            metadata = {'request_id': str(uuid4()), 'method': method, 'route': route, 'status': status,
                        'duration_ms': round((perf_counter() - started) * 1000, 2)}
            logger.log(logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO,
                       json.dumps(metadata),
                       extra={'status_code': status, 'request_metadata': metadata})
