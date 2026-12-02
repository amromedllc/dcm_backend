"""Synthetic, database-free coverage for log filtering and endpoint access."""
import ast
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest

from shared import log_buffer


class LogBufferTests(unittest.TestCase):
    def setUp(self):
        with log_buffer._lock:
            self.previous = list(log_buffer._buffer)
            self.previous_entries = list(log_buffer._entries)
            log_buffer._buffer.clear()
            log_buffer._entries.clear()
        self.handler = log_buffer.RingBufferHandler()

    def tearDown(self):
        with log_buffer._lock:
            log_buffer._buffer.clear()
            log_buffer._buffer.extend(self.previous)
            log_buffer._entries.clear()
            log_buffer._entries.extend(self.previous_entries)

    def emit(self, name, message):
        self.handler.emit(logging.LogRecord(name, logging.INFO, '', 0, message, (), None))

    def test_categories_filter_before_limit(self):
        self.emit('django.request', 'synthetic request')
        self.emit('apps.programs', 'synthetic application')
        self.emit('django.server', 'synthetic server')
        self.assertEqual(log_buffer.get_recent_logs(1, 'application'), ['synthetic application'])
        self.assertEqual(log_buffer.get_recent_logs(1, 'api'), ['synthetic server'])
        self.assertEqual(len(log_buffer.get_recent_logs(category='all')), 3)
        self.assertEqual(log_buffer.get_recent_logs(category='api'), ['synthetic request', 'synthetic server'])

    def test_empty_and_unknown_categories(self):
        self.assertEqual(log_buffer.get_recent_logs(category='api'), [])
        with self.assertRaises(ValueError):
            log_buffer.get_recent_logs(category='unknown')

    def test_endpoint_rejects_non_superadmins_and_invalid_filters(self):
        # Load only the endpoint, avoiding Django app/database initialization.
        source = Path(__file__).resolve().parents[2] / 'apps/accounts/api.py'
        function = next(node for node in ast.parse(source.read_text()).body if isinstance(node, ast.FunctionDef) and node.name == 'get_logs')
        function.decorator_list = []
        class HttpError(Exception):
            def __init__(self, status, message):
                self.status = status
        namespace = {'HttpError': HttpError}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), namespace)
        endpoint = namespace['get_logs']
        for role in ('admin', 'staff', 'supervisor'):
            with self.assertRaises(HttpError) as error:
                endpoint(SimpleNamespace(user=SimpleNamespace(is_superuser=False, role=role)))
            self.assertEqual(error.exception.status, 403)
        request = SimpleNamespace(user=SimpleNamespace(is_superuser=True))
        self.emit('django.request', 'synthetic request')
        self.assertEqual(endpoint(request, category='api')['logs'], ['synthetic request'])
        for params in ({'category': 'unknown'}, {'limit': 0}, {'limit': 1001}):
            with self.assertRaises(HttpError) as error:
                endpoint(request, **params)
            self.assertEqual(error.exception.status, 400)

    def test_error_email_and_audit_categories(self):
        self.handler.emit(logging.LogRecord('apps.programs', logging.ERROR, '', 0, 'synthetic error', (), None))
        record = logging.LogRecord('dcm.api.requests', logging.WARNING, '', 0, 'synthetic denied request', (), None)
        record.status_code = 403
        self.handler.emit(record)
        self.emit('dcm.email', 'synthetic email result')
        audit = logging.LogRecord('dcm.audit', logging.INFO, '', 0, 'audit_event', (), None)
        audit.event_type = 'auth.login'
        audit.metadata = {'synthetic_private_data': 'must-not-appear'}
        audit.resource_id = 'private-resource'
        self.handler.emit(audit)
        self.assertEqual(log_buffer.get_recent_logs(category='errors'), ['synthetic error'])
        self.assertEqual(log_buffer.get_recent_logs(category='api_errors'), ['synthetic denied request'])
        self.assertEqual(log_buffer.get_recent_logs(category='api_requests'), ['synthetic denied request'])
        self.assertEqual(log_buffer.get_recent_logs(category='email'), ['synthetic email result'])
        self.assertIn('auth.login', log_buffer.get_recent_logs(category='audit')[0])
        self.assertNotIn('must-not-appear', str(log_buffer.get_recent_logs()))
        self.assertNotIn('private-resource', str(log_buffer.get_recent_logs()))

    def test_repeated_requests_remain_individual_with_safe_metadata(self):
        for _ in range(2):
            record = logging.LogRecord('dcm.api.requests', logging.INFO, '', 0, 'synthetic request', (), None)
            record.request_metadata = {'request_id': 'synthetic-id', 'method': 'GET',
                                       'route': 'clients/<str:client_id>', 'status': 200, 'duration_ms': 3,
                                       'body': 'private-body', 'authorization': 'private-token'}
            self.handler.emit(record)
        entries = log_buffer.get_recent_log_entries(category='api_requests')
        self.assertEqual(len(entries), 2)
        self.assertNotEqual(entries[0]['id'], entries[1]['id'])
        self.assertIn('timestamp', entries[0])
        self.assertEqual(entries[0]['request']['duration_ms'], 3)
        self.assertNotIn('private-', str(entries))
        self.assertEqual(len(log_buffer.get_recent_log_entries(1, 'api_requests')), 1)
        self.assertEqual(log_buffer.get_recent_log_entries(category='email'), [])
