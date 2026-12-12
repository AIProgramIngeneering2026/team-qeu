"""Apply versioned PostgreSQL migrations explicitly, outside API startup."""
import os
from pathlib import Path
from .postgres_repository import PostgresJobRepository

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations" / "postgresql"


def apply_postgres_migrations(dsn: str) -> None:
    with PostgresJobRepository(dsn)._connect() as con:
        con.execute("SELECT pg_advisory_xact_lock(710001)")
        con.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
        applied = {r["version"] for r in con.execute("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version not in applied:
                con.execute(path.read_text(encoding="utf-8"), prepare=False)
                con.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (version,))


def main():
    dsn = os.environ.get("QEU_DATABASE_URL")
    if not dsn:
        raise SystemExit("QEU_DATABASE_URL is required")
    try:
        apply_postgres_migrations(dsn)
    except Exception:
        raise SystemExit("PostgreSQL migration failed; check DB availability and configuration") from None
    print("PostgreSQL migrations applied")


if __name__ == "__main__":
    main()
