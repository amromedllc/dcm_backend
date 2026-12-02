import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from shared.request_logging import APIRequestLoggingMiddleware
from shared.email_logging import LoggingEmailBackend


class RequestLoggingTests(unittest.TestCase):
    def request(self):
        return SimpleNamespace(path='/api/v1/clients/private-id', method='GET',
                               resolver_match=SimpleNamespace(route='api/v1/clients/<str:client_id>'),
                               body=b'private-body', META={'HTTP_AUTHORIZATION': 'private-token'},
                               GET={'secret': 'private-query'})

    def test_success_denial_and_server_error_are_recorded_without_inputs(self):
        for status in (200, 403, 500):
            with self.assertLogs('dcm.api.requests', level='INFO') as logs:
                response = APIRequestLoggingMiddleware(lambda request: SimpleNamespace(status_code=status))(self.request())
            self.assertEqual(response.status_code, status)
            payload = json.loads(logs.records[0].getMessage())
            self.assertEqual(payload['status'], status)
            self.assertEqual(payload['route'], 'api/v1/clients/<str:client_id>')
            self.assertGreaterEqual(payload['duration_ms'], 0)
            self.assertNotIn('private-', logs.output[0])

    def test_unhandled_exception_is_preserved_and_recorded(self):
        def fail(request):
            raise RuntimeError('private-provider-error')
        with self.assertLogs('dcm.api.requests', level='INFO') as logs:
            with self.assertRaises(RuntimeError):
                APIRequestLoggingMiddleware(fail)(self.request())
        self.assertEqual(json.loads(logs.records[0].getMessage())['status'], 500)
        self.assertNotIn('private-provider-error', logs.output[0])

    def test_non_api_requests_are_not_recorded(self):
        request = self.request()
        request.path = '/health/'
        with patch('shared.request_logging.logger') as logger:
            APIRequestLoggingMiddleware(lambda request: SimpleNamespace(status_code=200))(request)
        logger.log.assert_not_called()


class EmailLoggingTests(unittest.TestCase):
    def backend(self, transport):
        with patch('shared.email_logging.settings', SimpleNamespace(EMAIL_DELIVERY_BACKEND='synthetic.backend')), \
             patch('shared.email_logging.get_connection', return_value=transport) as connect:
            backend = LoggingEmailBackend(fail_silently=True, timeout=7)
        connect.assert_called_once_with('synthetic.backend', fail_silently=True, timeout=7)
        return backend

    def test_transport_result_and_connection_behavior_are_preserved(self):
        transport = Mock()
        transport.send_messages.return_value = 1
        backend = self.backend(transport)
        message = SimpleNamespace(subject='private-subject', body='private-body', to=['private-address'])
        with self.assertLogs('dcm.email', level='INFO') as logs:
            self.assertEqual(backend.send_messages([message]), 1)
        transport.send_messages.assert_called_once_with([message])
        self.assertNotIn('private-', str(logs.output))
        backend.open()
        backend.close()
        transport.open.assert_called_once()
        transport.close.assert_called_once()

    def test_failures_and_silent_failures_are_recorded_without_provider_details(self):
        transport = Mock()
        backend = self.backend(transport)
        transport.send_messages.side_effect = RuntimeError('private-provider-error')
        with self.assertLogs('dcm.email', level='INFO') as logs:
            with self.assertRaises(RuntimeError):
                backend.send_messages([object()])
        self.assertNotIn('private-provider-error', str(logs.output))
        self.assertEqual(logs.records[-1].levelname, 'ERROR')
        transport.send_messages.side_effect = None
        transport.send_messages.return_value = 0
        with self.assertLogs('dcm.email', level='INFO') as logs:
            self.assertEqual(backend.send_messages([object()]), 0)
        self.assertEqual(logs.records[-1].levelname, 'ERROR')

    def test_empty_batch_is_not_sent(self):
        transport = Mock()
        self.assertEqual(self.backend(transport).send_messages([]), 0)
        transport.send_messages.assert_not_called()
