"""Application layer combines P3 domain rules with a durable repository."""
import hashlib
import json
from typing import Any, Mapping
from .dispatcher import Dispatcher
from .errors import InvalidParams
from .job import Job
from .registry import Registry
from .sqlite_repository import SQLiteJobRepository

class DurableJobService:
    def __init__(self, registry: Registry, repository: SQLiteJobRepository):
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

    def run(self, job_id: str) -> Job:
        job = self.repository.get(job_id)
        self.dispatcher.run(job, on_started=self.repository.save)
        self.repository.save(job)
        return job
