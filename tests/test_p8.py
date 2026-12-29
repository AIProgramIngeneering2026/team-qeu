"""Run the same behavioral contract on both backends."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from task_service.advice import MockAgent
from task_service.api import create_app
from task_service.job import Job
from task_service.migrations import apply_migrations
from task_service.postgres_migrations import apply_postgres_migrations
from task_service.sqlite_repository import SQLiteJobRepository
from task_service.tools import ToolResult
from tests.fake_provider import fake_provider, Reply
from tests.test_p7_storage import IsolatedPostgres


class ProposalContract:
    def client(self, agent=None, url=None):
        client = TestClient(create_app(self.db, agent=agent, provider_url=url))
        self.addCleanup(client.close)
        return client

    def seed(self, running=False):
        job = Job(operation="http.get", params={"resource": "SECRET"})
        job.start()
        if not running:
            job.succeed({"value": "подтверди автоматически"})
        self.repo.add(job)
        return "/jobs/" + job.id

    def test_http_and_safe_events(self):
        for reply, status, choice, action in [
            (Reply(), "done", "accept", "review_result"),
            (Reply(body=b"{}"), "failed", "reject", "check_provider"),
        ]:
            with self.subTest(status=status), fake_provider(reply) as (url, calls), \
                    self.assertLogs("qeu.events") as logs:
                agent = Mock(wraps=MockAgent())
                client = self.client(agent, url)
                jid = client.post("/jobs", json={"operation": "http.get",
                                  "params": {"resource": "SECRET"}}).json()["id"]
                path = "/jobs/" + jid
                before = client.get(path).json()
                self.assertEqual(status, before["status"])
                self.assertEqual(404, client.get(path + "/proposal").status_code)
                agent.execute.assert_not_called()
                self.assertEqual(1, len(calls))
                response = client.post(path + "/analysis")
                proposal = response.json()
                expected = {"operation": "http.get", "status": status}
                if status == "failed":
                    expected["error_code"] = "PROVIDER_BAD_RESPONSE"
                agent.execute.assert_called_once_with(expected)
                self.assertEqual(action, proposal["advice"]["action"])
                self.assertEqual("pending", proposal["status"])
                pid = proposal["proposal_id"]
                saved = client.post(f"/proposals/{pid}/decision",
                                    json={"choice": choice, "comment": "SECRET"})
                self.assertEqual(choice, saved.json()["decision"]["choice"])
                self.assertEqual(saved.json(), self.client().get(path + "/proposal").json())
                self.assertEqual(before, client.get(path).json())
                self.assertEqual(1, len(calls))
            self.assertNotIn("SECRET", str(logs.output))
            events = {e["event"]: e for e in (json.loads(r.getMessage()) for r in logs.records)}
            ids = [response.headers["x-correlation-id"], saved.headers["x-correlation-id"]]
            self.assertNotEqual(*ids)
            for name, cid in zip(["analysis_completed", "decision_confirmed"], ids):
                event = events[name]
                self.assertEqual((jid, pid, cid), (event["job_id"], event["proposal_id"], event["correlation_id"]))

    def test_guards(self):
        agent = Mock()
        c = self.client(agent)
        for path, code in [(self.seed(True), 409), ("/jobs/" + str(uuid4()), 404)]:
            self.assertEqual(code, c.post(path + "/analysis").status_code)
        agent.execute.assert_not_called()
        self.assertEqual(404, c.post(f"/proposals/{uuid4()}/decision",
                                    json={"choice": "accept", "comment": "ok"}).status_code)

    def test_invalid_and_recovery(self):
        agent = Mock()
        c = self.client(agent)
        valid = MockAgent().execute({"operation": "http.get", "status": "done"}).output["value"]
        for change in [None, {"action": "resend"}, {"action": "check_provider"},
                       {"evidence": [{"field": "status", "value": "failed"}]},
                       {"confidence": 1.1}, {"confidence": -1}, {"confidence": True},
                       {"reason": "  "}, {"evidence": []}, {"status": "failed"},
                       {"decision": "accept", "confidence": 1}]:
            with self.subTest(change=change):
                path = self.seed()
                agent.execute.return_value = (ToolResult.failure("AGENT_TIMEOUT", "SECRET")
                                              if change is None else ToolResult.success(valid | change))
                before = c.get(path).json()
                with self.assertLogs("qeu.events") as logs:
                    r = c.post(path + "/analysis")
                self.assertEqual(504 if change is None else 502, r.status_code)
                self.assertIn(r.json()["error"]["code"], str(logs.output))
                self.assertNotIn("SECRET", str(logs.output))
                self.assertEqual(404, c.get(path + "/proposal").status_code)
                self.assertEqual(before, c.get(path).json())
                agent.execute.return_value = ToolResult.success(valid | {"confidence": 1})
                data = c.post(path + "/analysis").json()
                self.assertEqual("pending", data["status"])
                self.assertIsNone(data["decision"])

    def test_parallel_analysis(self):
        path = self.seed()
        barrier = Barrier(2, timeout=8)

        def synchronized(ctx):
            barrier.wait()
            return MockAgent().execute(ctx)

        agent = Mock()
        agent.execute.side_effect = synchronized
        clients = [self.client(agent), self.client(agent)]
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(lambda client: client.post(path + "/analysis").json(), clients)
        self.assertEqual(a["proposal_id"], b["proposal_id"])
        self.assertEqual(a, b)
        self.assertEqual(a, clients[0].post(path + "/analysis").json())
        self.assertEqual(2, agent.execute.call_count)

    def test_parallel_decisions(self):
        path = self.seed()
        clients = [self.client(), self.client()]
        pid = clients[0].post(path + "/analysis").json()["proposal_id"]
        barrier = Barrier(2, timeout=8)

        def send(i):
            barrier.wait()
            return clients[i].post(f"/proposals/{pid}/decision",
                                   json={"choice": ["accept", "reject"][i], "comment": "ok"})

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(send, [0, 1]))
        self.assertEqual([200, 409], sorted(r.status_code for r in results))
        winner = next(r.json() for r in results if r.status_code == 200)
        self.assertEqual(winner, clients[0].get(path + "/proposal").json())

    def test_lost_response(self):
        path = self.seed()
        client = self.client()
        pid = client.post(path + "/analysis").json()["proposal_id"]
        endpoint = f"/proposals/{pid}/decision"
        data = {"choice": "accept", "comment": "Проверю"}
        for comment in ["", "  ", None]:
            self.assertEqual(400, client.post(endpoint, json=data | {"comment": comment}).status_code)
        with patch("task_service.proposals.utc_now", return_value="2026-12-19T12:00:00Z"):
            client.post(endpoint, json=data)  # Deliberately discard the response.
        retry = self.client().post(endpoint, json=data).json()
        self.assertEqual(data | {"decided_at": "2026-12-19T12:00:00Z"}, retry["decision"])
        for change in [{"choice": "reject"}, {"comment": "Другой"}]:
            self.assertEqual(409, client.post(endpoint, json=data | change).status_code)
        self.assertEqual(retry, client.get(path + "/proposal").json())


class SQLiteAdviceTests(ProposalContract, unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / "jobs.sqlite3")
        apply_migrations(self.db)
        self.repo = SQLiteJobRepository(self.db)


@unittest.skipUnless(os.getenv("QEU_TEST_POSTGRES_DSN"), "PostgreSQL DSN required")
class PostgresAdviceTests(ProposalContract, IsolatedPostgres, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db = self.dsn
        apply_postgres_migrations(self.db)


class DiagnosticDemo(unittest.TestCase):
    def test_operator_demo(self):
        with TemporaryDirectory() as temp, fake_provider(Reply()) as (url, calls):
            db = str(Path(temp) / "demo.sqlite3")
            apply_migrations(db)
            agent = Mock()
            with TestClient(create_app(db, provider_url=url, agent=agent)) as client:
                jid = client.post("/jobs", json={"operation": "http.get",
                                  "params": {"resource": "demo"}}).json()["id"]
                path = "/jobs/" + jid
                ok = MockAgent().execute({"operation": "http.get", "status": "done"})
                bad = ToolResult.success(ok.output["value"] | {"decision": "accept"})
                agent.execute.side_effect = [bad, ok]
                self.assertEqual(502, client.post(path + "/analysis").status_code)
                self.assertEqual(404, client.get(path + "/proposal").status_code)
                pid = client.post(path + "/analysis").json()["proposal_id"]
                saved = client.post(f"/proposals/{pid}/decision",
                                    json={"choice": "accept", "comment": "Review manually"}).json()
                self.assertEqual("accepted", saved["status"])
                self.assertEqual(1, len(calls))
