"""Copy a stopped SQLite database into an empty migrated PostgreSQL database."""
import argparse
import os
from contextlib import closing
from pathlib import Path
import sqlite3
from .postgres_repository import PostgresJobRepository


def transfer_sqlite(source: str, dsn: str) -> tuple[int, int]:
    path = Path(source).resolve()
    if not path.is_file():
        raise ValueError("SQLite source does not exist")
    # Read a consistent source snapshot without modifying the original database.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as old:
        old.execute("BEGIN")
        jobs = old.execute("SELECT id,operation,params_json,status,result_json,error_json,created_at,updated_at FROM jobs").fetchall()
        keys = old.execute("SELECT key,body_hash,job_id FROM idempotency_keys").fetchall()
    with PostgresJobRepository(dsn)._connect() as con:
        # Destination must be empty; never silently overwrite existing records.
        con.execute("LOCK TABLE jobs, idempotency_keys IN ACCESS EXCLUSIVE MODE")
        if con.execute("SELECT EXISTS(SELECT 1 FROM jobs) AS present").fetchone()["present"]:
            raise ValueError("PostgreSQL destination must be empty")
        with con.cursor() as cur:
            cur.executemany("""INSERT INTO jobs(id,operation,params_json,status,result_json,error_json,created_at,updated_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""", jobs)
            cur.executemany("INSERT INTO idempotency_keys(key,body_hash,job_id) VALUES(%s,%s,%s)", keys)
    return len(jobs), len(keys)


def main():
    parser = argparse.ArgumentParser(description="Transfer SQLite Jobs and idempotency records to PostgreSQL")
    parser.add_argument("--source", required=True)
    args = parser.parse_args()
    dsn = os.environ.get("QEU_DATABASE_URL")
    if not dsn:
        raise SystemExit("QEU_DATABASE_URL is required")
    try:
        jobs, keys = transfer_sqlite(args.source, dsn)
    except Exception:
        raise SystemExit("Transfer failed; check source, destination and empty target requirement") from None
    print(f"Transferred jobs={jobs}, idempotency_keys={keys}")


if __name__ == "__main__":
    main()
