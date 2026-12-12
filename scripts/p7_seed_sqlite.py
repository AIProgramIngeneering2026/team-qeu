"""Create exactly one synthetic legacy Job through the existing SQLite service."""
import argparse
from pathlib import Path
from task_service.api import create_registry
from task_service.durable_service import DurableJobService
from task_service.migrations import apply_migrations
from task_service.sqlite_repository import SQLiteJobRepository


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', default='p7-demo.sqlite3')
    args = parser.parse_args()
    if Path(args.db).exists():
        raise SystemExit('Choose a new SQLite demo path; existing data is not overwritten')
    apply_migrations(args.db)
    service = DurableJobService(create_registry(), SQLiteJobRepository(args.db))
    job, _ = service.create('calculator.add', {'a': 15, 'b': 25}, 'transfer-demo')
    done = service.run(job.id)
    assert done.status == 'done' and done.result == {'value': 40}
    print(done.id)


if __name__ == '__main__':
    main()
