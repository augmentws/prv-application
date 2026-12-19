from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import selectinload

from app.analysis_tasks import review_decision_result_query
from app.authorization import ResourceRef, can, require
from app.decision_engine import DecisionAnswer
from app.dependencies import Principal
from app.job_archives import job_not_archived
from app.job_executions import CLASSIFICATION_ANALYSIS_TASK_JOB_TYPE, FACT_DEVELOPMENT_ANALYSIS_TASK_JOB_TYPE
from app.models import (
    MatterAnalysisTask,
    MatterAnalysisTaskRun,
    MatterAnalysisTaskVersion,
    MatterDocument,
    ReviewBatch,
    ReviewBatchRun,
    ReviewDecisionResult,
    WorkflowRun,
)
from app.review_batch_access import can_manage_batch_assignment
from app.routers.analysis_tasks import (
    question_answering_runs_query,
    require_analysis_task_for_view,
    require_analysis_task_viewer,
)
from app.schemas import MatterAnalysisTaskType


class AnalysisTaskCatalogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


class AnalysisTaskRunRequest(AnalysisTaskCatalogRequest):
    task_id: UUID
    run_id: UUID | None = Field(default=None, description="Pass a run ID to check that run's current status.")


class AnalysisDocumentResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    task_id: UUID
    run_id: UUID
    document_id: UUID


class AnalysisTaskOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    key: str
    name: str
    task_type: MatterAnalysisTaskType
    status: str
    current_version: int
    published_version: int | None


class AnalysisTaskCatalog(BaseModel):
    matter_id: UUID
    tasks: list[AnalysisTaskOption]
    next_offset: int | None


class AnalysisRunStatus(BaseModel):
    run_id: UUID
    task_version: int | None
    scope_type: Literal["MATTER", "REVIEW_BATCH"]
    scope_id: UUID
    status: str
    stage: str | None
    progress_completed: int
    progress_total: int | None
    progress_unit: str | None
    document_count: int | None
    failure_code: str | None
    created_at: datetime
    completed_at: datetime | None
    classification_scoring_run_id: UUID | None = None
    result_counts: dict[str, int] = Field(default_factory=dict)


class AnalysisTaskRuns(BaseModel):
    matter_id: UUID
    task_id: UUID
    task_type: MatterAnalysisTaskType
    runs: list[AnalysisRunStatus]
    next_offset: int | None


class AnalysisDocumentResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    review_batch_run_id: UUID
    matter_document_id: UUID
    matter_analysis_task_version_id: UUID
    status: str
    source_artifact_id: UUID
    source_content_hash: str
    paragraph_map_version: str
    coverage: dict[str, Any]
    answers: dict[str, DecisionAnswer]
    evidence: dict[str, Any]
    recommendations: dict[str, Any]
    routes: dict[str, Any]
    error_code: str | None


def list_existing_analysis_tasks(principal: Principal, payload: AnalysisTaskCatalogRequest) -> AnalysisTaskCatalog:
    db = principal.db
    require_analysis_task_viewer(db, principal, payload.matter_id)
    tasks = db.scalars(
        select(MatterAnalysisTask)
        .where(MatterAnalysisTask.matter_id == payload.matter_id)
        .order_by(MatterAnalysisTask.name, MatterAnalysisTask.id)
        .offset(payload.offset)
        .limit(payload.limit + 1)
    ).all()
    return AnalysisTaskCatalog(
        matter_id=payload.matter_id,
        tasks=[AnalysisTaskOption.model_validate(task) for task in tasks[: payload.limit]],
        next_offset=payload.offset + payload.limit if len(tasks) > payload.limit else None,
    )


def _visible_batch(principal: Principal, matter_id: UUID):
    db = principal.db
    if not can(db, principal, "batch.view", ResourceRef.matter(matter_id)):
        return false()
    visible = and_(ReviewBatch.matter_id == matter_id, ReviewBatch.status != "ARCHIVED")
    if not can_manage_batch_assignment(db, principal, matter_id):
        visible = and_(
            visible, or_(ReviewBatch.assigned_user_id.is_(None), ReviewBatch.assigned_user_id == principal.user.id)
        )
    return visible


def _visible_question_answering_runs(principal: Principal, task: MatterAnalysisTask):
    snapshot = ReviewBatchRun.configuration_snapshot["task_id"].as_string()
    original_input = WorkflowRun.input_snapshot["task_id"].as_string()
    return (
        question_answering_runs_query(task.matter_id)
        .outerjoin(WorkflowRun, WorkflowRun.id == ReviewBatchRun.workflow_run_record_id)
        .where(
            func.coalesce(snapshot, original_input) == str(task.id),
            or_(ReviewBatchRun.review_batch_id.is_(None), _visible_batch(principal, task.matter_id)),
        )
    )


def _read_question_answering_status(
    run: ReviewBatchRun, batch: ReviewBatch | None, matter_id: UUID
) -> AnalysisRunStatus:
    execution = run.execution
    version = run.configuration_snapshot.get("task_version")
    return AnalysisRunStatus(
        run_id=run.id,
        task_version=version if type(version) is int else None,
        scope_type="REVIEW_BATCH" if batch is not None else "MATTER",
        scope_id=batch.id if batch is not None else matter_id,
        status=run.status,
        stage=execution.current_stage if execution is not None else None,
        progress_completed=execution.progress_completed if execution is not None else run.processed_document_count,
        progress_total=execution.progress_total if execution is not None else None,
        progress_unit=execution.progress_unit if execution is not None else "documents",
        document_count=batch.document_count if batch is not None else run.analysis_input_manifest.item_count,
        failure_code=execution.failure_code if execution is not None else None,
        created_at=run.created_at,
        completed_at=run.completed_at,
    )


def _read_task_status(run: MatterAnalysisTaskRun, version: int) -> AnalysisRunStatus:
    execution = run.execution
    scoring = run.classification_scoring_run
    counts = {key: value for key, value in (run.report.get("counts") or {}).items() if type(value) is int}
    if scoring is not None:
        counts = {
            "scored": scoring.scored_document_count,
            "abstained": scoring.abstained_document_count,
            "excluded": scoring.excluded_document_count,
            "failed": scoring.failed_document_count,
        }
    return AnalysisRunStatus(
        run_id=run.id,
        task_version=version,
        scope_type=run.scope_type,
        scope_id=run.scope_id,
        status=run.status,
        stage=execution.current_stage if execution is not None else run.current_stage,
        progress_completed=execution.progress_completed if execution is not None else run.progress_completed,
        progress_total=execution.progress_total if execution is not None else run.progress_total,
        progress_unit=execution.progress_unit if execution is not None else None,
        document_count=run.population_document_count,
        failure_code=run.failure_code,
        created_at=run.created_at,
        completed_at=run.completed_at,
        classification_scoring_run_id=run.classification_scoring_run_id,
        result_counts=counts,
    )


def list_existing_analysis_runs(principal: Principal, payload: AnalysisTaskRunRequest) -> AnalysisTaskRuns:
    db = principal.db
    task = require_analysis_task_for_view(db, principal, payload.matter_id, payload.task_id)
    if task.task_type == "QUESTION_ANSWERING":
        model = ReviewBatchRun
        statement = _visible_question_answering_runs(principal, task).options(
            selectinload(ReviewBatchRun.current_workflow_run), selectinload(ReviewBatchRun.analysis_input_manifest)
        )
    else:
        model = MatterAnalysisTaskRun
        job_type = CLASSIFICATION_ANALYSIS_TASK_JOB_TYPE
        if task.task_type == "FACT_DEVELOPMENT":
            require(db, principal, "analysis_task.run", ResourceRef.matter(task.matter_id))
            job_type = FACT_DEVELOPMENT_ANALYSIS_TASK_JOB_TYPE
        statement = (
            select(MatterAnalysisTaskRun, MatterAnalysisTaskVersion.version)
            .join(
                MatterAnalysisTaskVersion,
                MatterAnalysisTaskVersion.id == MatterAnalysisTaskRun.matter_analysis_task_version_id,
            )
            .outerjoin(
                ReviewBatch,
                and_(
                    MatterAnalysisTaskRun.scope_type == "REVIEW_BATCH", ReviewBatch.id == MatterAnalysisTaskRun.scope_id
                ),
            )
            .where(
                MatterAnalysisTaskRun.matter_id == task.matter_id,
                MatterAnalysisTaskRun.matter_analysis_task_id == task.id,
                MatterAnalysisTaskRun.run_kind == task.task_type,
                job_not_archived(job_type, MatterAnalysisTaskRun.id),
                or_(MatterAnalysisTaskRun.scope_type == "MATTER", _visible_batch(principal, task.matter_id)),
            )
            .options(
                selectinload(MatterAnalysisTaskRun.current_workflow_run),
                selectinload(MatterAnalysisTaskRun.classification_scoring_run),
            )
        )
    if payload.run_id is not None:
        rows = db.execute(statement.where(model.id == payload.run_id)).all()
        if not rows:
            raise HTTPException(status_code=404, detail="Analysis Task run not found")
    else:
        rows = db.execute(
            statement.order_by(model.created_at.desc(), model.id.desc()).offset(payload.offset).limit(payload.limit + 1)
        ).all()

    runs = [
        _read_question_answering_status(run, detail, task.matter_id)
        if isinstance(run, ReviewBatchRun)
        else _read_task_status(run, detail)
        for run, detail in rows[: payload.limit]
    ]
    return AnalysisTaskRuns(
        matter_id=task.matter_id,
        task_id=task.id,
        task_type=task.task_type,
        runs=runs,
        next_offset=payload.offset + payload.limit if len(rows) > payload.limit else None,
    )


def read_question_answering_result(
    principal: Principal, payload: AnalysisDocumentResultRequest
) -> AnalysisDocumentResult:
    db = principal.db
    task = require_analysis_task_for_view(db, principal, payload.matter_id, payload.task_id)
    require(db, principal, "document.view", ResourceRef.matter(task.matter_id))
    if task.task_type != "QUESTION_ANSWERING":
        raise HTTPException(status_code=422, detail="This tool reads question-answering document results")
    visible_run = db.execute(
        _visible_question_answering_runs(principal, task).where(ReviewBatchRun.id == payload.run_id)
    ).first()
    if visible_run is None:
        raise HTTPException(status_code=404, detail="Analysis Task run not found")
    result = db.scalar(
        review_decision_result_query(payload.run_id, payload.document_id)
        .join(MatterDocument, MatterDocument.id == ReviewDecisionResult.matter_document_id)
        .join(
            MatterAnalysisTaskVersion,
            MatterAnalysisTaskVersion.id == ReviewDecisionResult.matter_analysis_task_version_id,
        )
        .where(
            MatterDocument.matter_id == task.matter_id,
            MatterAnalysisTaskVersion.matter_analysis_task_id == task.id,
        )
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Decision Result not found")
    return AnalysisDocumentResult.model_validate(result)
