from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.authorization import ResourceRef, require
from app.dependencies import Principal
from app.models import MatterAnalysisTask, MatterAnalysisTaskRun, ReviewBatchRun
from app.review_batch_access import get_scoped_review_batch, require_batch_assignment
from app.routers.analysis_tasks import (
    require_analysis_task_viewer,
    start_analysis_task_run,
    start_fact_development_run,
    start_whole_matter_question_answering_run,
)
from app.routers.review_batches import launch_review_batch_analysis_run
from app.schemas import (
    FactDevelopmentRunCreate,
    MatterAnalysisTaskRunCreate,
    MatterAnalysisTaskType,
    QuestionAnsweringWholeMatterRunCreate,
    ReviewBatchAnalysisRunCreate,
)


class AnalysisTaskLaunchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    task_id: UUID
    idempotency_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] = Field(
        description="Choose a unique key for this launch and reuse it when retrying the same request.",
    )
    batch_id: UUID | None = Field(default=None, description="Omit to run over the whole matter.")
    task_version_id: UUID | None = Field(
        default=None, description="Omit to use the batch's pinned version or the task's published version."
    )
    embedding_job_id: UUID | None = Field(
        default=None, description="Required for classification. Use a compatible completed embedding job."
    )


class AnalysisTaskLaunchReceipt(BaseModel):
    run_id: UUID
    status: str
    matter_id: UUID
    task_id: UUID
    task_type: MatterAnalysisTaskType
    task_version_id: UUID
    scope_type: Literal["MATTER", "REVIEW_BATCH"]
    scope_id: UUID


def start_existing_analysis_task(principal: Principal, request: AnalysisTaskLaunchRequest) -> AnalysisTaskLaunchReceipt:
    db = principal.db
    require_analysis_task_viewer(db, principal, request.matter_id)
    # All MCP launch paths use the same lock until Core commits the run and its enqueue.
    task = db.scalar(
        select(MatterAnalysisTask)
        .where(MatterAnalysisTask.matter_id == request.matter_id, MatterAnalysisTask.id == request.task_id)
        .with_for_update()
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Matter Analysis Task not found")
    resource = ResourceRef.matter(request.matter_id)
    if task.task_type == "QUESTION_ANSWERING" and request.batch_id is not None:
        require(db, principal, "batch.run_analysis", resource)
    else:
        require(db, principal, "analysis_task.run", resource)
    if request.batch_id is not None:
        require(db, principal, "batch.view", resource)
        batch = get_scoped_review_batch(db, request.matter_id, request.batch_id)
        require_batch_assignment(db, principal, batch)
    if task.task_type == "CLASSIFICATION" and request.embedding_job_id is None:
        raise HTTPException(status_code=422, detail="Classification requires embedding_job_id")
    if task.task_type != "CLASSIFICATION" and request.embedding_job_id is not None:
        raise HTTPException(status_code=422, detail="embedding_job_id applies only to classification")

    key_digest = sha256(f"{principal.user.id}:{task.id}:{request.idempotency_key}".encode()).hexdigest()
    key = f"mcp-analysis:{key_digest}"
    scope_type = "MATTER" if request.batch_id is None else "REVIEW_BATCH"
    scope_id = request.batch_id or request.matter_id
    run: ReviewBatchRun | MatterAnalysisTaskRun | None
    if task.task_type == "QUESTION_ANSWERING":
        run = db.scalar(
            select(ReviewBatchRun).where(
                ReviewBatchRun.run_type == "WORKFLOW",
                ReviewBatchRun.idempotency_key == key,
                ReviewBatchRun.configuration_snapshot["task_id"].as_string() == str(task.id),
            )
        )
    else:
        run = db.scalar(
            select(MatterAnalysisTaskRun).where(
                MatterAnalysisTaskRun.matter_analysis_task_id == task.id,
                MatterAnalysisTaskRun.idempotency_key == key,
            )
        )
    if run is None:
        if task.status != "ACTIVE":
            raise HTTPException(status_code=409, detail="An active Analysis Task is required")
        route_args = {"matter_id": request.matter_id, "principal": principal, "db": db}
        version_id = request.task_version_id
        if task.task_type == "QUESTION_ANSWERING" and request.batch_id is not None:
            run = launch_review_batch_analysis_run(
                **route_args,
                batch_id=request.batch_id,
                payload=ReviewBatchAnalysisRunCreate(
                    matter_analysis_task_id=task.id, matter_analysis_task_version_id=version_id
                ),
                idempotency_key=key,
            )
        elif task.task_type == "QUESTION_ANSWERING":
            run = start_whole_matter_question_answering_run(
                **route_args,
                task_id=task.id,
                payload=QuestionAnsweringWholeMatterRunCreate(
                    idempotency_key=key, matter_analysis_task_version_id=version_id
                ),
            )
        elif task.task_type == "CLASSIFICATION":
            run = start_analysis_task_run(
                **route_args,
                task_id=task.id,
                payload=MatterAnalysisTaskRunCreate(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    embedding_job_id=request.embedding_job_id,
                    idempotency_key=key,
                    matter_analysis_task_version_id=version_id,
                ),
            )
        else:
            run = start_fact_development_run(
                **route_args,
                task_id=task.id,
                payload=FactDevelopmentRunCreate(
                    scope_type=scope_type,
                    review_batch_id=request.batch_id,
                    idempotency_key=key,
                    matter_analysis_task_version_id=version_id,
                ),
            )
    if isinstance(run, ReviewBatchRun):
        actor_id = run.initiated_by_user_id
        pinned_version_id = UUID(run.configuration_snapshot["task_version_id"])
        embedding_job_id = None
    else:
        actor_id = run.created_by_user_id
        pinned_version_id = run.matter_analysis_task_version_id
        embedding_job_id = run.embedding_job_id
    if (
        actor_id != principal.user.id
        or run.scope_type != scope_type
        or run.scope_id != scope_id
        or (request.task_version_id is not None and pinned_version_id != request.task_version_id)
        or embedding_job_id != request.embedding_job_id
    ):
        raise HTTPException(status_code=409, detail="Idempotency key belongs to a different Analysis Task launch")
    return AnalysisTaskLaunchReceipt(
        run_id=run.id,
        status=run.status,
        matter_id=request.matter_id,
        task_id=task.id,
        task_type=task.task_type,
        task_version_id=pinned_version_id,
        scope_type=scope_type,
        scope_id=scope_id,
    )
