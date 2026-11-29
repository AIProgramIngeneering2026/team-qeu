"""Explicit versioned SQLite migrations; never auto-create schema during API startup."""
import argparse
from contextlib import closing
import sqlite3
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

def apply_migrations(database: str) -> None:
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
        applied = {r[0] for r in connection.execute("SELECT version FROM schema_migrations")}
        for sql_file in sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(sql_file.name.split("_", 1)[0])
            if version in applied:
                continue
            # Schema and migration marker form one atomic transaction.
            script = sql_file.read_text(encoding="utf-8")
            connection.executescript("BEGIN IMMEDIATE;\n" + script + f"\nINSERT INTO schema_migrations(version) VALUES ({version});\nCOMMIT;")

def main():
    parser = argparse.ArgumentParser(description="Apply Qeu SQLite schema migrations")
    parser.add_argument("--db", default="jobs.sqlite3")
    args = parser.parse_args()
    apply_migrations(args.db)
    print(f"Migrations applied: {args.db}")

if __name__ == "__main__":
    main()
