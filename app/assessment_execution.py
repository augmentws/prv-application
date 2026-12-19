import asyncio
import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.artifact_gateway import get_preferred_text_source, read_artifact_bytes, store_derived_artifact
from app.assessment_output_repair import normalize_document_analysis_output
from app.assessment_synthesis import (
    SYNTHESIS_WORKFLOW_VERSION,
    UNIT_OUTPUT_SCHEMAS,
    assemble_synthesis_result,
    compile_synthesis_manifest,
    manifest_summary,
    normalize_unit_output,
    synthesis_unit_execution_limits,
    unit_dynamic_input,
    unit_instructions,
    validate_unit_output,
)
from app.audit import record_audit
from app.config import Settings, get_settings
from app.document_analysis_schemas import (
    DOCUMENT_ANALYSIS_DOCUMENT_INSTRUCTIONS,
    DOCUMENT_ANALYSIS_MODEL_OUTPUT_SCHEMA,
    DOCUMENT_ANALYSIS_PIPELINE_VERSION,
)
from app.document_evidence import (
    PARAGRAPH_MAP_VERSION,
    EvidenceParagraph,
    ParagraphMap,
    build_document_map_plan,
    document_map_coverage,
    render_document_analysis_markdown,
    render_model_document,
    segment_paragraphs,
    validate_document_analysis_citations,
)
from app.embedding_gateway import get_query_embedding_gateway
from app.evidence_first_contracts import grounded_criterion_elements
from app.evidence_routing import DIRECT_SYNTHESIS_SOURCE
from app.evidence_synthesis_inputs import (
    assessment_uses_evidence_first_synthesis,
    load_evidence_first_synthesis_inputs,
)
from app.execution_accounting import refresh_workflow_execution_usage
from app.matter_definition_assessments import (
    AssessmentError,
    RetrievalHit,
    assessment_control_population,
    materialize_assessment_batch,
    merge_retrieval_candidates,
    select_control_documents,
)
from app.model_execution import content_hash, validate_structured_output
from app.models import (
    BatchTopic,
    BatchTopicAssignment,
    BatchTopicTaxonomy,
    Matter,
    MatterDefinitionAssessmentCandidate,
    MatterDefinitionAssessmentQuery,
    MatterDefinitionAssessmentQuestion,
    MatterDefinitionAssessmentRun,
    MatterDefinitionAssessmentSynthesisAttempt,
    MatterDefinitionAssessmentSynthesisUnit,
    MatterDefinitionRevision,
    MatterDocument,
    MetadataDefinition,
    ReviewBatchRun,
    ReviewBatchRunDocument,
    SearchIndexGeneration,
    SkillDefinitionVersion,
    SkillRun,
    WorkflowRun,
    WorkflowStepRun,
)
from app.schemas import MatterSearchRequest, MatterSearchResponse
from app.search.client import OpenSearchClient
from app.search.query import execute_search
from app.skill_execution import (
    complete_skill_run,
    create_skill_run,
    execute_skill_call,
    execute_skill_run,
    fail_skill_run,
)
from app.token_estimation import estimate_analysis_tokens

SYNTHESIS_COVERAGE_POLICY = {
    "version": "assessment_synthesis_coverage_v1",
    "minimum_successful_documents": 3,
    "minimum_success_ratio": 0.5,
}
REFINEMENT_DIMENSIONS = {
    "INCLUSION_EXCLUSION_BOUNDARIES",
    "UNCOVERED_SUBJECTS",
    "CONFLICTING_TREATMENT",
    "TEMPORAL_SCOPE",
    "GEOGRAPHIC_SCOPE",
    "ACTOR_ENTITY_SCOPE",
}
ISSUE_HEADING_PATTERN = re.compile(
    r"^\s*#{1,6}\s+Issue\s+(?P<number>[1-9][0-9]*)\s*:\s*(?P<name>.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
ISSUE_REFERENCE_PATTERN = re.compile(r"\bIssue\s+(?P<number>[1-9][0-9]*)\b", re.IGNORECASE)
MAX_RETRIEVAL_OFFSET = 10_000
MAX_RETRIEVAL_PLAN_ATTEMPTS = 3


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _records(db: Session, assessment_id: uuid.UUID):
    assessment = db.get(MatterDefinitionAssessmentRun, assessment_id)
    if assessment is None:
        raise AssessmentError("Assessment not found")
    workflow = db.get(WorkflowRun, assessment.workflow_run_id)
    revision = db.get(MatterDefinitionRevision, assessment.matter_definition_revision_id)
    matter = db.get(Matter, assessment.matter_id)
    if workflow is None or revision is None or matter is None:
        raise AssessmentError("Assessment references are incomplete")
    return assessment, workflow, revision, matter


def _step(db: Session, workflow: WorkflowRun, *, ordinal: int, role_key: str, total_count: int = 1) -> WorkflowStepRun:
    step = db.scalar(
        select(WorkflowStepRun).where(
            WorkflowStepRun.workflow_run_id == workflow.id,
            WorkflowStepRun.ordinal == ordinal,
        )
    )
    if step is None:
        step = WorkflowStepRun(
            workflow_run_id=workflow.id,
            role_key=role_key,
            ordinal=ordinal,
            fan_out_group="documents" if role_key == "document_analysis" else None,
            status="QUEUED",
            total_count=total_count,
        )
        db.add(step)
        db.flush()
    elif total_count > step.total_count:
        step.total_count = total_count
    return step


def _skill_version(db: Session, assessment: MatterDefinitionAssessmentRun, role_key: str) -> SkillDefinitionVersion:
    role = assessment.binding_snapshot.get(role_key) or {}
    version_id = role.get("skill_definition_version_id")
    if not version_id:
        raise AssessmentError(f"Assessment has no pinned binding for {role_key}")
    version = db.get(SkillDefinitionVersion, uuid.UUID(version_id))
    if version is None:
        raise AssessmentError(f"Pinned skill version for {role_key} no longer exists")
    return version


def _pinned_model(assessment: MatterDefinitionAssessmentRun, role_key: str) -> str | None:
    models = assessment.configuration_snapshot.get("resolved_models")
    if not isinstance(models, dict):
        return None
    value = models.get(role_key)
    return value if isinstance(value, str) and value else None


def _normalized_query(item: dict[str, Any], *, ordinal: int) -> tuple[dict[str, Any], MatterSearchRequest]:
    search_data = item.get("search") or item.get("search_request") or item.get("request")
    if not isinstance(search_data, dict):
        raise AssessmentError(f"Retrieval query {ordinal} does not contain a controlled search request")
    raw_dsl_keys = {"query_dsl", "dsl", "bool", "must", "should", "knn"}
    if raw_dsl_keys.intersection(search_data):
        raise AssessmentError(f"Retrieval query {ordinal} contains raw search DSL")
    allowed = set(MatterSearchRequest.model_fields)
    extras = set(search_data) - allowed
    if extras:
        raise AssessmentError(f"Retrieval query {ordinal} has unsupported fields: {', '.join(sorted(extras))}")
    request = MatterSearchRequest.model_validate(
        {**search_data, "offset": 0, "size": min(500, max(1, int(item.get("quota", 50)))), "facets": []}
    )
    normalized = {
        "criterion_key": str(item.get("criterion_key") or f"criterion_{ordinal}"),
        "criterion_label": str(item.get("criterion_label") or item.get("label") or f"Criterion {ordinal}"),
        "rationale": str(item.get("rationale") or "Diagnostic retrieval query"),
        "quota": min(500, max(1, int(item.get("quota", request.size)))),
        "search": request.model_dump(mode="json", by_alias=True),
    }
    return normalized, request


def _validate_retrieval_plan(output: dict[str, Any]) -> None:
    raw_criteria = output.get("criteria")
    if not isinstance(raw_criteria, list) or not raw_criteria:
        raise AssessmentError("Retrieval planner must return at least one criterion")
    criterion_keys: set[str] = set()
    for index, item in enumerate(raw_criteria, start=1):
        if not isinstance(item, dict) or not str(item.get("criterion_key") or "").strip():
            raise AssessmentError(f"Retrieval criterion {index} must have a criterion_key")
        criterion_key = str(item["criterion_key"])
        if criterion_key in criterion_keys:
            raise AssessmentError(f"Retrieval criterion key {criterion_key!r} is duplicated")
        criterion_keys.add(criterion_key)
    raw_queries = output.get("queries")
    if not isinstance(raw_queries, list) or not raw_queries:
        raise AssessmentError("Retrieval planner must return at least one query")
    query_criterion_keys: set[str] = set()
    for index, item in enumerate(raw_queries, start=1):
        if not isinstance(item, dict):
            raise AssessmentError(f"Retrieval query {index} must be an object")
        normalized, _ = _normalized_query(item, ordinal=index)
        query_criterion_keys.add(normalized["criterion_key"])
    missing = sorted(criterion_keys - query_criterion_keys)
    unknown = sorted(query_criterion_keys - criterion_keys)
    if missing:
        raise AssessmentError(f"Retrieval plan has no query for criteria: {', '.join(missing)}")
    if unknown:
        raise AssessmentError(f"Retrieval queries reference unknown criteria: {', '.join(unknown)}")


def _normalized_retrieval_plan(output: dict[str, Any], *, review_guidance: str) -> dict[str, Any]:
    _validate_retrieval_plan(output)
    criteria = []
    for raw in output["criteria"]:
        criterion = {key: value for key, value in raw.items() if key != "elements"}
        elements = grounded_criterion_elements(raw.get("elements"), review_guidance=review_guidance)
        if elements:
            criterion["elements"] = [element.model_dump(mode="json") for element in elements]
        criteria.append(criterion)
    return {
        "criteria": criteria,
        "queries": [_normalized_query(item, ordinal=index)[0] for index, item in enumerate(output["queries"], start=1)],
        "sampling_guidance": output.get("sampling_guidance") or {},
    }


def _replace_retrieval_plan(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    workflow: WorkflowRun,
    plan: dict[str, Any],
) -> list[MatterDefinitionAssessmentQuery]:
    assessment.configuration_snapshot = {**assessment.configuration_snapshot, "retrieval_plan": plan}
    workflow.configuration_snapshot = {**workflow.configuration_snapshot, "retrieval_plan": plan}
    db.execute(
        delete(MatterDefinitionAssessmentQuery).where(
            MatterDefinitionAssessmentQuery.assessment_run_id == assessment.id
        )
    )
    rows = [
        MatterDefinitionAssessmentQuery(
            assessment_run_id=assessment.id,
            ordinal=index,
            criterion_key=item["criterion_key"],
            criterion_label=item["criterion_label"],
            rationale=item["rationale"],
            search_request=item["search"],
            quota=item["quota"],
        )
        for index, item in enumerate(plan["queries"], start=1)
    ]
    db.add_all(rows)
    db.flush()
    return rows


def retrieval_plan_feedback(
    plan: dict[str, Any],
    query_rows: list[MatterDefinitionAssessmentQuery],
    *,
    unique_retrieved_count: int,
    selected_count: int,
    target_document_count: int,
    retrieval_target_count: int,
    control_sample_size: int,
    attempt: int,
) -> dict[str, Any]:
    """Build auditable search feedback and decide whether a plan can freeze a batch."""

    rows_by_criterion: dict[str, list[MatterDefinitionAssessmentQuery]] = defaultdict(list)
    for row in query_rows:
        rows_by_criterion[row.criterion_key].append(row)
    topics: list[dict[str, Any]] = []
    zero_result_topics: list[str] = []
    for criterion in plan.get("criteria") or []:
        criterion_key = str(criterion.get("criterion_key") or "")
        rows = rows_by_criterion.get(criterion_key, [])
        result_count = sum(row.result_count for row in rows)
        if result_count == 0:
            zero_result_topics.append(str(criterion.get("criterion_label") or criterion_key))
        topics.append(
            {
                "criterion_key": criterion_key,
                "criterion_label": str(criterion.get("criterion_label") or criterion_key),
                "result_count": result_count,
                "queries": [
                    {
                        "query": row.search_request.get("query"),
                        "search_mode": row.search_request.get("search_mode"),
                        "quota": row.quota,
                        "result_count": row.result_count,
                    }
                    for row in rows
                ],
            }
        )
    return {
        "attempt": attempt,
        "target_document_count": target_document_count,
        "retrieval_target_count": retrieval_target_count,
        "control_sample_size": control_sample_size,
        "unique_retrieved_count": unique_retrieved_count,
        "selected_count": selected_count,
        "zero_result_topics": zero_result_topics,
        "target_filled": selected_count == target_document_count,
        "topics": topics,
    }


@dataclass
class _RetrievalQueryCursor:
    row: MatterDefinitionAssessmentQuery
    request: MatterSearchRequest
    offset: int = 0
    exhausted: bool = False


def collect_retrieval_hits(
    query_rows: list[MatterDefinitionAssessmentQuery],
    *,
    maximum_document_count: int,
    execute_page: Callable[[MatterDefinitionAssessmentQuery, MatterSearchRequest], MatterSearchResponse],
    excluded_document_ids: set[uuid.UUID] | None = None,
) -> list[RetrievalHit]:
    """Retrieve balanced rounds until deduplication leaves enough unique documents."""

    cursors = [
        _RetrievalQueryCursor(
            row=row,
            request=MatterSearchRequest.model_validate(row.search_request),
        )
        for row in query_rows
    ]
    excluded_document_ids = excluded_document_ids or set()
    hits: list[RetrievalHit] = []
    unique_document_ids: set[uuid.UUID] = set()
    while len(unique_document_ids) < maximum_document_count:
        fetched_any = False
        for cursor in cursors:
            if cursor.exhausted:
                continue
            remaining_offset = MAX_RETRIEVAL_OFFSET - cursor.offset
            if remaining_offset <= 0:
                cursor.exhausted = True
                continue
            page_size = min(cursor.request.size, remaining_offset)
            page_request = cursor.request.model_copy(update={"offset": cursor.offset, "size": page_size})
            response = execute_page(cursor.row, page_request)
            cursor.row.result_count = response.total
            page_hits = list(response.hits)
            for rank, hit in enumerate(page_hits, start=cursor.offset + 1):
                if hit.document_id in excluded_document_ids:
                    continue
                hits.append(
                    RetrievalHit(
                        document_id=hit.document_id,
                        query_ordinal=cursor.row.ordinal,
                        criterion_key=cursor.row.criterion_key,
                        rank=rank,
                        score=hit.score,
                        best_passage=(hit.best_passage.model_dump(mode="json") if hit.best_passage else None),
                    )
                )
                unique_document_ids.add(hit.document_id)
            cursor.offset += len(page_hits)
            fetched_any = fetched_any or bool(page_hits)
            cursor.exhausted = (
                len(page_hits) < page_size or cursor.offset >= response.total or cursor.offset >= MAX_RETRIEVAL_OFFSET
            )
        if not fetched_any or all(cursor.exhausted for cursor in cursors):
            break
    return hits


def plan_retrieval(db: Session, assessment_id: uuid.UUID, *, model: Any | None = None) -> dict[str, Any]:
    assessment, workflow, revision, matter = _records(db, assessment_id)
    existing = assessment.configuration_snapshot.get("retrieval_plan")
    if isinstance(existing, dict):
        return existing
    assessment.status = "PLANNING"
    assessment.started_at = assessment.started_at or utcnow()
    workflow.status = "RUNNING"
    workflow.started_at = workflow.started_at or utcnow()
    step = _step(db, workflow, ordinal=1, role_key="retrieval_planner")
    step.status = "RUNNING"
    step.started_at = step.started_at or utcnow()
    version = _skill_version(db, assessment, "retrieval_planner")
    model = model if model is not None else _pinned_model(assessment, "retrieval_planner")
    output, _ = asyncio.run(
        execute_skill_run(
            db,
            workflow=workflow,
            step=step,
            skill_version=version,
            scope_type="MATTER_DEFINITION_REVISION",
            scope_id=revision.id,
            stable_context={"matter_definition": revision.content_markdown},
            dynamic_input={
                "matter_id": str(matter.id),
                "target_document_count": assessment.requested_document_count,
                "control_sample_size": assessment.control_sample_size,
            },
            cache_identity={
                "tenant_id": str(workflow.tenant_id),
                "matter_id": str(matter.id),
                "guidance_id": str(revision.matter_definition_id),
                "revision_hash": assessment.definition_content_hash,
                "skill_version_id": str(version.id),
            },
            output_validators=(_validate_retrieval_plan,),
            model=model,
        )
    )
    plan = _normalized_retrieval_plan(output, review_guidance=revision.content_markdown)
    _replace_retrieval_plan(db, assessment, workflow, plan)
    step.status = "COMPLETED"
    step.completed_count = 1
    step.completed_at = utcnow()
    db.commit()
    return plan


def refine_retrieval_plan(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    workflow: WorkflowRun,
    revision: MatterDefinitionRevision,
    matter: Matter,
    *,
    previous_plan: dict[str, Any],
    feedback: dict[str, Any],
    model: Any | None = None,
) -> tuple[dict[str, Any], list[MatterDefinitionAssessmentQuery]]:
    """Ask the pinned planner for a complete replacement plan using measured search results."""

    step = _step(db, workflow, ordinal=1, role_key="retrieval_planner")
    step.status = "RUNNING"
    step.completed_at = None
    step.total_count += 1
    version = _skill_version(db, assessment, "retrieval_planner")
    model = model if model is not None else _pinned_model(assessment, "retrieval_planner")
    required_criterion_keys = {
        str(item.get("criterion_key"))
        for item in previous_plan.get("criteria") or []
        if isinstance(item, dict) and item.get("criterion_key")
    }

    def validate_refinement(output: dict[str, Any]) -> None:
        _validate_retrieval_plan(output)
        returned_keys = {
            str(item.get("criterion_key"))
            for item in output.get("criteria") or []
            if isinstance(item, dict) and item.get("criterion_key")
        }
        if returned_keys != required_criterion_keys:
            missing = sorted(required_criterion_keys - returned_keys)
            added = sorted(returned_keys - required_criterion_keys)
            details = []
            if missing:
                details.append(f"missing: {', '.join(missing)}")
            if added:
                details.append(f"added: {', '.join(added)}")
            raise AssessmentError(
                "A refined retrieval plan must preserve the original criterion keys (" + "; ".join(details) + ")"
            )

    output, _ = asyncio.run(
        execute_skill_run(
            db,
            workflow=workflow,
            step=step,
            skill_version=version,
            scope_type="MATTER_DEFINITION_REVISION",
            scope_id=revision.id,
            stable_context={"matter_definition": revision.content_markdown},
            dynamic_input={
                "matter_id": str(matter.id),
                "target_document_count": assessment.requested_document_count,
                "control_sample_size": assessment.control_sample_size,
                "previous_plan": previous_plan,
                "retrieval_feedback": feedback,
                "required_action": (
                    "Return a complete revised plan. Repair every zero-result topic and add focused queries "
                    "or broader HYBRID retrieval until the target can be filled."
                ),
            },
            cache_identity={
                "tenant_id": str(workflow.tenant_id),
                "matter_id": str(matter.id),
                "guidance_id": str(revision.matter_definition_id),
                "revision_hash": assessment.definition_content_hash,
                "skill_version_id": str(version.id),
                "retrieval_attempt": feedback["attempt"] + 1,
            },
            output_validators=(validate_refinement,),
            model=model,
        )
    )
    plan = _normalized_retrieval_plan(output, review_guidance=revision.content_markdown)
    # Search feedback can refine the query plan. Keep element definitions pinned to the initial guidance plan.
    previous_elements = {item["criterion_key"]: item.get("elements") for item in previous_plan["criteria"]}
    for criterion in plan["criteria"]:
        criterion.pop("elements", None)
        if elements := previous_elements[criterion["criterion_key"]]:
            criterion["elements"] = elements
    rows = _replace_retrieval_plan(db, assessment, workflow, plan)
    step.status = "COMPLETED"
    step.completed_count += 1
    step.completed_at = utcnow()
    return plan, rows


def _retrieval_clarification_message(feedback: dict[str, Any]) -> str:
    zero_topics = feedback["zero_result_topics"]
    topic_message = f" Topics with no results: {', '.join(zero_topics)}." if zero_topics else ""
    return (
        "Retrieval needs clarification before this assessment can start. "
        f"After {feedback['attempt']} planning attempts, retrieval could select "
        f"{feedback['selected_count']} of the {feedback['target_document_count']} target documents."
        f"{topic_message} Clarify the affected topic terminology or scope in Review Guidance, then start a new "
        "assessment. No partial review batch was created."
    )


def retrieve_and_materialize(db: Session, assessment_id: uuid.UUID, settings: Settings) -> list[str]:
    assessment, workflow, revision, matter = _records(db, assessment_id)
    if assessment.review_batch_id is not None:
        rows = db.scalars(
            select(ReviewBatchRunDocument.matter_document_id).where(
                ReviewBatchRunDocument.review_batch_run_id == assessment.review_batch_run_id
            )
        )
        return [str(value) for value in rows]
    plan = assessment.configuration_snapshot.get("retrieval_plan")
    if not isinstance(plan, dict):
        raise AssessmentError("Retrieval plan has not been created")
    assessment.status = "RETRIEVING"
    step = _step(db, workflow, ordinal=2, role_key="retrieval_execution", total_count=len(plan["queries"]))
    step.status = "RUNNING"
    step.started_at = step.started_at or utcnow()
    generation = db.get(SearchIndexGeneration, assessment.search_index_generation_id)
    if generation is None:
        raise AssessmentError("Pinned search generation no longer exists")
    definitions = list(
        db.scalars(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == matter.id,
                MetadataDefinition.status == "ACTIVE",
            )
        )
    )
    query_rows = list(
        db.scalars(
            select(MatterDefinitionAssessmentQuery)
            .where(MatterDefinitionAssessmentQuery.assessment_run_id == assessment.id)
            .order_by(MatterDefinitionAssessmentQuery.ordinal)
        )
    )
    control_population = assessment_control_population(db, assessment)
    reserved_control_documents = select_control_documents(
        control_population,
        sample_size=assessment.control_sample_size,
        target_document_count=assessment.requested_document_count,
        seed=str(assessment.id),
    )
    reserved_control_count = len(reserved_control_documents)
    retrieval_target_count = assessment.requested_document_count - reserved_control_count
    validation_history = assessment.configuration_snapshot.get("retrieval_validation_attempts")
    if not isinstance(validation_history, list):
        validation_history = []
    client = OpenSearchClient(settings)
    try:
        for attempt in range(1, MAX_RETRIEVAL_PLAN_ATTEMPTS + 1):
            query_vectors: dict[int, list[float] | None] = {}

            def execute_page(
                row: MatterDefinitionAssessmentQuery,
                request: MatterSearchRequest,
                _query_vectors: dict[int, list[float] | None] = query_vectors,
            ) -> MatterSearchResponse:
                if row.ordinal not in _query_vectors:
                    _query_vectors[row.ordinal] = (
                        get_query_embedding_gateway().embed([request.query or ""], "query").embeddings[0]
                        if request.search_mode != "KEYWORD"
                        else None
                    )
                return execute_search(
                    client,
                    generation.index_name,
                    request,
                    definitions,
                    tenant_id=str(matter.client.tenant_id),
                    matter_id=str(matter.id),
                    query_vector=_query_vectors[row.ordinal],
                )

            hits = collect_retrieval_hits(
                query_rows,
                maximum_document_count=max(1, retrieval_target_count),
                execute_page=execute_page,
                excluded_document_ids=set(reserved_control_documents),
            )
            step.completed_count += len(query_rows)
            selected, candidates = merge_retrieval_candidates(
                hits,
                maximum_document_count=assessment.requested_document_count,
                query_quotas={row.ordinal: row.quota for row in query_rows},
                control_document_ids=reserved_control_documents,
                control_sample_size=reserved_control_count,
                seed=str(assessment.id),
            )
            feedback = retrieval_plan_feedback(
                plan,
                query_rows,
                unique_retrieved_count=len({hit.document_id for hit in hits}),
                selected_count=len(selected),
                target_document_count=assessment.requested_document_count,
                retrieval_target_count=retrieval_target_count,
                control_sample_size=reserved_control_count,
                attempt=attempt,
            )
            validation_history = [*validation_history, feedback]
            assessment.configuration_snapshot = {
                **assessment.configuration_snapshot,
                "retrieval_validation_attempts": validation_history,
                "retrieval_validation": feedback,
            }
            workflow.configuration_snapshot = assessment.configuration_snapshot
            if not feedback["zero_result_topics"] and feedback["target_filled"]:
                break
            if attempt == MAX_RETRIEVAL_PLAN_ATTEMPTS:
                message = _retrieval_clarification_message(feedback)
                assessment.configuration_snapshot = {
                    **assessment.configuration_snapshot,
                    "failure_kind": "RETRIEVAL_NEEDS_CLARIFICATION",
                }
                workflow.configuration_snapshot = assessment.configuration_snapshot
                assessment.status = "FAILED"
                assessment.error_message = message
                assessment.completed_at = utcnow()
                step.status = "FAILED"
                step.failed_count = max(1, step.failed_count)
                step.error_message = message
                step.completed_at = assessment.completed_at
                db.commit()
                return []
            plan, query_rows = refine_retrieval_plan(
                db,
                assessment,
                workflow,
                revision,
                matter,
                previous_plan=plan,
                feedback=feedback,
            )
            step.total_count += len(query_rows)
    finally:
        client.close()
    assessment.status = "BUILDING_BATCH"
    materialize_assessment_batch(
        db,
        assessment,
        selected=selected,
        all_candidates=candidates,
        query_plan=plan,
    )
    step.status = "COMPLETED"
    step.completed_at = utcnow()
    analysis_step = _step(
        db,
        workflow,
        ordinal=3,
        role_key="document_analysis",
        total_count=len(selected),
    )
    # The parent owns the aggregate step lifecycle. Child document and provider
    # batch workers must not update this shared row while performing model or
    # artifact work.
    analysis_step.status = "RUNNING"
    analysis_step.started_at = analysis_step.started_at or utcnow()

    analysis_inputs: list[str] = []
    source_hashes: list[str] = []
    request_count = 0
    reduce_input_overhead_characters = 0
    selected_documents = {
        document.id: document
        for document in db.scalars(
            select(MatterDocument).where(MatterDocument.id.in_([item.document_id for item in selected]))
        )
    }
    db.commit()
    for item in selected:
        document = selected_documents.get(item.document_id)
        if document is None:
            continue
        source = get_preferred_text_source(
            collection_item_id=document.collection_item_id,
            actor_user_id=assessment.initiated_by_user_id,
            tenant_id=matter.client.tenant_id,
            client_id=matter.client_id,
        )
        if source is not None:
            source_hashes.append(source.content_hash)
            paragraph_map = segment_paragraphs(source.text)
            map_plan = build_document_map_plan(
                paragraph_map,
                max_characters=settings.definition_assessment_map_max_characters,
            )
            analysis_inputs.extend(window.text for window in map_plan.windows)
            request_count += len(map_plan.windows)
            if len(map_plan.windows) > 1:
                request_count += 1
                reduce_input_overhead_characters += len(map_plan.windows) * 4800
    version = _skill_version(db, assessment, "document_analysis")
    estimate = estimate_analysis_tokens(
        analysis_inputs,
        stable_prefix=revision.content_markdown
        + version.instructions
        + json.dumps(version.output_schema, sort_keys=True),
        model=version.model_key,
        request_count=request_count,
        reduce_input_overhead_characters=reduce_input_overhead_characters,
    )
    assessment.estimated_input_tokens = estimate.input_tokens
    assessment.estimated_output_tokens = estimate.output_tokens
    assessment.token_estimator = estimate.method
    assessment.token_estimator_version = estimate.version
    assessment.estimation_model = version.model_key
    assessment.estimate_source_hashes = source_hashes
    assessment.status = "SUMMARIZING"
    review_run = db.get(ReviewBatchRun, assessment.review_batch_run_id)
    if review_run is not None:
        review_run.status = "RUNNING"
    db.commit()
    return [str(item.document_id) for item in selected]


def analyze_document(
    db: Session,
    assessment_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    model: Any | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    assessment, workflow, revision, matter = _records(db, assessment_id)
    if assessment.status == "CANCELED":
        return {"status": "CANCELED"}
    if assessment.review_batch_run_id is None:
        raise AssessmentError("Assessment batch run has not been created")
    run_document = db.get(ReviewBatchRunDocument, (assessment.review_batch_run_id, document_id))
    if run_document is None:
        raise AssessmentError("Document is not in the assessment batch")
    if run_document.status in {"COMPLETED", "SKIPPED"}:
        return {"status": run_document.status}
    document = db.get(MatterDocument, document_id)
    if document is None:
        raise AssessmentError("Matter document not found")
    db.commit()
    source = get_preferred_text_source(
        collection_item_id=document.collection_item_id,
        actor_user_id=assessment.initiated_by_user_id,
        tenant_id=matter.client.tenant_id,
        client_id=matter.client_id,
    )
    run_document.status = "IN_PROGRESS"
    run_document.failure_code = None
    run_document.failure_message = None
    run_document.failure_retriable = False
    if source is None:
        run_document.status = "SKIPPED"
        run_document.failure_code = "NO_TEXT_SOURCE"
        run_document.failure_message = "Document has no analyzable text source"
        run_document.completed_at = utcnow()
        db.commit()
        return {"status": "SKIPPED", "reason": "NO_TEXT_SOURCE"}
    paragraph_map = segment_paragraphs(source.text)
    if not paragraph_map.paragraphs:
        run_document.status = "SKIPPED"
        run_document.failure_code = "EMPTY_TEXT_SOURCE"
        run_document.failure_message = "Document text source is empty"
        run_document.completed_at = utcnow()
        db.commit()
        return {"status": "SKIPPED", "reason": "EMPTY_TEXT_SOURCE"}
    step = _step(db, workflow, ordinal=3, role_key="document_analysis", total_count=assessment.selected_count)
    version = _skill_version(db, assessment, "document_analysis")
    settings = settings or get_settings()
    plan = build_document_map_plan(
        paragraph_map,
        max_characters=settings.definition_assessment_map_max_characters,
    )
    model = model if model is not None else _pinned_model(assessment, "document_analysis")
    output, skill_run, pipeline_diagnostics = asyncio.run(
        _execute_document_analysis(
            db,
            assessment=assessment,
            workflow=workflow,
            step=step,
            version=version,
            revision=revision,
            document=document,
            source=source,
            paragraph_map=paragraph_map,
            plan=plan,
            model=model,
        )
    )
    artifact_id = persist_document_analysis(
        db,
        assessment=assessment,
        matter=matter,
        revision=revision,
        document=document,
        run_document=run_document,
        version=version,
        source=source,
        paragraph_map=paragraph_map,
        output=output,
        skill_run=skill_run,
        pipeline_diagnostics=pipeline_diagnostics,
    )
    db.commit()
    return {"status": "COMPLETED", "artifact_id": str(artifact_id)}


def persist_document_analysis(
    db: Session,
    *,
    assessment: MatterDefinitionAssessmentRun,
    matter: Matter,
    revision: MatterDefinitionRevision,
    document: MatterDocument,
    run_document: ReviewBatchRunDocument,
    version: SkillDefinitionVersion,
    source,
    paragraph_map: ParagraphMap,
    output: dict[str, Any],
    skill_run: SkillRun,
    pipeline_diagnostics: dict[str, Any] | None = None,
) -> uuid.UUID:
    markdown = render_document_analysis_markdown(output)
    payload = {
        "schema_version": version.output_schema_key,
        "pipeline_version": DOCUMENT_ANALYSIS_PIPELINE_VERSION,
        "pipeline_diagnostics": pipeline_diagnostics or {},
        "result": output,
        "rendered_markdown": markdown,
        "paragraph_map": paragraph_map.as_dict(),
        "source": {
            "artifact_id": str(source.artifact_id),
            "content_hash": source.content_hash,
            "artifact_role": source.artifact_role,
            "media_type": source.media_type,
        },
    }
    derivation_key = content_hash(
        {
            "source_content_hash": source.content_hash,
            "review_batch_run_id": str(assessment.review_batch_run_id),
            "guidance_id": str(revision.matter_definition_id),
            "definition_content_hash": assessment.definition_content_hash,
            "skill_version_id": str(version.id),
            "model_key": version.model_key,
            "model_policy": version.model_policy,
            "output_schema_version": version.output_schema_key,
            "analysis_pipeline_version": DOCUMENT_ANALYSIS_PIPELINE_VERSION,
            "paragraph_map_version": PARAGRAPH_MAP_VERSION,
        }
    )
    artifact, _ = store_derived_artifact(
        collection_item_id=document.collection_item_id,
        content=json.dumps(payload, sort_keys=True, ensure_ascii=False).encode(),
        artifact_type="SUMMARY",
        source_artifact_id=source.artifact_id,
        relationship="DERIVED_FROM",
        processing_run_id=assessment.review_batch_run_id,
        derivation_key=derivation_key,
        artifact_metadata={
            "matter_id": str(matter.id),
            "matter_document_id": str(document.id),
            "review_batch_id": str(assessment.review_batch_id),
            "review_batch_run_id": str(assessment.review_batch_run_id),
            "guidance_id": str(revision.matter_definition_id),
            "matter_definition_revision_id": str(revision.id),
            "skill_definition_version_id": str(version.id),
            "schema_version": version.output_schema_key,
            "analysis_pipeline_version": DOCUMENT_ANALYSIS_PIPELINE_VERSION,
            "pipeline_mode": (pipeline_diagnostics or {}).get("mode", "UNKNOWN"),
            "restored_near_miss_count": (pipeline_diagnostics or {}).get("restored_near_miss_count", 0),
            "restored_clarification_count": (pipeline_diagnostics or {}).get("restored_clarification_count", 0),
            "source_role": source.artifact_role,
            "source_hash": source.content_hash,
            "paragraph_map_version": PARAGRAPH_MAP_VERSION,
            "cache_fingerprint": skill_run.cache_fingerprint,
        },
        actor_user_id=assessment.initiated_by_user_id,
        tenant_id=matter.client.tenant_id,
        client_id=matter.client_id,
        media_type="application/json",
        filename=f"{document.id}-document-analysis.json",
    )
    skill_run.output_artifact_id = artifact.artifact_id
    run_document.status = "COMPLETED"
    run_document.failure_code = None
    run_document.failure_message = None
    run_document.failure_retriable = False
    run_document.completed_at = utcnow()
    return artifact.artifact_id


def _query_directed_assessment_map(
    db: Session,
    *,
    assessment: MatterDefinitionAssessmentRun,
    matter_document_id: uuid.UUID,
    paragraph_map: ParagraphMap,
    maximum_characters: int,
) -> tuple[ParagraphMap, dict[str, Any]]:
    """Select bounded, query-attributed passages for one large assessment document."""

    candidate = db.scalar(
        select(MatterDefinitionAssessmentCandidate).where(
            MatterDefinitionAssessmentCandidate.assessment_run_id == assessment.id,
            MatterDefinitionAssessmentCandidate.matter_document_id == matter_document_id,
        )
    )
    provenance = candidate.retrieval_provenance if candidate is not None else []
    ranges: list[tuple[int, int, int, str]] = []
    for item in provenance:
        if not isinstance(item, dict):
            continue
        passage = item.get("best_passage")
        if not isinstance(passage, dict):
            continue
        try:
            start = max(0, int(passage["char_start"]) - 4_000)
            end = min(paragraph_map.source_length, int(passage["char_end"]) + 4_000)
            ordinal = int(item.get("query_ordinal", 0))
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            ranges.append((start, end, ordinal, str(item.get("criterion_key") or "unmapped")))

    selection_kind = "QUERY_ATTRIBUTED"
    if not ranges:
        selection_kind = "CONTROL_SAMPLE"
        sample_width = max(2_000, min(10_000, maximum_characters // 3))
        anchors = (0, paragraph_map.source_length // 2, max(0, paragraph_map.source_length - 1))
        ranges = [
            (
                max(0, anchor - sample_width // 2),
                min(paragraph_map.source_length, anchor + sample_width // 2),
                index,
                "control_sample",
            )
            for index, anchor in enumerate(anchors, start=1)
        ]

    selected: dict[str, EvidenceParagraph] = {}
    selected_characters = 0
    per_range_budget = max(2_000, maximum_characters // max(1, len(ranges)))
    for start, end, _ordinal, _criterion_key in sorted(ranges, key=lambda value: (value[2], value[0])):
        range_characters = 0
        for paragraph in paragraph_map.paragraphs:
            if paragraph.char_end <= start or paragraph.char_start >= end:
                continue
            if paragraph.paragraph_id in selected:
                continue
            remaining = min(
                maximum_characters - selected_characters,
                per_range_budget - range_characters,
            )
            if remaining <= 0:
                break
            admitted = paragraph
            if len(paragraph.text) > remaining:
                clip_start = max(paragraph.char_start, start)
                clip_end = min(paragraph.char_end, end, clip_start + remaining)
                if clip_end <= clip_start:
                    continue
                text_start = clip_start - paragraph.char_start
                text_end = text_start + (clip_end - clip_start)
                admitted = EvidenceParagraph(
                    paragraph_id=paragraph.paragraph_id,
                    text=paragraph.text[text_start:text_end],
                    char_start=clip_start,
                    char_end=clip_end,
                    line_start=paragraph.line_start,
                    line_end=paragraph.line_end,
                )
            selected[paragraph.paragraph_id] = admitted
            selected_characters += len(admitted.text)
            range_characters += len(admitted.text)
            if selected_characters >= maximum_characters:
                break
        if selected_characters >= maximum_characters:
            break
    if not selected and paragraph_map.paragraphs:
        first = paragraph_map.paragraphs[0]
        selected[first.paragraph_id] = first

    ordered = tuple(sorted(selected.values(), key=lambda paragraph: paragraph.char_start))
    return (
        ParagraphMap(
            version=paragraph_map.version,
            source_length=paragraph_map.source_length,
            paragraphs=ordered,
        ),
        {
            "selection_kind": selection_kind,
            "query_ordinals": sorted({value[2] for value in ranges}),
            "criterion_keys": sorted({value[3] for value in ranges}),
            "passage_range_count": len(ranges),
            "selected_paragraph_count": len(ordered),
            "selected_character_count": sum(len(value.text) for value in ordered),
            "full_source_character_count": paragraph_map.source_length,
        },
    )


async def _execute_document_analysis(
    db: Session,
    *,
    assessment: MatterDefinitionAssessmentRun,
    workflow: WorkflowRun,
    step: WorkflowStepRun,
    version: SkillDefinitionVersion,
    revision: MatterDefinitionRevision,
    document: MatterDocument,
    source,
    paragraph_map: ParagraphMap,
    plan,
    model: Any | None,
):
    stable_context = {"matter_definition": revision.content_markdown}
    cache_identity = {
        "tenant_id": str(workflow.tenant_id),
        "matter_id": str(assessment.matter_id),
        "guidance_id": str(revision.matter_definition_id),
        "revision_hash": assessment.definition_content_hash,
        "skill_version_id": str(version.id),
        "schema_version": version.output_schema_key,
        "paragraph_map_version": PARAGRAPH_MAP_VERSION,
        "analysis_pipeline_version": DOCUMENT_ANALYSIS_PIPELINE_VERSION,
    }
    document_metadata = {
        "matter_document_id": str(document.id),
        "collection_item_id": str(document.collection_item_id),
        "source_artifact_id": str(source.artifact_id),
        "source_hash": source.content_hash,
    }
    skill_run = create_skill_run(
        db,
        workflow=workflow,
        step=step,
        skill_version=version,
        scope_type="MATTER_DOCUMENT",
        scope_id=document.id,
        request_input={
            "definition_hash": assessment.definition_content_hash,
            "source_hash": source.content_hash,
            "map_plan_version": plan.version,
            "window_count": len(plan.windows),
        },
    )
    db.commit()
    try:
        if len(plan.windows) == 1:
            output = await execute_skill_call(
                db,
                workflow=workflow,
                step=step,
                skill_version=version,
                skill_run=skill_run,
                stable_context=stable_context,
                dynamic_input={
                    "analysis_stage": "DOCUMENT",
                    "document": {**document_metadata, "text": render_model_document(paragraph_map)},
                    "paragraph_map": paragraph_map.as_dict()["paragraphs"],
                },
                cache_identity=cache_identity,
                output_normalizers=(normalize_document_analysis_output,),
                output_validators=(lambda result: validate_document_analysis_citations(result, paragraph_map),),
                output_schema=DOCUMENT_ANALYSIS_MODEL_OUTPUT_SCHEMA,
                additional_instructions=DOCUMENT_ANALYSIS_DOCUMENT_INSTRUCTIONS,
                refresh_workflow_usage=False,
                model=model,
            )
            output["coverage"] = document_map_coverage(
                paragraph_map,
                plan,
                successful_window_ids={plan.windows[0].window_id},
            )
            validate_structured_output(output, version.output_schema)
            complete_skill_run(db, skill_run, refresh_workflow_usage=False)
            diagnostics = {
                "mode": "DIRECT",
                "window_count": 1,
                "final_near_miss_count": sum(
                    1
                    for item in output.get("criterion_matches") or []
                    if isinstance(item, dict) and item.get("match_type") == "NEAR_MISS"
                ),
                "final_clarification_count": len(output.get("clarification_requests") or []),
                "restored_near_miss_count": 0,
                "restored_clarification_count": 0,
            }
            return output, skill_run, diagnostics

        query_map, query_diagnostics = _query_directed_assessment_map(
            db,
            assessment=assessment,
            matter_document_id=document.id,
            paragraph_map=paragraph_map,
            maximum_characters=get_settings().definition_assessment_map_max_characters,
        )
        db.commit()
        output = await execute_skill_call(
            db,
            workflow=workflow,
            step=step,
            skill_version=version,
            skill_run=skill_run,
            stable_context=stable_context,
            dynamic_input={
                "analysis_stage": "DOCUMENT",
                "document": {**document_metadata, "text": render_model_document(query_map)},
                "paragraph_map": query_map.as_dict()["paragraphs"],
                "assessment_passage_selection": query_diagnostics,
            },
            cache_identity=cache_identity,
            output_normalizers=(normalize_document_analysis_output,),
            output_validators=(lambda result: validate_document_analysis_citations(result, query_map),),
            output_schema=DOCUMENT_ANALYSIS_MODEL_OUTPUT_SCHEMA,
            additional_instructions=(
                DOCUMENT_ANALYSIS_DOCUMENT_INSTRUCTIONS
                + "\n\nThis is a query-directed Matter Definition assessment sample from a large document. "
                "Evaluate only the supplied passages. Do not infer that absent material is absent from the full "
                "document, and do not convert a lack of signal in these passages into a negative document finding."
            ),
            refresh_workflow_usage=False,
            model=model,
        )
        query_plan = build_document_map_plan(
            query_map,
            max_characters=get_settings().definition_assessment_map_max_characters,
        )
        original_by_id = {value.paragraph_id: value for value in paragraph_map.paragraphs}
        partial_ids = [
            value.paragraph_id
            for value in query_map.paragraphs
            if (
                value.char_start > original_by_id[value.paragraph_id].char_start
                or value.char_end < original_by_id[value.paragraph_id].char_end
            )
        ]
        output["coverage"] = {
            "status": "PARTIAL",
            "map_plan_version": query_plan.version,
            "paragraph_map_version": query_map.version,
            "window_count": max(1, len(query_plan.windows)),
            "successful_window_count": len(query_plan.windows),
            "analyzed_paragraph_ids": [
                value.paragraph_id for value in query_map.paragraphs if value.paragraph_id not in partial_ids
            ],
            "partial_paragraph_ids": partial_ids,
            "omitted_ranges": [
                {
                    "reason": "QUERY_DIRECTED_ASSESSMENT_SAMPLE",
                    "full_source_character_count": paragraph_map.source_length,
                    "selected_character_count": query_diagnostics["selected_character_count"],
                }
            ],
        }
        validate_structured_output(output, version.output_schema)
        complete_skill_run(db, skill_run, refresh_workflow_usage=False)
        return (
            output,
            skill_run,
            {
                "mode": "QUERY_DIRECTED_LARGE_DOCUMENT",
                **query_diagnostics,
            },
        )
    except Exception as exc:
        fail_skill_run(skill_run, exc)
        db.commit()
        raise


def refresh_progress(
    db: Session,
    assessment_id: uuid.UUID,
    *,
    commit: bool = True,
) -> dict[str, int]:
    # Every assessment aggregate writer takes this lock first. Document workers
    # deliberately avoid aggregate writes, so concurrent provider finalizers
    # serialize only for this short rollup instead of holding workflow-step
    # locks while processing an entire provider batch.
    with db.no_autoflush:
        assessment = db.scalar(
            select(MatterDefinitionAssessmentRun)
            .where(MatterDefinitionAssessmentRun.id == assessment_id)
            .with_for_update()
        )
    if assessment is None:
        raise AssessmentError("Assessment not found")
    workflow = db.get(WorkflowRun, assessment.workflow_run_id)
    if workflow is None:
        raise AssessmentError("Assessment workflow is unavailable")
    if assessment.review_batch_run_id is None:
        raise AssessmentError("Assessment batch run has not been created")
    counts = dict(
        db.execute(
            select(ReviewBatchRunDocument.status, func.count())
            .where(ReviewBatchRunDocument.review_batch_run_id == assessment.review_batch_run_id)
            .group_by(ReviewBatchRunDocument.status)
        ).all()
    )
    assessment.summarized_count = int(counts.get("COMPLETED", 0))
    assessment.skipped_count = int(counts.get("SKIPPED", 0))
    assessment.failed_count = int(counts.get("FAILED", 0))
    review_run = db.get(ReviewBatchRun, assessment.review_batch_run_id)
    if review_run is not None:
        review_run.processed_document_count = assessment.summarized_count + assessment.skipped_count
    step = _step(db, workflow, ordinal=3, role_key="document_analysis", total_count=assessment.selected_count)
    step.completed_count = assessment.summarized_count + assessment.skipped_count
    step.failed_count = assessment.failed_count
    refresh_workflow_execution_usage(db, workflow.id)
    if commit:
        db.commit()
    return {key.lower(): int(value) for key, value in counts.items()}


def _load_document_analyses(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    matter: Matter,
) -> tuple[list[dict[str, Any]], int, int]:
    completed_document_ids: set[uuid.UUID] | None = None
    if assessment.review_batch_run_id is not None:
        completed_document_ids = set(
            db.scalars(
                select(ReviewBatchRunDocument.matter_document_id).where(
                    ReviewBatchRunDocument.review_batch_run_id == assessment.review_batch_run_id,
                    ReviewBatchRunDocument.status == "COMPLETED",
                )
            )
        )
        if not completed_document_ids:
            return [], 0, 0
    statement = select(SkillRun.scope_id, SkillRun.output_artifact_id).where(
        SkillRun.workflow_run_id == assessment.workflow_run_id,
        SkillRun.scope_type == "MATTER_DOCUMENT",
        SkillRun.status == "COMPLETED",
        SkillRun.output_artifact_id.is_not(None),
    )
    if completed_document_ids is not None:
        statement = statement.where(SkillRun.scope_id.in_(completed_document_ids))
    rows = db.execute(statement.order_by(SkillRun.created_at.desc(), SkillRun.id.desc())).all()
    analyses: list[dict[str, Any]] = []
    loaded_document_ids: set[uuid.UUID] = set()
    invalid = 0
    partial = 0
    for document_id, artifact_id in rows:
        if document_id is None or document_id in loaded_document_ids:
            continue
        loaded_document_ids.add(document_id)
        try:
            payload = json.loads(
                read_artifact_bytes(
                    artifact_id=artifact_id,
                    actor_user_id=assessment.initiated_by_user_id,
                    tenant_id=matter.client.tenant_id,
                    client_id=matter.client_id,
                )
            )
            result = payload["result"]
            if not isinstance(result, dict):
                raise TypeError("Analysis result is not an object")
            coverage = result.get("coverage") or {}
            if coverage.get("status") == "PARTIAL":
                partial += 1
            analyses.append(
                {
                    "matter_document_id": str(document_id),
                    "output_artifact_id": str(artifact_id),
                    "analysis": result,
                }
            )
        except (KeyError, TypeError, ValueError, PermissionError, json.JSONDecodeError):
            invalid += 1
    return analyses, partial, invalid


def _load_synthesis_document_analyses(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    matter: Matter,
) -> tuple[list[dict[str, Any]], int, int, dict[str, Any]]:
    if assessment_uses_evidence_first_synthesis(assessment):
        loaded = load_evidence_first_synthesis_inputs(
            db,
            assessment=assessment,
            matter=matter,
        )
        return (
            loaded.analyses,
            loaded.partial_count,
            loaded.invalid_count,
            loaded.diagnostics,
        )
    analyses, partial, invalid = _load_document_analyses(db, assessment, matter)
    return (
        analyses,
        partial,
        invalid,
        {
            "source": DIRECT_SYNTHESIS_SOURCE,
            "population_document_count": assessment.selected_count,
            "loaded_document_count": len(analyses),
        },
    )


def _coverage_envelope(
    assessment: MatterDefinitionAssessmentRun,
    *,
    successful: int,
    partial: int,
    invalid: int,
) -> dict[str, Any]:
    selected = assessment.selected_count
    ratio = successful / selected if selected else 0.0
    sufficient = (
        successful >= SYNTHESIS_COVERAGE_POLICY["minimum_successful_documents"]
        and ratio >= SYNTHESIS_COVERAGE_POLICY["minimum_success_ratio"]
    )
    return {
        "policy": SYNTHESIS_COVERAGE_POLICY,
        "selected_document_count": selected,
        "successful_document_count": successful,
        "skipped_document_count": assessment.skipped_count,
        "failed_document_count": assessment.failed_count,
        "partial_coverage_document_count": partial,
        "invalid_result_count": invalid,
        "successful_document_ratio": ratio,
        "status": "SUFFICIENT" if sufficient else "INSUFFICIENT",
    }


def _synthesis_context(
    analyses: list[dict[str, Any]],
    coverage: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    determination_counts: Counter[str] = Counter()
    match_type_counts: Counter[str] = Counter()
    criterion_counts: dict[str, Counter[str]] = defaultdict(Counter)
    near_misses: list[dict[str, Any]] = []
    document_candidates: list[dict[str, Any]] = []
    limitation_examples: list[dict[str, Any]] = []
    limitation_count = 0

    for row in analyses:
        document_id = str(row["matter_document_id"])
        analysis = row["analysis"]
        determination_counts[str(analysis.get("determination") or "UNKNOWN")] += 1
        for match in analysis.get("criterion_matches") or []:
            if not isinstance(match, dict):
                continue
            match_type = str(match.get("match_type") or "UNKNOWN")
            criterion_key = str(match.get("criterion_key") or "UNSPECIFIED")
            match_type_counts[match_type] += 1
            criterion_counts[criterion_key][match_type] += 1
            if match_type == "NEAR_MISS":
                issue_match = re.search(r"\bissue[\s_-]*(\d+)(?!\d)", criterion_key, flags=re.IGNORECASE)
                normalized_key = (
                    f"ISSUE_{int(issue_match.group(1))}"
                    if issue_match
                    else re.sub(r"[^A-Z0-9]+", "_", criterion_key.upper()).strip("_") or "UNSPECIFIED"
                )
                near_misses.append(
                    {
                        "matter_document_id": document_id,
                        "criterion_key": criterion_key,
                        "normalized_criterion_key": normalized_key,
                        "label": str(match.get("label") or criterion_key),
                        "reasoning": str(match.get("reasoning") or ""),
                        "paragraph_ids": list(match.get("citation_ids") or []),
                    }
                )
        for candidate in analysis.get("clarification_requests") or []:
            if isinstance(candidate, dict):
                document_candidates.append({"matter_document_id": document_id, **candidate})
        limitations = [str(value) for value in analysis.get("limitations") or [] if str(value).strip()]
        limitation_count += len(limitations)
        if limitations and len(limitation_examples) < 50:
            limitation_examples.append({"matter_document_id": document_id, "limitations": limitations})

    statistics = {
        "selected_document_count": int(coverage.get("selected_document_count", 0)),
        "analyzed_document_count": len(analyses),
        "skipped_document_count": int(coverage.get("skipped_document_count", 0)),
        "failed_document_count": int(coverage.get("failed_document_count", 0)),
        "partial_coverage_document_count": int(coverage.get("partial_coverage_document_count", 0)),
        "invalid_result_count": int(coverage.get("invalid_result_count", 0)),
        "determination_counts": dict(sorted(determination_counts.items())),
        "criterion_match_type_counts": dict(sorted(match_type_counts.items())),
        "criterion_match_counts": {
            key: dict(sorted(counts.items())) for key, counts in sorted(criterion_counts.items())
        },
    }
    grouped_near_misses: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for near_miss in near_misses:
        grouped_near_misses[near_miss["normalized_criterion_key"]].append(near_miss)
    recurring_patterns = []
    for normalized_key, occurrences in sorted(grouped_near_misses.items()):
        document_ids = {item["matter_document_id"] for item in occurrences}
        if len(document_ids) < 2:
            continue
        recurring_patterns.append(
            {
                "signal_id": f"NEAR_MISS_{normalized_key}",
                "criterion_key": normalized_key,
                "labels": sorted({item["label"] for item in occurrences}),
                "occurrence_count": len(occurrences),
                "document_count": len(document_ids),
                "representative_evidence": occurrences[:8],
            }
        )
    signals = {
        "near_miss_count": len(near_misses),
        "near_misses": near_misses,
        "recurring_near_miss_pattern_count": len(recurring_patterns),
        "recurring_near_miss_patterns": recurring_patterns,
        "document_clarification_candidate_count": len(document_candidates),
        "document_clarification_candidates": document_candidates,
        "document_limitation_count": limitation_count,
        "document_limitation_examples": limitation_examples,
        "document_limitation_examples_truncated": limitation_count > len(limitation_examples),
    }
    return statistics, signals


def _analysis_citation_ids(value: Any) -> set[str]:
    if isinstance(value, dict):
        result: set[str] = set()
        for key, child in value.items():
            if key in {"citation_ids", "paragraph_ids", "analyzed_paragraph_ids"} and isinstance(child, list):
                result.update(str(item) for item in child)
            else:
                result.update(_analysis_citation_ids(child))
        return result
    if isinstance(value, list):
        result: set[str] = set()
        for child in value:
            result.update(_analysis_citation_ids(child))
        return result
    return set()


def _numbered_issue_names(matter_definition: str) -> dict[str, str]:
    return {
        match.group("number"): " ".join(match.group("name").rstrip("#").split())
        for match in ISSUE_HEADING_PATTERN.finditer(matter_definition)
    }


def _enforce_named_issue_references(value: Any, matter_definition: str) -> None:
    """Expand bare issue references and reject references carrying the wrong title."""

    issue_names = _numbered_issue_names(matter_definition)
    if not issue_names:
        return

    def normalize(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            for key, child in node.items():
                node[key] = normalize(child, f"{path}.{key}" if path else str(key))
            return node
        if isinstance(node, list):
            for index, child in enumerate(node):
                node[index] = normalize(child, f"{path}.{index}" if path else str(index))
            return node
        if not isinstance(node, str):
            return node

        normalized = node
        for match in reversed(list(ISSUE_REFERENCE_PATTERN.finditer(node))):
            number = match.group("number")
            issue_name = issue_names.get(number)
            if issue_name is None:
                raise ValueError(f"{path} refers to Issue {number}, which is not defined in the Matter Definition")
            expected = f"Issue {number}: {issue_name}"
            if normalized[match.start() :].startswith(expected):
                continue
            suffix = normalized[match.end() :].lstrip()
            if suffix.startswith(":"):
                raise ValueError(f'{path} must use the exact issue reference "{expected}"')
            normalized = f"{normalized[: match.start()]}{expected}{normalized[match.end() :]}"
        return normalized

    normalize(value, "output")


def _validate_synthesis_refinement(
    result: dict[str, Any],
    analyses: list[dict[str, Any]],
    coverage: dict[str, Any],
    refinement_signals: dict[str, Any] | None = None,
    matter_definition: str | None = None,
) -> None:
    if matter_definition:
        _enforce_named_issue_references(result, matter_definition)
    refinement = result.get("refinement_assessment")
    if not isinstance(refinement, dict):
        raise AssessmentError("refinement_assessment is required")
    outcome = refinement.get("outcome")
    questions = result.get("clarification_questions")
    if not isinstance(questions, list):
        raise AssessmentError("clarification_questions must be an array")
    dimensions = refinement.get("evaluated_dimensions")
    if not isinstance(dimensions, list):
        raise AssessmentError("refinement_assessment.evaluated_dimensions must be an array")
    dimension_names = [item.get("dimension") for item in dimensions if isinstance(item, dict)]
    if set(dimension_names) != REFINEMENT_DIMENSIONS or len(dimension_names) != len(REFINEMENT_DIMENSIONS):
        raise ValueError("refinement assessment must evaluate each required dimension exactly once")
    question_needed = any(isinstance(item, dict) and item.get("conclusion") == "QUESTION_NEEDED" for item in dimensions)
    sufficient = coverage.get("status") == "SUFFICIENT"
    if not sufficient and outcome != "INSUFFICIENT_EVIDENCE":
        raise ValueError("insufficient coverage requires INSUFFICIENT_EVIDENCE")
    if sufficient and outcome == "INSUFFICIENT_EVIDENCE":
        raise ValueError("sufficient coverage cannot return INSUFFICIENT_EVIDENCE")
    if outcome == "QUESTIONS_PROPOSED" and not questions:
        raise ValueError("QUESTIONS_PROPOSED requires at least one clarification question")
    if outcome == "NO_REFINEMENT_WARRANTED" and (questions or question_needed):
        raise ValueError("NO_REFINEMENT_WARRANTED requires no questions and no QUESTION_NEEDED dimensions")
    if questions and outcome != "QUESTIONS_PROPOSED":
        raise ValueError("clarification questions require QUESTIONS_PROPOSED")
    for question in questions:
        suggestions = question.get("suggested_answers") if isinstance(question, dict) else None
        if not isinstance(suggestions, list) or not 1 <= len(suggestions) <= 3:
            raise ValueError("clarification questions require one to three suggested answers")
        if any(not isinstance(value, str) or not value.strip() for value in suggestions):
            raise ValueError("clarification question suggested answers must be non-empty strings")
        if len({value.strip().casefold() for value in suggestions}) != len(suggestions):
            raise ValueError("clarification question suggested answers must be distinct")

    signals = refinement_signals or {}
    recurring_patterns = signals.get("recurring_near_miss_patterns") or []
    document_candidates = signals.get("document_clarification_candidates") or []
    if (recurring_patterns or document_candidates) and outcome != "QUESTIONS_PROPOSED":
        raise ValueError(
            "recurring near-miss patterns and document clarification candidates require clarification questions"
        )
    if len(questions) < len(recurring_patterns):
        raise ValueError(
            "clarification questions must include at least one question for each recurring near-miss pattern"
        )

    allowed = {str(row["matter_document_id"]): _analysis_citation_ids(row["analysis"]) for row in analyses}
    evidence_groups = [item.get("evidence") for item in questions if isinstance(item, dict)]
    evidence_groups.extend(
        item.get("evidence")
        for item in dimensions
        if isinstance(item, dict) and item.get("conclusion") == "QUESTION_NEEDED"
    )
    for evidence in evidence_groups:
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("questions and QUESTION_NEEDED dimensions require evidence")
        for reference in evidence:
            if not isinstance(reference, dict):
                raise AssessmentError("refinement evidence must be an object")
            document_id = str(reference.get("matter_document_id") or "")
            paragraph_ids = reference.get("paragraph_ids")
            if document_id not in allowed:
                raise ValueError(f"refinement evidence references unknown document {document_id}")
            if not isinstance(paragraph_ids, list) or not paragraph_ids:
                raise ValueError("refinement evidence requires paragraph_ids")
            unknown = sorted({str(item) for item in paragraph_ids} - allowed[document_id])
            if unknown:
                raise ValueError(
                    f"refinement evidence for document {document_id} contains unknown paragraph IDs: "
                    + ", ".join(unknown)
                )

    for pattern in recurring_patterns:
        if not isinstance(pattern, dict):
            continue
        signal_id = str(pattern.get("signal_id") or "recurring near-miss pattern")
        pattern_evidence = pattern.get("representative_evidence") or []
        allowed_pattern_citations = {
            (str(item.get("matter_document_id") or ""), str(paragraph_id))
            for item in pattern_evidence
            if isinstance(item, dict)
            for paragraph_id in item.get("paragraph_ids") or []
        }
        covered = any(
            isinstance(question, dict)
            and any(
                isinstance(reference, dict)
                and any(
                    (str(reference.get("matter_document_id") or ""), str(paragraph_id)) in allowed_pattern_citations
                    for paragraph_id in reference.get("paragraph_ids") or []
                )
                for reference in question.get("evidence") or []
            )
            for question in questions
        )
        if not covered:
            raise ValueError(f"clarification questions must address recurring signal {signal_id}")


def _topic_key(value: Any, ordinal: int) -> str:
    candidate = "".join(character if character.isalnum() else "_" for character in str(value or "").lower())
    candidate = "_".join(part for part in candidate.split("_") if part)[:100]
    return candidate or f"topic_{ordinal}"


def _persist_synthesis(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    result: dict[str, Any],
) -> None:
    assessment.guidance_refinement_status = "NOT_READY"
    assessment.guidance_refinement_workflow_run_id = None
    assessment.refined_matter_definition_revision_id = None
    assessment.guidance_refinement_error_message = None
    db.execute(
        delete(MatterDefinitionAssessmentQuestion).where(
            MatterDefinitionAssessmentQuestion.assessment_run_id == assessment.id
        )
    )
    seen_questions: set[str] = set()
    for item in result.get("clarification_questions") or []:
        if not isinstance(item, dict) or not str(item.get("question") or "").strip():
            continue
        normalized_question = " ".join(str(item["question"]).casefold().split())
        if normalized_question in seen_questions:
            continue
        seen_questions.add(normalized_question)
        priority = str(item.get("priority") or "MEDIUM").upper()
        if priority not in {"HIGH", "MEDIUM", "LOW"}:
            priority = "MEDIUM"
        db.add(
            MatterDefinitionAssessmentQuestion(
                assessment_run_id=assessment.id,
                question=str(item["question"]).strip(),
                rationale=str(item.get("rationale") or "Clarification would improve the review guidance").strip(),
                priority=priority,
                blocking=bool(item.get("blocking", False)),
                evidence=item.get("evidence") if isinstance(item.get("evidence"), list) else [],
                suggested_answers=[
                    str(value).strip() for value in item.get("suggested_answers") or [] if str(value).strip()
                ][:3],
            )
        )

    if assessment.review_batch_id is None:
        return
    prior_for_assessment = db.scalar(
        select(BatchTopicTaxonomy).where(BatchTopicTaxonomy.source_assessment_run_id == assessment.id)
    )
    if prior_for_assessment is not None:
        db.delete(prior_for_assessment)
        db.flush()
    existing = list(
        db.scalars(
            select(BatchTopicTaxonomy)
            .where(BatchTopicTaxonomy.review_batch_id == assessment.review_batch_id)
            .order_by(BatchTopicTaxonomy.version.desc())
        )
    )
    for taxonomy in existing:
        if taxonomy.status == "ACTIVE":
            taxonomy.status = "RETIRED"
    db.flush()
    taxonomy = BatchTopicTaxonomy(
        review_batch_id=assessment.review_batch_id,
        source_assessment_run_id=assessment.id,
        version=(existing[0].version + 1) if existing else 1,
        status="ACTIVE",
    )
    db.add(taxonomy)
    db.flush()
    allowed_documents = set(
        db.scalars(
            select(ReviewBatchRunDocument.matter_document_id).where(
                ReviewBatchRunDocument.review_batch_run_id == assessment.review_batch_run_id
            )
        )
    )
    used_keys: set[str] = set()
    for ordinal, item in enumerate(result.get("topics") or [], start=1):
        if not isinstance(item, dict):
            continue
        key = _topic_key(item.get("topic_key") or item.get("key") or item.get("label"), ordinal)
        if key in used_keys:
            key = f"{key[:90]}_{ordinal}"
        used_keys.add(key)
        topic = BatchTopic(
            taxonomy_id=taxonomy.id,
            topic_key=key,
            label=str(item.get("label") or item.get("name") or key.replace("_", " ").title())[:200],
            description=str(item.get("description") or "").strip() or None,
            ordinal=ordinal,
        )
        db.add(topic)
        db.flush()
        assigned_documents: set[uuid.UUID] = set()
        for assignment in item.get("assignments") or []:
            if not isinstance(assignment, dict):
                continue
            try:
                document_id = uuid.UUID(str(assignment.get("matter_document_id") or assignment.get("document_id")))
            except (TypeError, ValueError):
                continue
            if document_id not in allowed_documents or document_id in assigned_documents:
                continue
            assigned_documents.add(document_id)
            confidence = min(1.0, max(0.0, float(assignment.get("confidence", 0.5))))
            db.add(
                BatchTopicAssignment(
                    review_batch_id=assessment.review_batch_id,
                    taxonomy_id=taxonomy.id,
                    topic_id=topic.id,
                    matter_document_id=document_id,
                    confidence=confidence,
                    evidence=assignment.get("evidence") if isinstance(assignment.get("evidence"), list) else [],
                )
            )


def _validate_staged_synthesis_unit(
    output: dict[str, Any],
    *,
    unit: dict[str, Any],
    dynamic_input: dict[str, Any],
    matter_definition: str,
) -> None:
    _enforce_named_issue_references(output, matter_definition)
    validate_unit_output(unit, output, allowed_context=dynamic_input)


def _current_synthesis_attempt(
    db: Session,
    assessment: MatterDefinitionAssessmentRun,
    manifest: dict[str, Any],
) -> MatterDefinitionAssessmentSynthesisAttempt:
    attempt = (
        db.get(MatterDefinitionAssessmentSynthesisAttempt, assessment.current_synthesis_attempt_id)
        if assessment.current_synthesis_attempt_id is not None
        else None
    )
    if attempt is not None and attempt.manifest_hash == manifest["content_hash"] and attempt.status == "RUNNING":
        return attempt

    reusable_units: dict[tuple[str, str], MatterDefinitionAssessmentSynthesisUnit] = {}
    if attempt is not None and attempt.manifest_hash == manifest["content_hash"]:
        reusable_units = {
            (row.unit_type, row.unit_key): row
            for row in db.scalars(
                select(MatterDefinitionAssessmentSynthesisUnit).where(
                    MatterDefinitionAssessmentSynthesisUnit.attempt_id == attempt.id,
                    MatterDefinitionAssessmentSynthesisUnit.status == "COMPLETED",
                    MatterDefinitionAssessmentSynthesisUnit.output.is_not(None),
                )
            )
        }

    attempt = MatterDefinitionAssessmentSynthesisAttempt(
        assessment_run_id=assessment.id,
        manifest_version=manifest["version"],
        manifest_hash=manifest["content_hash"],
        manifest=manifest,
        manifest_summary=manifest_summary(manifest),
        workflow_version=SYNTHESIS_WORKFLOW_VERSION,
        status="RUNNING",
        total_unit_count=len(manifest["units"]),
    )
    db.add(attempt)
    db.flush()
    assessment.current_synthesis_attempt_id = attempt.id
    for ordinal, unit in enumerate(manifest["units"], start=1):
        reusable = reusable_units.get((str(unit["unit_type"]), str(unit["unit_key"])))
        db.add(
            MatterDefinitionAssessmentSynthesisUnit(
                attempt_id=attempt.id,
                unit_type=str(unit["unit_type"]),
                unit_key=str(unit["unit_key"]),
                ordinal=ordinal,
                status="COMPLETED" if reusable is not None else "QUEUED",
                input_hash=content_hash(
                    {
                        "manifest_hash": manifest["content_hash"],
                        "unit": unit,
                    }
                ),
                attempt_count=0,
                output=reusable.output if reusable is not None else None,
                completed_at=utcnow() if reusable is not None else None,
            )
        )
    db.flush()
    return attempt


def _synthesis_error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    if isinstance(exc, ValueError):
        return "INVALID_OUTPUT"
    return "MODEL_FAILURE"


def _run_staged_synthesis(
    db: Session,
    *,
    assessment: MatterDefinitionAssessmentRun,
    workflow: WorkflowRun,
    revision: MatterDefinitionRevision,
    matter: Matter,
    step: WorkflowStepRun,
    analyses: list[dict[str, Any]],
    coverage: dict[str, Any],
    model: Any | None,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    retrieval_plan = assessment.configuration_snapshot.get("retrieval_plan")
    if not isinstance(retrieval_plan, dict):
        raise AssessmentError("Assessment retrieval plan is unavailable for synthesis")
    manifest = compile_synthesis_manifest(analyses, coverage, retrieval_plan)
    attempt = _current_synthesis_attempt(db, assessment, manifest)
    assessment.synthesis_status = "RUNNING"
    assessment.completion_disposition = None
    assessment.synthesis_diagnostics = {
        "workflow_version": SYNTHESIS_WORKFLOW_VERSION,
        **manifest_summary(manifest),
        "analysis_input": coverage.get("analysis_input", {}),
    }
    db.commit()

    version = _skill_version(db, assessment, "assessment_synthesis")
    selected_model = model if model is not None else _pinned_model(assessment, "assessment_synthesis")
    units_by_key = {(str(unit["unit_type"]), str(unit["unit_key"])): unit for unit in manifest["units"]}
    unit_rows = list(
        db.scalars(
            select(MatterDefinitionAssessmentSynthesisUnit)
            .where(MatterDefinitionAssessmentSynthesisUnit.attempt_id == attempt.id)
            .order_by(MatterDefinitionAssessmentSynthesisUnit.ordinal)
        )
    )
    for row in unit_rows:
        if row.status == "COMPLETED" and row.output is not None:
            continue
        unit = units_by_key[(row.unit_type, row.unit_key)]
        completed_outputs = [
            {
                "unit_type": completed.unit_type,
                "unit_key": completed.unit_key,
                "output": completed.output,
            }
            for completed in unit_rows
            if completed.status == "COMPLETED"
            and completed.output is not None
            and not (completed.unit_type == "TOPIC_FINDING" and not str(completed.output.get("finding") or "").strip())
        ]
        dynamic_input = unit_dynamic_input(manifest, unit, completed_outputs)
        row.status = "RUNNING"
        row.attempt_count += 1
        row.started_at = utcnow()
        row.completed_at = None
        row.error_code = None
        row.error_message = None
        row.error_details = {}
        db.commit()
        normalization_warnings: list[dict[str, Any]] = []

        def normalize_output(
            output: dict[str, Any],
            *,
            target: dict[str, Any] = unit,
            context: dict[str, Any] = dynamic_input,
            warning_sink: list[dict[str, Any]] = normalization_warnings,
        ) -> dict[str, Any]:
            normalized, warnings = normalize_unit_output(target, output, allowed_context=context)
            warning_sink[:] = warnings
            return normalized

        try:
            output, skill_run = asyncio.run(
                execute_skill_run(
                    db,
                    workflow=workflow,
                    step=step,
                    skill_version=version,
                    scope_type="MATTER_DEFINITION_ASSESSMENT_SYNTHESIS_UNIT",
                    scope_id=row.id,
                    stable_context={"matter_definition": revision.content_markdown},
                    dynamic_input=dynamic_input,
                    cache_identity={
                        "tenant_id": str(workflow.tenant_id),
                        "matter_id": str(matter.id),
                        "guidance_id": str(revision.matter_definition_id),
                        "revision_hash": assessment.definition_content_hash,
                        "skill_version_id": str(version.id),
                        "assessment_id": str(assessment.id),
                        "manifest_hash": manifest["content_hash"],
                        "unit_type": row.unit_type,
                        "unit_key": row.unit_key,
                        "unit_input_hash": row.input_hash,
                    },
                    output_schema=UNIT_OUTPUT_SCHEMAS[row.unit_type],
                    limits=synthesis_unit_execution_limits(row.unit_type, version.limits),
                    additional_instructions=unit_instructions(unit),
                    output_normalizers=(normalize_output,),
                    output_validators=(
                        lambda output, target=unit, context=dynamic_input: _validate_staged_synthesis_unit(
                            output,
                            unit=target,
                            dynamic_input=context,
                            matter_definition=revision.content_markdown,
                        ),
                    ),
                    model=selected_model,
                )
            )
            row.output = output
            row.skill_run_id = skill_run.id
            row.status = "COMPLETED"
            row.error_details = {"normalization_warnings": normalization_warnings} if normalization_warnings else {}
            row.completed_at = utcnow()
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            raise
        except Exception as exc:
            # Model/output failures leave a failed SkillRun and per-request usage in
            # this transaction. Preserve that diagnostic record before updating the
            # synthesis-unit projection.
            db.commit()
            row = db.get(MatterDefinitionAssessmentSynthesisUnit, row.id)
            if row is None:
                raise AssessmentError("Synthesis unit disappeared while recording its failure") from exc
            row.status = "FAILED"
            row.error_code = _synthesis_error_code(exc)
            row.error_message = str(exc)[:4000]
            row.error_details = {
                "exception_type": type(exc).__name__,
                **({"normalization_warnings": normalization_warnings} if normalization_warnings else {}),
            }
            row.completed_at = utcnow()
            db.commit()

    unit_rows = list(
        db.scalars(
            select(MatterDefinitionAssessmentSynthesisUnit)
            .where(MatterDefinitionAssessmentSynthesisUnit.attempt_id == attempt.id)
            .order_by(MatterDefinitionAssessmentSynthesisUnit.ordinal)
        )
    )
    outputs = {
        (row.unit_type, row.unit_key): row.output
        for row in unit_rows
        if row.status == "COMPLETED" and row.output is not None
    }
    failed_units = [
        {
            "unit_type": row.unit_type,
            "unit_key": row.unit_key,
            "attempt_count": row.attempt_count,
            "error_code": row.error_code,
            "error_message": row.error_message,
        }
        for row in unit_rows
        if row.status == "FAILED"
    ]
    normalization_warnings = [
        {
            "unit_type": row.unit_type,
            "unit_key": row.unit_key,
            **warning,
        }
        for row in unit_rows
        for warning in row.error_details.get("normalization_warnings", [])
        if isinstance(warning, dict)
    ]
    completed_count = sum(row.status == "COMPLETED" for row in unit_rows)
    try:
        result, disposition, diagnostics = assemble_synthesis_result(
            manifest,
            outputs,
            failed_units,
            normalization_warnings,
        )
        validate_structured_output(
            {
                key: result[key]
                for key in (
                    "narrative",
                    "findings",
                    "topics",
                    "refinement_assessment",
                    "clarification_questions",
                )
            },
            version.output_schema,
        )
    except Exception as exc:
        finalization_error = {
            "error_code": _synthesis_error_code(exc),
            "error_message": str(exc)[:4000],
            "exception_type": type(exc).__name__,
            "stage": "FINAL_VALIDATION",
            "retryable": False,
        }
        attempt.completed_unit_count = completed_count
        attempt.failed_unit_count = len(failed_units)
        attempt.status = "FAILED"
        attempt.completion_disposition = "ACTION_REQUIRED"
        attempt.diagnostics = {
            **manifest_summary(manifest),
            "failed_units": failed_units,
            "finalization_error": finalization_error,
        }
        attempt.completed_at = utcnow()
        assessment.synthesis_status = "FAILED"
        assessment.completion_disposition = "ACTION_REQUIRED"
        assessment.synthesis_diagnostics = {
            **assessment.synthesis_diagnostics,
            "finalization_error": finalization_error,
            "operator_message": (
                "Document analysis is preserved. The final synthesis result failed deterministic "
                "validation and was not retried unchanged."
            ),
        }
        db.commit()
        raise
    attempt.completed_unit_count = completed_count
    attempt.failed_unit_count = len(failed_units)
    attempt.status = "COMPLETED" if not failed_units else "COMPLETED_WITH_ERRORS"
    attempt.completion_disposition = disposition
    attempt.result = result
    attempt.diagnostics = diagnostics
    attempt.completed_at = utcnow()
    assessment.synthesis_status = "COMPLETED" if not failed_units else "PARTIAL"
    assessment.completion_disposition = disposition
    assessment.synthesis_diagnostics = {
        **diagnostics,
        "analysis_input": coverage.get("analysis_input", {}),
    }
    db.flush()
    return result, disposition, diagnostics


def synthesize_assessment(
    db: Session,
    assessment_id: uuid.UUID,
    *,
    model: Any | None = None,
) -> dict[str, Any]:
    assessment, workflow, revision, matter = _records(db, assessment_id)
    if assessment.synthesis_result is not None:
        return assessment.synthesis_result
    refresh_progress(db, assessment_id)
    db.refresh(assessment)
    analyses, partial, invalid, input_diagnostics = _load_synthesis_document_analyses(
        db,
        assessment,
        matter,
    )
    assessment.partial_coverage_count = partial
    assessment.invalid_result_count = invalid
    coverage = _coverage_envelope(
        assessment,
        successful=len(analyses),
        partial=partial,
        invalid=invalid,
    )
    coverage["analysis_input"] = input_diagnostics
    corpus_statistics, _refinement_signals = _synthesis_context(analyses, coverage)
    assessment.coverage_snapshot = coverage
    assessment.status = "SYNTHESIZING"
    step = _step(db, workflow, ordinal=4, role_key="assessment_synthesis")
    step.status = "RUNNING"
    step.started_at = step.started_at or utcnow()
    if coverage["status"] == "INSUFFICIENT":
        result = {
            "coverage": coverage,
            "corpus_statistics": corpus_statistics,
            "status": "INSUFFICIENT_COVERAGE",
            "narrative": "The assessment did not meet the minimum coverage required for substantive fit conclusions.",
            "findings": [],
            "topics": [],
            "refinement_assessment": {
                "outcome": "INSUFFICIENT_EVIDENCE",
                "rationale": "Coverage did not meet the minimum required to evaluate Matter Definition refinements.",
                "evaluated_dimensions": [
                    {
                        "dimension": dimension,
                        "conclusion": "NOT_EVALUATED",
                        "rationale": "This dimension was not evaluated because corpus coverage was insufficient.",
                        "evidence": [],
                    }
                    for dimension in sorted(REFINEMENT_DIMENSIONS)
                ],
            },
            "clarification_questions": [],
        }
        assessment.synthesis_status = "COMPLETED"
        assessment.completion_disposition = "READY_WITH_WARNINGS"
        assessment.synthesis_diagnostics = {
            "coverage_status": "INSUFFICIENT",
            "operator_message": "The assessment completed, but coverage was insufficient for substantive conclusions.",
            "analysis_input": input_diagnostics,
        }
    else:
        result, _, _ = _run_staged_synthesis(
            db,
            assessment=assessment,
            workflow=workflow,
            revision=revision,
            matter=matter,
            step=step,
            analyses=analyses,
            coverage=coverage,
            model=model,
        )
    _persist_synthesis(db, assessment, result)
    assessment.synthesis_result = result
    step.status = "COMPLETED"
    step.completed_count = 1
    step.completed_at = utcnow()
    db.commit()
    return result


def fail_document(db: Session, assessment_id: uuid.UUID, document_id: uuid.UUID, message: str) -> None:
    assessment = db.get(MatterDefinitionAssessmentRun, assessment_id)
    if assessment is None or assessment.review_batch_run_id is None:
        return
    run_document = db.get(ReviewBatchRunDocument, (assessment.review_batch_run_id, document_id))
    if run_document is not None:
        run_document.status = "FAILED"
        run_document.completed_at = utcnow()
    db.commit()


def archive_superseded_assessments(
    db: Session,
    *,
    assessment: MatterDefinitionAssessmentRun,
    revision: MatterDefinitionRevision,
    archived_at: datetime,
) -> list[uuid.UUID]:
    """Hide older failed attempts once a later assessment completes successfully."""

    db.flush()
    superseded = list(
        db.scalars(
            select(MatterDefinitionAssessmentRun)
            .join(
                MatterDefinitionRevision,
                MatterDefinitionRevision.id == MatterDefinitionAssessmentRun.matter_definition_revision_id,
            )
            .where(
                MatterDefinitionAssessmentRun.matter_id == assessment.matter_id,
                MatterDefinitionAssessmentRun.id != assessment.id,
                MatterDefinitionAssessmentRun.created_at <= assessment.created_at,
                MatterDefinitionAssessmentRun.status.in_(("FAILED", "CANCELED")),
                MatterDefinitionAssessmentRun.archived_at.is_(None),
                MatterDefinitionRevision.matter_definition_id == revision.matter_definition_id,
            )
        )
    )
    for prior in superseded:
        prior.archived_at = archived_at
        prior.archived_by_user_id = None
        prior.archive_reason = "SUPERSEDED"
        prior.superseded_by_assessment_id = assessment.id
    return [prior.id for prior in superseded]


def _assessment_terminal_status(assessment: MatterDefinitionAssessmentRun) -> str:
    has_document_errors = bool(
        assessment.failed_count or assessment.partial_coverage_count or assessment.invalid_result_count
    )
    return (
        "COMPLETED_WITH_ERRORS"
        if has_document_errors
        or assessment.synthesis_status in {"PARTIAL", "FAILED"}
        or assessment.completion_disposition == "ACTION_REQUIRED"
        else "COMPLETED"
    )


def complete_assessment(db: Session, assessment_id: uuid.UUID) -> None:
    assessment, workflow, revision, matter = _records(db, assessment_id)
    refresh_progress(db, assessment_id, commit=False)
    now = utcnow()
    has_document_errors = bool(
        assessment.failed_count or assessment.partial_coverage_count or assessment.invalid_result_count
    )
    coverage_snapshot = assessment.coverage_snapshot if isinstance(assessment.coverage_snapshot, dict) else {}
    analysis_input = coverage_snapshot.get("analysis_input", {})
    if not isinstance(analysis_input, dict):
        analysis_input = {}
    fallback_count = int(analysis_input.get("fallback_document_count", 0) or 0)
    has_document_warnings = bool(has_document_errors or assessment.skipped_count or fallback_count)
    if assessment.completion_disposition == "READY" and has_document_warnings:
        assessment.completion_disposition = "READY_WITH_WARNINGS"
        assessment.synthesis_diagnostics = {
            **assessment.synthesis_diagnostics,
            "document_warnings": {
                "failed_count": assessment.failed_count,
                "skipped_count": assessment.skipped_count,
                "partial_coverage_count": assessment.partial_coverage_count,
                "invalid_result_count": assessment.invalid_result_count,
                "deterministic_fallback_count": fallback_count,
            },
        }
    final_status = _assessment_terminal_status(assessment)
    assessment.status = final_status
    assessment.completed_at = now
    workflow.status = final_status
    workflow.completed_at = now
    step = _step(db, workflow, ordinal=3, role_key="document_analysis", total_count=assessment.selected_count)
    step.status = final_status
    step.completed_at = now
    synthesis_step = _step(db, workflow, ordinal=4, role_key="assessment_synthesis")
    if synthesis_step.status not in {"COMPLETED", "FAILED"}:
        synthesis_step.status = final_status
        synthesis_step.completed_at = now
    review_run = db.get(ReviewBatchRun, assessment.review_batch_run_id)
    if review_run is not None:
        review_run.status = final_status
        review_run.completed_at = now
    superseded_assessment_ids = archive_superseded_assessments(
        db,
        assessment=assessment,
        revision=revision,
        archived_at=now,
    )
    record_audit(
        db,
        tenant_id=matter.client.tenant_id,
        actor_user_id=assessment.initiated_by_user_id,
        action="matter_definition.assessment.completed",
        target_type="matter_definition_assessment_run",
        target_id=assessment.id,
        details={
            "matter_id": str(matter.id),
            "guidance_id": str(revision.matter_definition_id),
            "matter_definition_revision_id": str(revision.id),
            "revision": revision.revision,
            "status": final_status,
            "completion_disposition": assessment.completion_disposition,
            "synthesis_status": assessment.synthesis_status,
            "superseded_assessment_ids": [str(value) for value in superseded_assessment_ids],
        },
    )
    from app.review_programs import project_review_program_assessment_terminal

    project_review_program_assessment_terminal(db, assessment=assessment)
    db.commit()


def fail_assessment(db: Session, assessment_id: uuid.UUID, message: str) -> None:
    # Use the same first lock as progress/finalization so failure recording
    # cannot deadlock with a concurrent provider-batch rollup.
    with db.no_autoflush:
        assessment = db.scalar(
            select(MatterDefinitionAssessmentRun)
            .where(MatterDefinitionAssessmentRun.id == assessment_id)
            .with_for_update()
        )
    if assessment is None or assessment.status == "CANCELED":
        return
    failed_during_synthesis = assessment.status == "SYNTHESIZING"
    if assessment.status == "FAILED" and assessment.error_message:
        message = assessment.error_message
    assessment.status = "FAILED"
    assessment.error_message = message[:4000]
    assessment.completed_at = utcnow()
    if failed_during_synthesis:
        assessment.synthesis_status = "FAILED"
        assessment.completion_disposition = "ACTION_REQUIRED"
        assessment.synthesis_diagnostics = {
            **assessment.synthesis_diagnostics,
            "workflow_error": message[:4000],
            "operator_message": "Document analysis is preserved. Retry synthesis without reprocessing documents.",
        }
    workflow = db.get(WorkflowRun, assessment.workflow_run_id)
    if workflow is not None:
        workflow.status = "FAILED"
        workflow.error_message = message[:4000]
        workflow.completed_at = assessment.completed_at
        steps = db.scalars(
            select(WorkflowStepRun).where(
                WorkflowStepRun.workflow_run_id == workflow.id,
                WorkflowStepRun.status.in_(("QUEUED", "RUNNING")),
            )
        )
        for step in steps:
            latest_failure = db.scalar(
                select(SkillRun)
                .where(
                    SkillRun.workflow_step_run_id == step.id,
                    SkillRun.status == "FAILED",
                )
                .order_by(SkillRun.created_at.desc())
                .limit(1)
            )
            step.status = "FAILED"
            step.failed_count = max(1, step.failed_count)
            step.error_message = (
                latest_failure.error_message if latest_failure and latest_failure.error_message else message
            )[:4000]
            step.completed_at = assessment.completed_at
    review_run = db.get(ReviewBatchRun, assessment.review_batch_run_id) if assessment.review_batch_run_id else None
    if review_run is not None:
        review_run.status = "FAILED"
        review_run.error_message = message[:4000]
        review_run.completed_at = assessment.completed_at
    from app.review_programs import project_review_program_assessment_terminal

    project_review_program_assessment_terminal(db, assessment=assessment)
    db.commit()
