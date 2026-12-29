"""P4: API happy path, unified errors, idempotency, persistence and migrations."""
import os
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
import yaml
from fastapi.testclient import TestClient
from task_service.api import create_app
from task_service.migrations import apply_migrations

class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.temp.name, "p4.sqlite3")
        apply_migrations(self.db)
        self.app = create_app(self.db)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def create(self, key="sample-1", operation="calculator.add", params=None):
        return self.client.post("/jobs", json={"operation": operation,
                                "params": params if params is not None else {"a": 4, "b": 5}},
                                headers={"Idempotency-Key": key} if key else {})

    def test_happy_path_and_result(self):
        result = self.create()
        self.assertEqual(202, result.status_code)
        job_id = result.json()["id"]
        current = self.client.get("/jobs/" + job_id)
        self.assertEqual(200, current.status_code)
        self.assertEqual("done", current.json()["status"])
        self.assertEqual({"value": 9}, current.json()["result"])
        self.assertIn("created_at", current.json())

    def test_idempotent_replay_and_conflict(self):
        first = self.create("same-key")
        second = self.create("same-key")
        self.assertEqual(202, first.status_code)
        self.assertEqual(200, second.status_code)
        self.assertEqual(first.json()["id"], second.json()["id"])
        rejected = self.create("same-key", params={"a": 90, "b": 5})
        self.assertEqual(409, rejected.status_code)
        self.assertEqual("IDEMPOTENCY_KEY_REUSED", rejected.json()["error"]["code"])
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])

    def test_error_shapes_and_status(self):
        cases = [
            (self.client.get("/jobs/not-a-uuid"), 400, "INVALID_ID"),
            (self.client.get("/jobs/" + str(uuid4())), 404, "JOB_NOT_FOUND"),
            (self.create("unknown", operation="missing", params={}), 400, "UNKNOWN_OPERATION"),
            (self.create("bad", params={"a": True, "b": 1}), 400, "INVALID_PARAMS"),
            (self.client.post("/jobs", json={"operation": "calculator.add"}), 400, "INVALID_PARAMS"),
        ]
        for response, status, code in cases:
            with self.subTest(code=code):
                self.assertEqual(status, response.status_code, response.text)
                self.assertEqual(code, response.json()["error"]["code"])
                self.assertIn("message", response.json()["error"])
                self.assertNotIn("traceback", response.text.lower())

    def test_survives_restart(self):
        first = self.create("persistence-key")
        job_id = first.json()["id"]
        another_client = TestClient(create_app(self.db), raise_server_exceptions=False)
        self.assertEqual("done", another_client.get("/jobs/" + job_id).json()["status"])
        self.assertEqual({"value":9}, another_client.get("/jobs/" + job_id).json()["result"])
        replay = another_client.post("/jobs", json={"operation":"calculator.add","params":{"a":4,"b":5}},
                                     headers={"Idempotency-Key":"persistence-key"})
        self.assertEqual(200, replay.status_code)
        self.assertEqual(job_id, replay.json()["id"])
        another_client.close()

    def test_migrations_idempotent_on_fresh_database(self):
        new_db = os.path.join(self.temp.name, "new.sqlite3")
        apply_migrations(new_db)
        apply_migrations(new_db)
        with closing(sqlite3.connect(new_db)) as connection:
            self.assertEqual([1, 2], [r[0] for r in connection.execute("SELECT version FROM schema_migrations ORDER BY version")])
            self.assertTrue(connection.execute("SELECT name FROM sqlite_master WHERE name='jobs'").fetchone())

    def test_state_and_result_in_one_row_transaction(self):
        result = self.create("atomic-key", operation="text.uppercase", params={"text":"привет"})
        with closing(sqlite3.connect(self.db)) as connection:
            state, value = connection.execute("SELECT status,result_json FROM jobs WHERE id=?",
                                              (result.json()["id"],)).fetchone()
        self.assertEqual("done", state)
        self.assertIn("ПРИВЕТ", value)

    def test_no_mutating_status_endpoint(self):
        job_id = self.create("status-key").json()["id"]
        response = self.client.patch("/jobs/" + job_id, json={"status":"done"})
        self.assertEqual(405, response.status_code)
        self.assertEqual("METHOD_NOT_ALLOWED", response.json()["error"]["code"])

    def test_contract_generated_from_code(self):
        contract = Path(__file__).resolve().parent.parent / "docs" / "api" / "openapi.yaml"
        self.assertEqual(self.app.openapi(), yaml.safe_load(contract.read_text(encoding="utf-8")))

if __name__ == "__main__":
    unittest.main()
