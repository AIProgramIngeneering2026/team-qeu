"""P7 health probes and real PostgreSQL integration; isolated test schemas."""
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from task_service.api import create_app, create_registry
from task_service.durable_service import DurableJobService
from task_service.job import Job
from task_service.migrations import apply_migrations
from task_service.postgres_migrations import apply_postgres_migrations, main as migrate_main
from task_service.postgres_repository import PostgresJobRepository
from task_service.sqlite_repository import SQLiteJobRepository
from task_service.transfer_sqlite import transfer_sqlite, main as transfer_main


class HealthTests(unittest.TestCase):
    def test_sqlite_probe_missing_schema_and_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'jobs.sqlite3')
            with TestClient(create_app(path)) as client:
                self.assertEqual(200, client.get('/live').status_code)
                self.assertEqual(503, client.get('/ready').status_code)
                apply_migrations(path)
                self.assertEqual({'status': 'ready'}, client.get('/ready').json())
                self.assertEqual(200, client.get('/live').status_code)

    def test_background_exception_is_sanitized(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'jobs.sqlite3')
            apply_migrations(path)
            with TestClient(create_app(path)) as client, \
                 patch('task_service.durable_service.DurableJobService.run', side_effect=RuntimeError('PRIVATE_SECRET')), \
                 self.assertLogs('qeu.events', level='INFO') as captured:
                created = client.post('/jobs', json={'operation': 'calculator.add', 'params': {'a': 1, 'b': 2}})
                self.assertEqual(202, created.status_code)
            output = '\n'.join(captured.output)
            self.assertNotIn('PRIVATE_SECRET', output)
            self.assertIn('BACKGROUND_EXECUTION_ERROR', output)
            self.assertIn(created.headers['X-Correlation-ID'], output)
            self.assertIn(created.json()['id'], output)

    def test_cli_requires_dsn_and_hides_failure_details(self):
        with patch.dict(os.environ, {'QEU_DATABASE_URL': ''}):
            with self.assertRaisesRegex(SystemExit, 'QEU_DATABASE_URL is required'):
                migrate_main()
            with patch('sys.argv', ['transfer_sqlite', '--source', 'missing.sqlite3']):
                with self.assertRaisesRegex(SystemExit, 'QEU_DATABASE_URL is required'):
                    transfer_main()
        with patch.dict(os.environ, {'QEU_DATABASE_URL': 'postgresql://qeu:secret@db/qeu'}):
            with patch('task_service.postgres_migrations.apply_postgres_migrations', side_effect=RuntimeError('secret')):
                with self.assertRaisesRegex(SystemExit, '^PostgreSQL migration failed;') as err:
                    migrate_main()
                self.assertNotIn('secret', str(err.exception))
            with patch('sys.argv', ['transfer_sqlite', '--source', 'missing.sqlite3']):
                with self.assertRaisesRegex(SystemExit, '^Transfer failed;'):
                    transfer_main()


class IsolatedPostgres:
    def setUp(self):
        import psycopg
        from psycopg import sql
        base = os.environ['QEU_TEST_POSTGRES_DSN']
        self.schema = 'p7_' + uuid4().hex
        with psycopg.connect(base, connect_timeout=3) as con:
            con.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        def cleanup():
            with psycopg.connect(base, connect_timeout=3) as con:
                con.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))
        self.addCleanup(cleanup)
        parts = urlsplit(base)
        query = dict(parse_qsl(parts.query))
        query['options'] = (query.get('options', '') + ' -c search_path=' + self.schema).strip()
        self.dsn = urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))
        self.repo = PostgresJobRepository(self.dsn)


@unittest.skipUnless(os.environ.get('QEU_TEST_POSTGRES_DSN'), 'QEU_TEST_POSTGRES_DSN not set (real PostgreSQL required)')
class PostgresTests(IsolatedPostgres, unittest.TestCase):
    def test_migrations_and_health(self):
        with TestClient(create_app(self.dsn)) as client:
            self.assertEqual(200, client.get('/live').status_code)
            self.assertEqual(503, client.get('/ready').status_code)
            with patch.dict(os.environ, {'QEU_DATABASE_URL': self.dsn}):
                migrate_main()
            apply_postgres_migrations(self.dsn)
            self.assertEqual({'status': 'ready'}, client.get('/ready').json())
            self.assertEqual(200, client.get('/live').status_code)
        with self.repo._connect() as con:
            self.assertEqual([{'version': 1}, {'version': 2}], con.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall())

    def test_api_persistence_idempotency_failure(self):
        apply_postgres_migrations(self.dsn)
        payload = {'operation': 'calculator.add', 'params': {'a': 2, 'b': 3}}
        headers = {'Idempotency-Key': 'p7-demo'}
        with TestClient(create_app(self.dsn)) as client:
            created = client.post('/jobs', json=payload, headers=headers)
            self.assertEqual(202, created.status_code)
            job_id = created.json()['id']
            result = client.get('/jobs/' + job_id)
            self.assertEqual(200, result.status_code)
            self.assertEqual({'value': 5}, result.json()['result'])
            replay = client.post('/jobs', json=payload, headers=headers)
            self.assertEqual((200, job_id), (replay.status_code, replay.json()['id']))
            conflict = client.post('/jobs', json={'operation': 'calculator.add', 'params': {'a': 7, 'b': 3}}, headers=headers)
            self.assertEqual(409, conflict.status_code)
            failure = client.post('/jobs', json={'operation': 'calculator.multiply', 'params': {'a': 1e308, 'b': 1e308}})
            self.assertEqual(202, failure.status_code)
            failed = client.get('/jobs/' + failure.json()['id']).json()
            self.assertEqual('failed', failed['status'])
            self.assertEqual('CALCULATION_FAILED', failed['error']['code'])
            self.assertNotIn('result', failed)
        with TestClient(create_app(self.dsn)) as restarted:
            self.assertEqual('done', restarted.get('/jobs/' + job_id).json()['status'])
            self.assertEqual('failed', restarted.get('/jobs/' + failure.json()['id']).json()['status'])
        self.assertEqual({'value': 5}, self.repo.get(job_id).result)

    def test_concurrent_idempotency(self):
        apply_postgres_migrations(self.dsn)
        barrier = Barrier(2, timeout=5)
        def create():
            service = DurableJobService(create_registry(), PostgresJobRepository(self.dsn))
            barrier.wait()
            job, created = service.create('calculator.add', {'a': 2, 'b': 3}, 'race')
            return job.id, created
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create) for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual([False, True], sorted(r[1] for r in results))
        with self.repo._connect() as con:
            self.assertEqual(1, con.execute('SELECT COUNT(*) AS n FROM jobs').fetchone()['n'])
            self.assertEqual(1, con.execute('SELECT COUNT(*) AS n FROM idempotency_keys').fetchone()['n'])

    def test_repo_add_save_missing_recovery(self):
        apply_postgres_migrations(self.dsn)
        job = Job(operation='calculator.add', params={'a': 1, 'b': 2})
        with self.assertRaises(KeyError):
            self.repo.get(job.id)
        with self.assertRaises(KeyError):
            self.repo.save(job)
        self.repo.add(job)
        job.start()
        self.repo.save(job)
        self.assertEqual('running', self.repo.get(job.id).status)
        self.assertEqual(1, self.repo.recover_after_restart())
        self.assertEqual('WORKER_INTERRUPTED', self.repo.get(job.id).error['code'])
        self.assertEqual(0, self.repo.recover_after_restart())

    def test_transfer_real_sqlite_job_and_key(self):
        apply_postgres_migrations(self.dsn)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'demo.sqlite3')
            apply_migrations(path)
            service = DurableJobService(create_registry(), SQLiteJobRepository(path))
            job, _ = service.create('calculator.add', {'a': 15, 'b': 25}, 'transfer-demo')
            service.run(job.id)
            with patch.dict(os.environ, {'QEU_DATABASE_URL': self.dsn}), patch('sys.argv', ['transfer_sqlite', '--source', path]):
                transfer_main()
            with self.assertRaisesRegex(ValueError, 'destination must be empty'):
                transfer_sqlite(path, self.dsn)
            self.assertEqual({'value': 40}, SQLiteJobRepository(path).get(job.id).result)
        with TestClient(create_app(self.dsn)) as client:
            current = client.get('/jobs/' + job.id)
            self.assertEqual(200, current.status_code)
            self.assertEqual({'value': 40}, current.json()['result'])
            self.assertEqual('done', current.json()['status'])
            replay = client.post('/jobs', json={'operation': 'calculator.add', 'params': {'a': 15, 'b': 25}},
                                 headers={'Idempotency-Key': 'transfer-demo'})
            self.assertEqual((200, job.id), (replay.status_code, replay.json()['id']))
