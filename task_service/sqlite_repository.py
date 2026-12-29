"""SQLite adapter for the P3 repository interface and persistent idempotency keys."""
import json
from contextlib import closing
import sqlite3
from pathlib import Path
from .job import Job


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

class SQLiteJobRepository:
    def __init__(self, database: str):
        self.database = str(Path(database))

    def _connect(self):
        conn = sqlite3.connect(self.database, timeout=10)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _from_row(row):
        job = Job(
            operation=row["operation"],
            params=json.loads(row["params_json"]),
            id=row["id"],
            result=json.loads(row["result_json"]) if row["result_json"] is not None else None,
            error=json.loads(row["error_json"]) if row["error_json"] is not None else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        job._status = row["status"]
        return job

    def check_ready(self) -> None:
        with closing(self._connect()) as con, con:
            con.execute("SELECT id FROM jobs LIMIT 0")
            con.execute("SELECT key FROM idempotency_keys LIMIT 0")
            con.execute("SELECT id,job_id,advice_json FROM proposals LIMIT 0")
            con.execute("SELECT proposal_id,choice,comment,decided_at FROM decisions LIMIT 0")

    def add(self, job: Job) -> None:
        with closing(self._connect()) as con, con:
            con.execute("""INSERT INTO jobs(id,operation,params_json,status,result_json,error_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""", (
                    job.id, job.operation, _json(job.params), job.status, None, None,
                    job.created_at, job.updated_at,
                ))

    def create_with_key(self, job: Job, key: str | None, body_hash: str):
        """One transaction ensures the same key never creates two Jobs, even concurrently."""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            if key is not None:
                old = con.execute("SELECT body_hash,job_id FROM idempotency_keys WHERE key=?", (key,)).fetchone()
                if old is not None:
                    if old["body_hash"] != body_hash:
                        raise ValueError("IDEMPOTENCY_KEY_REUSED")
                    row = con.execute("SELECT * FROM jobs WHERE id=?", (old["job_id"],)).fetchone()
                    con.commit()
                    return self._from_row(row), False
            con.execute("""INSERT INTO jobs(id,operation,params_json,status,result_json,error_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""", (
                    job.id, job.operation, _json(job.params), job.status, None, None,
                    job.created_at, job.updated_at,
                ))
            if key is not None:
                con.execute("INSERT INTO idempotency_keys(key,body_hash,job_id) VALUES(?,?,?)", (key,body_hash,job.id))
            con.commit()
            return job, True
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    def get(self, job_id: str) -> Job:
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            return self._from_row(row)

    def save(self, job: Job) -> None:
        """State + result/error + time are updated atomically in one SQL transaction."""
        with closing(self._connect()) as con, con:
            cursor = con.execute("""UPDATE jobs SET status=?,result_json=?,error_json=?,updated_at=? WHERE id=?""", (
                job.status,
                _json(job.result) if job.result is not None else None,
                _json(job.error) if job.error is not None else None,
                job.updated_at,
                job.id,
            ))
            if cursor.rowcount != 1:
                raise KeyError(job.id)

    def recover_after_restart(self):
        """Mark interrupted tasks failed without losing durable completed results."""
        with closing(self._connect()) as con, con:
            cur = con.execute("""UPDATE jobs SET status='failed',result_json=NULL,
                error_json=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                WHERE status='running'""", (
                _json({"code":"WORKER_INTERRUPTED","message":"The worker stopped before the job completed"}),
            ))
            return cur.rowcount
