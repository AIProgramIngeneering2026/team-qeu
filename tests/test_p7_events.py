"""P7.1/P7.2: structured events, correlation and safe metadata."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from fastapi.testclient import TestClient
from task_service.api import create_app
from task_service.migrations import apply_migrations
from tests.fake_provider import fake_provider, Reply


class EventTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = str(Path(directory.name) / "jobs.sqlite3")
        apply_migrations(self.db)

    def assert_chain(self, events, created, polled, outcome, operation, error=None):
        create_id = created.headers["X-Correlation-ID"]
        poll_id = polled.headers["X-Correlation-ID"]
        UUID(create_id)
        UUID(poll_id)
        self.assertNotEqual(create_id, poll_id)
        job_id = created.json()["id"]
        self.assertEqual(job_id, polled.json()["id"])
        self.assertEqual(outcome, polled.json()["status"])
        by_event = {event["event"]: event for event in events if event.get("job_id") == job_id}
        for name in ("job_created", "job_started", "job_finished", "job_status_read"):
            event = by_event[name]
            self.assertEqual(operation, event["operation"])
            self.assertTrue(event["timestamp"].endswith("+00:00"))
            self.assertIn(event["level"], ("INFO", "WARNING"))
            self.assertEqual(poll_id if name == "job_status_read" else create_id, event["correlation_id"])
        self.assertEqual("created", by_event["job_created"]["outcome"])
        self.assertEqual("running", by_event["job_started"]["outcome"])
        self.assertEqual(outcome, by_event["job_finished"]["outcome"])
        self.assertEqual(outcome, by_event["job_status_read"]["outcome"])
        self.assertEqual(error, by_event["job_finished"].get("error_code"))
        for cid, status in ((create_id, 202), (poll_id, 200)):
            self.assertTrue(any(e["event"] == "request_started" and e["correlation_id"] == cid for e in events))
            self.assertTrue(any(e["event"] == "request_finished" and e["correlation_id"] == cid
                                and e["status_code"] == status and e["job_id"] == job_id for e in events))

    def test_success_and_secrets(self):
        secret = "P7_ARTIFICIAL_SECRET_8241"
        with TestClient(create_app(self.db)) as client, self.assertLogs("qeu.events", level="INFO") as captured:
            created = client.post("/jobs?secret=" + secret,
                                  json={"operation": "text.uppercase", "params": {"text": secret}},
                                  headers={"Authorization": "Bearer " + secret, "Idempotency-Key": secret,
                                           "X-Correlation-ID": secret})
            self.assertEqual(202, created.status_code)
            polled = client.get("/jobs/" + created.json()["id"])
            self.assertEqual(200, polled.status_code)
            self.assertEqual({"value": secret}, polled.json()["result"])
            replay = client.post("/jobs", json={"operation": "text.uppercase", "params": {"text": secret}},
                                 headers={"Idempotency-Key": secret})
            self.assertEqual(200, replay.status_code)
            self.assertNotEqual(created.headers["X-Correlation-ID"], replay.headers["X-Correlation-ID"])
            rejected = client.post("/jobs", json={"operation": secret, "params": {}})
            self.assertEqual(400, rejected.status_code)
            self.assertIn("X-Correlation-ID", rejected.headers)
            invalid = client.post("/jobs", content=secret)
            self.assertEqual(415, invalid.status_code)
            self.assertIn("X-Correlation-ID", invalid.headers)
        events = [json.loads(record.getMessage()) for record in captured.records]
        self.assertNotIn(secret, "\n".join(captured.output))
        self.assert_chain(events, created, polled, "done", "text.uppercase")
        self.assertEqual(1, sum(e["event"] == "job_started" for e in events))
        self.assertEqual(1, sum(e["event"] == "job_finished" for e in events))

    def test_expected_failure(self):
        secret = "P7_ARTIFICIAL_RESOURCE_8242"
        with fake_provider(Reply(503), Reply(503), Reply(503)) as (url, calls), \
             TestClient(create_app(self.db, provider_url=url)) as client, \
             self.assertLogs("qeu.events", level="INFO") as captured:
            created = client.post("/jobs", json={"operation": "http.get", "params": {"resource": secret}})
            self.assertEqual(202, created.status_code)
            polled = client.get("/jobs/" + created.json()["id"])
            self.assertEqual(200, polled.status_code)
        self.assertEqual(3, len(calls))
        self.assertNotIn(secret, "\n".join(captured.output))
        self.assert_chain([json.loads(r.getMessage()) for r in captured.records],
                          created, polled, "failed", "http.get", "PROVIDER_REQUEST_FAILED")
        self.assertNotIn("result", polled.json())
