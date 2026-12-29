"""One proposal per terminal job and one immutable decision per proposal."""
import json
import logging
from contextlib import contextmanager
from uuid import UUID, uuid4

from fastapi import Request

from .advice import Decision, InvalidAdvice, MockAgent, Proposal, analyze
from .events import emit
from .job import utc_now
from .postgres_repository import PostgresJobRepository


class ProposalStore:
    def __init__(self, repo):
        self.repo = repo

    @contextmanager
    def transaction(self):
        con = self.repo._connect()
        try:
            with con:
                def execute(sql, params):
                    if isinstance(self.repo, PostgresJobRepository):
                        sql = sql.replace("?", "%s")
                    return con.execute(sql, params)
                yield execute
        finally:
            con.close()

    def read(self, job_id, advice_json=None):
        with self.transaction() as execute:
            if advice_json is not None:
                execute("""INSERT INTO proposals(id,job_id,advice_json) VALUES(?,?,?)
                           ON CONFLICT(job_id) DO NOTHING""", (str(uuid4()), job_id, advice_json))
            row = execute("""SELECT p.id,p.advice_json,d.choice,d.comment,d.decided_at
                             FROM proposals p LEFT JOIN decisions d ON d.proposal_id=p.id
                             WHERE p.job_id=?""", (job_id,)).fetchone()
            if row is None:
                return None
            choice = row["choice"]
            return dict(proposal_id=row["id"], job_id=job_id, advice=json.loads(row["advice_json"]),
                        status={None: "pending", "accept": "accepted", "reject": "rejected"}[choice],
                        decision=None if not choice else {k: row[k] for k in ("choice", "comment", "decided_at")})

    def decide(self, pid, decision):
        # Insert first, then read the winner. No read-to-write lock upgrade in SQLite.
        with self.transaction() as execute:
            execute("""INSERT INTO decisions(proposal_id,choice,comment,decided_at)
                       SELECT id,?,?,? FROM proposals WHERE id=?
                       ON CONFLICT(proposal_id) DO NOTHING""",
                    (decision.choice, decision.comment, utc_now(), pid))
            row = execute("SELECT job_id FROM proposals WHERE id=?", (pid,)).fetchone()
        return self.read(row["job_id"]) if row else None


def install_routes(app, repo, error, error_model, agent):
    store = ProposalStore(repo)
    agent = agent if agent is not None else MockAgent()

    def errors(*codes):
        return {code: {"model": error_model} for code in codes}

    def missing():
        return error(404, "PROPOSAL_NOT_FOUND", "Proposal not found")

    @app.post("/jobs/{job_id}/analysis", response_model=Proposal,
              responses=errors(400, 404, 409, 502, 504))
    def request_analysis(request: Request, job_id: UUID):
        try:
            job = repo.get(str(job_id))
        except KeyError:
            return error(404, "JOB_NOT_FOUND", "Job not found")
        request.state.job_id = job.id
        if job.operation != "http.get" or job.status not in ("done", "failed"):
            return error(409, "JOB_NOT_ANALYZABLE", "Expected a finished http.get job")
        cid = request.state.correlation_id
        proposal = store.read(job.id)
        if proposal is None:
            try:
                raw = analyze(job, agent)
            except (TimeoutError, ValueError) as exc:
                timeout = isinstance(exc, TimeoutError)
                code = "AGENT_TIMEOUT" if timeout else "INVALID_ADVICE"
                emit("analysis_failed", cid, job_id=job.id, error_code=code,
                     outcome=exc.code if isinstance(exc, InvalidAdvice) else code, level=logging.WARNING)
                return error(504 if timeout else 502, code, "No valid advice available")
            proposal = store.read(job.id, raw)
        emit("analysis_completed", cid, job_id=job.id, proposal_id=proposal["proposal_id"],
             outcome=proposal["status"])
        return proposal

    @app.get("/jobs/{job_id}/proposal", response_model=Proposal, responses=errors(400, 404))
    def get_proposal(request: Request, job_id: UUID):
        request.state.job_id = str(job_id)
        return store.read(str(job_id)) or missing()

    @app.post("/proposals/{proposal_id}/decision", response_model=Proposal,
              responses={**errors(400, 404, 409, 415),
                         413: {"model": error_model, "description": "Content Too Large"}})
    def decide(request: Request, proposal_id: UUID, decision: Decision):
        if not decision.comment.strip() or "\x00" in decision.comment:
            return error(400, "INVALID_PARAMS", "Invalid comment")
        proposal = store.decide(str(proposal_id), decision)
        if not proposal:
            return missing()
        request.state.job_id = proposal["job_id"]
        saved = proposal["decision"]
        if (saved["choice"], saved["comment"]) != (decision.choice, decision.comment):
            return error(409, "DECISION_CONFLICT", "Decision is final")
        emit("decision_confirmed", request.state.correlation_id, job_id=proposal["job_id"],
             proposal_id=str(proposal_id), outcome=proposal["status"])
        return proposal
