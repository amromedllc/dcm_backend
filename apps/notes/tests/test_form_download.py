"""Real HTTP against a synthetic local provider; no live DocuSeal calls."""
import threading
import json
from urllib.parse import urlsplit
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
                self.server.paths.append(self.path)
                parsed = urlsplit(self.path)
                slug = parsed.path.split('/')[2]
                status = {'unavailable': 503, 'redirect': 302}.get(slug, 200)
                content_type = 'application/pdf'
                payload = b'<html>Sign in</html>' if slug == 'html' else b'PK\x03\x04zip' if slug == 'zip' else PDF
                if parsed.path.startswith('/submitters/manifest'):
                    content_type = 'application/json'
                    links = ['/file/synthetic/document.pdf']
                    if slug == 'manifest-multiple' and parsed.query != 'combined=true':
                        links = ['/file/part1.pdf', '/file/part2.pdf']
                    elif slug == 'manifest-external':
                        links = ['https://untrusted.example.test/never-fetch']
                    elif slug == 'manifest-empty':
                        links = []
                    elif slug == 'manifest-credentials':
                        links = [f'http://user:password@127.0.0.1:{self.server.server_port}/file/document.pdf']
                    elif slug == 'manifest-bad-pdf':
                        links = ['/file/html']
                    payload = json.dumps(links).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                if status == 302:
                    self.send_header('Location', 'https://untrusted.example.test/never-follow')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.server.paths = []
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

    def test_resolves_the_json_download_manifest(self):
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            self.assertEqual(download_completed_form('manifest'), PDF)
        self.assertIn('/file/synthetic/document.pdf', self.server.paths)

    def test_multiple_documents_request_the_provider_combined_pdf(self):
        before = len(self.server.paths)
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            self.assertEqual(download_completed_form('manifest-multiple'), PDF)
        paths = self.server.paths[before:]
        self.assertIn('/submitters/manifest-multiple/download?combined=true', paths)
        self.assertNotIn('/file/part1.pdf', paths)
        self.assertNotIn('/file/part2.pdf', paths)

    def test_empty_unsafe_or_non_pdf_manifests_fail_closed(self):
        with override_settings(DOCUSEAL_BASE_URL=self.base):
            for slug in ['manifest-empty', 'manifest-external', 'manifest-credentials', 'manifest-bad-pdf']:
                with self.subTest(slug=slug), self.assertRaises(HttpError) as error:
                    download_completed_form(slug)
                self.assertEqual(error.exception.status_code, 502)

    def test_relative_and_same_origin_links_are_allowed_without_unsafe_origins(self):
        from apps.notes.form_download import _document_url
        self.assertEqual(_document_url('https://forms.example.test', '/file/synthetic.pdf'), 'https://forms.example.test/file/synthetic.pdf')
        for link in ['http://forms.example.test/file/doc.pdf', '//other.example.test/file/doc.pdf',
                     'https://forms.example.test:8443/file/doc.pdf', 'file:///tmp/doc.pdf',
                     'https://forms.example.test/file/doc.pdf#fragment']:
            with self.subTest(link=link), self.assertRaises(HttpError):
                _document_url('https://forms.example.test', link)


class ManifestDownloadUnitTests(SimpleTestCase):
    """Port-free checks; these do not replace the localhost HTTP fixture suite."""
    @override_settings(DOCUSEAL_BASE_URL='https://forms.example.test')
    def test_json_manifest_resolves_to_pdf_with_bounded_requests(self):
        from unittest.mock import Mock
        manifest = Mock()
        manifest.status_code = 200
        manifest.iter_content.return_value = [b'["/file/synthetic/document.pdf"]']
        manifest.__enter__ = Mock(return_value=manifest)
        manifest.__exit__ = Mock(return_value=False)
        document = Mock()
        document.status_code = 200
        document.iter_content.return_value = [PDF]
        document.__enter__ = Mock(return_value=document)
        document.__exit__ = Mock(return_value=False)
        with patch('apps.notes.form_download.requests.get', side_effect=[manifest, document]) as get:
            self.assertEqual(download_completed_form('synthetic'), PDF)
        self.assertEqual(get.call_args_list[1].args[0], 'https://forms.example.test/file/synthetic/document.pdf')
        for call in get.call_args_list:
            self.assertFalse(call.kwargs['allow_redirects'])
            self.assertTrue(call.kwargs['stream'])
            self.assertNotIn('headers', call.kwargs)

    @override_settings(DOCUSEAL_BASE_URL='https://forms.example.test')
    def test_combined_pdf_is_requested_when_provider_returns_multiple_documents(self):
        responses = [b'["/file/first.pdf", "/file/second.pdf"]', b'["/file/combined.pdf"]', PDF]
        with patch('apps.notes.form_download._fetch', side_effect=responses) as fetch:
            self.assertEqual(download_completed_form('synthetic'), PDF)
        self.assertEqual(fetch.call_args_list[1].args[0], 'https://forms.example.test/submitters/synthetic/download?combined=true')
        self.assertEqual(fetch.call_args_list[2].args[0], 'https://forms.example.test/file/combined.pdf')

    @override_settings(DOCUSEAL_BASE_URL='https://forms.example.test')
    def test_unsafe_manifest_is_not_fetched(self):
        with patch('apps.notes.form_download._fetch', return_value=b'["http://169.254.169.254/never-fetch"]') as fetch:
            with self.assertRaises(HttpError):
                download_completed_form('synthetic')
        self.assertEqual(fetch.call_count, 1)

    def test_empty_oversized_and_invalid_manifest_payloads_fail(self):
        from apps.notes.form_download import _manifest
        for data in [b'[]', b'null', b'{"url":"/file/doc.pdf"}', b'<html></html>', b'[12]', b' ' * 65537]:
            with self.subTest(data_type=type(data).__name__), self.assertRaises(HttpError):
                _manifest(data)

    def test_origin_guards_remain_in_place(self):
        from apps.notes.form_download import _document_url
        for url in ['http://forms.example.test/file/a.pdf', 'https://evil.example.test/a.pdf',
                    'https://user:password@forms.example.test/file/a.pdf', '//evil.example.test/a.pdf']:
            with self.subTest(url=url), self.assertRaises(HttpError):
                _document_url('https://forms.example.test', url)
