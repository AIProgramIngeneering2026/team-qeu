"""Application layer combines P3 domain rules with a durable repository."""
import hashlib
import json
import logging
from uuid import uuid4
from .events import emit
from typing import Any, Mapping
from .dispatcher import Dispatcher
from .errors import InvalidParams
from .job import Job
from .registry import Registry
from .sqlite_repository import SQLiteJobRepository
from .postgres_repository import PostgresJobRepository

class DurableJobService:
    def __init__(self, registry: Registry, repository: SQLiteJobRepository | PostgresJobRepository):
        self.registry = registry
        self.repository = repository
        self.dispatcher = Dispatcher(registry)

    def create(self, operation: str, params: Mapping[str, Any], key: str | None = None):
        tool = self.registry.get(operation)
        if not isinstance(params, Mapping):
            raise InvalidParams("params must be an object", "params")
        tool.validate(params)
        body = json.dumps({"operation": operation, "params": params}, sort_keys=True,
                          ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return self.repository.create_with_key(Job(operation=operation, params=dict(params)), key, digest)

    def run(self, job_id: str, correlation_id: str | None = None) -> Job:
        correlation_id = correlation_id or str(uuid4())
        job = self.repository.get(job_id)

        def on_started(current: Job) -> None:
            self.repository.save(current)
            emit("job_started", correlation_id, job_id=current.id,
                 operation=current.operation, outcome=current.status)

        self.dispatcher.run(job, on_started=on_started)
        self.repository.save(job)
        emit("job_finished", correlation_id, job_id=job.id, operation=job.operation,
             outcome=job.status, error_code=job.error["code"] if job.error else None,
             level=logging.WARNING if job.status == "failed" else logging.INFO)
        return job
