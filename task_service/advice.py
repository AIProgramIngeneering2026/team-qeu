"""Private analysis Tool and strict validation of its untrusted output."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .tools import ToolResult

ACTIONS = {"done": "review_result", "failed": "check_provider"}
ERRORS = {"PROVIDER_TIMEOUT", "PROVIDER_REQUEST_FAILED", "PROVIDER_BAD_RESPONSE",
          "WORKER_INTERRUPTED", "BACKGROUND_EXECUTION_ERROR"}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Evidence(StrictModel):
    field: Literal["operation", "status", "error_code"]
    value: str


class Advice(StrictModel):
    action: Literal["review_result", "check_provider"]
    reason: str = Field(min_length=1, max_length=500)
    evidence: list[Evidence] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


class Decision(StrictModel):
    choice: Literal["accept", "reject"]
    comment: str = Field(min_length=1, max_length=500, pattern=r"\S")


class SavedDecision(Decision):
    decided_at: str


class Proposal(StrictModel):
    proposal_id: str
    job_id: str
    advice: Advice
    status: Literal["pending", "accepted", "rejected"]
    decision: SavedDecision | None


class InvalidAdvice(ValueError):
    """Only fixed diagnostic codes are safe to log."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class MockAgent:
    def validate(self, params):
        if params.get("operation") != "http.get" or params.get("status") not in ACTIONS:
            raise ValueError("Unsupported job")

    def execute(self, params):
        self.validate(params)
        done = params["status"] == "done"
        field = "error_code" if "error_code" in params else "status"
        return ToolResult.success({
            "action": ACTIONS[params["status"]],
            "reason": ("Проверьте полученный результат." if done else
                       "Запрос завершился ошибкой. Сверьте сведения у провайдера."),
            "evidence": [{"field": field, "value": params[field]}],
            "confidence": 0.8,
        })


def analyze(job, agent):
    context = {"operation": job.operation, "status": job.status}
    code = (job.error or {}).get("code")
    if code in ERRORS:
        context["error_code"] = code
    result = agent.execute(context.copy())
    if not result.ok:
        if result.error.get("code") == "AGENT_TIMEOUT":
            raise TimeoutError
        raise ValueError
    if not isinstance(result.output, dict) or set(result.output) != {"value"}:
        raise ValueError
    raw = result.output["value"]
    if isinstance(raw, dict) and set(raw) - set(Advice.model_fields):
        raise InvalidAdvice("UNEXPECTED_FIELD")
    advice = Advice.model_validate(raw)
    if advice.action != ACTIONS[job.status] or not advice.reason.strip():
        raise InvalidAdvice("INVALID_ACTION_OR_REASON")
    if any(context.get(item.field) != item.value for item in advice.evidence):
        raise InvalidAdvice("EVIDENCE_MISMATCH")
    return advice.model_dump_json()
