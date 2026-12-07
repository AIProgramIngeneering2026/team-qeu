"""P6 contract and integration tests through REST API, Job, Tool and real HTTP fake."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
from task_service.api import create_app
from task_service.http_adapter import HTTPAdapter, RetryPolicy
from task_service.migrations import apply_migrations
from task_service.sqlite_repository import SQLiteJobRepository
from tests.fake_provider import fake_provider, Reply


class ExternalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / 'jobs.sqlite3')
        apply_migrations(self.db)

    def run_job(self, url, policy=None, resource='items/42'):
        start = time.monotonic()
        with TestClient(create_app(self.db, provider_url=url, provider_policy=policy)) as client:
            created = client.post('/jobs', json={'operation': 'http.get', 'params': {'resource': resource}})
            self.assertEqual(202, created.status_code, created.text)
            self.assertEqual('created', created.json()['status'])
            job_id = created.json()['id']
            response = client.get('/jobs/' + job_id)
            self.assertEqual(200, response.status_code)
            data = response.json()
            stored = SQLiteJobRepository(self.db).get(job_id)
            self.assertEqual((data['status'], data.get('result'), data.get('error')),
                             (stored.status, stored.result, stored.error))
        return data, time.monotonic() - start

    def assert_failed(self, data, code):
        self.assertEqual('failed', data['status'])
        self.assertEqual(code, data['error']['code'])
        self.assertNotIn('result', data)

    def test_success_through_job(self):
        with fake_provider(Reply(content_type='application/json; charset=utf-8')) as (url, calls):
            data, _ = self.run_job(url)
            self.assertEqual('done', data['status'])
            self.assertEqual({'value': 'ready'}, data['result'])
            self.assertEqual([('/items/42', 'application/json')], calls)

    def test_readable_body_wrong_http_status(self):
        with fake_provider(Reply(201)) as (url, calls):
            data, _ = self.run_job(url)
            self.assert_failed(data, 'PROVIDER_REQUEST_FAILED')
            self.assertEqual(1, len(calls))

    def test_readable_body_wrong_or_missing_header(self):
        for content_type in ('text/plain', None):
            with self.subTest(content_type=content_type), fake_provider(Reply(content_type=content_type)) as (url, calls):
                data, _ = self.run_job(url)
                self.assert_failed(data, 'PROVIDER_BAD_RESPONSE')
                self.assertEqual(1, len(calls))

    def test_regression_missing_value(self):
        with fake_provider(Reply(body=b'{"unexpected":"ready"}')) as (url, calls):
            data, _ = self.run_job(url)
            self.assert_failed(data, 'PROVIDER_BAD_RESPONSE')
            self.assertEqual(1, len(calls))

    def test_bad_json(self):
        with fake_provider(Reply(body=b'{broken')) as (url, calls):
            data, _ = self.run_job(url)
            self.assert_failed(data, 'PROVIDER_BAD_RESPONSE')
            self.assertEqual(1, len(calls))

    def test_wrong_value_type(self):
        for body in (b'[]', b'{"value":null}', b'{"value":42}', b'{"value":""}'):
            with self.subTest(body=body), fake_provider(Reply(body=body)) as (url, calls):
                data, _ = self.run_job(url)
                self.assert_failed(data, 'PROVIDER_BAD_RESPONSE')
                self.assertEqual(1, len(calls))

    def test_slow_provider_attempt_timeout_then_success(self):
        policy = RetryPolicy(attempt_timeout=0.25, total_timeout=2, backoff=0.02)
        with fake_provider(Reply(delay=0.8), Reply()) as (url, calls):
            data, elapsed = self.run_job(url, policy)
            self.assertEqual('done', data['status'])
            self.assertEqual(2, len(calls))
            self.assertLess(elapsed, 2)

    def test_total_deadline_on_slow_provider(self):
        policy = RetryPolicy(attempt_timeout=0.25, total_timeout=0.55, max_attempts=3, backoff=0.03)
        with fake_provider(*[Reply(delay=1)] * 3) as (url, calls):
            data, elapsed = self.run_job(url, policy)
            self.assert_failed(data, 'PROVIDER_TIMEOUT')
            self.assertGreaterEqual(elapsed, 0.25)
            self.assertLess(elapsed, 1.2)  # small scheduling allowance for CI
            self.assertLessEqual(len(calls), 3)

    def test_retry_503_then_success(self):
        with fake_provider(Reply(503), Reply()) as (url, calls):
            data, _ = self.run_job(url)
            self.assertEqual('done', data['status'])
            self.assertEqual({'value': 'ready'}, data['result'])
            self.assertEqual(2, len(calls))

    def test_permanent_error_and_redirect_no_retry(self):
        for status in (400, 404, 429, 302):
            with self.subTest(status=status), fake_provider(Reply(status)) as (url, calls):
                data, _ = self.run_job(url)
                self.assert_failed(data, 'PROVIDER_REQUEST_FAILED')
                self.assertEqual(1, len(calls))

    def test_retry_limit(self):
        with fake_provider(*[Reply(503)] * 4) as (url, calls):
            data, _ = self.run_job(url)
            self.assert_failed(data, 'PROVIDER_REQUEST_FAILED')
            self.assertEqual(3, len(calls))

    def test_disconnect_then_success(self):
        with fake_provider(Reply(disconnect=True), Reply()) as (url, calls):
            data, _ = self.run_job(url)
            self.assertEqual('done', data['status'])
            self.assertEqual(2, len(calls))

    def test_disconnect_exhausted(self):
        with fake_provider(*[Reply(disconnect=True)] * 3) as (url, calls):
            data, _ = self.run_job(url)
            self.assert_failed(data, 'PROVIDER_REQUEST_FAILED')
            self.assertEqual(3, len(calls))

    def test_no_retry_if_backoff_exceeds_budget(self):
        policy = RetryPolicy(total_timeout=0.8, backoff=1)
        with fake_provider(Reply(503)) as (url, calls):
            data, _ = self.run_job(url, policy)
            self.assert_failed(data, 'PROVIDER_TIMEOUT')
            self.assertEqual(1, len(calls))

    def test_invalid_resource_not_saved_or_sent(self):
        with fake_provider() as (url, calls), TestClient(create_app(self.db, provider_url=url)) as client:
            for params in ({}, {'resource': 1}, {'resource': ''}, {'resource': 'x' * 256},
                           {'resource': '//internal'}, {'resource': '/absolute'}, {'resource': '../secret'},
                           {'resource': 'https://other'}, {'resource': 'a//b'}, {'resource': 'x?y'},
                           {'resource': 'ok', 'extra': 1}):
                with self.subTest(params=params):
                    r = client.post('/jobs', json={'operation': 'http.get', 'params': params})
                    self.assertEqual(400, r.status_code)
                    self.assertEqual('INVALID_PARAMS', r.json()['error']['code'])
            self.assertEqual([], calls)
            with closing(sqlite3.connect(self.db)) as con:
                self.assertEqual(0, con.execute('SELECT COUNT(*) FROM jobs').fetchone()[0])

    def test_invalid_provider_config(self):
        for url in ('file:///etc/passwd', 'http://', 'http://user:pass@localhost', 'http://localhost?q=1', 'http://localhost#x'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                HTTPAdapter(url)
