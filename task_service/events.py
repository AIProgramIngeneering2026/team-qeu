"""Structured, allow-listed service events. Never log payloads, headers or URLs."""
import json
import logging
from datetime import datetime, timezone

LOGGER = logging.getLogger("qeu.events")
LOGGER.setLevel(logging.INFO)
if not LOGGER.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    LOGGER.addHandler(handler)
LOGGER.propagate = False

# HTTP client debug/access messages may contain user-provided resource paths.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def emit(event: str, correlation_id: str, *, level: int = logging.INFO,
         proposal_id: str | None = None,
         job_id: str | None = None, operation: str | None = None,
         outcome: str | None = None, error_code: str | None = None,
         status_code: int | None = None) -> None:
    """Only explicitly selected metadata is accepted; no arbitrary dicts."""
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": logging.getLevelName(level),
        "event": event,
        "correlation_id": correlation_id,
    }
    for key, value in (("job_id", job_id), ("proposal_id", proposal_id), ("operation", operation),
                       ("outcome", outcome), ("error_code", error_code),
                       ("status_code", status_code)):
        if value is not None:
            record[key] = value
    LOGGER.log(level, json.dumps(record, ensure_ascii=False, separators=(",", ":")))
