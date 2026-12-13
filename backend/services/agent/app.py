"""Internal API for proposing and verifying career sites."""

from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .models import (
    ErrorResponse,
    ExistingSiteCheckRequest,
    ExistingSiteCheckResponse,
    Proposal,
    ProposalRequest,
    VerificationRequest,
    VerificationResponse,
)
from .service import AgentError, AgentService


load_dotenv(Path(__file__).resolve().parents[2] / ".env")


def create_app(service: AgentService | None = None, sub_repo=None) -> FastAPI:
    app = FastAPI(
        title="JobPostingTracker Agent Service",
        responses={code: {"model": ErrorResponse} for code in (422, 429, 502, 503, 504)},
    )
    agents = service or AgentService()

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        # FastAPI's default errors echo input values, including unrecognized fields.
        message = "Provide a nonempty company_name of up to 200 characters."
        if request.url.path == "/agents/verify":
            message += " Include a public HTTP(S) candidate_url without credentials."
        if any(error["type"] == "extra_forbidden" for error in exc.errors()):
            message = "Remove unrecognized request fields."
        return JSONResponse(status_code=422, content={"error": {"code": "invalid_input", "message": message}})

    @app.exception_handler(AgentError)
    async def agent_error(request: Request, exc: AgentError):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": str(exc)}})

    @app.post("/agents/propose")
    def propose(request: ProposalRequest) -> Proposal:
        return agents.propose(request)

    @app.post("/agents/verify")
    def verify(request: VerificationRequest) -> VerificationResponse:
        return agents.verify(request)

    @app.post("/agents/check-existing")
    def check_existing(request: ExistingSiteCheckRequest) -> ExistingSiteCheckResponse:
        nonlocal sub_repo
        if sub_repo is None:
            from databases.subscriptions.repository import SubscriptionRepository
            sub_repo = SubscriptionRepository()
        return agents.check_existing_site(sub_repo, request)

    return app


app = create_app()
