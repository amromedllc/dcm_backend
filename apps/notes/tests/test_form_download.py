"""Real HTTP against a synthetic local provider; no live DocuSeal calls."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from ninja.errors import HttpError
from apps.notes.form_download import download_completed_form

PDF = b'%PDF-1.4\nSynthetic provider fixture\n%%EOF\n'


class FormDownloadTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                slug = self.path.split('/')[2]
                status = {'unavailable': 503, 'redirect': 302}.get(slug, 200)
                payload = b'<html>Sign in</html>' if slug == 'html' else b'PK\x03\x04zip' if slug == 'zip' else PDF
                self.send_response(status)
                self.send_header('Content-Type', 'application/pdf')
                if status == 302:
                    self.send_header('Location', 'https://untrusted.example.test/never-follow')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        super().tearDownClass()

    def test_completed_pdf_download_uses_real_http(self):
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            self.assertEqual(download_completed_form('completed'), PDF)

    def test_upstream_errors_redirects_html_and_archives_fail_closed(self):
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            for slug in ['unavailable', 'redirect', 'html', 'zip']:
                with self.subTest(slug=slug), self.assertRaises(HttpError) as error:
                    download_completed_form(slug)
                self.assertEqual(error.exception.status_code, 502)

    def test_size_limit_and_forged_slugs_are_rejected(self):
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            with patch('apps.notes.form_download.MAX_PDF_BYTES', 10), self.assertRaises(HttpError):
                download_completed_form('completed')
            for slug in ['../escape', 'https://other.example.test', 'a?token=synthetic', '']:
                with self.subTest(slug=slug), self.assertRaises(HttpError) as error:
                    download_completed_form(slug)
                self.assertEqual(error.exception.status_code, 409)

    def test_timeout_is_a_retryable_sanitized_error(self):
        import requests
        with patch('apps.notes.form_download.requests.get', side_effect=requests.Timeout('sensitive upstream data')):
            with self.assertRaises(HttpError) as error:
                download_completed_form('completed')
        self.assertEqual(error.exception.status_code, 502)
        self.assertNotIn('sensitive', error.exception.message)
