"""PostgreSQL storage, preserving the Job and idempotency contracts of P4."""
from .job import Job, utc_now
from .sqlite_repository import SQLiteJobRepository, _json


class PostgresJobRepository:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self):
        # Import lazily so SQLite-only runs do not require a PostgreSQL driver.
        import psycopg
        from psycopg.rows import dict_row
        from psycopg.conninfo import conninfo_to_dict
        options = conninfo_to_dict(self.dsn).get("options", "")
        return psycopg.connect(self.dsn, connect_timeout=2, row_factory=dict_row,
                               options=options + " -c statement_timeout=2000 -c lock_timeout=1500")

    @staticmethod
    def _insert(con, job: Job):
        con.execute("""INSERT INTO jobs(id,operation,params_json,status,result_json,error_json,created_at,updated_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""", (
            job.id, job.operation, _json(job.params), job.status,
            _json(job.result) if job.result is not None else None,
            _json(job.error) if job.error is not None else None, job.created_at, job.updated_at))

    def add(self, job: Job) -> None:
        with self._connect() as con:
            self._insert(con, job)

    def create_with_key(self, job: Job, key: str | None, body_hash: str):
        with self._connect() as con:
            if key is not None:
                # Transaction-scoped lock serializes competing requests for the same key.
                # A hash collision only serializes unrelated keys; it cannot merge them.
                con.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
                old = con.execute("SELECT body_hash,job_id FROM idempotency_keys WHERE key=%s", (key,)).fetchone()
                if old is not None:
                    if old["body_hash"] != body_hash:
                        raise ValueError("IDEMPOTENCY_KEY_REUSED")
                    row = con.execute("SELECT * FROM jobs WHERE id=%s", (old["job_id"],)).fetchone()
                    return SQLiteJobRepository._from_row(row), False
            self._insert(con, job)
            if key is not None:
                con.execute("INSERT INTO idempotency_keys(key,body_hash,job_id) VALUES(%s,%s,%s)",
                            (key, body_hash, job.id))
            return job, True

    def get(self, job_id: str) -> Job:
        with self._connect() as con:
            row = con.execute("SELECT * FROM jobs WHERE id=%s", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            return SQLiteJobRepository._from_row(row)

    def save(self, job: Job) -> None:
        with self._connect() as con:
            cur = con.execute("""UPDATE jobs SET status=%s,result_json=%s,error_json=%s,updated_at=%s WHERE id=%s""", (
                job.status, _json(job.result) if job.result is not None else None,
                _json(job.error) if job.error is not None else None, job.updated_at, job.id))
            if cur.rowcount != 1:
                raise KeyError(job.id)

    def recover_after_restart(self) -> int:
        with self._connect() as con:
            cur = con.execute("""UPDATE jobs SET status='failed',result_json=NULL,error_json=%s,updated_at=%s
                WHERE status='running'""", (_json({"code":"WORKER_INTERRUPTED",
                    "message":"The worker stopped before the job completed"}), utc_now()))
            return cur.rowcount

    def check_ready(self) -> None:
        # A fresh connection on every probe allows recovery without an API restart.
        with self._connect() as con:
            con.execute("SELECT id FROM jobs LIMIT 0")
            con.execute("SELECT key FROM idempotency_keys LIMIT 0")
            con.execute("SELECT id,job_id,advice_json FROM proposals LIMIT 0")
            con.execute("SELECT proposal_id,choice,comment,decided_at FROM decisions LIMIT 0")
