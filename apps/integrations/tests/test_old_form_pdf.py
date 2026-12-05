"""Port-free transport regressions using synthetic responses, never live TPMS."""
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock, patch
import jwt
import requests
from django.test import SimpleTestCase, override_settings
from apps.integrations import assigned_notes_client as client

PDF = b'%PDF-1.4\nSynthetic\n%%EOF\n'
SECRET = 'synthetic-only-signing-key-not-for-production'


@override_settings(TPMS_API_BASE_URL='https://tpms.example.test', TPMS_API_TIMEOUT_SECONDS=2,
                   TPMS_PROGRESSLY_SHARED_SECRET=SECRET)
class OldFormPdfTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(external_employee_id=501)

    def response(self, payload=None, content_type='application/pdf', data=PDF, status=200):
        response = Mock(status_code=status, headers={'Content-Type': content_type})
        response.json.return_value = payload
        response.iter_content.return_value = [data]
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def listing(self, identifier='custom-456-123'):
        return self.response({'status': 'success', 'notes': [
            {'id': identifier, 'name': 'Synthetic note', 'url': 'https://tpms.example.test/form/456'}]})

    def test_complete_identifier_pdf_bytes_and_fresh_tokens(self):
        with patch.object(client.requests, 'post', side_effect=[self.listing(), self.response()]) as post:
            self.assertEqual(client.download_created_session_form(self.user, 123, 'custom-456-123'), PDF)
        first, second = post.call_args_list
        self.assertTrue(second.args[0].endswith('/api/v1/ios/progressly/sn-pdf'))
        body = second.kwargs['json']
        self.assertEqual(body['session_id'], 123)
        self.assertEqual(body['created_note_id'], 'custom-456-123')
        claims = [jwt.decode(call.kwargs['json']['token'], SECRET, algorithms=['HS256'], audience='tpms-progressly')
                  for call in (first, second)]
        self.assertNotEqual(claims[0]['jti'], claims[1]['jti'])
        self.assertEqual(claims[1]['tpms_user_id'], 501)
        self.assertFalse(second.kwargs['allow_redirects'])
        self.assertTrue(second.kwargs['stream'])

    def test_existing_url_only_completion_api_is_preserved(self):
        with patch.object(client.requests, 'post', return_value=self.listing()):
            self.assertEqual(client.fetch_created_session_notes(self.user, 123), ['https://tpms.example.test/form/456'])

    def test_identifier_must_belong_to_session_and_is_never_guessed(self):
        for identifier in ('custom-other-123', 'custom-456-123 '):
            with self.subTest(identifier=identifier), patch.object(client.requests, 'post', return_value=self.listing()) as post:
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.download_created_session_form(self.user, 123, identifier)
                self.assertEqual(error.exception.status, 404)
                self.assertEqual(post.call_count, 1)
        with patch.object(client.requests, 'post', return_value=self.listing(None)) as post:
            with self.assertRaises(client.AssignedNotesError):
                client.download_created_session_form(self.user, 123, 'custom-456-123')
            self.assertEqual(post.call_count, 1)

    def test_json_redirect_and_non_pdf_responses_are_rejected_without_echoing_body(self):
        for response in (self.response(content_type='application/json', data=b'{"token":"private"}'),
                         self.response(status=302), self.response(status=502), self.response(data=b'private')):
            with self.subTest(status=response.status_code), patch.object(client.requests, 'post', side_effect=[self.listing(), response]):
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.download_created_session_form(self.user, 123, 'custom-456-123')
                self.assertNotIn('private', str(error.exception))

    def test_size_limit_and_connection_failure(self):
        with patch('apps.notes.form_download.MAX_PDF_BYTES', 4), patch.object(client.requests, 'post', side_effect=[self.listing(), self.response()]):
            with self.assertRaises(client.AssignedNotesError):
                client.download_created_session_form(self.user, 123, 'custom-456-123')
        with patch.object(client.requests, 'post', side_effect=[self.listing(), requests.Timeout('private')]):
            with self.assertRaises(client.AssignedNotesError) as error:
                client.download_created_session_form(self.user, 123, 'custom-456-123')
            self.assertNotIn('private', str(error.exception))

    def test_builtin_and_invalid_ids_are_rejected_before_any_upstream_request(self):
        for identifier in ('19-123', '456', 'custom-', '', None, 19):
            with self.subTest(identifier=identifier), patch.object(client.requests, 'post') as post:
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.download_created_session_form(self.user, 123, identifier)
                self.assertEqual(error.exception.status, 422)
                post.assert_not_called()

    def test_upstream_422_remains_422_and_does_not_expose_json_body(self):
        with patch.object(client.requests, 'post', side_effect=[self.listing(), self.response(
                status=422, content_type='application/json', data=b'{"detail":"private"}')]):
            with self.assertRaises(client.AssignedNotesError) as error:
                client.download_created_session_form(self.user, 123, 'custom-456-123')
        self.assertEqual(error.exception.status, 422)
        self.assertIn('422', str(error.exception))
        self.assertNotIn('private', str(error.exception))

    def test_document_checksum_matches_returned_bytes(self):
        for supplied in (hashlib.sha256(PDF).hexdigest(), hashlib.sha256(PDF).hexdigest().upper()):
            response = self.response()
            response.headers['X-Document-SHA256'] = supplied
            with self.subTest(supplied=supplied), patch.object(client.requests, 'post', side_effect=[self.listing(), response]):
                self.assertEqual(client.download_created_session_form(self.user, 123, 'custom-456-123'), PDF)

    def test_mismatched_or_malformed_document_checksum_is_rejected(self):
        for supplied in ('0' * 64, 'not-a-digest', '', 'z' * 64):
            response = self.response()
            response.headers['X-Document-SHA256'] = supplied
            with self.subTest(supplied=supplied), patch.object(client.requests, 'post', side_effect=[self.listing(), response]):
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.download_created_session_form(self.user, 123, 'custom-456-123')
                self.assertEqual(error.exception.status, 502)
                self.assertIn('checksum', str(error.exception))

    def test_json_export_errors_preserve_upstream_http_status(self):
        for status in (400, 401, 403, 404, 409, 422, 429, 500, 503):
            response = self.response(payload={'detail': 'private'}, content_type='application/json', status=status)
            with self.subTest(status=status), patch.object(client.requests, 'post', side_effect=[self.listing(), response]):
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.download_created_session_form(self.user, 123, 'custom-456-123')
                self.assertEqual(error.exception.status, status)
                self.assertNotIn('private', str(error.exception))

    def test_completed_list_errors_also_preserve_http_status(self):
        for status in (401, 403, 422, 429, 503):
            response = self.response(payload={'detail': 'private'}, content_type='application/json', status=status)
            with self.subTest(status=status), patch.object(client.requests, 'post', return_value=response):
                with self.assertRaises(client.AssignedNotesError) as error:
                    client.fetch_created_session_forms(self.user, 123)
                self.assertEqual(error.exception.status, status)
                self.assertNotIn('private', str(error.exception))
