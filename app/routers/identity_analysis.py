import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.authorization import ResourceRef, can
from app.database import get_db
from app.dependencies import Principal, get_principal
from app.identity_analysis import create_identity_analysis
from app.identity_domain_recommendations import (
    IdentityDomainRecommendationError,
    create_identity_domain_recommendation_run,
    decide_domain_recommendation,
    recommendation_result,
)
from app.job_executions import JobExecutionConflict
from app.legal_team_discovery import (
    DiscoveryMode,
    LegalTeamDiscoveryError,
    create_legal_team_run,
    latest_legal_team_run,
    load_legal_team_result,
)
from app.matter_entities import MatterEntityError
from app.models import (
    Matter,
    MatterEntity,
    MatterIdentityAnalysis,
    MatterIdentityDomainDecision,
    MatterIdentityRecommendationRun,
    WorkflowRun,
)
from app.schemas import (
    MatterIdentityAnalysisRead,
    MatterIdentityDomainDecisionCreate,
    MatterIdentityDomainDecisionRead,
    MatterIdentityDomainRecommendationPage,
    MatterIdentityRecommendationRunRead,
)
from app.workflows.dispatcher import (
    enqueue_identity_analysis,
    enqueue_identity_domain_recommendations,
    enqueue_legal_team_discovery,
)

router = APIRouter(prefix="/v1/matters/{matter_id}/identity-analysis-jobs", tags=["matter identity analysis"])


class LegalTeamDiscoveryRead(BaseModel):
    id: uuid.UUID
    status: str
    current_stage: str | None
    progress_completed: int
    progress_total: int | None
    failure_summary: str | None
    candidate_count: int
    proposed_count: int
    matched_document_count: int
    selected_document_count: int
    failed_packet_count: int

    @classmethod
    def from_run(cls, run: WorkflowRun) -> "LegalTeamDiscoveryRead":
        return cls(
            id=run.id, status=run.status, current_stage=run.current_stage,
            progress_completed=run.progress_completed, progress_total=run.progress_total,
            failure_summary=run.failure_summary,
            **{key: run.progress.get(key, 0) for key in (
                "candidate_count", "proposed_count", "matched_document_count",
                "selected_document_count", "failed_packet_count",
            )},
        )


class LegalTeamCandidateRead(BaseModel):
    name: str
    title: str
    organization: str
    emails: list[str]
    quote: str
    document_id: uuid.UUID
    document_label: str


class LegalTeamCandidatePage(BaseModel):
    candidates: list[LegalTeamCandidateRead]
    total: int


def _matter(db: Session, matter_id: uuid.UUID, principal: Principal, permission_key: str) -> Matter:
    matter = db.get(Matter, matter_id)
    if matter is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Matter not found")
    if not can(db, principal, permission_key, ResourceRef.matter(matter.id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Permission required: {permission_key}")
    return matter


def _analysis(db: Session, matter_id: uuid.UUID, analysis_id: uuid.UUID) -> MatterIdentityAnalysis:
    analysis = db.scalar(
        select(MatterIdentityAnalysis).where(
            MatterIdentityAnalysis.id == analysis_id,
            MatterIdentityAnalysis.matter_id == matter_id,
        )
    )
    if analysis is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Identity Analysis not found")
    return analysis


def _recommendation_run(
    db: Session,
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    run_id: uuid.UUID,
) -> MatterIdentityRecommendationRun:
    run = db.scalar(
        select(MatterIdentityRecommendationRun).where(
            MatterIdentityRecommendationRun.id == run_id,
            MatterIdentityRecommendationRun.matter_id == matter_id,
            MatterIdentityRecommendationRun.identity_analysis_id == analysis_id,
        )
    )
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Identity domain review not found")
    return run


@router.post(
    "/{analysis_id}/legal-team-discovery",
    response_model=LegalTeamDiscoveryRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def start_legal_team_discovery(
    matter_id: uuid.UUID, analysis_id: uuid.UUID,
    mode: DiscoveryMode = "legal_team",
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> LegalTeamDiscoveryRead:
    matter = _matter(db, matter_id, principal, "entity.manage")
    _matter(db, matter_id, principal, "document.view")
    analysis = _analysis(db, matter_id, analysis_id)
    try:
        run, created = create_legal_team_run(db, matter, analysis, principal.user.id, mode=mode)
        if created:
            enqueue_legal_team_discovery(db, run.dbos_workflow_id, str(run.id))
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return LegalTeamDiscoveryRead.from_run(run)


@router.get("/{analysis_id}/legal-team-discovery", response_model=LegalTeamDiscoveryRead | None)
def get_legal_team_discovery(
    matter_id: uuid.UUID, analysis_id: uuid.UUID,
    mode: DiscoveryMode = "legal_team",
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> LegalTeamDiscoveryRead | None:
    _matter(db, matter_id, principal, "entity.view")
    _matter(db, matter_id, principal, "document.view")
    _analysis(db, matter_id, analysis_id)
    run = latest_legal_team_run(db, matter_id, analysis_id, mode)
    return LegalTeamDiscoveryRead.from_run(run) if run else None


@router.get("/{analysis_id}/legal-team-discovery/candidates", response_model=LegalTeamCandidatePage)
def get_legal_team_candidates(
    matter_id: uuid.UUID, analysis_id: uuid.UUID,
    offset: int = Query(default=0, ge=0), limit: int = Query(default=25, ge=1, le=100),
    mode: DiscoveryMode = "legal_team",
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> LegalTeamCandidatePage:
    _matter(db, matter_id, principal, "entity.view")
    _matter(db, matter_id, principal, "document.view")
    _analysis(db, matter_id, analysis_id)
    run = latest_legal_team_run(db, matter_id, analysis_id, mode)
    artifact_id = run.progress.get("result_artifact_id") if run else None
    if not run or not artifact_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Legal team discovery is still pending.")
    db.commit()
    try:
        candidates = load_legal_team_result(run, uuid.UUID(artifact_id), principal.user.id)["candidates"]
    except LegalTeamDiscoveryError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return LegalTeamCandidatePage(candidates=candidates[offset:offset + limit], total=len(candidates))


@router.post("", response_model=MatterIdentityAnalysisRead, status_code=status.HTTP_202_ACCEPTED)
def start_identity_analysis(
    matter_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> MatterIdentityAnalysis:
    matter = _matter(db, matter_id, principal, "entity.manage")
    try:
        analysis = create_identity_analysis(db, matter, actor_user_id=principal.user.id)
        enqueue_identity_analysis(db, analysis.workflow_id, str(analysis.id))
        db.commit()
    except (JobExecutionConflict, IntegrityError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An Identity Analysis is already active for this matter",
        ) from exc
    db.refresh(analysis)
    return analysis


@router.get("", response_model=list[MatterIdentityAnalysisRead])
def list_identity_analyses(
    matter_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> list[MatterIdentityAnalysis]:
    _matter(db, matter_id, principal, "entity.view")
    return list(
        db.scalars(
            select(MatterIdentityAnalysis)
            .where(MatterIdentityAnalysis.matter_id == matter_id)
            .order_by(MatterIdentityAnalysis.created_at.desc())
            .limit(limit)
        )
    )


@router.get("/{analysis_id}", response_model=MatterIdentityAnalysisRead)
def get_identity_analysis(
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> MatterIdentityAnalysis:
    _matter(db, matter_id, principal, "entity.view")
    return _analysis(db, matter_id, analysis_id)


@router.post(
    "/{analysis_id}/domain-recommendation-runs",
    response_model=MatterIdentityRecommendationRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def start_identity_domain_recommendations(
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> MatterIdentityRecommendationRun:
    matter = _matter(db, matter_id, principal, "entity.manage")
    analysis = _analysis(db, matter_id, analysis_id)
    try:
        run = create_identity_domain_recommendation_run(
            db,
            matter=matter,
            analysis=analysis,
            actor_user_id=principal.user.id,
        )
        enqueue_identity_domain_recommendations(db, run.workflow_id, str(run.id))
        db.commit()
    except (IdentityDomainRecommendationError, JobExecutionConflict, IntegrityError) as exc:
        db.rollback()
        code = status.HTTP_409_CONFLICT if isinstance(exc, (JobExecutionConflict, IntegrityError)) else 422
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    db.refresh(run)
    return run


@router.get(
    "/{analysis_id}/domain-recommendation-runs",
    response_model=list[MatterIdentityRecommendationRunRead],
)
def list_identity_domain_recommendations(
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> list[MatterIdentityRecommendationRun]:
    _matter(db, matter_id, principal, "entity.view")
    _analysis(db, matter_id, analysis_id)
    return list(
        db.scalars(
            select(MatterIdentityRecommendationRun)
            .where(MatterIdentityRecommendationRun.identity_analysis_id == analysis_id)
            .order_by(MatterIdentityRecommendationRun.created_at.desc())
            .limit(limit)
        )
    )


@router.get(
    "/{analysis_id}/domain-recommendation-runs/{run_id}/recommendations",
    response_model=MatterIdentityDomainRecommendationPage,
)
def get_identity_domain_recommendations(
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    run_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> MatterIdentityDomainRecommendationPage:
    matter = _matter(db, matter_id, principal, "entity.view")
    run = _recommendation_run(db, matter_id, analysis_id, run_id)
    try:
        result = recommendation_result(run, matter)
    except IdentityDomainRecommendationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    decisions = {
        row.domain: row
        for row in db.scalars(
            select(MatterIdentityDomainDecision).where(MatterIdentityDomainDecision.recommendation_run_id == run.id)
        )
    }
    proposed_entity_ids = {
        uuid.UUID(str(row["proposed_entity_id"]))
        for row in result.get("recommendations", [])
        if row.get("proposed_entity_id")
    }
    proposed_entities = {
        entity.id: entity
        for entity in db.scalars(select(MatterEntity).where(MatterEntity.id.in_(proposed_entity_ids)))
    } if proposed_entity_ids else {}
    recommendations = []
    for raw in result.get("recommendations", []):
        row = dict(raw)
        decision = decisions.get(row["domain"])
        row["decision"] = decision.decision if decision else None
        row["entity_id"] = decision.entity_id if decision else None
        proposed_entity_id = row.get("proposed_entity_id")
        proposal = proposed_entities.get(uuid.UUID(str(proposed_entity_id))) if proposed_entity_id else None
        if proposal is not None:
            if proposal.status == "CONFIRMED":
                row["publication_status"] = "ALREADY_CONFIRMED"
            elif proposal.status == "PROPOSED":
                row["publication_status"] = "PROPOSED"
            else:
                row["publication_status"] = "SKIPPED_REJECTED_MAPPING"
        recommendations.append(row)
    return MatterIdentityDomainRecommendationPage(
        run_id=run.id,
        reviewed_domain_count=int(result.get("reviewed_domain_count", 0)),
        recommendations=recommendations,
    )


@router.post(
    "/{analysis_id}/domain-recommendation-runs/{run_id}/decisions",
    response_model=MatterIdentityDomainDecisionRead,
)
def decide_identity_domain_recommendation(
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    run_id: uuid.UUID,
    payload: MatterIdentityDomainDecisionCreate,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> MatterIdentityDomainDecision:
    matter = _matter(db, matter_id, principal, "entity.manage")
    run = _recommendation_run(db, matter_id, analysis_id, run_id)
    try:
        decision = decide_domain_recommendation(
            db,
            matter=matter,
            run=run,
            domain=payload.domain,
            decision=payload.decision,
            organization_name=payload.organization_name,
            entity_id=payload.entity_id,
            actor_user_id=principal.user.id,
        )
        db.commit()
    except (IdentityDomainRecommendationError, MatterEntityError, IntegrityError) as exc:
        db.rollback()
        code = status.HTTP_409_CONFLICT if isinstance(exc, (MatterEntityError, IntegrityError)) else 422
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    db.refresh(decision)
    return decision
