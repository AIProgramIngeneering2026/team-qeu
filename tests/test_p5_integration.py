"""P5: real HTTP adapter, SQLite and SQL migrations; no mocks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from fastapi.testclient import TestClient
from task_service.api import create_app, create_registry
from task_service.durable_service import DurableJobService
from task_service.migrations import apply_migrations
from task_service.sqlite_repository import SQLiteJobRepository


class ApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / 'jobs.sqlite3')
        apply_migrations(self.db)
        self.client = TestClient(create_app(self.db), raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def post_job(self, params, key=None, operation='calculator.add'):
        return self.client.post('/jobs', json={'operation': operation, 'params': params},
                                headers={} if key is None else {'Idempotency-Key': key})

    def assert_error(self, response, status, code):
        self.assertEqual(status, response.status_code, response.text)
        payload = response.json()
        self.assertEqual({'error'}, set(payload))
        self.assertEqual(code, payload['error']['code'])
        self.assertIsInstance(payload['error']['message'], str)
        self.assertTrue(payload['error']['message'])
        self.assertLessEqual(set(payload['error']), {'code', 'message', 'field'})
        self.assertNotIn('traceback', response.text.lower())

    def test_api_creation_to_result_persists_job(self):
        created = self.post_job({'a': 2, 'b': 3}, 'happy')
        self.assertEqual(202, created.status_code)
        self.assertEqual('created', created.json()['status'])
        job_id = created.json()['id']
        response = self.client.get('/jobs/' + job_id)
        self.assertEqual(200, response.status_code)
        self.assertEqual('done', response.json()['status'])
        self.assertEqual({'value': 5}, response.json()['result'])
        stored = SQLiteJobRepository(self.db).get(job_id)
        self.assertEqual(('done', {'value': 5}, None), (stored.status, stored.result, stored.error))

    def test_api_same_key_reordered_body_replays_original_job(self):
        first = self.post_job({'a': 2, 'b': 3}, 'replay')
        self.assertEqual(202, first.status_code)
        replay = self.post_job({'b': 3, 'a': 2}, 'replay')
        self.assertEqual(200, replay.status_code)
        self.assertEqual(first.json()['id'], replay.json()['id'])
        self.assertEqual({'value': 5}, replay.json()['result'])
        conflict = self.post_job({'a': 9, 'b': 3}, 'replay')
        self.assert_error(conflict, 409, 'IDEMPOTENCY_KEY_REUSED')
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(1, con.execute('SELECT COUNT(*) FROM jobs').fetchone()[0])
            self.assertEqual(1, con.execute('SELECT COUNT(*) FROM idempotency_keys').fetchone()[0])

    def test_api_no_key_creates_independent_jobs(self):
        first = self.post_job({'a': 2, 'b': 3})
        second = self.post_job({'a': 2, 'b': 3})
        self.assertEqual((202, 202), (first.status_code, second.status_code))
        self.assertNotEqual(first.json()['id'], second.json()['id'])

    def test_api_invalid_requests_return_unified_errors(self):
        cases = [
            (lambda: self.client.get('/jobs/not-a-uuid'), 400, 'INVALID_ID'),
            (lambda: self.client.get('/jobs/00000000-0000-0000-0000-000000000001'), 404, 'JOB_NOT_FOUND'),
            (lambda: self.post_job({}, operation='unknown'), 400, 'UNKNOWN_OPERATION'),
            (lambda: self.post_job({'a': True, 'b': 1}), 400, 'INVALID_PARAMS'),
            (lambda: self.post_job({'a': 1, 'b': 1}, 'x' * 129), 400, 'INVALID_PARAMS'),
            (lambda: self.client.post('/jobs', content='not json'), 415, 'UNSUPPORTED_MEDIA_TYPE'),
            (lambda: self.client.post('/jobs', content=b'x' * (1024 * 1024 + 1),
                                      headers={'Content-Type': 'application/json'}), 413, 'REQUEST_TOO_LARGE'),
        ]
        for request, status, code in cases:
            with self.subTest(status=status, code=code):
                self.assert_error(request(), status, code)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM jobs').fetchone()[0])

    def test_api_calculation_overflow_persists_failed_job(self):
        created = self.post_job({'a': 1e308, 'b': 1e308}, 'overflow', 'calculator.multiply')
        self.assertEqual(202, created.status_code)
        job_id = created.json()['id']
        actual = self.client.get('/jobs/' + job_id)
        self.assertEqual(200, actual.status_code)
        self.assertEqual('failed', actual.json()['status'])
        self.assertEqual('CALCULATION_FAILED', actual.json()['error']['code'])
        self.assertNotIn('result', actual.json())
        stored = SQLiteJobRepository(self.db).get(job_id)
        self.assertEqual('failed', stored.status)
        self.assertEqual('CALCULATION_FAILED', stored.error['code'])
        self.assertIsNone(stored.result)

    def test_migrations_empty_database_creates_schema_only_once(self):
        db = str(Path(self.temp.name) / 'fresh.sqlite3')
        self.assertFalse(Path(db).exists())
        apply_migrations(db)
        apply_migrations(db)
        with closing(sqlite3.connect(db)) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'jobs', 'idempotency_keys', 'schema_migrations'} <= tables)
            self.assertEqual([(1,), (2,)], con.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall())

    def test_repository_same_key_concurrent_creation_inserts_one_job(self):
        barrier = Barrier(2, timeout=5)

        def create():
            service = DurableJobService(create_registry(), SQLiteJobRepository(self.db))
            barrier.wait()
            job, created = service.create('calculator.add', {'a': 2, 'b': 3}, 'race')
            return job.id, created

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create) for _ in range(2)]
            results = [f.result(timeout=15) for f in futures]
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual([False, True], sorted(r[1] for r in results))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(1, con.execute('SELECT COUNT(*) FROM jobs').fetchone()[0])
            self.assertEqual(1, con.execute('SELECT COUNT(*) FROM idempotency_keys').fetchone()[0])
