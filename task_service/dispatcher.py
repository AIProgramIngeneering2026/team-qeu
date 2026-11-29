"""Generic dispatcher. A persistence hook records the running transition for P4."""
from typing import Callable
from .job import Job
from .registry import Registry
from .tools import ToolResult

class Dispatcher:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry

    def run(self, job: Job, on_started: Callable[[Job], None] | None = None) -> Job:
        tool = self.registry.get(job.operation)
        job.start()
        if on_started is not None:
            on_started(job)
        try:
            result = tool.execute(job.params)
            if not isinstance(result, ToolResult):
                raise TypeError("Tool violated ToolResult contract")
        except Exception:
            job.fail({"code": "TOOL_EXECUTION_FAILED", "message": "Tool execution failed"})
            return job
        if result.ok:
            job.succeed(result.output)
        else:
            job.fail(result.error)
        return job
