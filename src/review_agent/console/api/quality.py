"""Authenticated admin transport for quality reports and human decisions."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import application as console_application
from ...review import decisions as review_decisions
from ..auth import ConsoleAuth
from ...postgres.team_access import AccessRequest
from ...domain.feedback import FeedbackTargetOwner, FeedbackTriageStatus
from ...domain.finding import DecisionKind
from ...domain.review import ReviewPurpose
from ...postgres import quality_feedback, quality_report, quality_triage, reporting
from ...postgres.findings import FingerprintNotFound
from ...postgres.runtime import PostgreSQLRuntime


Repository = Annotated[
    str, Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=200)
]
OptionalRepository = Annotated[
    str | None,
    Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=200),
]
Fingerprint = Annotated[str, Path(pattern=r"^[0-9a-f]{8,64}$")]


class FindingDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=200)
    ]
    occurrence_id: Annotated[int, Field(ge=1)]
    decision: DecisionKind
    reason: Annotated[str, Field(min_length=1, max_length=2000)]
    adr_id: Annotated[str, Field(max_length=80)] = ""
    expires_days: Annotated[int | None, Field(ge=1, le=3650)] = None

    @field_validator("occurrence_id", "expires_days", mode="before")
    @classmethod
    def reject_boolean(cls, value: object) -> object:
        # Keep true from becoming occurrence 1 or a one-day suppression.
        if isinstance(value, bool):
            raise ValueError("Expected an integer")
        return value


class QualityTriageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FeedbackTriageStatus
    reason: Annotated[str, Field(min_length=1, max_length=2000)]
    stable_key: Annotated[str, Field(max_length=160)] = ""
    target_owner: FeedbackTargetOwner | None = None
    evidence_reference: Annotated[str, Field(max_length=500)] = ""
    path: Annotated[str, Field(max_length=500)] = ""
    category: Annotated[str, Field(max_length=80)] = ""


def _input_error(error: ValueError) -> HTTPException:
    return HTTPException(status_code=422, detail=str(error))


def create_router(runtime: PostgreSQLRuntime, auth: ConsoleAuth) -> APIRouter:
    """Create quality routes over the existing operator application boundary."""
    router = APIRouter(dependencies=[Depends(auth.current_user)])

    def report(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        days: Annotated[int, Query(ge=1, le=90)] = 30,
        start: datetime | None = None,
        end: datetime | None = None,
        repository: OptionalRepository = None,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
    ) -> quality_report.QualityReport:
        try:
            return console_application.quality_report(
                runtime,
                access=access,
                repository=repository,
                purpose=purpose,
                days=days,
                start=start,
                end=end,
            )
        except ValueError as exc:
            raise _input_error(exc) from exc

    def feedback(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        repository: OptionalRepository = None,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ) -> quality_feedback.QualityFeedbackPage:
        return console_application.quality_feedback(runtime, access=access, repository=repository, purpose=purpose, limit=limit, offset=offset)

    def finding(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        fingerprint: Fingerprint,
        repository: Repository,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
        occurrence_id: Annotated[
            int | None, Query(ge=1, le=9223372036854775807)
        ] = None,
        decisions_before_id: Annotated[int | None, Query(ge=1)] = None,
    ) -> quality_feedback.AdminFindingDetail:
        try:
            return console_application.show_finding(
                runtime,
                access=access,
                repository=repository,
                fingerprint=fingerprint,
                purpose=purpose,
                occurrence_id=occurrence_id,
                decisions_before_id=decisions_before_id,
            )
        except (FingerprintNotFound, reporting.FindingNotFound):
            raise HTTPException(404, "Published finding not found") from None
        except ValueError as exc:
            raise _input_error(exc) from exc

    def findings_for_review(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        run_id: Annotated[int, Path(ge=1)],
    ) -> quality_feedback.ReviewFindingPage:
        return console_application.review_findings(runtime, access=access, run_id=run_id)

    def decide(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        fingerprint: Fingerprint,
        request: FindingDecisionRequest,
    ) -> review_decisions.OperatorDecisionResult:
        try:
            return console_application.decide_finding(
                runtime,
                review_decisions.DecisionRequest(
                    repository=request.repository,
                    fingerprint=fingerprint,
                    occurrence_id=request.occurrence_id,
                    decision=request.decision.value,
                    reason=request.reason,
                    actor="",
                    adr_id=request.adr_id,
                    expires_days=request.expires_days,
                ),
                access=access,
            )
        except (FingerprintNotFound, reporting.FindingNotFound):
            raise HTTPException(404, "Published finding not found") from None
        except ValueError as exc:
            raise _input_error(exc) from exc

    def triage(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        feedback_id: Annotated[int, Path(ge=1)],
        request: QualityTriageRequest,
    ) -> quality_triage.QualityFeedbackTriage:
        try:
            return console_application.triage_review_feedback(
                runtime, access=access,
                feedback_id=feedback_id,
                status=request.status.value,
                stable_key=request.stable_key,
                target_owner=(
                    request.target_owner.value
                    if request.target_owner is not None
                    else ""
                ),
                evidence_reference=request.evidence_reference,
                path=request.path,
                category=request.category,
                reason=request.reason,
            )
        except quality_triage.QualityFeedbackNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise _input_error(exc) from exc

    router.add_api_route("/api/quality", report, methods=["GET"])
    router.add_api_route("/api/quality/feedback", feedback, methods=["GET"])
    router.add_api_route(
        "/api/findings/{fingerprint}", finding, methods=["GET"]
    )
    router.add_api_route(
        "/api/history/{run_id}/findings", findings_for_review, methods=["GET"]
    )
    router.add_api_route(
        "/api/findings/{fingerprint}/decisions", decide, methods=["POST"]
    )
    router.add_api_route(
        "/api/quality/feedback/{feedback_id}/triage", triage, methods=["POST"]
    )
    return router
