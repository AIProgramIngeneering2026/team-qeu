"""HTTP adapter for P4. Domain transitions remain inside Job/Dispatcher."""
import os
import sqlite3
from typing import Any
from uuid import UUID, uuid4
import logging
from .events import emit
from .proposals import install_routes
from fastapi import BackgroundTasks, FastAPI, Header, Request
from starlette.exceptions import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, ConfigDict, Field
from .durable_service import DurableJobService
from .errors import DomainError
from .registry import Registry
from .sqlite_repository import SQLiteJobRepository
from .postgres_repository import PostgresJobRepository
from .tools import CalculatorTool, TextTool
from .job import Job
from .http_adapter import HTTPAdapter, RetryPolicy
from .http_tool import HTTPTool

class CreateJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    params: dict[str, Any]

class ErrorDetail(BaseModel):
    code: str
    message: str
    field: str | None = None

class ApiError(BaseModel):
    error: ErrorDetail

class JobResponse(BaseModel):
    id: str
    operation: str
    status: str
    created_at: str
    updated_at: str
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

def _job_response(job: Job) -> dict:
    data = {"id": job.id, "operation": job.operation, "status": job.status,
            "created_at": job.created_at, "updated_at": job.updated_at}
    if job.result is not None:
        data["result"] = job.result
    if job.error is not None:
        data["error"] = job.error
    return data

def _error(status: int, code: str, message: str, field: str | None = None):
    item = {"code": code, "message": message}
    if field is not None:
        item["field"] = field
    return JSONResponse({"error": item}, status_code=status)

def create_registry(provider_url: str | None = None, provider_policy: RetryPolicy | None = None):
    registry = Registry()
    for name in sorted(CalculatorTool.OPERATIONS):
        registry.register(name, CalculatorTool(name))
    for name in sorted(TextTool.OPERATIONS):
        registry.register(name, TextTool(name))
    base_url = provider_url or os.environ.get("QEU_PROVIDER_URL", "http://127.0.0.1:8081")
    registry.register("http.get", HTTPTool(HTTPAdapter(base_url, provider_policy)))
    return registry

def create_app(database: str | None = None, *, provider_url: str | None = None,
               provider_policy: RetryPolicy | None = None, agent=None) -> FastAPI:
    db_path = database or os.environ.get("QEU_DATABASE_URL") or os.environ.get("QEU_DB", "jobs.sqlite3")
    repo = (PostgresJobRepository(db_path) if db_path.startswith(("postgresql://", "postgres://"))
            else SQLiteJobRepository(db_path))
    service = DurableJobService(create_registry(provider_url, provider_policy), repo)
    app = FastAPI(title="Qeu Task Execution Service", version="0.4.0",
                  description="Job execution API with SQLite or PostgreSQL storage")

    @app.middleware("http")
    async def enforce_request_constraints(request: Request, call_next):
        if request.method == "POST" and (request.url.path == "/jobs" or request.url.path.endswith("/decision")):
            if not request.headers.get("content-type", "").lower().startswith("application/json"):
                return _error(415, "UNSUPPORTED_MEDIA_TYPE", "Content-Type must be application/json")
            size = request.headers.get("content-length")
            if size is not None and size.isdecimal() and int(size) > 1024 * 1024:
                return _error(413, "REQUEST_TOO_LARGE", "Request body exceeds 1 MiB")
        return await call_next(request)

    @app.middleware("http")
    async def correlate_request(request: Request, call_next):
        # Do not trust incoming IDs: each request gets a new server-generated ID.
        correlation_id = str(uuid4())
        request.state.correlation_id = correlation_id
        emit("request_started", correlation_id)
        try:
            response = await call_next(request)
        except Exception:
            # Do not log exception messages, paths, request bodies or headers.
            response = _error(500, "INTERNAL_ERROR", "Internal server error")
        response.headers["X-Correlation-ID"] = correlation_id
        emit("request_finished", correlation_id,
             job_id=getattr(request.state, "job_id", None),
             status_code=response.status_code,
             level=logging.ERROR if response.status_code >= 500 else logging.INFO)
        return response

    @app.exception_handler(HTTPException)
    async def http_exception(request: Request, exc: HTTPException):
        code = "METHOD_NOT_ALLOWED" if exc.status_code == 405 else "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
        return _error(exc.status_code, code, "Request cannot be fulfilled")

    @app.exception_handler(DomainError)
    async def domain_exception(request: Request, exc: DomainError):
        status = 409 if exc.code == "INVALID_STATE_TRANSITION" else 400
        return _error(status, exc.code, exc.message, exc.field)

    @app.exception_handler(RequestValidationError)
    async def validation_exception(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        first = errors[0] if errors else {}
        field = ".".join(str(x) for x in first.get("loc", []) if x not in ("body",))
        return _error(400, "INVALID_PARAMS", "Invalid request parameters", field or None)

    @app.exception_handler(Exception)
    async def internal_exception(request: Request, exc: Exception):
        # Never disclose SQL, local file paths, or tracebacks to the HTTP client.
        return _error(500, "INTERNAL_ERROR", "Internal server error")

    @app.get("/live")
    def live():
        return {"status": "alive"}

    @app.get("/ready", responses={503: {"description": "Database unavailable"}})
    def ready(request: Request):
        try:
            repo.check_ready()
        except Exception:
            emit("readiness_failed", request.state.correlation_id,
                 level=logging.WARNING, error_code="DATABASE_UNAVAILABLE")
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return {"status": "ready"}

    def run_background(job_id: str, correlation_id: str) -> None:
        try:
            service.run(job_id, correlation_id)
        except Exception:
            # Response has already been sent. Never log DB exception details or payloads.
            # This event does not claim that a final state was persisted.
            emit("job_execution_interrupted", correlation_id, job_id=job_id,
                 error_code="BACKGROUND_EXECUTION_ERROR", level=logging.ERROR)

    @app.post("/jobs", response_model=JobResponse, response_model_exclude_none=True,
              status_code=202,
              responses={200: {"model": JobResponse, "description": "Idempotent replay"},
                         400: {"model": ApiError}, 409: {"model": ApiError},
                         413: {"model": ApiError, "description": "Content Too Large"}, 415: {"model": ApiError},
                         500: {"model": ApiError}})
    async def create_job(request: Request, payload: CreateJobRequest,
                         background_tasks: BackgroundTasks,
                         idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        if not request.headers.get("content-type", "").lower().startswith("application/json"):
            return _error(415, "UNSUPPORTED_MEDIA_TYPE", "Content-Type must be application/json")
        if idempotency_key is not None and not 1 <= len(idempotency_key) <= 128:
            return _error(400, "INVALID_PARAMS", "Idempotency-Key must have 1–128 characters", "Idempotency-Key")
        try:
            job, created = service.create(payload.operation, payload.params, idempotency_key)
        except ValueError as exc:
            if str(exc) == "IDEMPOTENCY_KEY_REUSED":
                return _error(409, "IDEMPOTENCY_KEY_REUSED", "Key belongs to another request", "Idempotency-Key")
            raise
        request.state.job_id = job.id
        emit("job_created" if created else "job_replayed", request.state.correlation_id,
             job_id=job.id, operation=job.operation, outcome=job.status)
        if created:
            background_tasks.add_task(run_background, job.id, request.state.correlation_id)
        return JSONResponse(_job_response(job), status_code=202 if created else 200)

    @app.get("/jobs/{job_id}", response_model=JobResponse, response_model_exclude_none=True,
             responses={400: {"model": ApiError}, 404: {"model": ApiError}, 500: {"model": ApiError}})
    def get_job(request: Request, job_id: str):
        try:
            UUID(job_id)
        except (ValueError, AttributeError):
            return _error(400, "INVALID_ID", "Job id must be a UUID", "id")
        try:
            job = repo.get(job_id)
            request.state.job_id = job.id
            emit("job_status_read", request.state.correlation_id, job_id=job.id,
                 operation=job.operation, outcome=job.status)
            return _job_response(job)
        except KeyError:
            return _error(404, "JOB_NOT_FOUND", "Job not found", "id")

    install_routes(app, repo, _error, ApiError, agent)

    # FastAPI documents 422 by default even though RequestValidationError is mapped to 400 here.
    def checked_openapi():
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version,
                                 description=app.description, routes=app.routes)
            for path_data in schema.get("paths", {}).values():
                for operation in path_data.values():
                    if isinstance(operation, dict):
                        operation.get("responses", {}).pop("422", None)
            app.openapi_schema = schema
        return app.openapi_schema
    app.openapi = checked_openapi
    return app

app = create_app()
