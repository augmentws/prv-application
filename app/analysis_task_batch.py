from __future__ import annotations

import json
import uuid

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.analysis_input_manifests import (
    AnalysisInputContract,
    AnalysisInputDocument,
    AnalysisInputManifestError,
    AnalysisInputManifestReader,
    prepare_analysis_input_manifest,
    publish_analysis_input_manifest,
)
from app.analysis_tasks import MatterAnalysisTaskConflict, decision_provider_engine_key
from app.artifact_gateway import get_collection_item_analysis_input_snapshots
from app.config import get_settings
from app.execution_accounting import refresh_workflow_execution_usage
from app.job_executions import (
    ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
    JobExecutionConflict,
    JobScope,
    cancel_job_execution,
    create_job_execution,
    current_job_execution,
    transition_job_execution,
)
from app.models import (
    AnalysisInputManifest,
    AnalysisTaskBatchSet,
    AnalysisTaskExecutionProfile,
    Matter,
    MatterAnalysisTask,
    MatterAnalysisTaskVersion,
    MatterDocument,
    MetadataDefinition,
    ReviewBatch,
    ReviewBatchDocument,
    ReviewBatchRun,
    ReviewBatchRunDocument,
    ReviewDecisionResult,
    ReviewProgramRun,
    WorkflowRun,
    WorkflowStepRun,
    utcnow,
)
from app.workflow_specs import (
    MATTER_ANALYSIS_TASK_BATCH_SPEC,
    MATTER_ANALYSIS_TASK_PLAYGROUND_SPEC,
    binding_snapshot,
    resolve_workflow_skill_bindings,
    validate_skill_version_for_role,
)
from app.workflows.dispatcher import enqueue_analysis_task_batch

QUESTION_ANSWERING_INPUT_OWNER_TYPE = "REVIEW_BATCH_RUN"
QUESTION_ANSWERING_INPUT_CONTRACT_KEY = "question-answering.population"
QUESTION_ANSWERING_INPUT_CONTRACT_VERSION = 1
QUESTION_ANSWERING_INPUT_RESOLVER_VERSION = "question-answering-population-resolver-v1"
REUSE_CURRENT_PROFILE_RESULTS_MODE = "REUSE_CURRENT_PROFILE_RESULTS"


def _allows_review_program_coverage_ad_hoc(
    *,
    review_program_run: ReviewProgramRun | None,
    batch: ReviewBatch,
    task_version: MatterAnalysisTaskVersion,
    notification_parent_type: str | None,
    notification_parent_id: uuid.UUID | None,
    execution_policy: dict,
) -> bool:
    """Allow corrected overlapping program scopes for task versions published by older templates."""

    selection = batch.selection_definition or {}
    qa_task_setup = (
        (review_program_run.progress_summary or {}).get("qa_task_setup")
        if review_program_run is not None
        else None
    )
    common = bool(
        notification_parent_type == "REVIEW_PROGRAM_RUN"
        and notification_parent_id is not None
        and review_program_run is not None
        and review_program_run.id == notification_parent_id
        and selection.get("review_program_run_id") == str(review_program_run.id)
        and (
            selection.get("review_program_id") or selection.get("program_id")
        )
        == str(review_program_run.program_id)
        and selection.get("batching_policy") == "AD_HOC_BATCH"
        and selection.get("task_version_id") == str(task_version.id)
        and isinstance(qa_task_setup, dict)
        and qa_task_setup.get("task_version_id") == str(task_version.id)
    )
    if not common:
        return False
    if selection.get("purpose") == "CLASSIFIER_POSITIVE_QA_COVERAGE":
        return bool(
            execution_policy.get("mode") == REUSE_CURRENT_PROFILE_RESULTS_MODE
            and selection.get("input_manifest_id")
            == execution_policy.get("input_manifest_id")
        )
    return bool(
        selection.get("purpose") == "NEGATIVE_POPULATION_QC"
        and not execution_policy
        and selection.get("input_manifest_id")
    )


def _profile_reused_document_ids(
    manifest: AnalysisInputManifest,
    *,
    actor_user_id: uuid.UUID,
    execution_profile_key: str,
    candidate_document_ids: set[uuid.UUID],
) -> set[uuid.UUID]:
    """Return frozen population documents that already had this profile's current result."""

    if (
        manifest.input_contract.get("key") != "review-program.classifier-positive-coverage"
        or manifest.input_contract.get("version") != 1
    ):
        raise MatterAnalysisTaskConflict(
            "Current-profile result reuse requires a classifier-positive coverage manifest"
        )
    try:
        rows = AnalysisInputManifestReader(
            manifest,
            actor_user_id=actor_user_id,
        ).rows(0, manifest.item_count)
    except AnalysisInputManifestError as exc:
        raise MatterAnalysisTaskConflict(
            "Classifier-positive coverage manifest is unavailable for result reuse"
        ) from exc

    reused: set[uuid.UUID] = set()
    for row in rows:
        try:
            document_id = uuid.UUID(str(row["matter_document_id"]))
            missing_profile_keys = json.loads(str(row["missing_profile_keys"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise MatterAnalysisTaskConflict(
                "Classifier-positive coverage manifest has invalid profile reuse metadata"
            ) from exc
        if not isinstance(missing_profile_keys, list) or not all(
            isinstance(value, str) for value in missing_profile_keys
        ):
            raise MatterAnalysisTaskConflict(
                "Classifier-positive coverage manifest has invalid profile reuse metadata"
            )
        if document_id in candidate_document_ids and execution_profile_key not in missing_profile_keys:
            reused.add(document_id)
    return reused


def queue_analysis_task_batch(
    db: Session,
    *,
    matter: Matter,
    batch: ReviewBatch,
    task: MatterAnalysisTask,
    task_version: MatterAnalysisTaskVersion,
    initiated_by_user_id: uuid.UUID,
    execution_profile: AnalysisTaskExecutionProfile | None = None,
    idempotency_key: str | None = None,
    dispatch: bool = True,
    notification_parent_type: str | None = None,
    notification_parent_id: uuid.UUID | None = None,
    document_execution_policy: dict | None = None,
) -> tuple[WorkflowRun, ReviewBatchRun]:
    if (notification_parent_type is None) != (notification_parent_id is None):
        raise MatterAnalysisTaskConflict(
            "Analysis task notification parent type and id must be supplied together"
        )
    if batch.matter_id != matter.id or batch.status != "READY":
        raise MatterAnalysisTaskConflict("A ready review batch is required")
    if task.matter_id != matter.id or task_version.matter_analysis_task_id != task.id:
        raise MatterAnalysisTaskConflict("Analysis task version does not belong to this matter")
    execution_policy = dict(document_execution_policy or {})
    review_program_run = (
        db.get(ReviewProgramRun, notification_parent_id)
        if notification_parent_type == "REVIEW_PROGRAM_RUN" and notification_parent_id is not None
        else None
    )
    batch_set = None
    if batch.analysis_task_batch_set_id is not None:
        batch_set = db.get(AnalysisTaskBatchSet, batch.analysis_task_batch_set_id)
        if (
            batch_set is None
            or batch_set.matter_analysis_task_id != task.id
            or batch_set.matter_analysis_task_version_id != task_version.id
        ):
            raise MatterAnalysisTaskConflict("Managed batch must run with its Batch Set's pinned task version")
    elif (
        "AD_HOC_BATCH"
        not in (task_version.scope_policy or {}).get("allowed_modes", ["AD_HOC_BATCH"])
        and not _allows_review_program_coverage_ad_hoc(
            review_program_run=review_program_run,
            batch=batch,
            task_version=task_version,
            notification_parent_type=notification_parent_type,
            notification_parent_id=notification_parent_id,
            execution_policy=execution_policy,
        )
    ):
        raise MatterAnalysisTaskConflict("This task version does not allow ad hoc batch execution")
    allowed_version_statuses = {"PUBLISHED", "RETIRED"} if batch_set is not None else {"PUBLISHED"}
    if task_version.status not in allowed_version_statuses or task_version.compilation_status != "READY":
        raise MatterAnalysisTaskConflict("Batch evaluation requires a ready, published task version")
    if (
        execution_profile is not None
        and execution_profile.matter_analysis_task_version_id != task_version.id
    ):
        raise MatterAnalysisTaskConflict("Execution profile does not belong to this task version")
    decision_provider = (
        execution_profile.decision_provider if execution_profile is not None else task_version.decision_provider
    )
    if decision_provider == "OPENAI_DECISIONS" and not get_settings().openai_api_key:
        raise MatterAnalysisTaskConflict(
            "OpenAI Decisions is not configured. Set OPENAI_API_KEY before starting this analysis run."
        )

    documents = list(
        db.scalars(
            select(ReviewBatchDocument)
            .where(ReviewBatchDocument.review_batch_id == batch.id)
            .order_by(ReviewBatchDocument.sequence_number)
        )
    )
    if not documents:
        raise MatterAnalysisTaskConflict("The review batch has no documents")
    active_runs = db.scalars(
        select(ReviewBatchRun).where(
            ReviewBatchRun.review_batch_id == batch.id,
            ReviewBatchRun.run_type == "WORKFLOW",
            ReviewBatchRun.status.in_(("QUEUED", "RUNNING")),
        )
    )
    profile_id = str(execution_profile.id) if execution_profile is not None else None
    if any(
        run.configuration_snapshot.get("task_version_id") == str(task_version.id)
        and run.configuration_snapshot.get("execution_profile_id") == profile_id
        for run in active_runs
    ):
        raise MatterAnalysisTaskConflict("This task version is already running against the batch")

    resolved, binding_workflow_key = resolve_decision_binding(db, matter.client.tenant_id)
    bindings = binding_snapshot(resolved)
    role_binding = bindings["decision_evaluation"]
    role_binding["binding_workflow_key"] = binding_workflow_key
    engine_key = decision_provider_engine_key(decision_provider)
    model_key = (
        execution_profile.resolved_model
        if execution_profile is not None
        else task_version.decision_model or str(role_binding["model_key"])
    )
    profile_snapshot = (
        {
            "id": str(execution_profile.id),
            "key": execution_profile.key,
            "content_hash": execution_profile.content_hash,
            "model_key": execution_profile.model_key,
            "resolved_model": execution_profile.resolved_model,
            "model_policy": execution_profile.model_policy,
            "required_capabilities": execution_profile.required_capabilities,
            "skill_definition_version_id": str(execution_profile.skill_definition_version_id),
            "provider_adapter_version": execution_profile.provider_adapter_version,
        }
        if execution_profile is not None
        else None
    )
    reuse_document_ids: set[uuid.UUID] = set()
    if execution_policy:
        if execution_policy.get("mode") != REUSE_CURRENT_PROFILE_RESULTS_MODE:
            raise MatterAnalysisTaskConflict("Unsupported analysis task document execution policy")
        raw_manifest_id = execution_policy.get("input_manifest_id")
        if raw_manifest_id is None and batch_set is not None:
            raw_manifest_id = batch_set.input_manifest_id
        try:
            reuse_manifest_id = uuid.UUID(str(raw_manifest_id))
        except (TypeError, ValueError) as exc:
            raise MatterAnalysisTaskConflict(
                "Current-profile result reuse requires a pinned coverage manifest"
            ) from exc
        if execution_profile is None:
            raise MatterAnalysisTaskConflict(
                "Current-profile result reuse requires a pinned execution profile"
            )
        manifest = db.get(AnalysisInputManifest, reuse_manifest_id)
        if manifest is None:
            raise MatterAnalysisTaskConflict("Coverage input manifest is unavailable for result reuse")
        reuse_document_ids = _profile_reused_document_ids(
            manifest,
            actor_user_id=initiated_by_user_id,
            execution_profile_key=execution_profile.key,
            candidate_document_ids={document.matter_document_id for document in documents},
        )
    destination_ids = [uuid.UUID(value) for value in (task_version.destination_metadata_definition_ids or [])]
    destination_definitions = {
        definition.id: definition
        for definition in db.scalars(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == matter.id,
                MetadataDefinition.id.in_(destination_ids),
            )
        )
    }
    destination_fields = [
        {
            "id": str(definition.id),
            "key": definition.key,
            "display_name": definition.display_name,
        }
        for destination_id in destination_ids
        if (definition := destination_definitions.get(destination_id)) is not None
    ]
    workflow_id = f"analysis-task:{task.id}:version:{task_version.version}:batch:{batch.id}:{uuid.uuid4()}"
    review_run_id = uuid.uuid4()
    workflow = WorkflowRun(
        tenant_id=matter.client.tenant_id,
        client_id=matter.client_id,
        matter_id=matter.id,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run_id,
        attempt_number=1,
        workflow_key=MATTER_ANALYSIS_TASK_BATCH_SPEC.key,
        code_version=MATTER_ANALYSIS_TASK_BATCH_SPEC.code_version,
        dbos_workflow_id=workflow_id,
        status="QUEUED",
        current_stage="QUEUED",
        progress_completed=0,
        progress_total=len(documents),
        progress_unit="documents",
        input_snapshot={
            "task_id": str(task.id),
            "task_name": task.name,
            "task_version_id": str(task_version.id),
            "task_version": task_version.version,
            "definition_content_hash": task_version.definition_content_hash,
            "specification_content_hash": task_version.specification_content_hash,
            "review_batch_id": str(batch.id),
            "scope_type": "REVIEW_BATCH",
            "scope_id": str(batch.id),
            "analysis_task_batch_set_id": str(batch_set.id) if batch_set else None,
            "batch_set_ordinal": batch.batch_set_ordinal,
            "document_count": len(documents),
            "execution_profile_id": profile_id,
            "execution_profile_content_hash": (
                execution_profile.content_hash if execution_profile is not None else None
            ),
        },
        binding_snapshot=bindings,
        configuration_snapshot={
            "engine_key": engine_key,
            "model_key": model_key,
            "decision_provider": decision_provider,
            "execution_profile": profile_snapshot,
            "result_policy": "ISOLATED",
            "document_execution_policy": execution_policy or None,
            "reused_document_count": len(reuse_document_ids),
        },
        progress={"stage": "QUEUED", "total": len(documents), "completed": 0, "failed": 0},
        initiated_by_user_id=initiated_by_user_id,
        notification_policy="PARENT_MANAGED" if notification_parent_id is not None else "DEFAULT",
        notification_parent_type=notification_parent_type,
        notification_parent_id=notification_parent_id,
    )
    db.add(workflow)
    db.flush()
    db.add(
        WorkflowStepRun(
            workflow_run_id=workflow.id,
            role_key="decision_evaluation",
            ordinal=1,
            fan_out_group="documents",
            status="QUEUED",
            total_count=len(documents),
        )
    )
    review_run = ReviewBatchRun(
        id=review_run_id,
        review_batch_id=batch.id,
        analysis_task_batch_set_id=batch_set.id if batch_set else None,
        batch_set_ordinal=batch.batch_set_ordinal if batch_set else None,
        run_type="WORKFLOW",
        purpose="REVIEW",
        status="QUEUED",
        result_policy="ISOLATED",
        workflow_run_record_id=workflow.id,
        current_workflow_run_id=workflow.id,
        idempotency_key=idempotency_key,
        configuration_snapshot={
            "mode": "BATCH",
            "scope_type": "REVIEW_BATCH",
            "scope_id": str(batch.id),
            "task_id": str(task.id),
            "task_name": task.name,
            "task_version_id": str(task_version.id),
            "task_version": task_version.version,
            "analysis_task_batch_set_id": str(batch_set.id) if batch_set else None,
            "batch_set_ordinal": batch.batch_set_ordinal,
            "engine_key": engine_key,
            "model_key": model_key,
            "decision_provider": decision_provider,
            "execution_profile_id": profile_id,
            "execution_profile": profile_snapshot,
            "destination_fields": destination_fields,
            "document_execution_policy": execution_policy or None,
            "reused_document_count": len(reuse_document_ids),
        },
        initiated_by_user_id=initiated_by_user_id,
        dbos_workflow_id=workflow_id,
    )
    db.add(review_run)
    db.flush()
    db.add_all(
        [
            ReviewBatchRunDocument(
                review_batch_run_id=review_run.id,
                matter_document_id=document.matter_document_id,
                status=(
                    "SKIPPED"
                    if document.matter_document_id in reuse_document_ids
                    else "QUEUED"
                ),
                last_workflow_run_id=workflow.id,
                failure_code=(
                    "CURRENT_PROFILE_RESULT_REUSED"
                    if document.matter_document_id in reuse_document_ids
                    else None
                ),
                failure_message=(
                    "A matching current result already exists for this pinned execution profile."
                    if document.matter_document_id in reuse_document_ids
                    else None
                ),
                completed_at=(
                    utcnow() if document.matter_document_id in reuse_document_ids else None
                ),
            )
            for document in documents
        ]
    )
    db.flush()
    if dispatch:
        enqueue_analysis_task_batch(db, workflow_id, str(workflow.id))
    return workflow, review_run


def queue_analysis_task_matter(
    db: Session,
    *,
    matter: Matter,
    task: MatterAnalysisTask,
    task_version: MatterAnalysisTaskVersion,
    initiated_by_user_id: uuid.UUID,
    idempotency_key: str,
) -> tuple[WorkflowRun, ReviewBatchRun, bool]:
    """Freeze and queue a native whole-matter question-answering run without a synthetic Review Batch."""

    if task.task_type != "QUESTION_ANSWERING" or task.matter_id != matter.id:
        raise MatterAnalysisTaskConflict("An active question-answering task in this matter is required")
    if task_version.matter_analysis_task_id != task.id:
        raise MatterAnalysisTaskConflict("Analysis task version does not belong to this matter")
    if task_version.status != "PUBLISHED" or task_version.compilation_status != "READY":
        raise MatterAnalysisTaskConflict("Whole-matter evaluation requires a ready, published task version")
    if "WHOLE_MATTER" not in (task_version.scope_policy or {}).get("allowed_modes", []):
        raise MatterAnalysisTaskConflict("This task version does not allow WHOLE_MATTER execution")
    if task_version.decision_provider == "OPENAI_DECISIONS" and not get_settings().openai_api_key:
        raise MatterAnalysisTaskConflict(
            "OpenAI Decisions is not configured. Set OPENAI_API_KEY before starting this analysis run."
        )
    existing = next(
        (
            run
            for run in db.scalars(
                select(ReviewBatchRun).where(
                    ReviewBatchRun.review_batch_id.is_(None),
                    ReviewBatchRun.run_type == "WORKFLOW",
                    ReviewBatchRun.idempotency_key == idempotency_key,
                )
            )
            if run.configuration_snapshot.get("task_id") == str(task.id)
        ),
        None,
    )
    if existing is not None:
        workflow = db.get(WorkflowRun, existing.current_workflow_run_id)
        if workflow is None:
            raise MatterAnalysisTaskConflict("Whole-matter run execution is unavailable")
        return workflow, existing, False

    snapshot_at = utcnow()
    documents = list(
        db.scalars(
            select(MatterDocument)
            .where(MatterDocument.matter_id == matter.id, MatterDocument.created_at <= snapshot_at)
            .order_by(MatterDocument.created_at, MatterDocument.id)
        )
    )
    if not documents:
        raise MatterAnalysisTaskConflict("The matter has no documents")
    try:
        snapshots = get_collection_item_analysis_input_snapshots(
            item_ids=[document.collection_item_id for document in documents],
            actor_user_id=initiated_by_user_id,
            tenant_id=matter.client.tenant_id,
            client_id=matter.client_id,
        )
    except (httpx.HTTPError, PermissionError, ValueError) as exc:
        raise MatterAnalysisTaskConflict(f"Document inputs are unavailable: {exc}") from exc
    rows: list[AnalysisInputDocument] = []
    for ordinal, document in enumerate(documents, start=1):
        snapshot = snapshots.get(document.collection_item_id)
        source = snapshot.text_source if snapshot is not None else None
        common = {
            "matter_document_id": document.id,
            "collection_item_id": document.collection_item_id,
            "source_collection_id": document.source_collection_id,
            "scope_ordinal": ordinal,
        }
        if snapshot is None:
            rows.append(
                AnalysisInputDocument(**common, input_status="MISSING", failure_code="question.item_unavailable")
            )
        elif source is None:
            rows.append(
                AnalysisInputDocument(**common, input_status="MISSING", failure_code="question.no_text_source")
            )
        else:
            rows.append(
                AnalysisInputDocument(
                    **common,
                    source_artifact_id=source.artifact_id,
                    source_content_hash=source.content_hash,
                    resolved_inputs={
                        "text_source": {
                            "role": source.role,
                            "media_type": source.media_type,
                            "original_filename": source.original_filename,
                            "byte_length": source.byte_length,
                            "record_type": snapshot.record_type,
                        }
                    },
                )
            )
    contract = AnalysisInputContract(
        key=QUESTION_ANSWERING_INPUT_CONTRACT_KEY,
        version=QUESTION_ANSWERING_INPUT_CONTRACT_VERSION,
        resolver_version=QUESTION_ANSWERING_INPUT_RESOLVER_VERSION,
        required_input_paths=[
            "text_source.role",
            "text_source.media_type",
            "text_source.original_filename",
            "text_source.byte_length",
            "text_source.record_type",
        ],
        source_artifact_required=True,
        options={
            "task_version_id": str(task_version.id),
            "population_snapshot_at": snapshot_at.isoformat(),
        },
    )
    run_id = uuid.uuid4()
    try:
        prepared = prepare_analysis_input_manifest(rows, contract=contract, scope_type="MATTER", scope_id=matter.id)
        manifest, _ = publish_analysis_input_manifest(
            db,
            prepared=prepared,
            tenant_id=matter.client.tenant_id,
            client_id=matter.client_id,
            matter_id=matter.id,
            owner_type=QUESTION_ANSWERING_INPUT_OWNER_TYPE,
            owner_id=run_id,
            producer_kind="CORE",
            producer_run_id=run_id,
            actor_user_id=initiated_by_user_id,
        )
    except AnalysisInputManifestError as exc:
        raise MatterAnalysisTaskConflict(str(exc)) from exc

    resolved, binding_workflow_key = resolve_decision_binding(db, matter.client.tenant_id)
    bindings = binding_snapshot(resolved)
    role_binding = bindings["decision_evaluation"]
    role_binding["binding_workflow_key"] = binding_workflow_key
    engine_key = decision_provider_engine_key(task_version.decision_provider)
    model_key = task_version.decision_model or str(role_binding["model_key"])
    destination_ids = [uuid.UUID(value) for value in (task_version.destination_metadata_definition_ids or [])]
    destination_definitions = {
        definition.id: definition
        for definition in db.scalars(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == matter.id,
                MetadataDefinition.id.in_(destination_ids),
            )
        )
    }
    destination_fields = [
        {"id": str(definition.id), "key": definition.key, "display_name": definition.display_name}
        for destination_id in destination_ids
        if (definition := destination_definitions.get(destination_id)) is not None
    ]
    workflow_id = f"analysis-task:{task.id}:version:{task_version.version}:matter:{matter.id}:{run_id}"
    workflow = WorkflowRun(
        tenant_id=matter.client.tenant_id,
        client_id=matter.client_id,
        matter_id=matter.id,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=run_id,
        attempt_number=1,
        workflow_key=MATTER_ANALYSIS_TASK_BATCH_SPEC.key,
        code_version=MATTER_ANALYSIS_TASK_BATCH_SPEC.code_version,
        dbos_workflow_id=workflow_id,
        status="QUEUED",
        current_stage="QUEUED",
        progress_completed=0,
        progress_total=len(documents),
        progress_unit="documents",
        input_snapshot={
            "task_id": str(task.id),
            "task_name": task.name,
            "task_version_id": str(task_version.id),
            "task_version": task_version.version,
            "definition_content_hash": task_version.definition_content_hash,
            "specification_content_hash": task_version.specification_content_hash,
            "scope_type": "MATTER",
            "scope_id": str(matter.id),
            "analysis_input_manifest_id": str(manifest.id),
            "population_snapshot_at": snapshot_at.isoformat(),
            "document_count": len(documents),
        },
        binding_snapshot=bindings,
        configuration_snapshot={
            "engine_key": engine_key,
            "model_key": model_key,
            "decision_provider": task_version.decision_provider,
            "result_policy": "ISOLATED",
        },
        progress={"stage": "QUEUED", "total": len(documents), "completed": 0, "failed": 0},
        initiated_by_user_id=initiated_by_user_id,
    )
    db.add(workflow)
    db.flush()
    db.add(
        WorkflowStepRun(
            workflow_run_id=workflow.id,
            role_key="decision_evaluation",
            ordinal=1,
            fan_out_group="documents",
            status="QUEUED",
            total_count=len(documents),
        )
    )
    review_run = ReviewBatchRun(
        id=run_id,
        review_batch_id=None,
        run_type="WORKFLOW",
        purpose="REVIEW",
        status="QUEUED",
        result_policy="ISOLATED",
        workflow_run_record_id=workflow.id,
        current_workflow_run_id=workflow.id,
        analysis_input_manifest_id=manifest.id,
        idempotency_key=idempotency_key,
        configuration_snapshot={
            "mode": "WHOLE_MATTER",
            "scope_type": "MATTER",
            "scope_id": str(matter.id),
            "task_id": str(task.id),
            "task_name": task.name,
            "task_version_id": str(task_version.id),
            "task_version": task_version.version,
            "analysis_input_manifest_id": str(manifest.id),
            "population_snapshot_at": snapshot_at.isoformat(),
            "engine_key": engine_key,
            "model_key": model_key,
            "decision_provider": task_version.decision_provider,
            "destination_fields": destination_fields,
        },
        initiated_by_user_id=initiated_by_user_id,
        dbos_workflow_id=workflow_id,
    )
    db.add(review_run)
    db.flush()
    db.add_all(
        ReviewBatchRunDocument(
            review_batch_run_id=review_run.id,
            matter_document_id=document.id,
            status="QUEUED",
            input_manifest_ordinal=ordinal,
            last_workflow_run_id=workflow.id,
        )
        for ordinal, document in enumerate(documents, start=1)
    )
    db.flush()
    enqueue_analysis_task_batch(db, workflow_id, str(workflow.id))
    return workflow, review_run, True


def resolve_decision_binding(db: Session, tenant_id: uuid.UUID):
    try:
        return (
            resolve_workflow_skill_bindings(
                db,
                workflow_key=MATTER_ANALYSIS_TASK_BATCH_SPEC.key,
                tenant_id=tenant_id,
            ),
            MATTER_ANALYSIS_TASK_BATCH_SPEC.key,
        )
    except ValueError as batch_error:
        # Existing installations predate the batch workflow binding. Its decision role has the
        # same contract as the playground role, so reuse that configured Jev binding after
        # validating it against the batch specification. A later bootstrap will add the
        # dedicated binding without changing already frozen run provenance.
        try:
            fallback = resolve_workflow_skill_bindings(
                db,
                workflow_key=MATTER_ANALYSIS_TASK_PLAYGROUND_SPEC.key,
                tenant_id=tenant_id,
            )
            binding, definition, version = fallback["decision_evaluation"]
            validate_skill_version_for_role(
                definition,
                version,
                workflow_key=MATTER_ANALYSIS_TASK_BATCH_SPEC.key,
                role_key="decision_evaluation",
            )
        except ValueError as fallback_error:
            raise MatterAnalysisTaskConflict(
                f"Decision evaluation managed skill is not configured: {batch_error}"
            ) from fallback_error
        return {"decision_evaluation": (binding, definition, version)}, MATTER_ANALYSIS_TASK_PLAYGROUND_SPEC.key


def prepare_analysis_task_batch(db: Session, workflow_run_id: uuid.UUID) -> list[uuid.UUID]:
    _, review_run, step = _records(db, workflow_run_id)
    ordering = (
        ReviewBatchRunDocument.input_manifest_ordinal
        if review_run.analysis_input_manifest_id is not None
        else ReviewBatchRunDocument.matter_document_id
    )
    document_ids = list(
        db.scalars(
            select(ReviewBatchRunDocument.matter_document_id)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
                ReviewBatchRunDocument.status == "QUEUED",
            )
            .order_by(ordering)
        )
    )
    skipped = int(
        db.scalar(
            select(func.count())
            .select_from(ReviewBatchRunDocument)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
                ReviewBatchRunDocument.status == "SKIPPED",
            )
        )
        or 0
    )
    if not document_ids and not skipped:
        raise MatterAnalysisTaskConflict("Analysis task batch run has no documents")
    initial_progress = {
        "stage": "EVALUATING",
        "total": step.total_count,
        "completed": 0,
        "failed": 0,
    }
    if skipped:
        initial_progress["skipped"] = skipped
    transition_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        status="RUNNING",
        current_stage="EVALUATING",
        progress_completed=skipped,
        progress_total=step.total_count,
        progress=initial_progress,
    )
    now = utcnow()
    step.status = "RUNNING"
    step.started_at = step.started_at or now
    db.commit()
    return document_ids


def refresh_analysis_task_batch_progress(db: Session, workflow_run_id: uuid.UUID) -> dict[str, int]:
    workflow, review_run, step = _records(db, workflow_run_id)
    # A durable step may be recovered after its application transaction commits but before DBOS
    # records the step result. The immutable Decision Result is authoritative: never allow a late
    # failure callback from a duplicate/recovered attempt to leave that document marked failed.
    db.execute(
        update(ReviewBatchRunDocument)
        .where(
            ReviewBatchRunDocument.review_batch_run_id == review_run.id,
            ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
            ReviewBatchRunDocument.status != "COMPLETED",
            ReviewBatchRunDocument.matter_document_id.in_(
                select(ReviewDecisionResult.matter_document_id).where(
                    ReviewDecisionResult.review_batch_run_id == review_run.id
                )
            ),
        )
        .values(
            status="COMPLETED",
            failure_code=None,
            failure_message=None,
            failure_retriable=False,
            completed_at=utcnow(),
        )
    )
    db.flush()
    counts = dict(
        db.execute(
            select(ReviewBatchRunDocument.status, func.count())
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
            )
            .group_by(ReviewBatchRunDocument.status)
        ).all()
    )
    completed = int(counts.get("COMPLETED", 0))
    failed = int(counts.get("FAILED", 0))
    skipped = int(counts.get("SKIPPED", 0))
    processed = completed + failed + skipped
    review_run.processed_document_count = int(
        db.scalar(
            select(func.count())
            .select_from(ReviewBatchRunDocument)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.status.in_(("COMPLETED", "SKIPPED", "FAILED")),
            )
        )
        or 0
    )
    step.completed_count = completed + skipped
    step.failed_count = failed
    workflow.progress = {
        "stage": "EVALUATING",
        "total": step.total_count,
        "completed": completed,
        "failed": failed,
        "skipped": skipped,
    }
    transition_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        current_stage="EVALUATING",
        progress_completed=processed,
        progress=workflow.progress,
    )
    db.commit()
    return {"completed": completed, "failed": failed, "skipped": skipped, "processed": processed}


def fail_analysis_task_batch_document(
    db: Session,
    workflow_run_id: uuid.UUID,
    matter_document_id: uuid.UUID,
    message: str,
    *,
    failure_code: str = "ANALYSIS_DOCUMENT_FAILURE",
    retryable: bool = False,
) -> None:
    _, review_run, _ = _records(db, workflow_run_id)
    db.execute(
        update(ReviewBatchRunDocument)
        .where(
            ReviewBatchRunDocument.review_batch_run_id == review_run.id,
            ReviewBatchRunDocument.matter_document_id == matter_document_id,
            ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
            ReviewBatchRunDocument.status.in_(("QUEUED", "IN_PROGRESS")),
            ~select(ReviewDecisionResult.id)
            .where(
                ReviewDecisionResult.review_batch_run_id == review_run.id,
                ReviewDecisionResult.matter_document_id == matter_document_id,
            )
            .exists(),
        )
        .values(
            status="FAILED",
            failure_code=failure_code[:100],
            failure_message=message[:4000],
            failure_retriable=retryable,
            completed_at=utcnow(),
        )
    )
    # Do not update the shared workflow or step rows here. Document workers run concurrently;
    # aggregate status and errors once after all children have finished.
    db.commit()


def complete_analysis_task_batch(db: Session, workflow_run_id: uuid.UUID) -> None:
    progress = refresh_analysis_task_batch_progress(db, workflow_run_id)
    workflow, review_run, step = _records(db, workflow_run_id)
    now = utcnow()
    remaining_failed = int(
        db.scalar(
            select(func.count())
            .select_from(ReviewBatchRunDocument)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.status == "FAILED",
            )
        )
        or 0
    )
    retryable_failed = int(
        db.scalar(
            select(func.count())
            .select_from(ReviewBatchRunDocument)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run.id,
                ReviewBatchRunDocument.status == "FAILED",
                ReviewBatchRunDocument.failure_retriable.is_(True),
            )
        )
        or 0
    )
    status = "COMPLETED_WITH_ERRORS" if remaining_failed else "COMPLETED"
    final_progress = {
        "stage": status,
        "total": step.total_count,
        **progress,
        "remaining_failed": remaining_failed,
        "retryable_failed": retryable_failed,
    }
    failure_summary = None
    if remaining_failed:
        failure_summary = f"{remaining_failed} documents could not be evaluated"
        if retryable_failed:
            failure_summary += f"; {retryable_failed} can be retried"
    terminal_workflow = transition_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        status=status,
        current_stage=status,
        progress_completed=progress["processed"],
        progress=final_progress,
        failure_code="ANALYSIS_DOCUMENT_FAILURES" if remaining_failed else None,
        failure_summary=failure_summary,
        failure_retriable=retryable_failed > 0,
    )
    step.status = status
    step.completed_at = now
    if progress["failed"]:
        step.error_message = f"{progress['failed']} documents failed during this attempt"
    refresh_workflow_execution_usage(db, workflow.id)
    if terminal_workflow.notification_policy == "PARENT_MANAGED":
        from app.review_programs import project_review_program_classifier_positive_coverage_run_terminal

        project_review_program_classifier_positive_coverage_run_terminal(
            db,
            review_run=review_run,
            workflow=terminal_workflow,
        )
    db.commit()


def retry_analysis_task_batch_documents(
    db: Session,
    review_run: ReviewBatchRun,
    *,
    initiated_by_user_id: uuid.UUID,
    document_ids: list[uuid.UUID] | None = None,
) -> WorkflowRun:
    current = current_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        for_update=True,
    )
    if current is None:
        raise JobExecutionConflict("Analysis task batch execution was not found")
    if current.status != "COMPLETED_WITH_ERRORS":
        raise JobExecutionConflict("Only a completed analysis job with document errors can be retried")

    statement = select(ReviewBatchRunDocument).where(
        ReviewBatchRunDocument.review_batch_run_id == review_run.id,
        ReviewBatchRunDocument.status == "FAILED",
        ReviewBatchRunDocument.failure_retriable.is_(True),
    )
    requested = set(document_ids or [])
    if requested:
        statement = statement.where(ReviewBatchRunDocument.matter_document_id.in_(requested))
    failed_documents = list(db.scalars(statement.with_for_update()))
    selected_ids = {document.matter_document_id for document in failed_documents}
    if requested and selected_ids != requested:
        raise JobExecutionConflict("Every selected document must have a retryable failure")
    if not failed_documents:
        raise JobExecutionConflict("This job has no retryable failed documents")

    attempt_number = current.attempt_number + 1
    workflow_id = f"analysis-task-batch:{review_run.id}:attempt:{attempt_number}:{uuid.uuid4()}"
    input_snapshot = dict(current.input_snapshot or {})
    input_snapshot["retry_document_count"] = len(failed_documents)
    execution = create_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        scope=JobScope(
            tenant_id=current.tenant_id,
            client_id=current.client_id,
            matter_id=current.matter_id,
        ),
        workflow_key=current.workflow_key,
        code_version=current.code_version,
        dbos_workflow_id=workflow_id,
        initiated_by_user_id=initiated_by_user_id,
        current_stage="QUEUED",
        progress_total=len(failed_documents),
        progress_unit="documents",
        input_snapshot=input_snapshot,
        binding_snapshot=dict(current.binding_snapshot or {}),
        configuration_snapshot=dict(current.configuration_snapshot or {}),
        retry_of=current,
    )
    execution.progress = {
        "stage": "QUEUED",
        "total": len(failed_documents),
        "completed": 0,
        "failed": 0,
        "skipped": 0,
    }
    db.add(
        WorkflowStepRun(
            workflow_run_id=execution.id,
            role_key="decision_evaluation",
            ordinal=1,
            fan_out_group="documents",
            status="QUEUED",
            total_count=len(failed_documents),
        )
    )
    for document in failed_documents:
        document.status = "QUEUED"
        document.last_workflow_run_id = execution.id
        document.failure_code = None
        document.failure_message = None
        document.failure_retriable = False
        document.started_at = utcnow()
        document.completed_at = None
    db.flush()
    return execution


def cancel_analysis_task_batch_run(
    db: Session,
    review_run_id: uuid.UUID,
    *,
    actor_user_id: uuid.UUID,
) -> tuple[WorkflowRun, bool]:
    # Document workers update the common execution before projecting onto the batch run.
    # Take those locks in the same order so cancellation cannot deadlock with progress updates.
    locked_execution = current_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run_id,
        for_update=True,
    )
    if locked_execution is None:
        raise MatterAnalysisTaskConflict("Analysis task batch execution not found")
    execution, canceled = cancel_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run_id,
        actor_user_id=actor_user_id,
    )
    review_run = db.get(ReviewBatchRun, review_run_id)
    if review_run is None:
        raise MatterAnalysisTaskConflict("Analysis task batch run not found")

    now = utcnow()
    # Do not wait for documents whose provider calls are already in flight.
    # The canceled execution prevents queued document workflows from starting;
    # already-running calls may finish and retain their valid immutable result.
    cancellable_document_ids = list(
        db.scalars(
            select(ReviewBatchRunDocument.matter_document_id)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run_id,
                ReviewBatchRunDocument.status.in_(("QUEUED", "IN_PROGRESS")),
            )
            .with_for_update(skip_locked=True)
        )
    )
    for offset in range(0, len(cancellable_document_ids), 5000):
        document_ids = cancellable_document_ids[offset : offset + 5000]
        db.execute(
            update(ReviewBatchRunDocument)
            .where(
                ReviewBatchRunDocument.review_batch_run_id == review_run_id,
                ReviewBatchRunDocument.matter_document_id.in_(document_ids),
            )
            .values(status="SKIPPED", completed_at=now, updated_at=now)
        )
    db.flush()
    counts = dict(
        db.execute(
            select(ReviewBatchRunDocument.status, func.count())
            .where(ReviewBatchRunDocument.review_batch_run_id == review_run_id)
            .group_by(ReviewBatchRunDocument.status)
        ).all()
    )
    completed = int(counts.get("COMPLETED", 0))
    failed = int(counts.get("FAILED", 0))
    skipped = int(counts.get("SKIPPED", 0))
    processed = completed + failed + skipped
    total = sum(int(count) for count in counts.values())
    execution.current_stage = "CANCELED"
    execution.progress_completed = processed
    execution.progress_total = total
    execution.progress = {
        "stage": "CANCELED",
        "total": total,
        "completed": completed,
        "failed": failed,
        "skipped": skipped,
    }
    review_run.processed_document_count = processed
    step = db.scalar(
        select(WorkflowStepRun).where(
            WorkflowStepRun.workflow_run_id == execution.id,
            WorkflowStepRun.ordinal == 1,
        )
    )
    if step is not None and step.status not in {"COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"}:
        step.status = "CANCELED"
        step.completed_count = completed + skipped
        step.failed_count = failed
        step.completed_at = step.completed_at or now
    if canceled and execution.notification_policy == "PARENT_MANAGED":
        from app.review_programs import project_review_program_classifier_positive_coverage_run_terminal

        project_review_program_classifier_positive_coverage_run_terminal(
            db,
            review_run=review_run,
            workflow=execution,
        )
    return execution, canceled


def fail_analysis_task_batch(db: Session, workflow_run_id: uuid.UUID, message: str) -> None:
    workflow, review_run, step = _records(db, workflow_run_id)
    if workflow.status in {"COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED", "CANCELED"}:
        return
    now = utcnow()
    terminal_workflow = transition_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
        job_id=review_run.id,
        status="FAILED",
        current_stage="FAILED",
        progress={"stage": "FAILED"},
        failure_code="ANALYSIS_TASK_BATCH_FAILED",
        failure_summary=message,
        failure_retriable=True,
    )
    step.status = "FAILED"
    step.error_message = message[:4000]
    step.completed_at = now
    for run_document in db.scalars(
        select(ReviewBatchRunDocument).where(
            ReviewBatchRunDocument.review_batch_run_id == review_run.id,
            ReviewBatchRunDocument.last_workflow_run_id == workflow_run_id,
            ReviewBatchRunDocument.status.in_(("QUEUED", "IN_PROGRESS")),
        )
    ):
        run_document.status = "FAILED"
        run_document.failure_code = "ANALYSIS_TASK_BATCH_FAILED"
        run_document.failure_message = message[:4000]
        run_document.failure_retriable = True
        run_document.completed_at = now
    if terminal_workflow.notification_policy == "PARENT_MANAGED":
        from app.review_programs import project_review_program_classifier_positive_coverage_run_terminal

        project_review_program_classifier_positive_coverage_run_terminal(
            db,
            review_run=review_run,
            workflow=terminal_workflow,
        )
    db.commit()


def _records(
    db: Session,
    workflow_run_id: uuid.UUID,
) -> tuple[WorkflowRun, ReviewBatchRun, WorkflowStepRun]:
    workflow = db.get(WorkflowRun, workflow_run_id)
    if workflow is None or workflow.workflow_key != MATTER_ANALYSIS_TASK_BATCH_SPEC.key:
        raise MatterAnalysisTaskConflict("Analysis task batch workflow not found")
    review_run = db.scalar(
        select(ReviewBatchRun).where(ReviewBatchRun.workflow_run_record_id == workflow.id)
    )
    step = db.scalar(
        select(WorkflowStepRun).where(
            WorkflowStepRun.workflow_run_id == workflow.id,
            WorkflowStepRun.ordinal == 1,
        )
    )
    if review_run is None or step is None:
        raise MatterAnalysisTaskConflict("Analysis task batch provenance is incomplete")
    return workflow, review_run, step
